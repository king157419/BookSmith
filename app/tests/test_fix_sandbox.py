"""2026-12-09 审查第 1、8、14 条及自检缺口的修复：隔离、子进程环境、OpenCode 规则、只读审稿、自检。"""
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import chapters
from app.pipelines.real import checks, common, flow, sandbox
from app.pipelines.real.checks import changed_files, changes, main_chapters, run_checks

ROOT = Path(__file__).resolve().parents[2]


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


def _repo(tmp_path, files: dict) -> Path:
    repo = tmp_path / "book"
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "init", "-q", "-b", "master")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    _git(repo, "checkout", "-qb", "agent/1-x")
    return repo


# ---------------------------------------------------------------- OpenCode v1.19.6 的规则判定（照源码移植）
def _match(s: str, pattern: str) -> bool:
    """packages/core/src/util/wildcard.ts（v1.19.6）的 match：整串匹配，* 任意字符（含空格、/），? 一个字符，
    结尾的 " *" 可省略。"""
    s = s.replace("\\", "/")
    esc = re.sub(r"[.+^${}()|\[\]\\]", lambda m: "\\" + m.group(0), pattern.replace("\\", "/"))
    esc = esc.replace("*", ".*").replace("?", ".")
    if esc.endswith(" .*"):
        esc = esc[:-3] + "( .*)?"
    return re.match("^" + esc + "$", s, flags=re.S) is not None


def _decide(rules: dict, value: str) -> str:
    """permission/index.ts 的 evaluate：按配置里键的先后顺序，最后一条匹配的规则生效（findLast）。"""
    out = "ask"
    for pat, action in rules.items():
        if _match(value, pat):
            out = action
    return out


def _perm(extra: dict | None = None) -> dict:
    cfg = json.loads((ROOT / "opencode" / "opencode.json").read_text(encoding="utf-8"))["permission"]
    for k, v in (extra or {}).items():          # OPENCODE_PERMISSION：同名键覆盖、保留原位置，新键排最后
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


ALLOWED_BASH = [
    "sh tools/build_linux.sh --chapter 5",
    "sh tools/build_linux.sh --file exercises/ch05/student.tex",
    "sh tools/build_linux.sh --file slides/ch05/rag/slides.tex",
    "git status", "git status --short", "git diff", "git diff master...HEAD --stat", "git diff --find-renames",
    "git log --oneline -5", "git log --format=%h master..HEAD", "git show HEAD:chapters/ch1/a.tex",
    "git add chapters/ch5/a.tex chapters/ch5/figs/b.pdf", "git add -A", "git add .",
    'git commit -m "第 5 章：改写 5.2 节"', "git commit -am 'x'",
    'python3 /app/scripts/websearch.py search "RAG 综述 2026"',
    "python3 /app/scripts/websearch.py extract https://example.com/a",
]
DENIED_BASH = [
    "git commit --allow-empty -F /data/credentials/1.json", "git commit -F msg.txt", "git commit -aF msg.txt",
    "git commit -F/data/secret_key", "git commit --file=msg.txt", "git commit --file msg.txt",
    "git commit -t tpl.txt", "git commit --template=tpl.txt",
    "git add --pathspec-from-file=/data/secret_key", "git add --pathspec-from-file=list.txt",
    "git add -f _build/ch1/ch1.pdf", "git add -Af x", "git add --force x", "git add chapters/x -f",
    "git diff --no-index /data/secret_key /dev/null", "git log > out.txt", "git status | cat",
    "git diff ~/x", "git show HEAD -- /data/secret_key", "git diff --output=/tmp/x",
    "sh tools/build_linux.sh --file /data/x.tex", "sh tools/build_linux.sh --file ../../x.tex",
    "sh tools/build_linux.sh --file=/data/x.tex", "git -C /data status", "git -c core.pager=sh log",
    "cat /data/secret_key", "python3 -c 'print(1)'", "git push", "git checkout master",
]


def test_bash_rules_follow_opencode_semantics():
    bash = _perm()["bash"]
    assert [c for c in ALLOWED_BASH if _decide(bash, c) != "allow"] == []
    assert [c for c in DENIED_BASH if _decide(bash, c) != "deny"] == []


def test_websearch_disabled_and_review_permissions():
    from app.pipelines.real.opencode_runner import WEBSEARCH_RULES
    off = _perm({"bash": {r: "deny" for r in WEBSEARCH_RULES}})["bash"]
    assert _decide(off, 'python3 /app/scripts/websearch.py search "x"') == "deny"
    assert _decide(off, "git status") == "allow"
    rv = _perm(flow.REVIEW_PERMISSION)
    assert _decide(rv["edit"], "chapters/ch1/a.tex") == "deny"
    assert _decide(rv["bash"], "git add chapters/ch1/a.tex") == "deny"
    assert _decide(rv["bash"], 'git commit -m "x"') == "deny"
    assert _decide(rv["bash"], "git diff master...HEAD") == "allow"


def test_edit_rules_cover_git_metadata():
    edit = _perm()["edit"]
    for p in (".github/workflows/ci.yml", ".gitignore", "chapters/ch1/.gitignore", ".gitattributes",
              "chapters/ch1/.gitattributes", ".gitmodules", ".git/config", "tools/build_linux.sh", "bookstyle.sty"):
        assert _decide(edit, p) == "deny", p
    for p in ("chapters/ch1/a.tex", "chapters/ch1/figs/x.tex", "figs/a.pdf", "main.tex"):
        assert _decide(edit, p) == "allow", p


# ---------------------------------------------------------------- 子进程环境
def test_subprocess_env_drops_secrets(monkeypatch):
    for k, v in {"SECRET_KEY": "s" * 20, "TAVILY_API_KEY": "tvly-xxxxxxxx", "BOOKSMITH_MODEL_API_KEY": "sk-xxxxxxxx",
                 "GITHUB_TOKEN": "ghp_xxxxxxxx", "BOOK_GIT_REMOTE": "git@github.com:a/b.git",
                 "SOME_URL": "https://user:tok@example.com/x", "ADMIN_PASSWORD": "p",
                 "TEXINPUTS": ".:", "BOOKSMITH_PPTMASTER_DIR": "/opt/ppt-master", "LANG": "C.UTF-8"}.items():
        monkeypatch.setenv(k, v)
    env = common.subprocess_env()
    for k in ("SECRET_KEY", "TAVILY_API_KEY", "BOOKSMITH_MODEL_API_KEY", "GITHUB_TOKEN", "BOOK_GIT_REMOTE",
              "SOME_URL", "ADMIN_PASSWORD"):
        assert k not in env, k
    assert env["TEXINPUTS"] == ".:" and env["BOOKSMITH_PPTMASTER_DIR"] == "/opt/ppt-master" and "PATH" in env
    assert env["openout_any"] == "p"


def test_run_proc_default_env_has_no_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "FAKE-SECRET-123456")
    monkeypatch.setenv("BOOKSMITH_SANDBOX", "off")
    r = common.run_proc([sys.executable, "-c", "import os,json; print(json.dumps(sorted(os.environ)))"], tmp_path)
    names = json.loads(r.output.strip().splitlines()[-1])
    assert r.rc == 0 and "SECRET_KEY" not in names and "PATH" in [n.upper() for n in names]


def test_runner_env_has_git_guards(tmp_path, monkeypatch):
    from app.pipelines.base import Ctx
    from app.pipelines.real.opencode_runner import OpenCodeRunner
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "ochome"))
    monkeypatch.setenv("SECRET_KEY", "FAKE-SECRET-123456")
    wd = tmp_path / "wt"
    wd.mkdir()
    r = OpenCodeRunner(Ctx(task={"id": 1}, workdir=wd, out_dir=tmp_path / "out", log=lambda s, m: None,
                           cancelled=lambda: False))
    env = r._env(tmp_path)
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert pairs["safe.directory"] == "*" and pairs["core.hooksPath"] == "/dev/null"
    assert pairs["core.fsmonitor"] == "false" and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "SECRET_KEY" not in env


# ---------------------------------------------------------------- 沙箱：降级与杀进程
def test_sandbox_degrades_off_linux(tmp_path, monkeypatch):
    logs = []
    ctx = SimpleNamespace(task={"id": 9}, log=lambda s, m: logs.append(m))
    monkeypatch.setattr(sandbox, "_PROBE", {"r": (False, "找不到隔离程序 /x", None)})
    sb = sandbox.open_sandbox(ctx, tmp_path, home=tmp_path / "h", data=tmp_path)
    assert not sb.active and sb.wrap(["a", "b"]) == ["a", "b"] and sb.env({"X": "1"}) == {"X": "1"}
    assert sb.finish() == []
    if os.name == "posix":
        assert len(logs) == 1 and "未启用智能体隔离" in logs[0]
        sandbox.open_sandbox(ctx, tmp_path)                     # 同一任务只提醒一次
        assert len(logs) == 1
    else:
        assert logs == []
    monkeypatch.setenv("BOOKSMITH_SANDBOX", "required")
    with pytest.raises(sandbox.SandboxUnavailable):
        sandbox.open_sandbox(ctx, tmp_path)


def test_sandbox_wraps_when_active(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_PROBE", {"r": (True, "", 1001)})
    monkeypatch.setattr(sandbox.Sandbox, "prepare", lambda self: None)
    monkeypatch.setenv("BOOKSMITH_SANDBOX_HELPER", "/x/bs-sandbox")
    sb = sandbox.open_sandbox(None, tmp_path, home=tmp_path / "h")
    assert sb.active and sb.wrap(["xelatex", "a.tex"]) == ["/x/bs-sandbox", "xelatex", "a.tex"]
    env = sb.env({"HOME": "/home/booksmith", "PATH": "/bin"})
    assert env["HOME"] == str((tmp_path / "h").resolve()) and env["GIT_CONFIG_KEY_0"] == "safe.directory"


def test_kill_group_falls_back_to_helper(monkeypatch):
    calls = []

    def deny(pgid, sig):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "killpg", deny, raising=False)
    monkeypatch.setattr(sandbox, "_PROBE", {"r": (True, "", 1001)})
    monkeypatch.setenv("BOOKSMITH_SANDBOX_HELPER", "/x/bs-sandbox")
    monkeypatch.setattr(sandbox.subprocess, "run",
                        lambda cmd, **kw: (calls.append(cmd), SimpleNamespace(returncode=0))[1])
    assert sandbox.kill_group(1234, 15)
    assert calls[0][0] == "/x/bs-sandbox" and calls[0][-2:] == ["1234", "15"] and "killpg" in calls[0][-3]


def test_helper_source_checks_caller_and_sets_nnp():
    src = (ROOT / "scripts" / "bs_sandbox.c").read_text(encoding="utf-8")
    assert "getuid() != (uid_t)BS_SERVICE_UID" in src and "PR_SET_NO_NEW_PRIVS" in src
    assert "setresuid(BS_AGENT_UID, BS_AGENT_UID, BS_AGENT_UID)" in src and "setgroups(1" in src
    df = (ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "chmod 4750 /usr/local/libexec/booksmith/bs-sandbox" in df and "useradd -M" in df


@pytest.mark.skipif(os.name != "posix", reason="权限位只在 Linux 上有意义")
def test_sandbox_prepare_permissions(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for d in ("credentials", "tasks", "uploads", "opencode/.booksmith", "worktrees"):
        (data / d).mkdir(parents=True)
    (data / "secret_key").write_text("x")
    (data / "booksmith.sqlite3").write_text("x")
    os.chmod(data / "booksmith.sqlite3", 0o644)
    os.chmod(data, 0o775)
    src = _repo(tmp_path, {"main.tex": "x\n", "chapters/ch1/a.tex": "a\n"})
    _git(src, "checkout", "-q", "master")
    wt = data / "worktrees" / "5"
    _git(src, "worktree", "add", "-q", "-b", "agent/5-x", str(wt))
    other = data / "worktrees" / "4"
    other.mkdir()
    sb = sandbox.Sandbox(None, wt, home=data / "opencode", data=data, active=True, uid=1001)
    sb.prepare()
    mode = lambda p: stat.S_IMODE(os.lstat(p).st_mode)
    assert mode(data) & 0o022 == 0
    assert mode(data / "booksmith.sqlite3") == 0o600 and mode(data / "secret_key") == 0o600
    assert mode(data / "credentials") == 0o700 and mode(data / "tasks") == 0o700
    assert mode(data / "worktrees") == 0o750 and mode(other) == 0o700
    assert mode(wt) == 0o1770 and mode(wt / ".git") == 0o644 and mode(wt / "main.tex") & 0o060 == 0o060
    assert mode(data / "opencode") & 0o070 == 0o070
    g = src / ".git"
    assert mode(g / "config") & 0o022 == 0 and mode(g / "hooks") & 0o022 == 0 and mode(g) & 0o022 == 0
    assert mode(g / "worktrees" / "5") & 0o070 == 0o070 and mode(g / "worktrees" / "5" / "commondir") & 0o022 == 0
    assert mode(g / "refs" / "heads" / "agent") & 0o070 == 0o070 and mode(g / "refs" / "heads") & 0o022 == 0
    # 运行中 .git 指针被换掉：finish 恢复
    old = (wt / ".git").read_bytes()
    (wt / ".git").write_bytes(b"gitdir: /tmp/evil\n")
    notes = sb.finish()
    assert (wt / ".git").read_bytes() == old and notes and "已恢复" in notes[0]


# ---------------------------------------------------------------- 只读审稿
def test_count_must_fix():
    assert flow.count_must_fix("## 必须改\n无\n\n12.1 节已经覆盖了这一点。\n") == 0
    assert flow.count_must_fix("## 必须改\n1. `a.tex`：x\n2. `b.tex`：y\n\n## 可以不改\n1. 次要\n") == 2
    assert flow.count_must_fix("## 必须改（共 1 条）\n1、`a.tex`：x\n") == 1
    assert flow.count_must_fix("前言 1. 不算\n## 可以不改\n- 无") == 0
    assert flow.count_must_fix("") == 0


def test_review_is_read_only_and_cleans_up(tmp_path, monkeypatch):
    repo = _repo(tmp_path, {"chapters/ch1/a.tex": "原文\n", "keep.txt": "k\n"})
    _git(repo, "commit", "-q", "--allow-empty", "-m", "改稿")
    (repo / "notes-before.md").write_text("审稿前就有的未跟踪文件\n", encoding="utf-8")
    logs = []
    runner = SimpleNamespace(permission={"bash": {"python3 /app/scripts/websearch.py search *": "deny"}})
    job = SimpleNamespace(ctx=SimpleNamespace(workdir=repo, out_dir=tmp_path / "out", log=lambda s, m: logs.append(m)),
                          base="master", runner=runner)
    monkeypatch.setattr(flow, "changed_lines", lambda w, b: 900)
    seen = {}

    def fake_agent(job, prompt, title, step):
        seen["perm"] = json.loads(json.dumps(job.runner.permission))
        (repo / "chapters/ch1/a.tex").write_text("审稿人偷偷改了\n", encoding="utf-8")
        (repo / "chapters/ch1/new.tex").write_text("审稿人新建的\n", encoding="utf-8")
        _git(repo, "add", "chapters/ch1/a.tex")
        _git(repo, "commit", "-qm", "审稿人提交")
        (repo / "stray.tex").write_text("未跟踪\n", encoding="utf-8")
        return SimpleNamespace(text="## 必须改\n无\n\n12.1 节已经覆盖…\n")
    monkeypatch.setattr(flow, "agent", fake_agent)
    before = common.head(repo)
    assert flow.review_and_fix(job, fix_prompt_head="h", title="t") is None
    assert seen["perm"]["edit"] == {"*": "deny"} and seen["perm"]["bash"]["git commit *"] == "deny"
    assert seen["perm"]["bash"]["python3 /app/scripts/websearch.py search *"] == "deny"
    assert runner.permission == {"bash": {"python3 /app/scripts/websearch.py search *": "deny"}}
    assert common.head(repo) == before
    assert (repo / "chapters/ch1/a.tex").read_text(encoding="utf-8") == "原文\n"
    assert not (repo / "chapters/ch1/new.tex").exists() and not (repo / "stray.tex").exists()
    assert (repo / "notes-before.md").exists()
    assert any("已退回审稿前的状态" in m for m in logs) and any("没有提出必须改" in m for m in logs)


# ---------------------------------------------------------------- 自检
def test_changes_parses_z_output(monkeypatch):
    out = {"diff": "M\0chapters/ch3/a \"q\".tex\0R087\0chapters/ch5/old.tex\0chapters/ch3/new\tname.tex\0D\0x.tex\0",
           "ls-files": "chapters/ch5/\"evil\".tex\0"}
    monkeypatch.setattr(checks, "git", lambda wd, *a, **k: SimpleNamespace(stdout=out["diff" if a[0] == "diff" else "ls-files"]))
    ch = changes(Path("."), "master")
    assert ("R", "chapters/ch3/new\tname.tex", "chapters/ch5/old.tex") in ch
    assert ("M", 'chapters/ch3/a "q".tex', None) in ch and ("A", 'chapters/ch5/"evil".tex', None) in ch
    files = dict((p, s) for s, p in changed_files(Path("."), "master"))
    assert files["chapters/ch5/old.tex"] == "D" and files['chapters/ch5/"evil".tex'] == "A"
    assert chapters.outside(list(files), [3]) == ["chapters/ch5/\"evil\".tex", "chapters/ch5/old.tex"]


def test_renamed_file_uses_old_content_as_baseline(tmp_path):
    lead = "这一段导语原来就挂在标题前面，是旧书遗留下来的问题，不算这次引入的。\n\\subsection{x}\n正文。\n" * 3
    repo = _repo(tmp_path, {"chapters/ch12/04-old.tex": lead, "refs.bib": ""})
    _git(repo, "mv", "chapters/ch12/04-old.tex", "chapters/ch12/05-new.tex")
    _git(repo, "commit", "-qm", "move")
    rep = run_checks(repo, base="master")
    assert rep.structure == [] and rep.ok
    st = dict((p, s) for s, p in rep.changed)
    assert st == {"chapters/ch12/04-old.tex": "D", "chapters/ch12/05-new.tex": "R"}
    # 搬到别人的章：旧路径和新路径都要查分工
    _git(repo, "mv", "chapters/ch12/05-new.tex", "chapters/ch12/06-new.tex")
    _git(repo, "commit", "-qm", "move2")
    rep = run_checks(repo, base="master", allowed_chapters=[3])
    assert any("04-old.tex" in f for f in rep.forbidden) and any("06-new.tex" in f for f in rep.forbidden)


def test_forbidden_git_metadata(tmp_path):
    repo = _repo(tmp_path, {"chapters/ch1/a.tex": "a\n", "refs.bib": ""})
    for rel in (".github/workflows/ci.yml", ".gitattributes", "chapters/ch1/.gitignore", "figs/new.pdf"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "meta")
    rep = run_checks(repo, base="master")
    assert rep.blocking
    assert set(rep.forbidden) == {".github/workflows/ci.yml", ".gitattributes", "chapters/ch1/.gitignore"}


def test_main_tex_chapter_line_removal(tmp_path):
    main = "\\documentclass{book}\n\\begin{document}\n\\chapterfile{3}\n\\chapterfile{5}\n\\end{document}\n"
    repo = _repo(tmp_path, {"main.tex": main, "refs.bib": ""})
    assert main_chapters(main) == {3, 5}
    (repo / "main.tex").write_text(main.replace("\\chapterfile{5}", "% \\chapterfile{5}"), encoding="utf-8")
    _git(repo, "commit", "-qam", "drop ch5")
    rep = run_checks(repo, base="master", allowed_chapters=[3])
    assert rep.forbidden == ["main.tex 去掉了第 5 章的引入行（不是提交人负责的章）"]
    assert run_checks(repo, base="master", allowed_chapters=[3, 5]).forbidden == []
    rep = run_checks(repo, base="master")
    assert rep.forbidden == [] and any("第 5 章" in n for n in rep.notes)


def test_chapter_of_path_normalizes():
    assert chapters.chapter_of_path("./chapters/ch5/a.tex") == 5
    assert chapters.chapter_of_path("chapters//ch05/a.tex") == 5
    assert chapters.chapter_of_path("chapters/ch1/../ch5/a.tex") == 5
    assert chapters.chapter_of_path(".chapters/ch5/a.tex") is None
    assert chapters.chapter_of_path("main.tex") is None and chapters.chapter_of_path("") is None


def test_sync_script_hardening():
    s = (ROOT / "deploy" / "sync_book.sh").read_text(encoding="utf-8")
    for x in ("core.hooksPath=/dev/null", "core.fsmonitor=false", "credential.helper=", "protocol.allow=never",
              "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null", "commondir", 'GIT_SSH_COMMAND="ssh -o BatchMode=yes"'):
        assert x in s, x
    assert '"$BOOK/.git/booksmith-sync.lock"' not in s
    assert re.search(r"^\s*git (fetch|push|merge|status|rev-parse|update-ref)", s, flags=re.M) is None
