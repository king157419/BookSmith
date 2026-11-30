"""单线程任务队列。

方案：应用启动时（FastAPI lifespan）起一个守护线程，循环取最早的 queued 任务执行，
同一时间只跑一个任务（书稿仓库改动天然串行）。新任务入队时 wake() 立即唤醒，
否则每 2 秒轮询一次。测试里关掉线程，直接调用 run_once()。

注意：uvicorn 只能开 1 个 worker 进程（--workers 1），否则会有多个队列线程。
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import traceback
from pathlib import Path

from . import chapters, pipelines
from .bookrepo import BookRepo, RepoError, branch_name
from .config import Settings
from .db import ARTIFACT_KINDS, DB
from .model_creds import CredStore, copilot_models, describe, free_cred, pick_copilot_model
from .pipelines.base import RESULT_STATUSES, Ctx, PipelineCancelled, Result

log = logging.getLogger("booksmith.worker")


def _guess_kind(name: str) -> str:
    ext = Path(name).suffix.lower().lstrip(".")
    return {"pdf": "pdf", "pptx": "pptx", "diff": "diff", "patch": "diff", "md": "md",
            "log": "log", "txt": "log", "png": "png"}.get(ext, "md")


def merge_cost(old_json: str | None, new: dict) -> dict:
    """同一任务多次运行（newchapter 先出大纲、确认后写正文）时把用量累加，而不是用后一次覆盖前一次。"""
    import json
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
                self._wake.wait(2.0)
                self._wake.clear()

    # ---------- 执行一个任务 ----------
    def run_once(self) -> bool:
        task = self.db.claim_next_queued()
        if task is None:
            return False
        self.current_task_id = task["id"]
        try:
            self._run_task(task)
        finally:
            self.current_task_id = None
        return True

    def _run_task(self, task: dict) -> None:
        tid = task["id"]
        db = self.db

        def logf(step: str, message: str, level: str = "info") -> None:
            db.add_event(tid, step, message, level)

        def cancelled() -> bool:
            return db.get_status(tid) == "cancelled"

        logf("worker", "开始执行")
        pipeline = pipelines.get_pipeline(task["kind"])
        if pipeline is None:
            self._finish_failed(tid, f"没有注册 kind={task['kind']} 的流水线"
                                     f"（BOOKSMITH_PIPELINES={self.settings.pipelines}）。")
            return

        # 分支与 worktree
        branch = task.get("branch") or branch_name(tid, task["title"], task["kind"])
        try:
            workdir = self.repo.ensure_worktree(tid, branch)
        except (RepoError, OSError) as e:
            self._finish_failed(tid, f"准备书稿分支失败：{e}")
            return
        if task.get("branch") != branch:
            db.update_task(tid, branch=branch)
            task["branch"] = branch
        logf("worker", f"分支 {branch}，工作目录已就绪")

        out_dir = self.settings.tasks_dir / str(tid)
        out_dir.mkdir(parents=True, exist_ok=True)
        owner = task["user_id"]
        cred = self.creds.get(owner)
        # 新建任务时选的模型：free / free:<模型> 用 OpenCode 免费模型；mine:<模型> 用自己账号里的某个模型
        choice = str((task.get("params") or {}).get("model") or "")
        if choice.startswith("free"):
            cred = None
        elif cred and choice.startswith("mine:") and cred.get("mode") in ("copilot", "chatgpt"):
            cred = {**cred, "model": f"{cred['provider']}/{choice[5:]}"}
        if cred and cred.get("mode") == "copilot":
            cred = self._check_copilot(owner, cred, logf)
            if cred is None:
                self._finish_failed(tid, "提交人登录的 GitHub 账号没有可用的 Copilot 模型（可能没开通 Copilot 或额度用完）。"
                                         "请在「我的模型」里换成 API Key，或换一个开通了 Copilot 的账号，再写意见继续修改。")
                return
        if cred:
            logf("worker", f"使用提交人自己的模型：{describe(cred)}")
        elif self.settings.pipelines == "real" and self.settings.shared_model_for != "all":
            # 管理员也一样：不再用服务器 .env 里的 Key（那是管理员自己掏钱），没配就用免费模型
            free = choice[5:] if choice.startswith("free:") else self.settings.member_default_model
            if free:
                cred = free_cred(free)
                logf("worker", f"使用{describe(cred)}（免费；不稳定时会自动换另一个免费模型）")
            else:
                self._finish_failed(tid, "提交人还没有配置自己的模型。请先在「我的模型」里填 API Key 或登录账号，再重新提交。")
                return
        allowed = chapters.allowed_for(db, db.get_user(owner))
        if allowed is not None:
            logf("worker", "章节分工：只能改" + (chapters.label(allowed) if allowed else "公共文件（没有分到章）"))
        ctx = Ctx(task=task, workdir=workdir, out_dir=out_dir, allowed_chapters=allowed,
                  log=lambda step, msg, level="info": logf(step, msg, level), cancelled=cancelled,
                  plan=lambda todos: logf("计划", json.dumps(todos, ensure_ascii=False), "plan"),
                  model=cred, save_model=lambda c: self.creds.save(owner, c))

        try:
            result = pipeline.run(ctx)
        except PipelineCancelled:
            result = None
        except Exception as e:
            log.exception("任务 #%s 流水线异常", tid)
            (out_dir / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            db.add_artifact(tid, "error.log", str(out_dir / "error.log"), "log")
            self._finish_failed(tid, f"流水线异常：{type(e).__name__}: {e}")
            return

        if cancelled() or result is None:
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
            logf("worker", f"自动提交失败：{e}", "warn")

        self._register_artifacts(tid, out_dir, result.artifacts)
        if getattr(result, "cost", None):
            try:
                db.update_task(tid, cost_json=json.dumps(
                    merge_cost(task.get("cost_json"), result.cost), ensure_ascii=False))
            except Exception as e:  # 记用量失败不影响任务
                logf("worker", f"记录用量失败：{e}", "warn")

        if result.status == "awaiting_outline":
            db.update_task(tid, expect_status="running", status="awaiting_outline", summary=result.summary)
            logf("worker", "大纲已生成，等待确认")
        elif result.status == "awaiting_review":
            self._save_diff(tid, branch, out_dir, logf)
            db.update_task(tid, expect_status="running", status="awaiting_review", summary=result.summary)
            logf("worker", "完成，等待审核")
        else:
            self._save_diff(tid, branch, out_dir, logf)  # 失败也留下改动对比，"继续修改"时能看、能逐行写意见
            self._finish_failed(tid, "流水线报告失败", summary=result.summary)

    def _save_diff(self, tid: int, branch: str, out_dir: Path, logf) -> None:
        try:
            diff = self.repo.diff(branch)
            if not diff.strip():
                return
            (out_dir / "changes.diff").write_text(diff, encoding="utf-8")
            if not any(a["name"] == "changes.diff" for a in self.db.list_artifacts(tid)):
                self.db.add_artifact(tid, "changes.diff", str(out_dir / "changes.diff"), "diff")
        except Exception as e:
            logf("worker", f"生成 diff 失败：{e}", "warn")

    def _check_copilot(self, owner: int, cred: dict, logf) -> dict | None:
        """Copilot 账号只能用它开通的模型；选的不能用就换一个能用的（并存回），一个都没有返回 None。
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
            self.creds.save(owner, cred)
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
                self.db.add_event(tid, "worker", f"登记产物失败：{a!r}：{e}", "warn")

    def _finish_failed(self, tid: int, message: str, summary: str | None = None) -> None:
        self.db.add_event(tid, "worker", message, "error")
        fields = {"status": "failed"}
        if summary:
            fields["summary"] = summary
        elif not (self.db.get_task(tid) or {}).get("summary"):
            fields["summary"] = message
        self.db.update_task(tid, expect_status="running", **fields)
        try:
            self.repo.remove_worktree(tid)
        except Exception:
            pass
