"""章节分工：解析分工表、成员只能给自己的章提任务、智能体改了别人的章会被自检拦下。"""
import subprocess
from types import SimpleNamespace

from app import chapters
from app.pipelines.base import Ctx
from app.pipelines.real.checks import run_checks
from app.pipelines.real.flow import task_header
from app.tests.conftest import Client
from app.tests.test_web import member


def test_chapter_of_path():
    assert chapters.chapter_of_path("chapters/ch5/sec1.tex") == 5
    assert chapters.chapter_of_path("chapters/ch12/figs/a.png") == 12
    assert chapters.chapter_of_path("exercises/ch05/student.tex") == 5
    assert chapters.chapter_of_path("slides/ch07/deck.md") == 7
    assert chapters.chapter_of_path("ch4/main.tex") == 4
    for common in ("main.tex", "front/preface.tex", "refs.bib", "figs/x.png", "chapters/readme.md"):
        assert chapters.chapter_of_path(common) is None
    assert chapters.outside(["chapters/ch3/a.tex", "chapters/ch5/b.tex", "main.tex"], [3]) == ["chapters/ch5/b.tex"]
    assert chapters.outside(["chapters/ch5/b.tex"], None) == []


def test_parse_plan():
    users = {"lisi": 2, "zhangsan": 1}
    rows, errors = chapters.parse_plan(
        "# 注释行\n"
        "1 | 第一部分 基础 | 生成式 AI 概览 | ZhangSan\n"
        "第 3 章 ｜ 第二部分 ｜ 预训练 ｜ lisi\n"
        "2\t第一部分 基础\t语言模型\t\n"
        "\n", users)
    assert errors == []
    assert [(r["num"], r["owner_id"]) for r in rows] == [(1, 1), (2, None), (3, 2)]
    assert rows[2]["part"] == "第二部分" and rows[2]["title"] == "预训练"
    _, errors = chapters.parse_plan("1 | a | b | nobody\n2 | a | b |\n2 | a | b |\nx | a | b | c", users)
    assert len(errors) == 3 and "nobody" in errors[0]


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def test_checks_flag_other_peoples_chapters(tmp_path):
    repo = tmp_path / "book"
    for d in ("chapters/ch3", "chapters/ch5"):
        (repo / d).mkdir(parents=True)
    (repo / "chapters/ch3/a.tex").write_text("第三章\n", encoding="utf-8")
    (repo / "chapters/ch5/b.tex").write_text("第五章\n", encoding="utf-8")
    (repo / "refs.bib").write_text("", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "checkout", "-qb", "agent/1-x")
    (repo / "chapters/ch3/a.tex").write_text("第三章，加了一句。\n", encoding="utf-8")
    (repo / "chapters/ch5/b.tex").write_text("第五章，被别人改了。\n", encoding="utf-8")
    (repo / "refs.bib").write_text("@book{x,title={X}}\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "edit")

    rep = run_checks(repo, base="master", allowed_chapters=[3])
    assert rep.forbidden == ["chapters/ch5/b.tex（不是提交人负责的章）"] and not rep.ok
    assert run_checks(repo, base="master", allowed_chapters=[3, 5]).forbidden == []
    assert run_checks(repo, base="master").forbidden == []


def test_prompt_tells_agent_its_chapters(tmp_path):
    ctx = Ctx(task={"id": 7, "title": "t", "branch": "agent/7-t", "request": "改一下", "params": {}},
              workdir=tmp_path, out_dir=tmp_path, log=lambda *_: None, cancelled=lambda: False,
              allowed_chapters=[3, 4])
    head = task_header(SimpleNamespace(ctx=ctx, attachments_text=""), "维护")
    assert "第 3 章、第 4 章" in head and "chapters/ch3/" in head and "只能改这些章的文件" in head
    ctx.allowed_chapters = None
    assert "章节分工" not in task_header(SimpleNamespace(ctx=ctx, attachments_text=""), "维护")


def test_chapter_plan_limits_members(admin_client: Client):
    c = admin_client
    m = member(c)                                   # teacher
    m2 = member(c, "student2", "student-pass-2")
    # 没有分工表：不限制
    assert m.new_task(chapter=5).status_code == 303

    plan = "3 | 第二部分 | 预训练 | teacher\n4 | 第二部分 | 微调 | teacher\n5 | 第三部分 | 推理 | student2\n6 | 第三部分 | 部署 |"
    r = c.post("/admin/chapters", {"plan": plan})
    assert r.status_code == 303
    page = c.get("/admin").text
    assert "3 | 第二部分 | 预训练 | teacher" in page and "（未分配）" in page
    # 写错的用户名不保存
    c.post("/admin/chapters", {"plan": "1 | a | b | ghost"})
    assert len(c.db.list_chapters()) == 4
    # 成员也不能改分工
    assert m.post("/admin/chapters", {"plan": ""}).status_code in (403, 303) and len(c.db.list_chapters()) == 4

    # 新建任务页显示自己的章
    form = m.get("/tasks/new").text
    assert "你负责的章" in form and "预训练" in form and '<option value="5"' not in form
    # 给别人的章提任务被拒
    r = m.new_task(chapter=5)
    assert r.status_code == 403 and "student2" in r.text
    r = m.new_task(kind="slides", chapter=6)
    assert r.status_code == 403 and "还没有分给任何人" in r.text
    # 自己的章、或不指定章都可以
    assert m.new_task(chapter=3).status_code == 303
    assert m.new_task().status_code == 303
    # 没分到章的成员不能提交
    m3 = member(c, "student3", "student-pass-3")
    assert "还没有分到负责的章节" in m3.get("/tasks/new").text
    assert m3.new_task().status_code == 403
    # 管理员不受限制
    assert c.new_task(chapter=5, confirm_dup=1).status_code == 303
    # 书稿批注页能看到分工
    assert "章节分工" in m2.get("/book").text

    # worker 把分工传给流水线
    tid = int(m.new_task(chapter=4).headers["location"].rsplit("/", 1)[1])
    while c.worker.run_once():
        pass
    msgs = [e["message"] for e in c.db.events_after(tid, 0)]
    assert any("只能改第 3 章、第 4 章" in x for x in msgs)

    # 清空后恢复不限制
    assert c.post("/admin/chapters", {"plan": ""}).status_code == 303
    assert not c.db.has_chapter_plan() and m3.new_task().status_code == 303


def test_review_box_shows_touched_chapters(admin_client: Client):
    c = admin_client
    m = member(c)
    c.post("/admin/chapters", {"plan": "1 | 一 | 甲 | teacher\n2 | 一 | 乙 | admin"})
    tid = int(m.new_task(chapter=1).headers["location"].rsplit("/", 1)[1])
    while c.worker.run_once():
        pass
    task = c.db.get_task(tid)
    assert task["status"] == "awaiting_review"
    diff = next((a for a in c.db.list_artifacts(tid) if a["kind"] == "diff"), None)
    assert diff is not None
    from pathlib import Path
    Path(diff["path"]).write_text(
        "diff --git a/chapters/ch1/a.tex b/chapters/ch1/a.tex\n--- a/chapters/ch1/a.tex\n+++ b/chapters/ch1/a.tex\n@@ -1 +1 @@\n-x\n+y\n"
        "diff --git a/chapters/ch2/b.tex b/chapters/ch2/b.tex\n--- a/chapters/ch2/b.tex\n+++ b/chapters/ch2/b.tex\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8")
    page = c.get(f"/tasks/{tid}").text
    assert "这次改动涉及" in page and "第 2 章（admin）" in page and "不是提交人负责的章" in page


def test_shrink_is_only_a_hint(tmp_path):
    """改写旧书初稿时内容变少是正常的：只提示，不算问题；坏引用只提醒；改了不该改的文件才挡审核。"""
    repo = tmp_path / "book"
    (repo / "chapters/ch1").mkdir(parents=True)
    (repo / "chapters/ch1/a.tex").write_text(
        "\n".join([r"\section{一}\label{c1:a}", r"\section{二}", r"\begin{equation}x\end{equation}", ""]),
        encoding="utf-8")
    (repo / "refs.bib").write_text("", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "checkout", "-qb", "agent/1-x")
    (repo / "chapters/ch1/a.tex").write_text(r"\section{新写的一节}" "\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "rewrite")
    rep = run_checks(repo, base="master")
    assert rep.shrink and rep.ok and not rep.blocking and rep.problems() == []
    assert "有减少（只作提示" in rep.markdown()

    (repo / "chapters/ch1/a.tex").write_text(r"\section{新写的一节}见\ref{c1:gone}" "\n", encoding="utf-8")
    (repo / "tools").mkdir()
    (repo / "tools/x.sh").write_text("echo\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "bad ref")
    rep = run_checks(repo, base="master")
    assert not rep.ok and rep.blocking
    assert rep.warnings() == ["找不到标签的引用：c1:gone"]
