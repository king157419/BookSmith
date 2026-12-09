"""书稿仓库操作：为任务建分支和 worktree、提交、diff、合并、推送、清理。

约定：
- 主克隆在 BOOK_REPO_DIR，基线分支 master（BOOK_BASE_BRANCH 可改）。
- 每个任务分支 `agent/<id>-<slug>`；打回产生的子任务沿用父任务的分支。
- worktree 放在 DATA_DIR/worktrees/<task_id>。
- 合并用 `git merge --no-ff`；冲突时 `git merge --abort` 并抛 RepoError，master 保持原状。
- 所有改动引用（建分支、加/删 worktree、合并）的操作都在一把进程内锁里串行。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

GIT_NAME = "BookSmith"
GIT_EMAIL = "booksmith@localhost"

_lock = threading.RLock()


class RepoError(RuntimeError):
    pass


def slugify(title: str, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    s = s[:30].strip("-")
    return s or fallback


def branch_name(task_id: int, title: str, kind: str) -> str:
    return f"agent/{task_id}-{slugify(title, kind)}"


def git(args: list[str], cwd: Path | str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess:
    cmd = ["git", "-c", "core.quotepath=false", "-c", f"user.name={GIT_NAME}",
           "-c", f"user.email={GIT_EMAIL}", *args]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = env.get("GIT_TERMINAL_PROMPT") or "0"
    env["LC_ALL"] = env.get("LC_ALL") or "C.UTF-8"
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        # 不让 TimeoutExpired 漏到调用方之外：worker 只认 RepoError 就能把任务落到「失败」
        raise RepoError(f"git {' '.join(args[:3])} 超时（>{timeout}s），可能磁盘太慢或仓库被锁住") from None
    if check and p.returncode != 0:
        raise RepoError(f"git {' '.join(args)} 失败（{p.returncode}）：{(p.stderr or p.stdout).strip()}")
    return p


def _hand_back(path: Path | str) -> None:
    """服务在 worktree 里跑 git 之前：把智能体（隔离用户）建的文件补上组读写，免得权限错误（见 sandbox.hand_back）。"""
    try:
        from .pipelines.real.sandbox import hand_back
        hand_back(path)
    except Exception:
        pass


class BookRepo:
    def __init__(self, repo_dir: Path | str, worktrees_dir: Path | str,
                 base_branch: str = "master", remote: str = ""):
        self.repo = Path(repo_dir)
        self.worktrees = Path(worktrees_dir)
        self.base = base_branch
        self.remote = remote

    # ---------- 检查 ----------
    def check(self) -> None:
        if not (self.repo / ".git").exists():
            raise RepoError(f"书稿仓库不存在或不是 git 仓库：{self.repo}")
        p = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{self.base}"], self.repo, check=False)
        if p.returncode != 0:
            raise RepoError(f"书稿仓库没有 {self.base} 分支：{self.repo}")

    def branch_exists(self, branch: str) -> bool:
        return git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"],
                   self.repo, check=False).returncode == 0

    def worktree_path(self, task_id: int) -> Path:
        return self.worktrees / str(task_id)

    # ---------- worktree ----------
    def ensure_worktree(self, task_id: int, branch: str) -> Path:
        """为任务准备 worktree：分支不存在则从 master 新建；目录已存在且有效则复用。"""
        with _lock:
            self.check()
            path = self.worktree_path(task_id)
            if path.exists():
                p = git(["rev-parse", "--abbrev-ref", "HEAD"], path, check=False)
                if p.returncode == 0 and p.stdout.strip() == branch:
                    return path
                self._remove_worktree_dir(path)
            git(["worktree", "prune"], self.repo, check=False)
            self.worktrees.mkdir(parents=True, exist_ok=True)
            if self.branch_exists(branch):
                git(["worktree", "add", str(path), branch], self.repo)
            else:
                git(["worktree", "add", "-b", branch, str(path), self.base], self.repo)
            return path

    def _remove_worktree_dir(self, path: Path) -> None:
        if path.exists():
            _hand_back(path)
        git(["worktree", "remove", "--force", str(path)], self.repo, check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        git(["worktree", "prune"], self.repo, check=False)

    def remove_worktree(self, task_id: int) -> None:
        with _lock:
            self._remove_worktree_dir(self.worktree_path(task_id))

    def delete_branch(self, branch: str, force: bool = False) -> None:
        with _lock:
            git(["branch", "-D" if force else "-d", branch], self.repo, check=False)

    # ---------- 提交 / diff ----------
    @staticmethod
    def commit_all(workdir: Path | str, message: str) -> bool:
        """把 worktree 里所有改动提交；没有改动返回 False。流水线可直接调用。"""
        _hand_back(workdir)
        git(["add", "-A"], workdir)
        if git(["diff", "--cached", "--quiet"], workdir, check=False).returncode == 0:
            return False
        git(["commit", "-q", "-m", message], workdir)
        return True

    def diff(self, branch: str) -> str:
        """分支相对 master（merge-base）的 unified diff。"""
        p = git(["diff", "--no-color", "--find-renames", f"{self.base}...{branch}"], self.repo)
        return p.stdout

    def ahead_count(self, branch: str) -> int:
        p = git(["rev-list", "--count", f"{self.base}..{branch}"], self.repo, check=False)
        try:
            return int(p.stdout.strip())
        except ValueError:
            return 0

    # ---------- 合并 / 推送 ----------
    def _current_branch(self, path: Path) -> str | None:
        p = git(["symbolic-ref", "--quiet", "--short", "HEAD"], path, check=False)
        return p.stdout.strip() if p.returncode == 0 else None

    def merge(self, branch: str, message: str) -> str:
        """把分支 --no-ff 合并进 master，返回合并后的 master 提交号。冲突则恢复原状并抛错。"""
        with _lock:
            self.check()
            if not self.branch_exists(branch):
                raise RepoError(f"分支不存在：{branch}")
            if self._current_branch(self.repo) == self.base:
                where = self.repo
                dirty = git(["status", "--porcelain", "--untracked-files=no"], where).stdout.strip()
                if dirty:
                    raise RepoError(f"主仓库 {self.base} 有未提交的改动，先处理再合并：\n{dirty}")
                temp = None
            else:
                # 主克隆没检出 master（或是别的分支），用临时 worktree 合并
                temp = self.worktrees / "_merge"
                if temp.exists():
                    self._remove_worktree_dir(temp)
                git(["worktree", "add", str(temp), self.base], self.repo)
                where = temp
            try:
                p = git(["merge", "--no-ff", "-m", message, branch], where, check=False)
                if p.returncode != 0:
                    out = (p.stdout + p.stderr).strip()
                    conflicts = self._unmerged(where)
                    if self._merge_in_progress(where):
                        git(["merge", "--abort"], where, check=False)
                    if conflicts:
                        raise RepoError(
                            f"合并冲突（{'、'.join(conflicts[:10])}），{self.base} 保持不变。"
                            "多半是别的任务先合并、改了同一处。可以点「写意见继续修改」：流水线会先把最新的主干合进这个分支"
                            "（冲突处以主干为准），再让智能体把这个任务的改动重新套上去；也可以手工解决。")
                    hint = ""
                    gd = self._git_dir(where)
                    if ".lock" in out or "Unable to write index" in out or (gd and (gd / "index.lock").exists()):
                        hint = "书稿仓库正被另一个 git 操作占用（锁文件还在），稍后再试；一直这样请管理员检查有没有残留的锁文件。"
                    raise RepoError(f"合并没有完成（不是内容冲突），{self.base} 保持不变。{hint}\n{out}")
                return git(["rev-parse", "HEAD"], where).stdout.strip()
            finally:
                if temp is not None:
                    self._remove_worktree_dir(temp)

    @staticmethod
    def _unmerged(path: Path) -> list[str]:
        p = git(["diff", "--name-only", "--diff-filter=U"], path, check=False)
        return [x for x in p.stdout.splitlines() if x.strip()] if p.returncode == 0 else []

    @staticmethod
    def _git_dir(path: Path) -> Path | None:
        p = git(["rev-parse", "--git-dir"], path, check=False)
        if p.returncode != 0 or not p.stdout.strip():
            return None
        d = Path(p.stdout.strip())
        return d if d.is_absolute() else Path(path) / d

    def _merge_in_progress(self, path: Path) -> bool:
        d = self._git_dir(path)
        return bool(d and (d / "MERGE_HEAD").exists())

    # ---------- 续做前把最新主干合进任务分支 ----------
    def sync_with_base(self, path: Path | str) -> dict:
        """把最新的基线分支合进任务分支（在任务自己的 worktree 里）。返回：
        {"status": "uptodate" | "merged" | "resolved" | "failed", "conflicts": [...], "own_diff": str, "error": str}

        冲突时的做法（取舍见 docs 与报告）：冲突的那几处以主干为准（-X theirs，主干是 theirs），
        不冲突的改动照常保留，并把「本任务原来对这些文件的改动」作为 own_diff 返回，交给智能体重新套上去。
        这样工作区里永远不会留下 <<<<<<< 冲突标记，也不需要智能体有 merge 权限。"""
        path = Path(path)
        with _lock:
            _hand_back(path)
            if git(["merge-base", "--is-ancestor", self.base, "HEAD"], path, check=False).returncode == 0:
                return {"status": "uptodate", "conflicts": [], "own_diff": "", "error": ""}
            old_head = git(["rev-parse", "HEAD"], path).stdout.strip()
            mb = git(["merge-base", "HEAD", self.base], path, check=False)
            old_base = mb.stdout.strip() if mb.returncode == 0 else ""
            msg = f"合并最新的 {self.base}（续做前由 BookSmith 自动合并）"
            p = git(["merge", "--no-ff", "--no-edit", "-m", msg, self.base], path, check=False)
            if p.returncode == 0:
                return {"status": "merged", "conflicts": [], "own_diff": "", "error": ""}
            conflicts = self._unmerged(path)
            if self._merge_in_progress(path):
                git(["merge", "--abort"], path, check=False)
            if not conflicts:
                return {"status": "failed", "conflicts": [], "own_diff": "",
                        "error": (p.stderr or p.stdout).strip()[-800:]}
            own_diff = ""
            if old_base:
                own_diff = git(["diff", "--no-color", old_base, old_head, "--", *conflicts], path, check=False).stdout
            msg2 = f"合并最新的 {self.base}（有冲突：{'、'.join(conflicts[:5])}，冲突处以主干为准，由 BookSmith 自动处理）"
            p = git(["merge", "--no-ff", "--no-edit", "-X", "theirs", "-m", msg2, self.base], path, check=False)
            if p.returncode != 0:
                # 一边删了、另一边改了这类 -X 解决不了的：一律取主干的样子（主干删了就删）
                left = self._unmerged(path)
                ok = bool(left)
                for f in left:
                    if git(["checkout", "--theirs", "--", f], path, check=False).returncode == 0:
                        ok = git(["add", "--", f], path, check=False).returncode == 0 and ok
                    else:
                        ok = git(["rm", "-q", "--", f], path, check=False).returncode == 0 and ok
                if not ok or self._unmerged(path) or \
                        git(["commit", "-q", "--no-edit", "-m", msg2], path, check=False).returncode != 0:
                    if self._merge_in_progress(path):
                        git(["merge", "--abort"], path, check=False)
                    return {"status": "failed", "conflicts": conflicts, "own_diff": own_diff,
                            "error": (p.stderr or p.stdout).strip()[-800:]}
            return {"status": "resolved", "conflicts": conflicts, "own_diff": own_diff, "error": ""}

    # ---------- 被中断后重新领到的任务 ----------
    def recover_worktree(self, path: Path | str, message: str) -> list[str]:
        """清掉上次运行被杀留下的残留：worktree 自己的 *.lock、做了一半的合并；没提交的改动提交成一个
        「被中断时的半成品」（message）。返回做了哪些事（给进度看）。只碰这个 worktree 自己的 git 目录。"""
        path = Path(path)
        done: list[str] = []
        with _lock:
            _hand_back(path)
            gd = self._git_dir(path)
            if gd and gd.is_dir():
                for lock in gd.glob("*.lock"):
                    try:
                        lock.unlink()
                        done.append(f"删掉残留的锁文件 {lock.name}")
                    except OSError:
                        pass
                if (gd / "MERGE_HEAD").exists():
                    git(["merge", "--abort"], path, check=False)
                    done.append("放弃上次做了一半的合并")
                for d in ("rebase-merge", "rebase-apply"):
                    if (gd / d).exists():
                        git(["rebase", "--abort"], path, check=False)
                        done.append("放弃上次做了一半的变基")
            if git(["status", "--porcelain"], path, check=False).stdout.strip():
                if self.commit_all(path, message):
                    done.append("把没提交的半成品提交成一个「被中断时的半成品」")
        return done

    def worktree_ids(self) -> list[int]:
        """worktrees 目录下按任务号命名的检出（_merge 等其他目录不算）。"""
        if not self.worktrees.is_dir():
            return []
        return sorted(int(p.name) for p in self.worktrees.iterdir() if p.is_dir() and p.name.isdigit())

    def push(self) -> str:
        """推送 master 到 BOOK_GIT_REMOTE（远程名或 URL）。未配置时返回空串。"""
        if not self.remote:
            return ""
        with _lock:
            p = git(["push", self.remote, f"{self.base}:{self.base}"], self.repo, check=False, timeout=180)
            if p.returncode != 0:
                raise RepoError(f"推送失败：{(p.stderr or p.stdout).strip()}")
            return (p.stderr or p.stdout).strip()
