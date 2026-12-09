"""三个分支合并后的衔接：迁移、清理认识「合并中」、隔离用户与服务之间的交接、停用的成员、
自定义接口地址开工前复查、超长提示词、附件清理。"""
from __future__ import annotations

import dataclasses
import socket
import sqlite3
import sys
from pathlib import Path

import pytest

from app import cleanup, model_creds
from app import pipelines as pipelines_pkg
from app.bookrepo import BookRepo
from app.db import DB
from app.pipelines.base import Ctx, Result
from app.pipelines.real import common, sandbox
from app.pipelines.real import opencode_runner as R
from app.pipelines.real.opencode_runner import OpenCodeRunner
from app.tests.conftest import Client, git


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "ochome"))
    monkeypatch.delenv("BOOKSMITH_TASK_TIMEOUT", raising=False)
    sandbox._PROBE.clear()
    yield
    sandbox._PROBE.clear()


def _admin_id(c: Client) -> int:
    return c.db.get_user_by_name("admin")["id"]


def _task(c: Client, **kw) -> int:
    args = dict(user_id=_admin_id(c), kind="maintain", title="t", request="r")
    args.update(kw)
    return c.db.create_task(**args)


def _age(c: Client, tid: int, days: int) -> None:
    with c.db.conn() as cx:
        cx.execute("UPDATE tasks SET updated_at=? WHERE id=?", (cleanup.cutoff(days), tid))


def _events(c: Client, tid: int) -> list[str]:
    return [e["message"] for e in c.db.events_after(tid, 0)]


class Pipe:
    kind = "maintain"

    def __init__(self):
        self.ran = False

    def run(self, ctx: Ctx) -> Result:
        self.ran = True
        return Result(status="awaiting_review", summary="好了", artifacts=[])


# ======================================================================== 迁移
def test_merged_migration_on_old_database_is_safe_and_repeatable(tmp_path):
    """线上老库：users 没有 session_ver/disabled，artifacts 没有 purged_at，也没有 revoked_sessions 表。"""
    p = tmp_path / "old.sqlite3"
    cx = sqlite3.connect(p)
    cx.executescript("""
    CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        pw_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','member')),
        daily_quota INTEGER NOT NULL DEFAULT 10, created_at TEXT NOT NULL);
    CREATE TABLE tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id),
        kind TEXT NOT NULL, title TEXT NOT NULL, request TEXT NOT NULL DEFAULT '', params_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'queued', branch TEXT, parent_id INTEGER REFERENCES tasks(id), outline TEXT,
        feedback TEXT, summary TEXT, cost_json TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE artifacts(id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL REFERENCES tasks(id),
        name TEXT NOT NULL, path TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL);
    INSERT INTO users(username,pw_hash,role,created_at) VALUES('old','h','member','2026-01-01T00:00:00+08:00');
    INSERT INTO tasks(user_id,kind,title,status,created_at,updated_at)
        VALUES(1,'maintain','t','awaiting_review','2026-01-01T00:00:00+08:00','2026-01-01T00:00:00+08:00');
    INSERT INTO artifacts(task_id,name,path,kind,created_at) VALUES(1,'a.pdf','/x/a.pdf','pdf','2026-01-01T00:00:00+08:00');
    """)
    cx.commit()
    cx.close()
    db = DB(p)
    db.init()
    db.init()                                    # 重复执行不报错
    with db.conn() as c:
        ucols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
        acols = [r[1] for r in c.execute("PRAGMA table_info(artifacts)")]
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert ucols.count("session_ver") == 1 and ucols.count("disabled") == 1
    assert acols.count("purged_at") == 1 and "revoked_sessions" in tables
    u = db.get_user(1)
    assert u["username"] == "old" and u["session_ver"] == 0 and u["disabled"] == 0
    assert db.get_artifact(1)["purged_at"] is None and db.get_status(1) == "awaiting_review"
    db.revoke_session("sid-1", 2**31)            # 新表能用
    assert db.session_revoked("sid-1")


# ======================================================================== 清理认识「合并中」
def test_sweep_keeps_merging_and_unknown_status(admin_client: Client):
    c = admin_client
    repo = c.worker.repo
    merging = _task(c, title="合并中的")
    c.db.update_task(merging, status="merging")
    weird = _task(c, title="认不出的状态")
    c.db.update_task(weird, status="something_new")
    done = _task(c, title="已取消")
    c.db.update_task(done, status="cancelled")
    for tid in (merging, weird, done):
        repo.ensure_worktree(tid, f"agent/{tid}-t")
    st = cleanup.sweep_worktrees(c.db, repo)
    assert repo.worktree_path(merging).exists() and repo.worktree_path(weird).exists()
    assert not repo.worktree_path(done).exists() and st["worktrees"] == 1
    # 分支清理同样不碰合并中的链
    _age(c, merging, 400)
    assert "agent/%s-t" % merging not in cleanup.delete_old_branches(c.db, repo, 1, 1)["branch_names"]


# ======================================================================== 附件清理
def test_purge_uploads_only_when_every_referencing_task_is_old_and_finished(admin_client: Client):
    c = admin_client
    up = c.app.state.settings.data_dir / "uploads"

    def att_dir(name: str) -> tuple[Path, list[dict]]:
        d = up / name
        d.mkdir(parents=True, exist_ok=True)
        f = d / "批注.pdf"
        f.write_bytes(b"x" * 100)
        return d, [{"name": f.name, "path": str(f.resolve()), "size": 100}]

    d_old, a_old = att_dir("aaa1")             # 已结束 40 天：删
    d_recent, a_recent = att_dir("bbb2")       # 已结束 3 天：留
    d_chain, a_chain = att_dir("ccc3")         # 父任务旧、子任务还在待审核：留
    d_review, a_review = att_dir("ddd4")       # 待审核（很久没动）：留
    d_orphan, _ = att_dir("eee5")              # 没有任务引用：对应不上，留
    t1 = _task(c, params={"attachments": a_old})
    c.db.update_task(t1, status="merged")
    _age(c, t1, 40)
    t2 = _task(c, params={"attachments": a_recent})
    c.db.update_task(t2, status="failed")
    _age(c, t2, 3)
    parent = _task(c, params={"attachments": a_chain})
    c.db.update_task(parent, status="rejected")
    _age(c, parent, 40)
    child = _task(c, params={"attachments": a_chain}, parent_id=parent)
    c.db.update_task(child, status="awaiting_review")
    t4 = _task(c, params={"attachments": a_review})
    c.db.update_task(t4, status="awaiting_review")
    _age(c, t4, 400)
    st = cleanup.purge_uploads(c.app.state.settings, c.db, 30)
    assert st["uploads"] == 1 and st["upload_bytes"] == 100
    assert not d_old.exists()
    assert d_recent.exists() and d_chain.exists() and d_review.exists() and d_orphan.exists()
    # 已清理的附件：下载给 410 和一句话
    r = c.get(f"/tasks/{t1}/inputs/0")
    assert r.status_code == 410 and "过期清理" in r.text


# ======================================================================== 停用的成员
def test_disabled_owner_task_is_cancelled_without_running(admin_client: Client, monkeypatch):
    c = admin_client
    pipe = Pipe()
    monkeypatch.setattr(pipelines_pkg, "get_pipeline", lambda kind: pipe)
    bob_id = c.db.create_user("bob", "x", "member")
    tid = _task(c, user_id=bob_id)
    c.db.set_disabled(bob_id, True)
    assert c.worker.run_once()
    assert not pipe.ran and c.db.get_status(tid) == "cancelled"
    assert any("提交人账号已停用" in m for m in _events(c, tid))
    assert not c.worker.repo.worktree_path(tid).exists()


# ======================================================================== 自定义接口地址开工前复查
def _fake_dns(monkeypatch, ip: str):
    def fake(host, port, *a, **kw):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]
    monkeypatch.setattr(model_creds.socket, "getaddrinfo", fake)


def test_custom_base_url_rechecked_before_run(admin_client: Client, monkeypatch):
    c = admin_client
    c.worker.settings = dataclasses.replace(c.worker.settings, pipelines="real")
    pipe = Pipe()
    monkeypatch.setattr(pipelines_pkg, "get_pipeline", lambda kind: pipe)
    owner = _admin_id(c)
    c.worker.creds.save(owner, model_creds.build_key_cred("custom", "m1", "sk-custom-key-123456",
                                                          "https://relay.example.com/v1"))
    _fake_dns(monkeypatch, "10.0.0.8")           # 保存后域名被改指到内网
    tid = _task(c)
    c.worker.run_once()
    assert not pipe.ran and c.db.get_status(tid) == "failed"
    assert any("没通过安全检查" in m and "内网" in m for m in _events(c, tid))
    _fake_dns(monkeypatch, "93.184.216.34")      # 公网：照常跑
    tid2 = _task(c)
    c.worker.run_once()
    assert pipe.ran and c.db.get_status(tid2) == "awaiting_review"


def test_builtin_preset_url_is_not_resolved(monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("内置服务商的地址不该去解析")
    monkeypatch.setattr(model_creds.socket, "getaddrinfo", boom)
    model_creds.ensure_public_base_url(model_creds.build_key_cred("deepseek", "", "sk-abcdefgh12345"))
    model_creds.ensure_public_base_url(None)
    model_creds.ensure_public_base_url(model_creds.free_cred("opencode/x-free"))


# ======================================================================== 超长提示词
def test_long_prompt_goes_to_file(tmp_path):
    ctx = Ctx(task={"user_id": 7}, workdir=tmp_path, out_dir=tmp_path, log=lambda *a: None,
              cancelled=lambda: False, model=model_creds.free_cred("opencode/x-free"))
    runner = OpenCodeRunner(ctx)
    long = "开头的要求。\n" + "很长的章节内容" * 20000           # 远超 100KB
    arg = runner._prompt_arg(long)
    f = tmp_path / ".opencode" / "task-prompt.md"
    assert f.read_text(encoding="utf-8") == long
    assert len(arg.encode("utf-8")) < R.PROMPT_ARG_LIMIT
    assert arg.startswith("开头的要求。") and ".opencode/task-prompt.md，先读完再动手" in arg
    arg.encode("utf-8")                           # 截断处不能切坏汉字
    assert runner._prompt_arg("短提示") == "短提示" and not f.exists()      # 下一次短的：旧文件删掉


def test_long_prompt_reaches_command_line_shortened(tmp_path, monkeypatch):
    ctx = Ctx(task={"user_id": 7}, workdir=tmp_path, out_dir=tmp_path, log=lambda *a: None,
              cancelled=lambda: False, model=model_creds.free_cred("opencode/x-free"))
    runner = OpenCodeRunner(ctx)
    seen = {}

    def fake_popen(cmd, **kw):
        seen["cmd"] = cmd
        raise FileNotFoundError("x")
    monkeypatch.setattr(R.subprocess, "Popen", fake_popen)
    runner._run_once("x" * 300_000, "t", [], "智能体", {})
    assert max(len(a.encode("utf-8")) for a in seen["cmd"]) < R.PROMPT_ARG_LIMIT


# ======================================================================== 隔离用户 → 服务的交接
def test_hand_back_is_noop_without_sandbox(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(sandbox.subprocess, "run", lambda *a, **kw: called.append(a))
    monkeypatch.setattr(sandbox, "probe", lambda refresh=False: (False, "开发机", None))
    sandbox.hand_back(tmp_path)
    assert called == []


def test_hand_back_runs_as_agent_and_opens_locked_root(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(sandbox, "probe", lambda refresh=False: (True, "", 1001))
    monkeypatch.setattr(sandbox, "helper_path", lambda: "/x/bs-sandbox")
    monkeypatch.setattr(sandbox.subprocess, "run", lambda cmd, **kw: called.append(cmd))
    opened = []
    monkeypatch.setattr(sandbox, "_chmod", lambda p, **kw: opened.append((Path(p), kw)))
    sandbox.hand_back(tmp_path, tmp_path / "不存在")
    assert opened == [(tmp_path, {"add": 0o050})]       # 根目录先给组放开读和进入（可能被收紧成 0700）
    assert len(called) == 1
    cmd = called[0]
    assert cmd[0] == "/x/bs-sandbox" and cmd[1] == sys.executable and cmd[-1] == str(tmp_path)
    assert "chmod" in cmd[4] and "st_uid!=me" in cmd[4]


def test_hand_back_code_fixes_own_private_files(tmp_path):
    """直接跑交接脚本（这里属主就是自己）：0600 文件补 g+rw，0700 目录补 g+rwx，符号链接不跟。"""
    import os
    import stat
    import subprocess
    if os.name != "posix":
        pytest.skip("只在 Linux 上有意义")
    d = tmp_path / "w" / "sub"
    d.mkdir(parents=True)
    f = d / "tmp.tex"
    f.write_text("x")
    os.chmod(f, 0o600)
    os.chmod(d, 0o700)
    subprocess.run([sys.executable, "-I", "-c", sandbox._HAND_BACK_CODE, str(tmp_path / "w")], check=True)
    assert stat.S_IMODE(f.stat().st_mode) & 0o060 == 0o060
    assert stat.S_IMODE(d.stat().st_mode) & 0o070 == 0o070


def test_service_git_paths_hand_back_first(book_repo, tmp_path, monkeypatch):
    """服务在 worktree 里动手（提交半成品、合并主干、删 worktree）之前都先交接。"""
    seen = []
    monkeypatch.setattr(sandbox, "hand_back", lambda *p: seen.append([Path(x).name for x in p]))
    repo = BookRepo(book_repo, tmp_path / "wt")
    wt = repo.ensure_worktree(5, "agent/5-x")
    (wt / "new.tex").write_text("半成品", encoding="utf-8")
    repo.recover_worktree(wt, "半成品")
    repo.sync_with_base(wt)
    BookRepo.commit_all(wt, "x")
    repo.remove_worktree(5)
    assert seen.count(["5"]) >= 4


def test_restore_after_review_hands_back_first(book_repo, tmp_path, monkeypatch):
    from app.pipelines.real import flow
    seen = []
    monkeypatch.setattr(sandbox, "hand_back", lambda *p: seen.append(p))
    repo = BookRepo(book_repo, tmp_path / "wt")
    wt = repo.ensure_worktree(6, "agent/6-x")
    before = common.head(wt)
    (wt / "审稿人新建的.md").write_text("x", encoding="utf-8")
    ctx = Ctx(task={}, workdir=wt, out_dir=tmp_path, log=lambda *a: None, cancelled=lambda: False)
    assert flow._restore_after_review(ctx, before, set())
    assert seen and not (wt / "审稿人新建的.md").exists()


def test_opencode_session_cleanup_runs_as_agent_when_sandboxed(tmp_path, monkeypatch):
    home = tmp_path / "ochome"
    (home / ".local" / "share" / "opencode").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "probe", lambda refresh=False: (True, "", 1001))
    monkeypatch.setattr(sandbox, "helper_path", lambda: "/x/bs-sandbox")
    monkeypatch.setenv("BOOKSMITH_OPENCODE_BIN", sys.executable)
    calls = []

    class P:
        returncode = 0
        stdout = "[]"

    def runner(cmd, **kw):
        calls.append((cmd, kw["env"]))
        return P()
    db = type("D", (), {"running_count": lambda self: 0})()
    cleanup.clean_opencode_sessions(db, tmp_path, 30, runner=runner)
    cmd, env = calls[0]
    assert cmd[:2] == ["/x/bs-sandbox", sys.executable] and cmd[2:4] == ["session", "list"]
    assert env["HOME"] == str(home.resolve()) and Path(env["XDG_DATA_HOME"]) == home.resolve() / ".local" / "share"


def test_run_proc_kills_child_when_loop_errors(tmp_path, monkeypatch):
    """轮询循环里意外出错（比如查取消时数据库出错）：子进程也要杀掉，不能留在后台。"""
    killed = []
    monkeypatch.setattr(common, "_kill_tree", lambda proc: (killed.append(proc.pid), proc.kill()))

    def cancelled():
        raise RuntimeError("数据库坏了")
    ctx = Ctx(task={}, workdir=None, out_dir=tmp_path, log=lambda *a: None, cancelled=cancelled)
    with pytest.raises(RuntimeError):
        common.run_proc([sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, ctx, sandbox=False)
    assert killed


def test_merge_conflict_note_is_written_before_sandbox_grants(admin_client: Client, monkeypatch):
    """冲突说明由服务写在 .opencode/ 里，之后每次起智能体时 prepare 才给组放开读写：顺序对，智能体读得到。
    这里确认：说明在流水线开始前已经写好（worker._sync_base 在 pipeline.run 之前），且路径在 info/exclude 里。"""
    c = admin_client
    seen = {}

    class P2(Pipe):
        def run(self, ctx):
            seen["note"] = (Path(ctx.workdir) / ".opencode" / "merge-conflict.md").is_file()
            return super().run(ctx)
    pipe = P2()
    monkeypatch.setattr(pipelines_pkg, "get_pipeline", lambda kind: pipe)
    repo = c.worker.repo
    parent = _task(c, title="父")
    c.worker.run_once()
    branch = c.db.get_task(parent)["branch"]
    wt = repo.ensure_worktree(parent, branch)
    (wt / "chapters" / "ch01.tex").write_text("任务改的\n", encoding="utf-8")
    BookRepo.commit_all(wt, "任务改动")
    repo.remove_worktree(parent)
    (repo.repo / "chapters" / "ch01.tex").write_text("主干改的\n", encoding="utf-8")
    git(repo.repo, "commit", "-qam", "主干改动")
    c.db.update_task(parent, status="rejected")
    child = c.db.create_task(user_id=_admin_id(c), kind="maintain", title="父", request="r",
                             parent_id=parent, feedback="再改改")
    c.db.update_task(child, branch=branch)
    c.worker.run_once()
    assert seen.get("note") is True
    ex = git(wt if wt.exists() else repo.repo, "rev-parse", "--git-path", "info/exclude").strip()
    p = Path(ex) if Path(ex).is_absolute() else (repo.repo / ex)
    assert ".opencode/" in p.read_text(encoding="utf-8")
