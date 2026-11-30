"""2026-11-30：第 12 章按目录重组后审稿发现的结构硬伤，程序要能查出来；改动大时先自动审一遍。"""
import subprocess
from types import SimpleNamespace

from app.pipelines.real import flow
from app.pipelines.real.checks import run_checks, structure_issues


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


OLD = "\n".join([r"\section{高级 RAG：优化检索}", r"\label{c5:sec:advanced}",
                 "如果说基础 RAG 解决的是有没有资料，高级 RAG 解决的是怎样找得更全、更准、更精确的问题。",
                 r"\subsection{检索前}", r"\label{c5:subsec:pre}", "正文。", ""])
NEW = "\n".join(["如果说基础 RAG 解决的是有没有资料，高级 RAG 解决的是怎样找得更全、更准、更精确的问题。",
                 r"\input{chapters/ch12/figs/c5-fig-advanced}",
                 r"\subsection{检索前}", r"\paragraph{查询改写}\label{c5:subsec:rewrite}", "正文。",
                 r"\paragraph{工程问题}", r"\paragraph{权限}", "正文。", ""])


def test_structure_issues_unit():
    assert structure_issues(OLD) == set()
    assert structure_issues(NEW) == {"lead", "para-label:c5:subsec:rewrite", "empty-para"}
    assert structure_issues("% 注释里的字不算，注释里的字不算，注释里的字不算\n\\subsection{x}\n") == set()


def test_run_checks_reports_only_new_structure_problems(tmp_path):
    repo = tmp_path / "book"
    (repo / "chapters/ch12").mkdir(parents=True)
    (repo / "chapters/ch12/04-advanced.tex").write_text(OLD, encoding="utf-8")
    (repo / "chapters/ch12/00-intro.tex").write_text("本章导语，这里本来就在标题之前，章首导语文件不检查这一条。\n", encoding="utf-8")
    (repo / "refs.bib").write_text("", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "checkout", "-qb", "agent/1-x")
    (repo / "chapters/ch12/04-advanced.tex").write_text(NEW.replace(r"\input{chapters/ch12/figs/c5-fig-advanced}", ""),
                                                       encoding="utf-8")
    (repo / "chapters/ch12/00-intro.tex").write_text("改过的章首导语，仍然在标题之前，这是正常的写法不用报。\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "restructure")
    rep = run_checks(repo, base="master")
    assert not rep.ok and not rep.blocking
    joined = "；".join(rep.problems())
    assert "04-advanced.tex 第一个标题之前有正文" in joined and "c5:subsec:rewrite" in joined and "空的" in joined
    assert "00-intro" not in joined


def test_review_runs_only_for_big_changes(tmp_path, monkeypatch):
    calls = []
    logs = []
    job = SimpleNamespace(ctx=SimpleNamespace(workdir=tmp_path, out_dir=tmp_path, log=lambda s, m: logs.append(m)),
                          base="master")
    monkeypatch.setattr(flow, "changed_lines", lambda w, b: 50)
    assert flow.review_and_fix(job, fix_prompt_head="h", title="t") is None

    monkeypatch.setattr(flow, "changed_lines", lambda w, b: 900)
    monkeypatch.setattr(flow, "head", lambda w: "abc")

    class G:
        stdout = ""
    monkeypatch.setattr("app.pipelines.real.common.git", lambda *a, **k: G())

    def fake_agent(job, prompt, title, step):
        calls.append(step)
        text = ("## 必须改\n1. `a.tex` 开头：导语在标题前。移到标题下。\n2. `b.tex`：例题口径。改。\n\n## 可以不改\n- 无"
                if step == "审稿" else "1 已改；2 已改")
        return SimpleNamespace(text=text)
    monkeypatch.setattr(flow, "agent", fake_agent)
    note = flow.review_and_fix(job, fix_prompt_head="h", title="t")
    assert calls == ["审稿", "按审稿修改"] and "2 条必须改" in note
    assert (tmp_path / "logs" / "审稿.md").is_file()

    calls.clear()
    monkeypatch.setattr(flow, "agent", lambda job, prompt, title, step: (calls.append(step),
                        SimpleNamespace(text="## 必须改\n无\n\n## 可以不改\n- 无"))[1])
    assert flow.review_and_fix(job, fix_prompt_head="h", title="t") is None and calls == ["审稿"]


def test_skills_no_longer_force_minimal_change_for_restructure():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "skills"
    book = (root / "booksmith-book/SKILL.md").read_text(encoding="utf-8")
    maint = (root / "booksmith-maintain/SKILL.md").read_text(encoding="utf-8")
    assert "宁可少改、改准，也不要大面积重写" not in book and "## 十三、按目录重组" in book
    assert "### D. 按目录重组" in maint
    src = (Path(flow.__file__).parent / "maintain.py").read_text(encoding="utf-8")
    assert "按目录重组 / 改写：照 booksmith-book 第十三节" in src
