"""SQLite 存储（标准库 sqlite3）。表结构见 docs/04-架构与接口.md「任务模型」。

每次操作开一个短连接（WAL 模式），worker 线程和请求线程互不干扰。
时间统一存北京时间 ISO 字符串（UTC+8），每日额度也按北京时间算。
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

TZ = timezone(timedelta(hours=8))

# 顺序就是页面上的顺序：先两种写书的（维护、新章），再书周边的（习题、课件）
KINDS = ("maintain", "newchapter", "exercises", "slides")
STATUSES = (
    "queued", "running", "awaiting_outline", "awaiting_review",
    "merged", "rejected", "failed", "cancelled",
)
ACTIVE_STATUSES = ("queued", "running")
FINAL_STATUSES = ("merged", "rejected", "failed", "cancelled")
ARTIFACT_KINDS = ("pdf", "pptx", "diff", "md", "log", "png")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','member')),
    daily_quota INTEGER NOT NULL DEFAULT 10,
    created_at TEXT NOT NULL,
    session_ver INTEGER NOT NULL DEFAULT 0,
    disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS revoked_sessions(
    sid TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invites(
    code TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK(role IN ('admin','member')),
    created_by INTEGER REFERENCES users(id),
    used_by INTEGER REFERENCES users(id),
    expires_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    request TEXT NOT NULL DEFAULT '',
    params_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    branch TEXT,
    parent_id INTEGER REFERENCES tasks(id),
    outline TEXT,
    feedback TEXT,
    summary TEXT,
    cost_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id, created_at);
CREATE TABLE IF NOT EXISTS task_events(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    ts TEXT NOT NULL,
    step TEXT NOT NULL DEFAULT '',
    level TEXT NOT NULL DEFAULT 'info',
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_task ON task_events(task_id, id);
CREATE TABLE IF NOT EXISTS artifacts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL,
    purged_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id);
CREATE TABLE IF NOT EXISTS annotations(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artifact_id INTEGER NOT NULL REFERENCES artifacts(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    page INTEGER NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    comment TEXT NOT NULL DEFAULT '',
    rects_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','used','resolved')),
    used_in_task INTEGER REFERENCES tasks(id),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_annotations_artifact ON annotations(artifact_id, page);
CREATE TABLE IF NOT EXISTS chapter_owners(
    num INTEGER PRIMARY KEY,
    part TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    owner_id INTEGER REFERENCES users(id)
);
"""


def valid_rects(rects) -> list | None:
    """批注框：[[x, y, w, h], ...]，都是相对页面宽高的比例。
    每个数都要是有限数，x、y 在 0～1，w、h 大于 0 且不超过 1；有一个不对就返回 None。"""
    if not isinstance(rects, list) or len(rects) > 200:
        return None
    out = []
    for r in rects:
        if not isinstance(r, list) or len(r) != 4:
            return None
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in r):
            return None
        x, y, w, h = (float(v) for v in r)
        if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1):
            return None
        out.append([round(x, 5), round(y, 5), round(w, 5), round(h, 5)])
    return out


class UsernameTaken(Exception):
    """用户名已被占用（UNIQUE 冲突，包括两个人同时注册同一个名字）。"""


def now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def today_start() -> str:
    d = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.isoformat(timespec="seconds")


def parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def task_to_dict(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    d = dict(row)
    try:
        d["params"] = json.loads(d.get("params_json") or "{}")
    except json.JSONDecodeError:
        d["params"] = {}
    return d


class DB:
    def __init__(self, path: Path | str):
        self.path = str(path)

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        try:
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            self._migrate(c)

    @staticmethod
    def _migrate(c: sqlite3.Connection) -> None:
        """给已有数据库补新列。只加列、带默认值，可以重复执行；老数据原样保留。
        新表（revoked_sessions 等）由 SCHEMA 里的 CREATE TABLE IF NOT EXISTS 负责。"""
        cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
        if "session_ver" not in cols:
            # 默认 0：已有的登录凭证（没有 sv，按 0 算）继续有效，不会把大家踢下线
            c.execute("ALTER TABLE users ADD COLUMN session_ver INTEGER NOT NULL DEFAULT 0")
        if "disabled" not in cols:
            c.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
        # artifacts.purged_at = 文件被定期清理删掉的时间（NULL 表示文件还在）
        cols = {r[1] for r in c.execute("PRAGMA table_info(artifacts)").fetchall()}
        if "purged_at" not in cols:
            c.execute("ALTER TABLE artifacts ADD COLUMN purged_at TEXT")

    # ---------------- users ----------------
    def count_users(self) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def count_admins(self) -> int:
        """能用的管理员个数（停用的不算）。"""
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND disabled=0").fetchone()[0]

    def create_user(self, username: str, pw_hash: str, role: str, daily_quota: int = 10) -> int:
        """用户名已存在（含并发注册撞名）抛 UsernameTaken。"""
        try:
            with self.conn() as c:
                cur = c.execute(
                    "INSERT INTO users(username,pw_hash,role,daily_quota,created_at) VALUES(?,?,?,?,?)",
                    (username, pw_hash, role, daily_quota, now()),
                )
                return int(cur.lastrowid)
        except sqlite3.IntegrityError as e:
            raise UsernameTaken(username) from e

    def set_password(self, user_id: int, pw_hash: str) -> int:
        """改密码并让这个用户所有已登录的设备失效。返回新的 session_ver。"""
        with self.conn() as c:
            c.execute("UPDATE users SET pw_hash=?, session_ver=session_ver+1 WHERE id=?", (pw_hash, user_id))
            return c.execute("SELECT session_ver FROM users WHERE id=?", (user_id,)).fetchone()[0]

    def bump_session_ver(self, user_id: int) -> None:
        """让这个用户所有已登录的设备失效。"""
        with self.conn() as c:
            c.execute("UPDATE users SET session_ver=session_ver+1 WHERE id=?", (user_id,))

    def set_disabled(self, user_id: int, disabled: bool) -> None:
        with self.conn() as c:
            c.execute("UPDATE users SET disabled=?, session_ver=session_ver+1 WHERE id=?",
                      (1 if disabled else 0, user_id))

    def revoke_session(self, sid: str, expires_at: int) -> None:
        """退出登录：记下这次登录的 sid，到它本来过期的时间为止都不认。顺手清掉已过期的记录。"""
        with self.conn() as c:
            c.execute("DELETE FROM revoked_sessions WHERE expires_at<?", (int(time.time()),))
            c.execute("INSERT OR REPLACE INTO revoked_sessions(sid,expires_at) VALUES(?,?)", (sid, expires_at))

    def session_revoked(self, sid: str) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM revoked_sessions WHERE sid=?", (sid,)).fetchone() is not None

    def get_user(self, user_id: int) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            return dict(r) if r else None

    def get_user_by_name(self, username: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            return dict(r) if r else None

    def list_users(self) -> list[dict]:
        today = today_start()
        with self.conn() as c:
            rows = c.execute(
                """SELECT u.*,
                   (SELECT COUNT(*) FROM tasks t WHERE t.user_id=u.id AND t.created_at>=?) AS used_today,
                   (SELECT COUNT(*) FROM tasks t WHERE t.user_id=u.id) AS total_tasks
                   FROM users u ORDER BY u.id""",
                (today,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_user(self, user_id: int, *, role: str | None = None, daily_quota: int | None = None) -> None:
        with self.conn() as c:
            if role is not None:
                c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
            if daily_quota is not None:
                c.execute("UPDATE users SET daily_quota=? WHERE id=?", (daily_quota, user_id))

    def tasks_created_today(self, user_id: int) -> int:
        with self.conn() as c:
            return c.execute(
                "SELECT COUNT(*) FROM tasks WHERE user_id=? AND created_at>=?",
                (user_id, today_start()),
            ).fetchone()[0]

    # ---------------- invites ----------------
    def create_invite(self, code: str, role: str, created_by: int, expires_at: str | None) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT INTO invites(code,role,created_by,used_by,expires_at,created_at) VALUES(?,?,?,NULL,?,?)",
                (code, role, created_by, expires_at, now()),
            )

    def get_invite(self, code: str) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM invites WHERE code=?", (code,)).fetchone()
            return dict(r) if r else None

    def list_invites(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                """SELECT i.*, cu.username AS creator_name, uu.username AS used_by_name
                   FROM invites i
                   LEFT JOIN users cu ON cu.id=i.created_by
                   LEFT JOIN users uu ON uu.id=i.used_by
                   ORDER BY i.created_at DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_invite(self, code: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM invites WHERE code=? AND used_by IS NULL", (code,))
            return cur.rowcount > 0

    def register_with_invite(self, code: str, username: str, pw_hash: str, daily_quota: int) -> int | None:
        """原子地消耗邀请码并建用户；邀请码无效/已用/过期返回 None；用户名已被占用抛 UsernameTaken。"""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            inv = c.execute("SELECT * FROM invites WHERE code=?", (code,)).fetchone()
            if inv is None or inv["used_by"] is not None:
                return None
            exp = parse_ts(inv["expires_at"])
            if exp is not None and exp < datetime.now(TZ):
                return None
            try:
                cur = c.execute(
                    "INSERT INTO users(username,pw_hash,role,daily_quota,created_at) VALUES(?,?,?,?,?)",
                    (username, pw_hash, inv["role"], daily_quota, now()),
                )
            except sqlite3.IntegrityError as e:
                # 抛出去让 conn() 回滚，邀请码不会被白白用掉
                raise UsernameTaken(username) from e
            uid = int(cur.lastrowid)
            c.execute("UPDATE invites SET used_by=? WHERE code=?", (uid, code))
            return uid

    # ---------------- tasks ----------------
    def create_task(self, *, user_id: int, kind: str, title: str, request: str,
                    params: dict | None = None, parent_id: int | None = None,
                    branch: str | None = None, outline: str | None = None,
                    feedback: str | None = None) -> int:
        ts = now()
        with self.conn() as c:
            cur = c.execute(
                """INSERT INTO tasks(user_id,kind,title,request,params_json,status,branch,parent_id,
                   outline,feedback,created_at,updated_at)
                   VALUES(?,?,?,?,?,'queued',?,?,?,?,?,?)""",
                (user_id, kind, title, request, json.dumps(params or {}, ensure_ascii=False),
                 branch, parent_id, outline, feedback, ts, ts),
            )
            return int(cur.lastrowid)

    def get_task(self, task_id: int) -> dict | None:
        with self.conn() as c:
            r = c.execute(
                """SELECT t.*, u.username AS username FROM tasks t
                   LEFT JOIN users u ON u.id=t.user_id WHERE t.id=?""",
                (task_id,),
            ).fetchone()
            return task_to_dict(r)

    def list_tasks(self, *, user_id: int | None = None, status: str | None = None,
                   limit: int = 200) -> list[dict]:
        sql = "SELECT t.*, u.username AS username FROM tasks t LEFT JOIN users u ON u.id=t.user_id WHERE 1=1"
        args: list[Any] = []
        if user_id is not None:
            sql += " AND t.user_id=?"
            args.append(user_id)
        if status:
            sql += " AND t.status=?"
            args.append(status)
        sql += " ORDER BY t.id DESC LIMIT ?"
        args.append(limit)
        with self.conn() as c:
            return [task_to_dict(r) for r in c.execute(sql, args).fetchall()]

    def open_tasks_for_chapter(self, kind: str, chapter: int, user_id: int) -> list[dict]:
        """同一章、同一类的任务里还"没结束"的：别人或自己正在排队/运行/等确认/等审核的，
        以及自己失败了但还没续做的（可以在那里点"继续修改"）。用来在重复提交时提醒。"""
        sql = ("SELECT t.*, u.username AS username FROM tasks t LEFT JOIN users u ON u.id=t.user_id "
               "WHERE t.kind=? AND (t.status IN ('queued','running','awaiting_outline','awaiting_review') "
               "OR (t.status='failed' AND t.user_id=? "
               "AND NOT EXISTS (SELECT 1 FROM tasks c WHERE c.parent_id=t.id))) ORDER BY t.id DESC LIMIT 200")
        with self.conn() as c:
            rows = [task_to_dict(r) for r in c.execute(sql, (kind, user_id)).fetchall()]
        return [r for r in rows if r["params"].get("chapter") == chapter]

    def child_tasks(self, task_id: int) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM tasks WHERE parent_id=? ORDER BY id", (task_id,)).fetchall()
            return [task_to_dict(r) for r in rows]

    def running_count(self) -> int:
        with self.conn() as c:
            return c.execute("SELECT COUNT(*) FROM tasks WHERE status='running'").fetchone()[0]

    def queue_position(self, task_id: int) -> int:
        with self.conn() as c:
            return c.execute(
                "SELECT COUNT(*) FROM tasks WHERE status='queued' AND id<=?", (task_id,)
            ).fetchone()[0]

    def update_task(self, task_id: int, *, expect_status: str | tuple[str, ...] | None = None,
                    **fields: Any) -> bool:
        """更新字段；给了 expect_status 时只在当前状态匹配时更新（防止覆盖并发的取消等）。"""
        if "params" in fields:
            fields["params_json"] = json.dumps(fields.pop("params"), ensure_ascii=False)
        fields["updated_at"] = now()
        cols = ", ".join(f"{k}=?" for k in fields)
        args: list[Any] = list(fields.values()) + [task_id]
        sql = f"UPDATE tasks SET {cols} WHERE id=?"
        if expect_status is not None:
            exp = (expect_status,) if isinstance(expect_status, str) else tuple(expect_status)
            sql += f" AND status IN ({','.join('?' * len(exp))})"
            args.extend(exp)
        with self.conn() as c:
            return c.execute(sql, args).rowcount > 0

    def claim_next_queued(self) -> dict | None:
        """取最早的 queued 任务并原子地改成 running。"""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            r = c.execute("SELECT id FROM tasks WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
            if r is None:
                return None
            c.execute("UPDATE tasks SET status='running', updated_at=? WHERE id=?", (now(), r["id"]))
        return self.get_task(r["id"])

    def get_status(self, task_id: int) -> str | None:
        with self.conn() as c:
            r = c.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            return r["status"] if r else None

    def fail_interrupted(self) -> list[int]:
        """启动时把上次没跑完的 running 任务标成失败（进程被杀/重启）。
        外部部署脚本若在容器停着时已把它们改回 queued，这里就查不到它们，worker 会接着跑（见 Worker._prepare_branch）。
        标成失败的任务，worktree 里没提交的改动由 worker 空闲时的清理先提交到分支上（cleanup.sweep_worktrees）。"""
        with self.conn() as c:
            c.execute("BEGIN IMMEDIATE")
            ids = [r[0] for r in c.execute("SELECT id FROM tasks WHERE status='running'").fetchall()]
            for tid in ids:
                c.execute("UPDATE tasks SET status='failed', updated_at=? WHERE id=? AND status='running'", (now(), tid))
                c.execute(
                    "INSERT INTO task_events(task_id,ts,step,level,message) VALUES(?,?,?,?,?)",
                    (tid, now(), "worker", "error",
                     "服务重启，任务被中断。已经做的改动会保留在分支上，可以写意见「继续修改」接着做，或重新提交。"),
                )
            return ids

    # ---------------- events ----------------
    def add_event(self, task_id: int, step: str, message: str, level: str = "info") -> int:
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO task_events(task_id,ts,step,level,message) VALUES(?,?,?,?,?)",
                (task_id, now(), step, level, message),
            )
            return int(cur.lastrowid)

    def events_after(self, task_id: int, after_id: int = 0, limit: int = 500) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                "SELECT * FROM task_events WHERE task_id=? AND id>? ORDER BY id LIMIT ?",
                (task_id, after_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------------- artifacts ----------------
    def add_artifact(self, task_id: int, name: str, path: str, kind: str) -> int:
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO artifacts(task_id,name,path,kind,created_at) VALUES(?,?,?,?,?)",
                (task_id, name, path, kind, now()),
            )
            return int(cur.lastrowid)

    def list_artifacts(self, task_id: int) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM artifacts WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
            return [dict(r) for r in rows]

    def get_artifact(self, artifact_id: int) -> dict | None:
        with self.conn() as c:
            r = c.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            return dict(r) if r else None

    def mark_artifact_purged(self, artifact_id: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE artifacts SET purged_at=? WHERE id=? AND purged_at IS NULL", (now(), artifact_id))

    def purgeable_artifacts(self, before: str, kinds: tuple[str, ...]) -> list[dict]:
        """定期清理用：已结束（合并/取消/失败/打回）且 updated_at 早于 before 的任务里，还没清理过的这些种类的产物。
        不包括：当前正式书稿那份全书 PDF（/book 页面在用）、还有未处理批注的 PDF。"""
        latest = self.latest_book_pdf()
        q = (f"SELECT a.*, t.status AS task_status FROM artifacts a JOIN tasks t ON t.id=a.task_id "
             f"WHERE t.status IN ({','.join('?' * len(FINAL_STATUSES))}) AND t.updated_at<? "
             f"AND a.purged_at IS NULL AND a.kind IN ({','.join('?' * len(kinds))}) "
             "AND NOT EXISTS (SELECT 1 FROM annotations n WHERE n.artifact_id=a.id AND n.status='open') "
             "ORDER BY a.id")
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(q, (*FINAL_STATUSES, before, *kinds)).fetchall()]
        return [r for r in rows if not latest or r["id"] != latest["id"]]

    def finished_tasks_before(self, before: str) -> list[dict]:
        """已结束且 updated_at 早于 before 的任务（只要 id、状态、时间、分支）。"""
        with self.conn() as c:
            rows = c.execute(
                f"SELECT id, status, branch, parent_id, updated_at FROM tasks "
                f"WHERE status IN ({','.join('?' * len(FINAL_STATUSES))}) AND updated_at<? ORDER BY id",
                (*FINAL_STATUSES, before)).fetchall()
            return [dict(r) for r in rows]

    def tasks_on_branches(self) -> dict[str, list[dict]]:
        """分支名 → 用这个分支的所有任务（打回 / 继续修改的子任务和父任务共用一个分支），按 id 升序。"""
        with self.conn() as c:
            rows = c.execute("SELECT id, status, branch, parent_id, updated_at FROM tasks "
                             "WHERE branch IS NOT NULL AND branch<>'' ORDER BY id").fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["branch"], []).append(dict(r))
        return out

    def tasks_with_attachments(self) -> list[dict]:
        """带上传附件的任务（定期清理附件用）：id、状态、更新时间、params。"""
        with self.conn() as c:
            rows = c.execute("SELECT * FROM tasks WHERE params_json LIKE '%\"attachments\"%' ORDER BY id").fetchall()
        return [task_to_dict(r) for r in rows]

    def task_status_map(self, ids: list[int]) -> dict[int, str]:
        if not ids:
            return {}
        with self.conn() as c:
            rows = c.execute(f"SELECT id, status FROM tasks WHERE id IN ({','.join('?' * len(ids))})",
                             tuple(ids)).fetchall()
            return {r["id"]: r["status"] for r in rows}

    def latest_book_pdf(self) -> dict | None:
        """最近一次已合并任务产出的「全书.pdf」，当作当前正式书稿的样子。"""
        with self.conn() as c:
            r = c.execute(
                """SELECT a.* FROM artifacts a JOIN tasks t ON t.id=a.task_id
                   WHERE a.name='全书.pdf' AND t.status='merged' ORDER BY t.updated_at DESC, a.id DESC LIMIT 1"""
            ).fetchone()
            return dict(r) if r else None

    # ---------------- annotations（PDF 选中批注） ----------------
    def add_annotation(self, *, artifact_id: int, user_id: int, page: int, quote: str,
                       comment: str, rects: list) -> int:
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO annotations(artifact_id,user_id,page,quote,comment,rects_json,status,created_at)"
                " VALUES(?,?,?,?,?,?,'open',?)",
                (artifact_id, user_id, page, quote, comment, json.dumps(rects), now()),
            )
            return int(cur.lastrowid)

    def _annotation_rows(self, where: str, args: tuple) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                f"""SELECT n.*, u.username, a.task_id, a.name AS artifact_name FROM annotations n
                    JOIN users u ON u.id=n.user_id JOIN artifacts a ON a.id=n.artifact_id
                    WHERE {where} ORDER BY n.page, n.id""", args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                rects = valid_rects(json.loads(d.pop("rects_json") or "[]"))
            except ValueError:
                rects = None
            # 旧版本写进来的坏坐标（NaN、Infinity、越界）：当作没有框，不能让整个列表接口报错
            d["rects"] = rects if rects is not None else []
            out.append(d)
        return out

    def list_annotations(self, artifact_id: int) -> list[dict]:
        return self._annotation_rows("n.artifact_id=?", (artifact_id,))

    def get_annotation(self, ann_id: int) -> dict | None:
        rows = self._annotation_rows("n.id=?", (ann_id,))
        return rows[0] if rows else None

    def annotations_by_ids(self, ids: list[int]) -> list[dict]:
        if not ids:
            return []
        return self._annotation_rows(f"n.id IN ({','.join('?' * len(ids))})", tuple(ids))

    def open_book_annotations_elsewhere(self, artifact_id: int) -> list[dict]:
        """旧版本全书 PDF 上还没处理的批注（页码可能已经变了）。"""
        return self._annotation_rows("a.name='全书.pdf' AND n.artifact_id<>? AND n.status='open'", (artifact_id,))

    def update_annotation(self, ann_id: int, *, status: str | None = None, used_in_task: int | None = None,
                          expect_status: str | tuple[str, ...] | None = None) -> bool:
        """给了 expect_status 时只在当前状态匹配时才改（防止把「已转任务」的批注改回去）。"""
        where, extra = "id=?", []
        if expect_status is not None:
            exp = (expect_status,) if isinstance(expect_status, str) else tuple(expect_status)
            where += f" AND status IN ({','.join('?' * len(exp))})"
            extra = list(exp)
        sets, args = [], []
        if status is not None:
            sets.append("status=?")
            args.append(status)
        if used_in_task is not None:
            sets.append("used_in_task=?")
            args.append(used_in_task)
        if not sets:
            return False
        with self.conn() as c:
            return c.execute(f"UPDATE annotations SET {', '.join(sets)} WHERE {where}",
                             [*args, ann_id, *extra]).rowcount > 0

    def delete_annotation(self, ann_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM annotations WHERE id=?", (ann_id,))

    # ---------------- 章节分工 ----------------
    def list_chapters(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT ch.*, u.username FROM chapter_owners ch "
                             "LEFT JOIN users u ON u.id=ch.owner_id ORDER BY ch.num").fetchall()
            return [dict(r) for r in rows]

    def replace_chapters(self, rows: list[dict]) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM chapter_owners")
            c.executemany("INSERT INTO chapter_owners(num,part,title,owner_id) VALUES(?,?,?,?)",
                          [(r["num"], r.get("part", ""), r.get("title", ""), r.get("owner_id")) for r in rows])

    def has_chapter_plan(self) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM chapter_owners LIMIT 1").fetchone() is not None

    def chapters_of(self, user_id: int) -> list[int]:
        with self.conn() as c:
            return [r[0] for r in c.execute("SELECT num FROM chapter_owners WHERE owner_id=? ORDER BY num",
                                            (user_id,)).fetchall()]
