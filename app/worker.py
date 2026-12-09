"""单线程任务队列。

方案：应用启动时（FastAPI lifespan）起一个守护线程，循环取最早的 queued 任务执行，
同一时间只跑一个任务（书稿仓库改动天然串行）。新任务入队时 wake() 立即唤醒，
否则每 2 秒轮询一次。测试里关掉线程，直接调用 run_once()。

健壮性约定：
- 任何异常都落到「失败」并尽量清掉 worktree（run_once 兜底），不会让任务永远停在「运行中」。
- 整个任务有总时限 BOOKSMITH_TASK_TIMEOUT（秒，默认 5400 = 90 分钟，编译也算在内；0 表示不限）：
  到点 ctx.cancelled() 返回真，正在跑的编译/智能体被杀掉，任务记为失败、保留分支。
- 领到 worktree 已存在的任务（上次被中断后重新排队）：清掉残留锁，没提交的半成品提交成「被中断时的半成品」再继续。
- 子任务（打回 / 继续修改）开工前先把最新主干合进任务分支，冲突处以主干为准，再让智能体把本任务的改动重新套上去。
- 空闲时做定期清理（app/cleanup.py），每天最多一次。

注意：uvicorn 只能开 1 个 worker 进程（--workers 1），否则会有多个队列线程。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import traceback
from pathlib import Path

from . import chapters, pipelines
from .bookrepo import BookRepo, RepoError, branch_name
from .config import Settings
from .db import ARTIFACT_KINDS, DB
from .model_creds import (MODE_LABELS, CredError, CredStore, copilot_models, describe, ensure_public_base_url,
                          free_cred, pick_copilot_model)
from .pipelines.base import RESULT_STATUSES, Ctx, PipelineCancelled, Result, TaskTimedOut

log = logging.getLogger("booksmith.worker")


def _guess_kind(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return {"pdf": "pdf", "pptx": "pptx", "diff": "diff", "patch": "diff", "md": "md",
            "log": "log", "txt": "log", "png": "png"}.get(ext, "md")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _mask(text: str) -> str:
    """错误信息进事件、进页面之前打码（common.mask 会隐藏已登记的 Key / 令牌和疑似密钥）。"""
    try:
        from .pipelines.real.common import mask
        return mask(text)
    except Exception:  # 打码本身出错也不能把原文放出去
        return "（错误信息无法安全显示）"


def model_label(cred: dict | None) -> str:
    """进度里显示的模型：只写登录方式和模型名，不带邮箱、GitHub 用户名、Key 末四位（进度全员可见）。"""
    if not cred:
        return ""
    model = cred.get("model", "").partition("/")[2] or cred.get("model", "")
    if cred.get("mode") == "free":
        return f"OpenCode 免费模型 · {model}"
    return f"{MODE_LABELS.get(cred.get('mode'), '自己的模型')} · {model}"


def merge_cost(old_json: str | None, new: dict) -> dict:
    """同一任务多次运行（newchapter 先出大纲、确认后写正文）时把用量累加，而不是用后一次覆盖前一次。"""
    try:
        old = json.loads(old_json) if old_json else None
    except (TypeError, ValueError):
        old = None
    if not isinstance(old, dict):
        return dict(new)
    out = dict(new)
    for k, v in old.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool) and isinstance(new.get(k), (int, float)):
            out[k] = round(new[k] + v, 5)
        elif k not in out:
            out[k] = v
    out["stages"] = int(old.get("stages") or 1) + 1
    return out


class Worker:
    def __init__(self, settings: Settings, db: DB, repo: BookRepo):
        self.settings = settings
        self.db = db
        self.repo = repo
        self.creds = CredStore(settings.credentials_dir)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.current_task_id: int | None = None
        self._swept = False            # 启动后第一次空闲时清一次残留的 worktree

    # ---------- 线程控制 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="booksmith-worker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        log.info("任务队列线程已启动")
        while not self._stop.is_set():
            try:
                did = self.run_once()
            except Exception:  # 不让线程死掉
                log.exception("worker 循环异常")
                did = False
            if not did:
                try:
                    self.idle_housekeeping()
                except Exception:
                    log.exception("定期清理出错")
                self._wake.wait(2.0)
                self._wake.clear()

    # ---------- 空闲时的清理 ----------
    def idle_housekeeping(self, now: float | None = None) -> dict | None:
        """空闲时调用：启动后第一次先清残留 worktree 和中断时留下的 auth.json；之后每天最多一次定期清理。"""
        from . import cleanup
        if not self._swept:
            self._swept = True
            self.recover_leftover_auth()
            try:
                cleanup.sweep_worktrees(self.db, self.repo)
            except Exception:
                log.exception("清理残留 worktree 出错")
        return cleanup.maybe_run(self.settings, self.db, self.repo, now=now)

    # ---------- 执行一个任务 ----------
    def run_once(self) -> bool:
        task = self.db.claim_next_queued()
        if task is None:
            return False
        self.current_task_id = task["id"]
        try:
            try:
                self._run_task(task)
            except Exception as e:  # 兜底：准备阶段、收尾阶段的任何异常都落到「失败」
                self._crash(task["id"], e)
        finally:
            self.current_task_id = None
        return True

    def _crash(self, tid: int, e: BaseException) -> None:
        log.exception("任务 #%s 出错", tid)
        msg = _mask(f"{type(e).__name__}: {e}")
        try:
            out_dir = self.settings.tasks_dir / str(tid)
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "error.log").write_text(_mask(traceback.format_exc()), encoding="utf-8")
            if not any(a["name"] == "error.log" for a in self.db.list_artifacts(tid)):
                self.db.add_artifact(tid, "error.log", str(out_dir / "error.log"), "log")
        except Exception:
            pass
        self._finish_failed(tid, f"任务出错，已停止：{msg}")

    def _task_deadline(self) -> float | None:
        secs = _int_env("BOOKSMITH_TASK_TIMEOUT", 5400)
        return time.time() + secs if secs > 0 else None

    def _run_task(self, task: dict) -> None:
        tid = task["id"]
        db = self.db
        deadline = self._task_deadline()
        timed_out = [False]

        def logf(step: str, message: str, level: str = "info") -> None:
            db.add_event(tid, step, message, level)

        def user_cancelled() -> bool:
            try:
                return db.get_status(tid) == "cancelled"
            except sqlite3.Error:      # 数据库一时锁住：当作没取消，下一次再查
                return False

        def cancelled() -> bool:
            if deadline is not None and time.time() >= deadline:
                timed_out[0] = True
                return True
            return user_cancelled()

        logf("worker", "开始执行")
        # 提交人账号已被管理员停用：不跑，直接取消（排队时停用的也在这里拦下）
        owner_row = db.get_user(task["user_id"])
        if owner_row is not None and owner_row.get("disabled"):
            msg = "提交人账号已停用，任务没有运行，已取消。"
            logf("worker", msg, "warn")
            db.update_task(tid, expect_status="running", status="cancelled", summary=msg)
            return
        self.recover_leftover_auth()
        pipeline = pipelines.get_pipeline(task["kind"])
        if pipeline is None:
            self._finish_failed(tid, f"没有注册 kind={task['kind']} 的流水线"
                                     f"（BOOKSMITH_PIPELINES={self.settings.pipelines}）。")
            return

        # 分支与 worktree
        branch = task.get("branch") or branch_name(tid, task["title"], task["kind"])
        try:
            workdir = self._prepare_branch(task, branch, logf)
        except (RepoError, OSError) as e:
            self._finish_failed(tid, f"准备书稿分支失败：{_mask(str(e))}")
            return
        if task.get("branch") != branch:
            db.update_task(tid, branch=branch)
            task["branch"] = branch
        logf("worker", f"分支 {branch}，工作目录已就绪")

        out_dir = self.settings.tasks_dir / str(tid)
        out_dir.mkdir(parents=True, exist_ok=True)
        owner = task["user_id"]
        stored = self.creds.get(owner)
        cred = stored
        # 新建任务时选的模型：free / free:<模型> 用 OpenCode 免费模型；mine:<模型> 用自己账号里的某个模型
        choice = str((task.get("params") or {}).get("model") or "")
        if choice.startswith("free"):
            cred = None
        elif cred and choice.startswith("mine:") and cred.get("mode") in ("copilot", "chatgpt"):
            cred = {**cred, "model": f"{cred['provider']}/{choice[5:]}"}
        if cred and cred.get("mode") == "copilot":
            # 只有这次用的就是「我的模型」里的默认模型时，自动换模型才存回去；临时选的不改默认
            cred = self._check_copilot(owner, cred, logf, persist_model=cred.get("model") == (stored or {}).get("model"))
            if cred is None:
                self._finish_failed(tid, "提交人登录的 GitHub 账号没有可用的 Copilot 模型（可能没开通 Copilot 或额度用完）。"
                                         "请在「我的模型」里换成 API Key，或换一个开通了 Copilot 的账号，再写意见继续修改。")
                return
        if cred and cred.get("mode") == "key":
            # 自带 Key 的自定义接口地址：开工前再查一次只许公网（域名可能保存后被改指到内网）
            try:
                ensure_public_base_url(cred)
            except CredError as e:
                self._finish_failed(tid, f"「我的模型」里填的接口地址这次没通过安全检查：{e} 为了安全，任务没有运行。"
                                         "请到「我的模型」改成服务商的公网地址，再写意见继续修改。")
                return
        if cred:
            logf("worker", f"使用提交人自己的模型：{model_label(cred)}")
        elif self.settings.pipelines == "real":
            # 硬规矩：任何情况下都不用服务器 .env 里的 Key 给成员（包括管理员自己的任务）垫付；
            # BOOKSMITH_SHARED_MODEL=all 也不例外。没配自己的模型就用 OpenCode 免费模型。
            pinned = choice.startswith("free:") and bool(choice[5:])
            free = choice[5:] if pinned else self.settings.member_default_model
            if free:
                cred = {**free_cred(free), **({"pinned": True} if pinned else {})}
                logf("worker", f"使用{describe(cred)}（免费；"
                               + ("你选的这个没响应时才换另一个免费模型）" if pinned else "不稳定时会自动换另一个免费模型）"))
            elif choice.startswith("free"):
                self._finish_failed(tid, "选了免费模型，但服务器没有设置可用的免费模型。请在「我的模型」里配自己的模型后再试。")
                return
            else:
                self._finish_failed(tid, "提交人还没有配置自己的模型。请先在「我的模型」里填 API Key 或登录账号，再重新提交。")
                return
        allowed = chapters.allowed_for(db, db.get_user(owner))
        if allowed is not None:
            logf("worker", "章节分工：只能改" + (chapters.label(allowed) if allowed else "公共文件（没有分到章）"))
        ctx = Ctx(task=task, workdir=workdir, out_dir=out_dir, allowed_chapters=allowed,
                  log=lambda step, msg, level="info": logf(step, msg, level), cancelled=cancelled,
                  plan=lambda todos: logf("计划", json.dumps(todos, ensure_ascii=False), "plan"),
                  model=cred, save_model=self._token_saver(owner, stored, logf),
                  deadline=deadline, forbid_server_model=True)

        try:
            result = pipeline.run(ctx)
        except PipelineCancelled as e:
            if not user_cancelled() and (isinstance(e, TaskTimedOut) or timed_out[0]):
                self._finish_timeout(tid, branch, workdir, out_dir, logf)
                return
            result = None
        except Exception as e:
            log.exception("任务 #%s 流水线异常", tid)
            (out_dir / "error.log").write_text(_mask(traceback.format_exc()), encoding="utf-8")
            db.add_artifact(tid, "error.log", str(out_dir / "error.log"), "log")
            self._finish_failed(tid, f"流水线异常：{_mask(f'{type(e).__name__}: {e}')}")
            return

        if user_cancelled() or result is None:
            logf("worker", "任务已取消", "warn")
            db.update_task(tid, expect_status=("running", "cancelled"), status="cancelled")
            self.repo.remove_worktree(tid)
            return

        if not isinstance(result, Result) or result.status not in RESULT_STATUSES:
            self._finish_failed(tid, f"流水线返回了无效结果：{result!r}")
            return

        # 兜底：提交流水线留下的未提交改动
        try:
            if BookRepo.commit_all(workdir, f"agent: #{tid} 未提交的改动（worker 自动提交）"):
                logf("worker", "已自动提交流水线遗留的改动", "warn")
        except RepoError as e:
            logf("worker", f"自动提交失败：{_mask(str(e))}", "warn")

        if getattr(result, "cost", None):
            try:
                db.update_task(tid, cost_json=json.dumps(
                    merge_cost(task.get("cost_json"), result.cost), ensure_ascii=False))
            except Exception as e:  # 记用量失败不影响任务
                logf("worker", f"记录用量失败：{e}", "warn")

        # 先用「期望状态 = running」原子地改状态，改成了再登记产物；
        # 改不成说明用户刚好点了取消：不登记产物，把 worktree 清掉（取消运行中任务时网页不清它）
        if result.status == "awaiting_outline":
            if not db.update_task(tid, expect_status="running", status="awaiting_outline", summary=result.summary):
                self._lost_race(tid, logf)
                return
            self._register_artifacts(tid, out_dir, result.artifacts)
            logf("worker", "大纲已生成，等待确认")
        elif result.status == "awaiting_review":
            if not db.update_task(tid, expect_status="running", status="awaiting_review", summary=result.summary):
                self._lost_race(tid, logf)
                return
            self._save_diff(tid, branch, out_dir, logf)
            self._register_artifacts(tid, out_dir, result.artifacts)
            logf("worker", "完成，等待审核")
        else:
            if not self._finish_failed(tid, "流水线报告失败", summary=result.summary):
                self._lost_race(tid, logf)
                return
            self._register_artifacts(tid, out_dir, result.artifacts)
            self._save_diff(tid, branch, out_dir, logf)  # 失败也留下改动对比，"继续修改"时能看、能逐行写意见

    # ---------- 开工前：worktree、残留、合并主干 ----------
    def _prepare_branch(self, task: dict, branch: str, logf) -> Path:
        tid = task["id"]
        existed = self.repo.worktree_path(tid).exists()
        workdir = self.repo.ensure_worktree(tid, branch)
        try:
            from .pipelines.real.common import DEFAULT_EXCLUDES, ensure_excludes
            ensure_excludes(workdir, DEFAULT_EXCLUDES)       # 先排除编译产物，下面的自动提交才不会带上它们
        except Exception:
            pass
        if existed:
            done = self.repo.recover_worktree(workdir, f"agent: #{tid} 被中断时的半成品（worker 自动提交）")
            if done:
                logf("worker", "上次运行被中断，已处理留下的残留：" + "；".join(done), "warn")
            if any("半成品" in d for d in done):
                task["resume_note"] = (
                    "## 上次运行被中断\n这个任务上次运行到一半被中断了，当时没提交的半成品已经提交在分支上"
                    "（提交信息里有「被中断时的半成品」）。先用 `git log --oneline -5` 和 `git show --stat HEAD` "
                    "看清已经做了什么，在此基础上继续完成，不要重复已经做完的部分；半成品里明显写坏的地方要改好。")
        if task.get("parent_id") or (task.get("feedback") or "").strip():
            self._sync_base(task, workdir, logf)
        return workdir

    def _sync_base(self, task: dict, workdir: Path, logf) -> None:
        """续做（打回 / 继续修改）前把最新主干合进任务分支，避免审核通过时又是合并冲突。"""
        base = self.repo.base
        r = self.repo.sync_with_base(workdir)
        if r["status"] == "merged":
            logf("worker", f"已把最新的 {base} 合进这个分支（没有冲突）")
        elif r["status"] == "resolved":
            files = r["conflicts"]
            logf("worker", f"已把最新的 {base} 合进这个分支；{len(files)} 个文件和别的任务改到了同一处"
                           f"（{'、'.join(files[:5])}），冲突处先以 {base} 为准，交给智能体把这个任务的改动重新套上去", "warn")
            note_rel = ".opencode/merge-conflict.md"
            try:
                p = Path(workdir) / note_rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("# 这个任务原来对冲突文件的改动（合并最新主干前）\n\n```diff\n"
                             + _mask(r["own_diff"] or "（取不到改动）") + "\n```\n", encoding="utf-8")
            except OSError:
                note_rel = ""
            task["merge_note"] = (
                f"## 先处理：和最新的 {base} 合并时有冲突\n"
                f"别的任务已经合并进 {base}，和这个任务改到了同一处：" + "、".join(f"`{f}`" for f in files[:20]) + "。\n"
                f"流水线已经把最新的 {base} 合进本分支，**冲突的地方暂时取了 {base} 的版本**（不冲突的改动都还在）。"
                + (f"这个任务原来对这些文件的改动在 `{note_rel}` 里（diff 格式）。" if note_rel else "")
                + f"请以现在的 {base} 内容为准，把这个任务的改动重新套上去（别人新加的内容要保留，不要整段覆盖回旧版），"
                "改完 git add 并 git commit，最终说明里写一句冲突是怎么处理的。")
        elif r["status"] == "failed":
            logf("worker", f"没能把最新的 {base} 合进这个分支，按原来的分支继续"
                           f"（审核通过时可能还会合并冲突）：{_mask(r['error'])[:300]}", "warn")

    # ---------- 收尾 ----------
    def _finish_timeout(self, tid: int, branch: str, workdir: Path, out_dir: Path, logf) -> None:
        secs = _int_env("BOOKSMITH_TASK_TIMEOUT", 5400)
        try:
            if BookRepo.commit_all(workdir, f"agent: #{tid} 到总时限时的半成品（worker 自动提交）"):
                logf("worker", "已把到点时还没提交的改动提交到分支上", "warn")
        except Exception as e:
            logf("worker", f"自动提交失败：{_mask(str(e))}", "warn")
        self._save_diff(tid, branch, out_dir, logf)
        msg = (f"任务超过总时限（{secs // 60} 分钟）被停止。已经做的改动保留在分支 `{branch}` 上，"
               "可以写意见「继续修改」接着做；如果总是超时，换一个更稳定的模型，或把需求拆小一点。")
        self._finish_failed(tid, msg, summary=f"⏱ 超时：{msg}")

    def _lost_race(self, tid: int, logf) -> None:
        """收尾时状态已经不是 running（多半是用户刚点了取消）：不登记产物，清掉 worktree。"""
        st = None
        try:
            st = self.db.get_status(tid)
            logf("worker", f"收尾时任务已经是「{st}」，这一轮的结果不再登记", "warn")
        except Exception:
            pass
        if st in (None, "cancelled", "failed"):
            try:
                self.repo.remove_worktree(tid)
            except Exception:
                pass

    def _token_saver(self, owner: int, stored: dict | None, logf):
        """OpenCode 轮换了登录令牌时的回存：重新读当前凭据，只有登录方式、服务商、账号都没变、
        且令牌还是任务开始时那份，才只更新令牌字段（不动模型）；用户期间删了 / 换了就放弃。"""
        last = [((stored or {}).get("auth") or {}).get("refresh")]

        def save(c: dict) -> None:
            auth = (c or {}).get("auth") or {}
            if not stored or not auth.get("refresh"):
                return
            if self.creds.update_if_same(owner, stored, auth=auth, expect_refresh=last[0]):
                last[0] = auth["refresh"]
            else:
                logf("worker", "任务运行期间「我的模型」里的登录信息改过（换了账号、重新登录或删掉了），"
                               "这次刷新的令牌没有存回，你现在的设置不受影响。", "warn")
        return save

    def recover_leftover_auth(self) -> None:
        """容器在任务中途被杀时，OpenCode 已轮换的 refresh token 只留在 auth.json 里。
        开工前看一眼：残留的 auth.json 属于谁（auth.owner.json 标记），这个人的凭据还是当时那个账号、那份令牌，
        就把新令牌存回去；然后把两个文件删掉（下一次运行本来也会删）。"""
        try:
            from .pipelines.real.opencode_runner import auth_file_path, auth_marker_path, opencode_home, refresh_hash
            home = opencode_home()
            f, m = auth_file_path(home), auth_marker_path(home)
        except Exception:
            return
        if not f.exists() and not m.exists():
            return
        try:
            marker = json.loads(m.read_text(encoding="utf-8")) if m.is_file() else None
            data = json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None
            if isinstance(marker, dict) and isinstance(data, dict) and marker.get("user_id"):
                uid = int(marker["user_id"])
                entry = data.get(marker.get("provider"))
                cur = self.creds.get(uid)
                cur_refresh = ((cur or {}).get("auth") or {}).get("refresh")
                if (isinstance(entry, dict) and entry.get("refresh") and cur and cur_refresh
                        and entry["refresh"] != cur_refresh and refresh_hash(cur_refresh) == marker.get("refresh_sha")):
                    ref = {"mode": marker.get("mode"), "provider": marker.get("provider"),
                           "account": marker.get("account") or "", "auth": {"accountId": marker.get("account_id") or None}}
                    if self.creds.update_if_same(uid, ref, auth=entry, expect_refresh=cur_refresh):
                        log.info("已把上次中断时 OpenCode 刷新的登录令牌存回用户 #%s", uid)
        except (OSError, ValueError, TypeError):
            log.warning("读取上次残留的 auth.json 失败，已丢弃")
        finally:
            for p in (f, m):
                try:
                    if p.exists() or p.is_symlink():
                        p.unlink()
                except OSError:
                    pass

    def _save_diff(self, tid: int, branch: str, out_dir: Path, logf) -> None:
        try:
            diff = self.repo.diff(branch)
            if not diff.strip():
                return
            (out_dir / "changes.diff").write_text(diff, encoding="utf-8")
            if not any(a["name"] == "changes.diff" for a in self.db.list_artifacts(tid)):
                self.db.add_artifact(tid, "changes.diff", str(out_dir / "changes.diff"), "diff")
        except Exception as e:
            logf("worker", f"生成 diff 失败：{_mask(str(e))}", "warn")

    def _check_copilot(self, owner: int, cred: dict, logf, persist_model: bool = True) -> dict | None:
        """Copilot 账号只能用它开通的模型；选的不能用就换一个能用的，一个都没有返回 None。
        存回时只改「可用模型列表」，换了模型也只在这次用的就是默认模型时才存（persist_model）。
        查不到（网络问题）就照原样跑。"""
        avail = copilot_models((cred.get("auth") or {}).get("refresh") or "")
        if avail is None:
            return cred
        cur = cred["model"].partition("/")[2]
        pick = pick_copilot_model(avail, cur)
        if pick is None:
            return None
        if pick != cur or cred.get("available") != avail:
            cred = {**cred, "model": f"{cred['provider']}/{pick}", "available": avail}
            fields = {"available": avail}
            if persist_model and pick != cur:
                fields["model"] = cred["model"]
            self.creds.update_if_same(owner, cred, fields)
            if pick != cur:
                logf("worker", f"你的 Copilot 账号用不了 {cur}，改用 {pick}（可用：{'、'.join(avail[:8])}）")
        return cred

    def _register_artifacts(self, tid: int, out_dir: Path, artifacts: list[dict]) -> None:
        out_real = out_dir.resolve()
        # 同一任务可能运行多次（newchapter 大纲 + 正文）：同一个文件只登记一次
        known = {str(Path(a["path"]).resolve()) for a in self.db.list_artifacts(tid)}
        for a in artifacts or []:
            try:
                src = Path(a["path"])
                name = a.get("name") or src.name
                kind = a.get("kind") or _guess_kind(name)
                if kind not in ARTIFACT_KINDS:
                    kind = _guess_kind(name)
                if not src.is_file():
                    self.db.add_event(tid, "worker", f"产物不存在，已跳过：{name}", "warn")
                    continue
                if out_real not in src.resolve().parents:
                    dst = out_dir / Path(name).name
                    shutil.copyfile(src, dst)
                    src = dst
                if str(src.resolve()) in known:
                    continue
                known.add(str(src.resolve()))
                self.db.add_artifact(tid, name, str(src.resolve()), kind)
            except Exception as e:  # 单个产物出错不影响整体
                self.db.add_event(tid, "worker", f"登记产物失败：{a!r}：{_mask(str(e))}", "warn")

    def _finish_failed(self, tid: int, message: str, summary: str | None = None) -> bool:
        """记失败。数据库一时锁住就重试几次；只有真的改成了失败（或任务已被取消）才删 worktree。
        返回是否由这次调用把状态从 running 改成了 failed。"""
        try:
            self.db.add_event(tid, "worker", message, "error")
        except Exception:
            log.exception("任务 #%s 记录失败原因时出错", tid)
        fields = {"status": "failed"}
        if summary:
            fields["summary"] = summary
        else:
            try:
                if not (self.db.get_task(tid) or {}).get("summary"):
                    fields["summary"] = message
            except Exception:
                fields["summary"] = message
        changed = False
        for i in range(3):
            try:
                changed = self.db.update_task(tid, expect_status="running", **fields)
                break
            except sqlite3.Error:
                log.warning("任务 #%s 标记失败时数据库忙，第 %s 次重试", tid, i + 1)
                time.sleep(1 + i)
        try:
            st = self.db.get_status(tid)
        except Exception:
            st = None
        if changed or st in ("failed", "cancelled"):
            try:
                self.repo.remove_worktree(tid)
            except Exception:
                pass
        return changed
