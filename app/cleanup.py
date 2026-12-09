"""定期清理：磁盘只增不减的几样东西。worker 空闲时调用，每天最多一次（时间记在 DATA_DIR/cleanup-last.json）。

原则：宁可少删不可错删。
- 只动「已结束」（db.FINAL_STATUSES）的任务；待审核、合并中、等确认大纲、运行中、排队中，以及认不出的状态一律不碰
  （它们的产物、worktree、分支、附件都不动）。
- 已结束（已合并 / 已取消 / 失败 / 已打回）超过 BOOKSMITH_KEEP_ARTIFACT_DAYS 天（默认 30）的任务：
  删 PDF 产物（全书、预览）和 OpenCode 事件日志，说明、diff、课件 PPTX、错误日志都留着；
  数据库里把删掉的产物记上 purged_at。当前正式书稿那份全书 PDF、还挂着未处理批注的 PDF 不删。
- 分支：同一分支上最后一个任务已取消、且整条链超过 BOOKSMITH_KEEP_CANCELLED_BRANCH_DAYS 天（默认 30）没动过的删掉；
  失败的还能「继续修改」，要 BOOKSMITH_KEEP_FAILED_BRANCH_DAYS 天（默认 60）。只删 BookSmith 自己建的 agent/ 分支。
- worktree：已结束任务残留的检出删掉（失败任务先把没提交的改动提交到分支上）；没结束的不碰。
- 上传的附件（DATA_DIR/uploads/<随机名>/）：引用这个目录的所有任务都已结束超过 BOOKSMITH_KEEP_ARTIFACT_DAYS 天才删；
  打回 / 继续修改的子任务沿用父任务的附件，所以要整条链都结束才删。没有任何任务引用的目录对应不上，不删。
- OpenCode 会话库：用 OpenCode 自带的 `opencode session list --format json` / `opencode session delete <id>`
  删 BOOKSMITH_KEEP_SESSION_DAYS 天（默认 30）以前的会话；有任务在跑时不做。OpenCode 自己的日志文件同样按天数删。
- 每次清理在日志里记一行：删了什么、腾出多少。

BOOKSMITH_CLEANUP=0 关掉定期清理；BOOKSMITH_CLEANUP_INTERVAL_HOURS（默认 24）是两次清理的最短间隔。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from .db import FINAL_STATUSES, TZ

log = logging.getLogger("booksmith.cleanup")

PURGE_KINDS = ("pdf",)                     # 只删 PDF；PPTX 是课件任务唯一的成品，留着
# 没结束的状态（只作说明用；清理一律按「在 FINAL_STATUSES 里才动」判断，新加的状态默认不碰）
KEEP_STATUSES = ("queued", "running", "awaiting_outline", "awaiting_review", "merging")
MAX_SESSION_DELETES = 200                  # 一次最多删这么多个会话（树莓派上每个要起一次 opencode）
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{3,99}$")     # 不能以 - 开头（会被当成参数）


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def cutoff(days: int, now: float | None = None) -> str:
    """days 天以前的时间点，格式和数据库里一样（北京时间 ISO 字符串，可以直接比大小）。"""
    t = datetime.fromtimestamp(now if now is not None else time.time(), TZ) - timedelta(days=days)
    return t.isoformat(timespec="seconds")


def _size(p: Path) -> int:
    try:
        if p.is_symlink():
            return 0
        if p.is_file():
            return p.stat().st_size
        total = 0
        for root, _dirs, files in os.walk(p):
            for f in files:
                try:
                    total += os.lstat(os.path.join(root, f)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _mb(n: int) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


# ---------------------------------------------------------------- worktree
def sweep_worktrees(db, repo) -> dict:
    """删掉已结束任务残留的 worktree（重启时被中断、标成失败的任务也在里面）。"""
    ids = repo.worktree_ids()
    statuses = db.task_status_map(ids)
    n, freed = 0, 0
    for tid in ids:
        st = statuses.get(tid)
        if st not in FINAL_STATUSES:                 # 没结束（含合并中）、找不到任务记录的都不碰（宁可少删）
            continue
        path = repo.worktree_path(tid)
        size = _size(path)
        if st == "failed":
            try:      # 失败的还能「继续修改」：没提交的改动先存到分支上
                repo.recover_worktree(path, f"agent: #{tid} 被中断时的半成品（清理前自动提交）")
            except Exception as e:
                log.warning("任务 #%s 的 worktree 提交残留改动失败：%s", tid, e)
        try:
            repo.remove_worktree(tid)
        except Exception as e:
            log.warning("删除任务 #%s 的 worktree 失败：%s", tid, e)
            continue
        if not path.exists():
            n += 1
            freed += size
    if n:
        log.info("清理残留 worktree：%s 个，腾出 %s", n, _mb(freed))
    return {"worktrees": n, "worktree_bytes": freed}


# ---------------------------------------------------------------- 产物
def purge_artifacts(settings, db, days: int, now: float | None = None) -> dict:
    before = cutoff(days, now)
    root = Path(settings.tasks_dir).resolve()
    n, freed = 0, 0
    for a in db.purgeable_artifacts(before, PURGE_KINDS):
        task_root = (root / str(a["task_id"])).resolve()
        try:
            p = Path(a["path"]).resolve()
        except OSError:
            continue
        if task_root not in p.parents:               # 只删本任务产物目录里的文件
            continue
        try:
            if p.is_file():
                size = p.stat().st_size
                p.unlink()
                freed += size
                n += 1
            db.mark_artifact_purged(a["id"])
        except OSError as e:
            log.warning("删除产物 %s 失败：%s", p, e)
    logs = 0
    for t in db.finished_tasks_before(before):
        d = root / str(t["id"]) / "logs"
        if not d.is_dir():
            continue
        for f in list(d.glob("opencode-*.jsonl")) + list(d.glob("opencode-*.stderr.txt")):
            try:
                size = f.stat().st_size
                f.unlink()
                freed += size
                logs += 1
            except OSError:
                pass
    return {"artifacts": n, "event_logs": logs, "artifact_bytes": freed}


# ---------------------------------------------------------------- 上传的附件
def purge_uploads(settings, db, days: int, now: float | None = None) -> dict:
    """删「引用它的任务全都已结束超过 days 天」的附件目录。附件路径记在任务的 params.attachments[].path，
    目录结构是 DATA_DIR/uploads/<随机名>/<文件>；对不上这个结构、或没有任务引用的目录一律不删。"""
    before = cutoff(days, now)
    root = (Path(settings.data_dir) / "uploads").resolve()
    out = {"uploads": 0, "upload_bytes": 0}
    if not root.is_dir():
        return out
    deletable: dict[Path, bool] = {}
    for t in db.tasks_with_attachments():
        old = t["status"] in FINAL_STATUSES and (t["updated_at"] or "") < before
        for a in (t["params"].get("attachments") or []):
            if not isinstance(a, dict) or not a.get("path"):
                continue
            try:
                d = Path(str(a["path"])).resolve().parent
            except (OSError, ValueError):
                continue
            if d.parent != root:
                continue
            deletable[d] = deletable.get(d, True) and old
    for d, ok in sorted(deletable.items()):
        if not ok or d.is_symlink() or not d.is_dir():
            continue
        size = _size(d)
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            out["uploads"] += 1
            out["upload_bytes"] += size
    return out


# ---------------------------------------------------------------- 分支
def delete_old_branches(db, repo, cancelled_days: int, failed_days: int, now: float | None = None) -> dict:
    cancel_before, fail_before = cutoff(cancelled_days, now), cutoff(failed_days, now)
    deleted: list[str] = []
    for branch, tasks in db.tasks_on_branches().items():
        if not branch.startswith("agent/"):
            continue
        if any(t["status"] not in FINAL_STATUSES for t in tasks):
            continue
        last = tasks[-1]                      # 链上最后一个任务（子任务 id 更大）
        if last["status"] == "cancelled":
            before = cancel_before
        elif last["status"] in ("failed", "rejected"):
            before = fail_before
        else:                                 # 已合并的分支网页合并时就删了
            continue
        if any((t["updated_at"] or "") >= before for t in tasks):
            continue
        if not repo.branch_exists(branch):
            continue
        for t in tasks:
            if repo.worktree_path(t["id"]).exists():
                repo.remove_worktree(t["id"])
        repo.delete_branch(branch, force=True)
        if not repo.branch_exists(branch):
            deleted.append(branch)
    return {"branches": len(deleted), "branch_names": deleted}


# ---------------------------------------------------------------- OpenCode 会话库
def _opencode_env(home: Path) -> dict:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ", "SYSTEMROOT") if k in os.environ}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env.update({
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_CACHE_HOME": str(home / ".cache"), "XDG_STATE_HOME": str(home / ".local/state"),
        "OPENCODE_DISABLE_AUTOUPDATE": "1", "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1", "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1",
    })
    try:
        from .pipelines.real.common import booksmith_home, env_path
        cfg = env_path("BOOKSMITH_OPENCODE_CONFIG", booksmith_home() / "opencode" / "opencode.json")
        if Path(cfg).is_file():
            env["OPENCODE_CONFIG"] = str(Path(cfg).resolve())
    except Exception:
        pass
    return env


def clean_opencode_sessions(db, repo_dir: Path, days: int, now: float | None = None, runner=subprocess.run) -> dict:
    out = {"sessions": 0, "opencode_logs": 0, "opencode_bytes": 0}
    if db.running_count():
        out["skipped"] = "有任务在跑"
        return out
    from .pipelines.real.opencode_runner import opencode_home
    home = opencode_home()
    share = home / ".local" / "share" / "opencode"
    if not share.is_dir():
        return out
    size_before = _size(share)
    limit_s = (now if now is not None else time.time()) - days * 86400
    # OpenCode 自己的日志文件
    logdir = share / "log"
    if logdir.is_dir():
        for f in logdir.glob("*.log"):
            try:
                if f.stat().st_mtime < limit_s:
                    f.unlink()
                    out["opencode_logs"] += 1
            except OSError:
                pass
    # 会话：OpenCode v1.19 的会话存在 opencode.db（SQLite）里，只能用它自己的命令删
    bin_ = os.environ.get("BOOKSMITH_OPENCODE_BIN") or "opencode"
    if shutil.which(bin_) is None and not Path(bin_).is_file():
        out["skipped"] = "找不到 opencode"
    else:
        env = _opencode_env(home)
        # 会话库是智能体运行时（隔离用户）建的：能隔离时同样以隔离用户去列、去删，免得属主不同读写不了
        pre: list[str] = []
        try:
            from .pipelines.real.sandbox import helper_path, probe
            if probe()[0]:
                pre = [helper_path()]
        except Exception:
            pre = []
        try:
            p = runner([*pre, bin_, "session", "list", "--format", "json"], cwd=str(repo_dir), env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180)
            sessions = json.loads(p.stdout or "[]") if p.returncode == 0 else []
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            log.warning("列出 OpenCode 会话失败：%s", e)
            sessions = []
        old = [s for s in sessions if isinstance(s, dict) and isinstance(s.get("updated"), (int, float))
               and s["updated"] / 1000 < limit_s and SESSION_ID_RE.match(str(s.get("id") or ""))]
        for s in old[:MAX_SESSION_DELETES]:
            if db.running_count():            # 中途来了任务就停
                out["skipped"] = "清理中途有任务开始"
                break
            try:
                r = runner([*pre, bin_, "session", "delete", str(s["id"])], cwd=str(repo_dir), env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60)
                if r.returncode == 0:
                    out["sessions"] += 1
            except (OSError, subprocess.TimeoutExpired):
                break
    out["opencode_bytes"] = max(0, size_before - _size(share))
    return out


# ---------------------------------------------------------------- 总入口
def _stamp(settings) -> Path:
    return Path(settings.data_dir) / "cleanup-last.json"


def due(settings, now: float | None = None) -> bool:
    if os.environ.get("BOOKSMITH_CLEANUP", "1").strip().lower() in ("0", "false", "no"):
        return False
    now = now if now is not None else time.time()
    try:
        last = float(json.loads(_stamp(settings).read_text(encoding="utf-8")).get("ts") or 0)
    except (OSError, ValueError, AttributeError):
        last = 0.0
    return now - last >= _int_env("BOOKSMITH_CLEANUP_INTERVAL_HOURS", 24) * 3600


def run(settings, db, repo, now: float | None = None) -> dict:
    """做一次完整清理，返回统计（也写进日志）。每一项单独兜底，一项出错不影响其他项。"""
    stats: dict = {}
    steps = [
        ("worktree", lambda: sweep_worktrees(db, repo)),
        ("产物", lambda: purge_artifacts(settings, db, _int_env("BOOKSMITH_KEEP_ARTIFACT_DAYS", 30), now)),
        ("附件", lambda: purge_uploads(settings, db, _int_env("BOOKSMITH_KEEP_ARTIFACT_DAYS", 30), now)),
        ("分支", lambda: delete_old_branches(db, repo, _int_env("BOOKSMITH_KEEP_CANCELLED_BRANCH_DAYS", 30),
                                           _int_env("BOOKSMITH_KEEP_FAILED_BRANCH_DAYS", 60), now)),
        ("OpenCode 会话", lambda: clean_opencode_sessions(db, repo.repo, _int_env("BOOKSMITH_KEEP_SESSION_DAYS", 30), now)),
    ]
    for name, fn in steps:
        try:
            stats.update(fn())
        except Exception:
            log.exception("定期清理「%s」出错", name)
    freed = sum(int(stats.get(k) or 0) for k in ("worktree_bytes", "artifact_bytes", "upload_bytes", "opencode_bytes"))
    stats["freed_bytes"] = freed
    log.info("定期清理：PDF 产物 %s 个、事件日志 %s 个、附件目录 %s 个、worktree %s 个、分支 %s 个%s、OpenCode 会话 %s 个、"
             "OpenCode 日志 %s 个，共腾出约 %s%s",
             stats.get("artifacts", 0), stats.get("event_logs", 0), stats.get("uploads", 0), stats.get("worktrees", 0),
             stats.get("branches", 0),
             f"（{'、'.join(stats.get('branch_names') or [])}）" if stats.get("branch_names") else "",
             stats.get("sessions", 0), stats.get("opencode_logs", 0), _mb(freed),
             f"；跳过会话清理：{stats['skipped']}" if stats.get("skipped") else "")
    return stats


def maybe_run(settings, db, repo, now: float | None = None) -> dict | None:
    """到时间了才清理（每天最多一次）。先记时间再清理：清理中途重启也不会马上又来一次。"""
    if not due(settings, now):
        return None
    try:
        _stamp(settings).write_text(json.dumps({"ts": now if now is not None else time.time()}), encoding="utf-8")
    except OSError:
        return None                # 记不下时间就不清理，免得每次空闲都清一遍
    return run(settings, db, repo, now=now)
