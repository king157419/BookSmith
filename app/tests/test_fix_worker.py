"""后台任务健壮性修复（审查 2026-12-09）的测试：总时限、兜底、令牌回存、续做前合主干、附录改动、
定期清理、取消竞态、被中断后重新排队、免费模型、服务器 Key、检索次数锁。全部用假的智能体 / 子进程，不联网。"""
from __future__ import annotations

import dataclasses
import http.client
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import cleanup, model_creds
from app import pipelines as pipelines_pkg
from app import worker as worker_mod
from app.bookrepo import BookRepo, RepoError
from app.db import DB
from app.pipelines.base import Ctx, PipelineCancelled, Result, TaskTimedOut
from app.pipelines.real import opencode_runner as R
from app.pipelines.real.common import DEFAULT_EXCLUDES, ensure_excludes
from app.pipelines.real.flow import affected_chapters, task_header
from app.pipelines.real.opencode_runner import OpenCodeRunner, RunResult
from app.tests.conftest import Client, git

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated_opencode_home(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_OPENCODE_HOME", str(tmp_path / "ochome"))
    monkeypatch.delenv("BOOKSMITH_OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("BOOKSMITH_FREE_MODELS", raising=False)
    monkeypatch.delenv("BOOKSMITH_TASK_TIMEOUT", raising=False)
    R._FREE_PREF.update(model=None, until=0.0)
    yield
    R._FREE_PREF.update(model=None, until=0.0)


def _admin_id(c: Client) -> int:
    return c.db.get_user_by_name("admin")["id"]


def _task(c: Client, **kw) -> int:
    args = dict(user_id=_admin_id(c), kind="maintain", title="t", request="r")
    args.update(kw)
    return c.db.create_task(**args)


def _events(c: Client, tid: int) -> list[str]:
    return [e["message"] for e in c.db.events_after(tid, 0)]


class CapturePipe:
    """假流水线：记下 ctx，按需要执行一段动作，然后交审核。"""
    kind = "maintain"

    def __init__(self, action=None, status="awaiting_review", artifacts=None):
        self.action = action
        self.status = status
        self.artifacts = artifacts
        self.ctx: Ctx | None = None
        self.task_snapshot: dict = {}

    def run(self, ctx: Ctx) -> Result:
        self.ctx = ctx
        self.task_snapshot = dict(ctx.task)
        if self.action:
            self.action(ctx)
        arts = self.artifacts(ctx) if callable(self.artifacts) else (self.artifacts or [])
        return Result(status=self.status, summary="好了", artifacts=arts)


def _use(monkeypatch, pipe):
    monkeypatch.setattr(pipelines_pkg, "get_pipeline", lambda kind: pipe)


def _runner_ctx(tmp_path, cred=None, **kw):
    logs = []
    ctx = Ctx(task={"user_id": 7}, workdir=tmp_path, out_dir=tmp_path, log=lambda *a: logs.append(a[1]),
              cancelled=lambda: False, model=cred, **kw)
    return ctx, logs


# ======================================================================== 1. 总时限
def test_runner_refuses_new_session_near_deadline(tmp_path):
    ctx, logs = _runner_ctx(tmp_path, model_creds.free_cred("opencode/glm-5.3-flash-free"), deadline=time.time() + 60)
    runner = OpenCodeRunner(ctx)                      # 默认要留 300 秒
    runner._run_once = lambda *a: pytest.fail("快到总时限了还开了新会话")
    with pytest.raises(TaskTimedOut):
        runner.run("hi", title="t")
    assert any("不再开新的智能体会话" in m for m in logs)


def test_free_model_stalled_midway_switches_instead_of_retrying(tmp_path, monkeypatch):
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    ctx, logs = _runner_ctx(tmp_path, model_creds.free_cred("opencode/deepseek-v4.1-flash-free"))
    runner = OpenCodeRunner(ctx)
    tried, prompts = [], []

    def call(prompt, title, files, step, env):
        tried.append(runner.model)
        prompts.append(prompt)
        if len(tried) == 1:      # 开了头、中途挂住
            return RunResult(ok=False, steps=4, tool_calls=3, stalled=True, error="300s 没有任何进展")
        return RunResult(ok=True, steps=2)

    monkeypatch.setattr(runner, "_run_once", call)
    assert runner.run("干活", title="t", retries=2).ok
    assert tried == ["opencode/deepseek-v4.1-flash-free", "opencode/glm-5.3-flash-free"]
    assert "上一次会话中途出错" in prompts[1] and "git status" in prompts[1]


def _fake_opencode(tmp_path, monkeypatch, body: str):
    script = tmp_path / "fake_opencode.py"
    script.write_text(body, encoding="utf-8")
    real = subprocess.Popen
    monkeypatch.setattr(R.subprocess, "Popen", lambda cmd, **kw: real([sys.executable, str(script)], **kw))


def test_runner_kills_session_that_hangs_after_first_event(tmp_path, monkeypatch):
    _fake_opencode(tmp_path, monkeypatch,
                   "import json,time\nprint(json.dumps({'type':'step_start','sessionID':'s1','part':{}}),flush=True)\n"
                   "time.sleep(60)\n")
    ctx, _ = _runner_ctx(tmp_path, model_creds.free_cred("opencode/glm-5.3-flash-free"))
    runner = OpenCodeRunner(ctx, idle_timeout=3)
    t0 = time.time()
    r = runner._run_once("hi", "t", [], "智能体", {**os.environ})
    assert time.time() - t0 < 30
    assert not r.ok and r.stalled and not r.no_response and "没有任何进展" in r.error


def test_runner_kills_session_at_task_deadline(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_AGENT_MIN_SECONDS", "1")
    _fake_opencode(tmp_path, monkeypatch,
                   "import json,time\nwhile True:\n    print(json.dumps({'type':'reasoning','part':{'text':'想'}}),flush=True)\n"
                   "    time.sleep(0.5)\n")
    ctx, _ = _runner_ctx(tmp_path, model_creds.free_cred("opencode/glm-5.3-flash-free"), deadline=time.time() + 3)
    runner = OpenCodeRunner(ctx)
    t0 = time.time()
    with pytest.raises(TaskTimedOut):
        runner.run("hi", title="t")
    assert time.time() - t0 < 30


def test_worker_task_timeout_fails_and_keeps_branch(admin_client: Client, monkeypatch):
    c = admin_client
    monkeypatch.setenv("BOOKSMITH_TASK_TIMEOUT", "1")

    def slow(ctx):
        (Path(ctx.workdir) / "half.tex").write_text("写了一半\n", encoding="utf-8")
        while True:                          # 像编译一样一直跑，只看 ctx.cancelled()
            if ctx.cancelled():
                raise PipelineCancelled()
            time.sleep(0.05)

    _use(monkeypatch, CapturePipe(slow))
    tid = _task(c)
    c.worker.run_once()
    t = c.db.get_task(tid)
    assert t["status"] == "failed" and "超时" in t["summary"] and "继续修改" in t["summary"]
    assert not c.worker.repo.worktree_path(tid).exists()
    assert c.worker.repo.branch_exists(t["branch"])
    log = git(c.worker.repo.repo, "log", "--format=%s", t["branch"])
    assert "到总时限时的半成品" in log


# ======================================================================== 2. 兜底
@pytest.mark.parametrize("exc", [
    subprocess.TimeoutExpired(["git", "worktree"], 300),
    http.client.IncompleteRead(b"abc", 10),
    sqlite3.OperationalError("database is locked"),
    RuntimeError("连不上 sk-abcdefgh12345678xyz"),
])
def test_any_error_in_preparation_ends_in_failed(admin_client: Client, monkeypatch, exc):
    c = admin_client

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(c.worker.repo, "ensure_worktree", boom)
    tid = _task(c)
    assert c.worker.run_once() is True
    t = c.db.get_task(tid)
    assert t["status"] == "failed"
    msgs = " ".join(_events(c, tid))
    assert type(exc).__name__ in msgs and "sk-abcdefgh12345678xyz" not in msgs


def test_error_after_pipeline_also_ends_in_failed(admin_client: Client, monkeypatch):
    c = admin_client
    _use(monkeypatch, CapturePipe(status="failed"))

    def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(c.worker, "_save_diff", boom)
    tid = _task(c)
    c.worker.run_once()
    assert c.db.get_task(tid)["status"] == "failed"
    assert not c.worker.repo.worktree_path(tid).exists()


def test_finish_failed_retries_when_db_is_busy(admin_client: Client, monkeypatch):
    c = admin_client
    tid = _task(c)
    c.db.update_task(tid, status="running")
    real = c.db.update_task
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(*a, **k)

    monkeypatch.setattr(worker_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(c.db, "update_task", flaky)
    assert c.worker._finish_failed(tid, "出错了")
    assert c.db.get_status(tid) == "failed"


# ======================================================================== 3. 令牌回存
CHATGPT = {"mode": "chatgpt", "provider": "openai", "model": "openai/gpt-5.4", "account": "someone@example.com",
           "auth": {"type": "oauth", "refresh": "refresh-old-0001", "access": "access-old-0001", "expires": 1,
                    "accountId": "acc-1"}}


def test_credstore_update_if_same(tmp_path):
    s = model_creds.CredStore(tmp_path)
    s.save(1, CHATGPT)
    new_auth = {**CHATGPT["auth"], "refresh": "refresh-new-0002", "access": "access-new-0002"}
    tmp_model = {**CHATGPT, "model": "openai/gpt-5.5"}
    assert s.update_if_same(1, tmp_model, auth=new_auth, expect_refresh="refresh-old-0001")
    cur = s.get(1)
    assert cur["model"] == "openai/gpt-5.4" and cur["auth"]["refresh"] == "refresh-new-0002"
    assert cur["auth"]["accountId"] == "acc-1"
    # 期间重新登录过（refresh 变了）：不覆盖
    assert not s.update_if_same(1, CHATGPT, auth={"refresh": "x-stale-0003"}, expect_refresh="refresh-old-0001")
    # 换了账号：不写
    s.save(1, {**CHATGPT, "account": "other@example.com"})
    assert not s.update_if_same(1, CHATGPT, auth=new_auth)
    # 删了：不写、不重建
    s.delete(1)
    assert not s.update_if_same(1, CHATGPT, auth=new_auth) and s.get(1) is None
    assert not list(tmp_path.glob("*.tmp"))


def test_credstore_temp_file_has_random_suffix(tmp_path, monkeypatch):
    seen = []
    real = model_creds.os.replace
    monkeypatch.setattr(model_creds.os, "replace", lambda a, b: (seen.append(Path(a).name), real(a, b)))
    a, b = model_creds.CredStore(tmp_path), model_creds.CredStore(tmp_path)
    a.save(3, CHATGPT)
    b.save(3, CHATGPT)
    assert len(set(seen)) == 2 and all(n.startswith("3.json.") and n.endswith(".tmp") for n in seen)


def test_worker_saves_rotated_token_without_changing_model(admin_client: Client, monkeypatch):
    c = admin_client
    uid = _admin_id(c)
    c.worker.creds.save(uid, CHATGPT)

    def act(ctx):
        assert ctx.model["model"] == "openai/gpt-5.5"           # 这次临时选的
        ctx.save_model({**ctx.model, "auth": {**ctx.model["auth"], "refresh": "refresh-new-0002"}})

    _use(monkeypatch, CapturePipe(act))
    _task(c, params={"model": "mine:gpt-5.5"})
    c.worker.run_once()
    cur = c.worker.creds.get(uid)
    assert cur["model"] == "openai/gpt-5.4" and cur["auth"]["refresh"] == "refresh-new-0002"


def test_worker_does_not_restore_changed_or_deleted_cred(admin_client: Client, monkeypatch):
    c = admin_client
    uid = _admin_id(c)
    other = {**CHATGPT, "account": "new@example.com", "auth": {**CHATGPT["auth"], "refresh": "refresh-other-9"}}
    c.worker.creds.save(uid, CHATGPT)

    def switch(ctx):
        c.worker.creds.save(uid, other)             # 任务运行期间用户换了账号
        ctx.save_model({**ctx.model, "auth": {**ctx.model["auth"], "refresh": "refresh-new-0002"}})

    _use(monkeypatch, CapturePipe(switch))
    tid = _task(c)
    c.worker.run_once()
    assert c.worker.creds.get(uid)["auth"]["refresh"] == "refresh-other-9"
    assert any("没有存回" in m for m in _events(c, tid))

    c.worker.creds.save(uid, CHATGPT)

    def delete(ctx):
        c.worker.creds.delete(uid)
        ctx.save_model({**ctx.model, "auth": {**ctx.model["auth"], "refresh": "refresh-new-0002"}})

    _use(monkeypatch, CapturePipe(delete))
    _task(c)
    c.worker.run_once()
    assert c.worker.creds.get(uid) is None


def test_runner_writes_owner_marker_and_removes_it(tmp_path):
    ctx, _ = _runner_ctx(tmp_path, dict(CHATGPT))
    runner = OpenCodeRunner(ctx)
    runner._write_auth()
    marker = R.auth_marker_path(runner.home)
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["user_id"] == 7 and data["account"] == CHATGPT["account"]
    assert "refresh-old-0001" not in marker.read_text(encoding="utf-8")
    assert data["refresh_sha"] == R.refresh_hash("refresh-old-0001")
    runner._collect_auth()
    assert not marker.exists() and not R.auth_file_path(runner.home).exists()


def _leftover(home: Path, uid: int, cred: dict, rotated: str):
    f, m = R.auth_file_path(home), R.auth_marker_path(home)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"openai": {**cred["auth"], "refresh": rotated}}), encoding="utf-8")
    m.write_text(json.dumps({"user_id": uid, "mode": cred["mode"], "provider": cred["provider"],
                             "account": cred["account"], "account_id": cred["auth"]["accountId"],
                             "refresh_sha": R.refresh_hash(cred["auth"]["refresh"])}), encoding="utf-8")
    return f, m


def test_leftover_auth_after_crash_is_saved_back(admin_client: Client):
    c = admin_client
    uid = _admin_id(c)
    c.worker.creds.save(uid, CHATGPT)
    f, m = _leftover(R.opencode_home(), uid, CHATGPT, "refresh-rotated-7")
    c.worker.recover_leftover_auth()
    assert c.worker.creds.get(uid)["auth"]["refresh"] == "refresh-rotated-7"
    assert c.worker.creds.get(uid)["model"] == CHATGPT["model"]
    assert not f.exists() and not m.exists()
    # 已经换成别的账号：残留的不存回，照样删掉
    other = {**CHATGPT, "account": "new@example.com"}
    c.worker.creds.save(uid, other)
    f, m = _leftover(R.opencode_home(), uid, CHATGPT, "refresh-rotated-8")
    c.worker.recover_leftover_auth()
    assert c.worker.creds.get(uid)["auth"]["refresh"] == CHATGPT["auth"]["refresh"]
    assert not f.exists() and not m.exists()


# ======================================================================== 4. 进度里不带账号
def test_progress_does_not_show_account(admin_client: Client, monkeypatch):
    c = admin_client
    uid = _admin_id(c)
    c.worker.creds.save(uid, {"mode": "copilot", "provider": "github-copilot", "account": "octo-cat-user",
                              "model": "github-copilot/gpt-5.4",
                              "auth": {"type": "oauth", "refresh": "gho_tok_123456", "access": "gho_tok_123456",
                                       "expires": 0}})
    monkeypatch.setattr(worker_mod, "copilot_models", lambda tok: None)
    tid = _task(c)
    c.worker.run_once()
    msgs = _events(c, tid)
    assert any("使用提交人自己的模型：GitHub Copilot 账号 · gpt-5.4" == m for m in msgs)
    assert not any("octo-cat-user" in m for m in msgs)


def test_copilot_temp_choice_does_not_change_default(admin_client: Client, monkeypatch):
    c = admin_client
    uid = _admin_id(c)
    c.worker.creds.save(uid, {"mode": "copilot", "provider": "github-copilot", "account": "octo",
                              "model": "github-copilot/gpt-5.4",
                              "auth": {"type": "oauth", "refresh": "gho_tok_123456", "access": "x", "expires": 0}})
    monkeypatch.setattr(worker_mod, "copilot_models", lambda tok: ["gpt-4.1", "gpt-5.4"])
    _task(c, params={"model": "mine:claude-sonnet-5.5"})      # 临时选了账号里没有的
    c.worker.run_once()
    cur = c.worker.creds.get(uid)
    assert cur["model"] == "github-copilot/gpt-5.4" and cur["available"] == ["gpt-4.1", "gpt-5.4"]


# ======================================================================== 5. 合并冲突
def _repo(book_repo: Path, tmp_path: Path) -> BookRepo:
    return BookRepo(book_repo, tmp_path / "wt")


def _commit_master(book_repo: Path, rel: str, text: str | None, msg: str = "master 改动"):
    p = book_repo / rel
    if text is None:
        git(book_repo, "rm", "-q", rel)
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        git(book_repo, "add", "-A")
    git(book_repo, "commit", "-q", "-m", msg)


def test_sync_with_base_conflict_takes_master_and_returns_own_diff(book_repo, tmp_path):
    repo = _repo(book_repo, tmp_path)
    wt = repo.ensure_worktree(1, "agent/1-x")
    (wt / "chapters" / "ch01.tex").write_text("第一章（本任务的改法）\n", encoding="utf-8")
    (wt / "chapters" / "ch02.tex").write_text("第二章，本任务新加\n", encoding="utf-8")
    BookRepo.commit_all(wt, "任务改动")
    _commit_master(book_repo, "chapters/ch01.tex", "第一章（别的任务先合并的改法）\n")
    r = repo.sync_with_base(wt)
    assert r["status"] == "resolved" and r["conflicts"] == ["chapters/ch01.tex"]
    text = (wt / "chapters" / "ch01.tex").read_text(encoding="utf-8")
    assert text == "第一章（别的任务先合并的改法）\n" and "<<<<<<<" not in text
    assert (wt / "chapters" / "ch02.tex").is_file()                 # 不冲突的改动保留
    assert "本任务的改法" in r["own_diff"]
    assert subprocess.run(["git", "merge-base", "--is-ancestor", "master", "HEAD"], cwd=wt).returncode == 0
    assert not git(wt, "status", "--porcelain").strip()
    # 之后审核通过就不会再冲突
    assert repo.merge("agent/1-x", "合并")


def test_sync_with_base_modify_delete_conflict(book_repo, tmp_path):
    repo = _repo(book_repo, tmp_path)
    wt = repo.ensure_worktree(2, "agent/2-x")
    (wt / "chapters" / "ch01.tex").write_text("改过\n", encoding="utf-8")
    BookRepo.commit_all(wt, "任务改动")
    _commit_master(book_repo, "chapters/ch01.tex", None, "master 删掉了")
    r = repo.sync_with_base(wt)
    assert r["status"] == "resolved" and not (wt / "chapters" / "ch01.tex").exists()
    assert not git(wt, "status", "--porcelain").strip()


def test_sync_with_base_clean_and_uptodate(book_repo, tmp_path):
    repo = _repo(book_repo, tmp_path)
    wt = repo.ensure_worktree(3, "agent/3-x")
    assert repo.sync_with_base(wt)["status"] == "uptodate"
    (wt / "chapters" / "ch02.tex").write_text("新\n", encoding="utf-8")
    BookRepo.commit_all(wt, "任务改动")
    _commit_master(book_repo, "main.tex", "\\documentclass{book}\n% 改了\n")
    assert repo.sync_with_base(wt)["status"] == "merged"


def test_merge_error_messages(book_repo, tmp_path):
    repo = _repo(book_repo, tmp_path)
    wt = repo.ensure_worktree(4, "agent/4-x")
    (wt / "chapters" / "ch01.tex").write_text("任务改法\n", encoding="utf-8")
    BookRepo.commit_all(wt, "任务改动")
    _commit_master(book_repo, "chapters/ch01.tex", "主干改法\n")
    with pytest.raises(RepoError, match="合并冲突（chapters/ch01.tex）") as e:
        repo.merge("agent/4-x", "合并")
    assert "继续修改" in str(e.value)
    wt5 = repo.ensure_worktree(5, "agent/5-x")
    (wt5 / "chapters" / "new.tex").write_text("新\n", encoding="utf-8")
    BookRepo.commit_all(wt5, "任务改动")
    lock = book_repo / ".git" / "index.lock"
    lock.write_text("", encoding="utf-8")
    try:
        with pytest.raises(RepoError) as e:
            repo.merge("agent/5-x", "合并")
        assert "不是内容冲突" in str(e.value) and "锁" in str(e.value) and "合并冲突" not in str(e.value)
    finally:
        lock.unlink()


def test_git_timeout_becomes_repo_error(book_repo, monkeypatch):
    from app import bookrepo

    def slow(*a, **k):
        raise subprocess.TimeoutExpired(a[0], 300)

    monkeypatch.setattr(bookrepo.subprocess, "run", slow)
    with pytest.raises(RepoError, match="超时"):
        bookrepo.git(["status"], book_repo)


def test_child_task_merges_latest_master_first(admin_client: Client, monkeypatch):
    c = admin_client
    repo = c.worker.repo
    parent = _task(c)
    c.worker.run_once()                                       # 假流水线：在分支上提交一个文件
    branch = c.db.get_task(parent)["branch"]
    repo.remove_worktree(parent)                               # 网页打回时也会删父任务的 worktree
    c.db.update_task(parent, status="rejected")
    _commit_master(repo.repo, "chapters/ch01.tex", "第一章（别人改的）\n")
    pipe = CapturePipe()
    _use(monkeypatch, pipe)
    child = _task(c, parent_id=parent, branch=branch, feedback="再改改")
    c.worker.run_once()
    assert any("已把最新的 master 合进这个分支" in m for m in _events(c, child))
    assert subprocess.run(["git", "merge-base", "--is-ancestor", "master", branch], cwd=repo.repo).returncode == 0
    assert not pipe.task_snapshot.get("merge_note")


def test_child_task_conflict_gives_agent_a_note(admin_client: Client, monkeypatch):
    c = admin_client
    repo = c.worker.repo

    def edit(ctx):
        (Path(ctx.workdir) / "chapters" / "ch01.tex").write_text("第一章（任务一的改法）\n", encoding="utf-8")
        BookRepo.commit_all(ctx.workdir, "任务一")

    _use(monkeypatch, CapturePipe(edit))
    parent = _task(c)
    c.worker.run_once()
    branch = c.db.get_task(parent)["branch"]
    repo.remove_worktree(parent)
    c.db.update_task(parent, status="rejected")
    _commit_master(repo.repo, "chapters/ch01.tex", "第一章（任务二先合并的改法）\n")
    pipe = CapturePipe()
    _use(monkeypatch, pipe)
    child = _task(c, parent_id=parent, branch=branch, feedback="按意见改")
    c.worker.run_once()
    note = pipe.task_snapshot.get("merge_note") or ""
    assert "chapters/ch01.tex" in note and ".opencode/merge-conflict.md" in note
    assert "任务一的改法" in (pipe.ctx.workdir / ".opencode" / "merge-conflict.md").read_text(encoding="utf-8")
    assert c.db.get_task(child)["status"] == "awaiting_review"
    assert "merge-conflict" not in git(repo.repo, "ls-tree", "-r", "--name-only", branch)
    # 智能体看得到
    job = SimpleNamespace(ctx=SimpleNamespace(task=pipe.task_snapshot, allowed_chapters=None), attachments_text="")
    assert "和最新的 master 合并时有冲突" in task_header(job, "维护")


# ======================================================================== 6. 只改附录 / 图片 / bib
@pytest.mark.parametrize("rel,expect", [
    ("appendix/a.tex", ([], True)),
    ("figs/new.png", ([], True)),
    ("refs.bib", ([], True)),
    ("glossary.tex", ([], True)),
    ("chapters/ch3/sec.tex", ([3], False)),
    ("chapters/ch3/figs/x.png", ([3], False)),
    ("exercises/ch03/body.tex", ([], False)),
    ("slides/ch03/x/svg/01.svg", ([], False)),
])
def test_affected_chapters_counts_appendix_and_assets(book_repo, rel, expect):
    git(book_repo, "checkout", "-q", "-b", "agent/9-x")
    p = book_repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x\n")
    git(book_repo, "add", "-A")
    git(book_repo, "commit", "-q", "-m", "改")
    assert affected_chapters(book_repo, "master") == expect


def test_maintain_with_only_appendix_change_goes_to_full_build(book_repo, tmp_path, monkeypatch):
    from app.pipelines.real import maintain
    from app.pipelines.real.common import BuildResult
    repo = _repo(book_repo, tmp_path)
    wt = repo.ensure_worktree(11, "agent/11-x")
    out = tmp_path / "out"
    out.mkdir()
    logs = []
    ctx = Ctx(task={"id": 11, "user_id": 1, "title": "改附录", "request": "改附录 A", "branch": "agent/11-x",
                    "params": {}}, workdir=wt, out_dir=out, log=lambda *a: logs.append(a[1]),
              cancelled=lambda: False, model=model_creds.free_cred("opencode/glm-5.3-flash-free"))

    def fake_agent(job, prompt, title, step, files=None):
        (wt / "appendix").mkdir(exist_ok=True)
        (wt / "appendix" / "a.tex").write_text("\\chapter{附录}\n", encoding="utf-8")
        BookRepo.commit_all(wt, "改附录")
        return RunResult(ok=True, text="改了附录 A")

    pdf = out / "main.pdf"
    pdf.write_bytes(b"%PDF")
    built = []

    def fake_build(job, targets, **kw):
        built.append(targets)
        return [BuildResult(ok=True, rc=0, output="", summary="", pdf=pdf, seconds=0, target="全书")]

    monkeypatch.setattr(maintain, "agent", fake_agent)
    monkeypatch.setattr(maintain, "review_and_fix", lambda *a, **k: None)
    monkeypatch.setattr(maintain, "build_and_fix", fake_build)
    monkeypatch.setattr(maintain, "run_checks", lambda *a, **k: SimpleNamespace(
        ok=True, blocking=False, problems=lambda: [], warnings=lambda: [], markdown=lambda: ""))
    res = maintain.MaintainPipeline().run(ctx)
    assert res.status == "awaiting_review", res.summary
    assert built == [[{}]]                                   # 只做了全书编译
    assert any(a and a["name"] == "全书.pdf" for a in res.artifacts)


# ======================================================================== 7. 定期清理
def _age(c: Client, tid: int, days: float):
    ts = cleanup.cutoff(int(days)) if days >= 1 else cleanup.cutoff(0)
    with c.db.conn() as cx:
        cx.execute("UPDATE tasks SET updated_at=? WHERE id=?", (ts, tid))


def _art(c: Client, tid: int, name: str, kind: str, size: int = 1000) -> tuple[int, Path]:
    d = c.app.state.settings.tasks_dir / str(tid)
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(b"x" * size)
    return c.db.add_artifact(tid, name, str(p), kind), p


def test_db_migration_is_repeatable(tmp_path):
    db = DB(tmp_path / "x.sqlite3")
    db.init()
    db.init()
    with db.conn() as cx:
        cols = [r[1] for r in cx.execute("PRAGMA table_info(artifacts)")]
    assert cols.count("purged_at") == 1


def test_purge_old_artifacts_conservatively(admin_client: Client):
    c = admin_client
    old_merged = _task(c, title="旧的已合并")
    c.db.update_task(old_merged, status="merged")
    pdf, pdf_p = _art(c, old_merged, "第3章预览.pdf", "pdf")
    diff, diff_p = _art(c, old_merged, "changes.diff", "diff")
    md, md_p = _art(c, old_merged, "说明.md", "md")
    logs = c.app.state.settings.tasks_dir / str(old_merged) / "logs"
    logs.mkdir()
    (logs / "opencode-01.jsonl").write_text("{}", encoding="utf-8")
    (logs / "自检.md").write_text("留着", encoding="utf-8")
    annotated, annotated_p = _art(c, old_merged, "全书-旧.pdf", "pdf")
    c.db.add_annotation(artifact_id=annotated, user_id=_admin_id(c), page=1, quote="q", comment="还没处理", rects=[])
    _age(c, old_merged, 40)

    book = _task(c, title="最近一次合并（当前书稿）")
    c.db.update_task(book, status="merged")
    book_pdf, book_p = _art(c, book, "全书.pdf", "pdf")
    _age(c, book, 35)

    waiting = _task(c, title="待审核的老任务")
    c.db.update_task(waiting, status="awaiting_review")
    w_pdf, w_p = _art(c, waiting, "全书.pdf", "pdf")
    _age(c, waiting, 90)

    recent = _task(c, title="刚失败")
    c.db.update_task(recent, status="failed")
    r_pdf, r_p = _art(c, recent, "预览.pdf", "pdf")

    st = cleanup.purge_artifacts(c.app.state.settings, c.db, 30)
    assert st["artifacts"] == 1 and st["event_logs"] == 1
    assert not pdf_p.exists() and c.db.get_artifact(pdf)["purged_at"]
    assert diff_p.exists() and md_p.exists() and (logs / "自检.md").exists()
    assert not (logs / "opencode-01.jsonl").exists()
    for keep in (annotated_p, book_p, w_p, r_p):
        assert keep.exists()
    # 下载被清理的产物：410 加一句大白话，不是 500
    r = c.get(f"/tasks/{old_merged}/artifacts/{pdf}")
    assert r.status_code == 410 and "文件已过期清理" in r.text
    # 任务页：已清理的显示「已清理」，不给点了报错的链接
    page = c.get(f"/tasks/{old_merged}").text
    assert "（已清理）" in page and f"/artifacts/{pdf}?download=1" not in page
    api = c.get(f"/api/tasks/{old_merged}").json()
    assert next(a for a in api["artifacts"] if a["id"] == pdf)["purged"] is True


def test_delete_old_branches(admin_client: Client):
    c = admin_client
    repo = c.worker.repo

    def make(status, days, name, child_status=None):
        b = f"agent/{name}"
        git(repo.repo, "branch", b, "master")
        tid = _task(c, branch=b)
        c.db.update_task(tid, status=status)
        _age(c, tid, days)
        if child_status:
            ch = _task(c, branch=b, parent_id=tid)
            c.db.update_task(ch, status=child_status)
            _age(c, ch, days)
        return b

    gone = make("cancelled", 40, "old-cancelled")
    young = make("cancelled", 10, "young-cancelled")
    failed_40 = make("failed", 40, "failed-40")
    failed_70 = make("failed", 70, "failed-70")
    waiting = make("awaiting_review", 400, "waiting")
    revived = make("rejected", 100, "revived", child_status="queued")    # 父任务很旧，但续做还在排队
    st = cleanup.delete_old_branches(c.db, repo, 30, 60)
    assert set(st["branch_names"]) == {gone, failed_70}
    for b in (young, failed_40, waiting, revived):
        assert repo.branch_exists(b)


def test_sweep_worktrees(admin_client: Client):
    c = admin_client
    repo = c.worker.repo
    failed = _task(c)
    c.worker.run_once()
    c.db.update_task(failed, status="failed")              # 例如重启时被标成失败
    wt = repo.worktree_path(failed)
    (wt / "half.tex").write_text("半成品\n", encoding="utf-8")
    waiting = _task(c)
    c.worker.run_once()                                       # 待审核：留着
    st = cleanup.sweep_worktrees(c.db, repo)
    assert st["worktrees"] == 1 and not wt.exists() and repo.worktree_path(waiting).exists()
    log = git(repo.repo, "log", "--format=%s", c.db.get_task(failed)["branch"])
    assert "被中断时的半成品" in log


def test_clean_opencode_sessions(admin_client: Client, monkeypatch, tmp_path):
    c = admin_client
    monkeypatch.setenv("BOOKSMITH_OPENCODE_BIN", sys.executable)
    share = R.opencode_home() / ".local" / "share" / "opencode"
    (share / "log").mkdir(parents=True)
    old_log = share / "log" / "2026-10-01.log"
    old_log.write_text("x", encoding="utf-8")
    os.utime(old_log, (time.time() - 40 * 86400,) * 2)
    new_log = share / "log" / "today.log"
    new_log.write_text("x", encoding="utf-8")
    now_ms = time.time() * 1000
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd[1:])
        if cmd[1:3] == ["session", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([
                {"id": "ses_old1", "updated": now_ms - 40 * 86400e3},
                {"id": "ses_new1", "updated": now_ms - 86400e3},
                {"id": "--bad", "updated": now_ms - 40 * 86400e3}]))
        return SimpleNamespace(returncode=0, stdout="")

    st = cleanup.clean_opencode_sessions(c.db, c.worker.repo.repo, 30, runner=fake_run)
    assert st["sessions"] == 1 and st["opencode_logs"] == 1
    assert ["session", "delete", "ses_old1"] in calls and not any("--bad" in x for x in calls)
    assert not old_log.exists() and new_log.exists()
    # 有任务在跑：不动
    tid = _task(c)
    c.db.update_task(tid, status="running")
    calls.clear()
    assert cleanup.clean_opencode_sessions(c.db, c.worker.repo.repo, 30, runner=fake_run)["skipped"]
    assert not calls


def test_cleanup_runs_at_most_once_a_day(admin_client: Client, monkeypatch):
    c = admin_client
    monkeypatch.setenv("BOOKSMITH_OPENCODE_BIN", "definitely-not-installed-opencode")
    t = time.time()
    assert c.worker.idle_housekeeping(now=t) is not None
    assert c.worker.idle_housekeeping(now=t + 3600) is None
    assert c.worker.idle_housekeeping(now=t + 25 * 3600) is not None
    monkeypatch.setenv("BOOKSMITH_CLEANUP", "0")
    assert c.worker.idle_housekeeping(now=t + 60 * 3600) is None


# ======================================================================== 8. 取消与完成的竞态
def test_cancel_during_finish_registers_nothing(admin_client: Client, monkeypatch):
    c = admin_client
    pdf_box = {}

    def arts(ctx):
        p = Path(ctx.out_dir) / "预览.pdf"
        p.write_bytes(b"%PDF")
        pdf_box["p"] = p
        return [{"name": "预览.pdf", "path": str(p), "kind": "pdf"}]

    _use(monkeypatch, CapturePipe(artifacts=arts))
    tid = _task(c)
    real_commit = BookRepo.commit_all

    def commit_then_cancel(workdir, message):
        # 用户正好在 worker 检查完「没取消」之后点了取消
        c.db.update_task(tid, expect_status=("running",), status="cancelled")
        return real_commit(workdir, message)

    monkeypatch.setattr(worker_mod.BookRepo, "commit_all", staticmethod(commit_then_cancel))
    c.worker.run_once()
    assert c.db.get_status(tid) == "cancelled"
    assert c.db.list_artifacts(tid) == []
    assert not c.worker.repo.worktree_path(tid).exists()


# ======================================================================== 9. 被中断后重新排队
def test_requeued_task_with_leftover_worktree_continues(admin_client: Client, monkeypatch):
    c = admin_client
    repo = c.worker.repo
    tid = _task(c)
    c.worker.run_once()                                      # 留下 worktree（待审核）
    wt = repo.worktree_path(tid)
    c.db.update_task(tid, status="queued")                   # 外部脚本把被打断的任务改回排队
    (wt / "half.tex").write_text("写了一半\n", encoding="utf-8")
    gitdir = Path(git(wt, "rev-parse", "--git-dir").strip())
    gitdir = gitdir if gitdir.is_absolute() else wt / gitdir
    (gitdir / "index.lock").write_text("", encoding="utf-8")
    pipe = CapturePipe()
    _use(monkeypatch, pipe)
    c.worker.run_once()
    assert c.db.get_status(tid) == "awaiting_review"
    assert not (gitdir / "index.lock").exists()
    msgs = " ".join(_events(c, tid))
    assert "上次运行被中断" in msgs and "index.lock" in msgs
    assert "被中断时的半成品" in git(repo.repo, "log", "--format=%s", c.db.get_task(tid)["branch"])
    assert "上次运行被中断" in pipe.task_snapshot.get("resume_note", "")


# ======================================================================== 10. 小问题
def test_beamer_intermediate_files_are_excluded(book_repo):
    ensure_excludes(book_repo, DEFAULT_EXCLUDES)
    for name in ("slides.nav", "slides.snm", "slides.vrb", "main.bbl", "main.blg"):
        (book_repo / name).write_text("x", encoding="utf-8")
    assert not git(book_repo, "status", "--porcelain").strip()


def test_explicit_free_model_is_respected(tmp_path):
    R._FREE_PREF.update(model="opencode/nemotron-3.5-lightning-free", until=time.time() + 600)
    pinned = {**model_creds.free_cred("opencode/glm-5.3-flash-free"), "pinned": True}
    ctx, _ = _runner_ctx(tmp_path, pinned)
    assert OpenCodeRunner(ctx).model == "opencode/glm-5.3-flash-free"
    ctx2, _ = _runner_ctx(tmp_path, model_creds.free_cred("opencode/glm-5.3-flash-free"))
    assert OpenCodeRunner(ctx2).model == "opencode/nemotron-3.5-lightning-free"    # 没明确选的仍从能用的开始


def test_worker_marks_explicit_free_choice_as_pinned(admin_client: Client, monkeypatch):
    c = admin_client
    c.worker.settings = dataclasses.replace(c.worker.settings, pipelines="real")
    pipe = CapturePipe()
    _use(monkeypatch, pipe)
    _task(c, params={"model": "free:opencode/glm-5.3-flash-free"})
    c.worker.run_once()
    assert pipe.ctx.model == {"mode": "free", "provider": "opencode", "model": "opencode/glm-5.3-flash-free",
                              "pinned": True}
    assert pipe.ctx.forbid_server_model and pipe.ctx.deadline


def test_never_uses_server_key_even_when_shared(admin_client: Client, monkeypatch):
    c = admin_client
    c.worker.settings = dataclasses.replace(c.worker.settings, pipelines="real", shared_model_for="all")
    pipe = CapturePipe()
    _use(monkeypatch, pipe)
    _task(c, params={"model": "free"})
    c.worker.run_once()
    assert pipe.ctx.model["mode"] == "free"
    _task(c)                                                   # 没选、也没配自己的模型
    c.worker.run_once()
    assert pipe.ctx.model["mode"] == "free"
    # 连免费模型都没设：失败，而不是用服务器的 Key
    c.worker.settings = dataclasses.replace(c.worker.settings, member_default_model="")
    pipe.ctx = None
    tid = _task(c)
    c.worker.run_once()
    assert pipe.ctx is None and c.db.get_status(tid) == "failed"


def test_runner_refuses_server_key_when_forbidden(tmp_path, monkeypatch):
    monkeypatch.setenv("BOOKSMITH_MODEL_API_KEY", "server-admin-key-123")
    ctx, _ = _runner_ctx(tmp_path, None, forbid_server_model=True)
    with pytest.raises(ValueError, match="服务器的 Key"):
        OpenCodeRunner(ctx)


def _ws():
    spec = importlib.util.spec_from_file_location("bs_websearch_fix", ROOT / "scripts" / "websearch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_websearch_reserve_is_locked_under_concurrency(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    ws = _ws()
    (tmp_path / ".booksmith").mkdir()
    (tmp_path / ".booksmith" / "websearch.json").write_text(json.dumps({"limit": 5, "used": 0, "log": []}),
                                                             encoding="utf-8")
    ok, refused, errors = [], [], []

    def go(i):
        try:
            ws.reserve("search", f"q{i}")
            ok.append(i)
        except ws.WebSearchError:
            refused.append(i)
        except Exception as e:  # 不该有别的错误（比如 Windows 上替换文件撞车）
            errors.append(e)

    ths = [threading.Thread(target=go, args=(i,)) for i in range(16)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    st = json.loads((tmp_path / ".booksmith" / "websearch.json").read_text(encoding="utf-8"))
    assert not errors and len(ok) == 5 and len(refused) == 11
    assert st["used"] == 5 and len(st["log"]) == 5
