"""2026-12 审查修复（网页层）：限速、登录撤销、改密码/停用/重设、自带 Key 地址、批注、合并竞态、500、SSE、章节检查、部署文档。"""
from __future__ import annotations

import asyncio
import http.server
import json
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, main, model_creds
from app.bookrepo import RepoError
from app.db import DB, UsernameTaken, valid_rects
from app.main import create_app
from app.tests.conftest import BASE, Client
from app.tests.test_web import member

ADMIN_PW = "admin-pass-123"


def fresh(app) -> Client:
    return Client(TestClient(app), app)


def no_delay(c: Client):
    """测试里不真的等递增延迟（延迟本身单独测）。"""
    c.app.state.limiter.delay = lambda *a, **k: 0.0


def login_from(app, username, password, ip, cookies=None):
    cl = fresh(app)
    if cookies:
        for k, v in cookies.items():
            cl.tc.cookies.set(k, v, path=BASE)
    r = cl.post("/login", {"username": username, "password": password},
                headers={"X-Forwarded-For": ip})
    return cl, r


def run_task_to_review(c: Client, **params) -> int:
    tid = int(c.new_task(**params).headers["location"].rsplit("/", 1)[1])
    assert c.worker.run_once() is True
    assert c.db.get_task(tid)["status"] == "awaiting_review"
    return tid


# ============================================================ 1. 限速
def test_client_ip_uses_last_forwarded_value(admin_client: Client):
    """最左边的值是访客自己填的，换着填也逃不出「用户名+地址」的硬锁；按最后一个值算。"""
    c = admin_client
    no_delay(c)
    c.logout()
    for i in range(5):
        r = c.post("/login", {"username": "admin", "password": "bad-password"},
                   headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.7"})
        assert r.status_code == 400
    r = c.post("/login", {"username": "admin", "password": ADMIN_PW},
               headers={"X-Forwarded-For": "1.2.3.4, 203.0.113.7"})
    assert r.status_code == 429


def test_attacker_cannot_lock_out_real_user(admin_client: Client):
    c = admin_client
    no_delay(c)
    # 攻击者从很多地址乱试 admin
    for i in range(12):
        _, r = login_from(c.app, "admin", "bad-password", f"198.51.100.{i}")
        assert r.status_code == 400
    # 同一个攻击地址再试被硬锁
    for _ in range(5):
        login_from(c.app, "admin", "bad-password", "198.51.100.200")
    _, r = login_from(c.app, "admin", ADMIN_PW, "198.51.100.200")
    assert r.status_code == 429
    # 真管理员从自己的地址、用正确密码，照样能登录
    _, r = login_from(c.app, "admin", ADMIN_PW, "203.0.113.50")
    assert r.status_code == 303


def test_username_wide_cap_spares_known_device(admin_client: Client):
    """同一用户名 50 次失败后全局硬锁（换地址也绕不过），但以前登录成功过的设备不受影响。"""
    c = admin_client
    no_delay(c)
    known = c.tc.cookies.get(auth.KNOWN_DEVICE_COOKIE)
    assert known, "登录成功要发「这台设备登录过」的记号"
    for i in range(50):
        _, r = login_from(c.app, "admin", "bad-password", f"192.0.2.{i}")
        assert r.status_code == 400
    _, r = login_from(c.app, "admin", ADMIN_PW, "203.0.113.99")
    assert r.status_code == 429                                     # 新设备：锁住
    _, r = login_from(c.app, "admin", ADMIN_PW, "203.0.113.99", {auth.KNOWN_DEVICE_COOKIE: known})
    assert r.status_code == 303                                     # 登录过的设备：放行
    # 别人的「登录过」记号不能拿来给 admin 用
    m = member(c)
    _, r = login_from(c.app, "admin", ADMIN_PW, "203.0.113.99",
                      {auth.KNOWN_DEVICE_COOKIE: m.tc.cookies.get(auth.KNOWN_DEVICE_COOKIE)})
    assert r.status_code == 429


def test_limiter_delay_bounded_and_table_capped(monkeypatch):
    lim = auth.LoginLimiter(window=600, max_keys=100)
    assert lim.retry_after("nobody") == 0 and lim.failures("nobody") == 0
    assert "nobody" not in lim._fails                               # 只读查询不建条目
    for _ in range(4):
        lim.fail("u")
    assert lim.delay("u") == 0
    lim.fail("u")
    assert lim.delay("u") == 1
    for _ in range(20):
        lim.fail("u")
    assert lim.delay("u") == 8                                       # 有上限
    for i in range(500):
        lim.fail(f"k{i}")
    assert len(lim._fails) <= 101                                    # 条目数有上限
    # 过期的会被清掉
    t0 = time.time()
    monkeypatch.setattr(auth.time, "time", lambda: t0 + 10_000)
    lim.fail("new")
    assert set(lim._fails) == {"new"}


def test_scrypt_runs_off_event_loop(admin_client: Client, monkeypatch):
    seen = []
    real = auth.verify_password

    def spy(pw, stored):
        try:
            asyncio.get_running_loop()
            seen.append("loop")
        except RuntimeError:
            seen.append("thread")
        return real(pw, stored)

    monkeypatch.setattr(auth, "verify_password", spy)
    admin_client.logout()
    admin_client.login("admin", ADMIN_PW)
    assert seen == ["thread"]


# ============================================================ 2. 登录可撤销
def test_logout_revokes_old_cookie(admin_client: Client):
    c = admin_client
    tok = c.tc.cookies.get("bs_session")
    c.logout()
    c.tc.cookies.set("bs_session", tok, path=BASE)
    assert c.get("/tasks").status_code == 303
    # 另一台设备上的登录不受影响
    c2 = fresh(c.app)
    c2.login("admin", ADMIN_PW)
    c3 = fresh(c.app)
    c3.login("admin", ADMIN_PW)
    c3.logout()
    assert c2.get("/tasks").status_code == 200


def test_old_style_token_still_valid_then_revocable(admin_client: Client):
    c = admin_client
    uid = c.db.get_user_by_name("admin")["id"]
    old = c.app.state.signer.sign({"uid": uid, "iat": int(time.time())})  # 升级前发的凭证：没有 sv、sid
    o = fresh(c.app)
    o.tc.cookies.set("bs_session", old, path=BASE)
    assert o.get("/tasks").status_code == 200
    o.logout()
    o.tc.cookies.set("bs_session", old, path=BASE)
    assert o.get("/tasks").status_code == 303


def test_migration_on_existing_db_is_safe_and_repeatable(tmp_path: Path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript("""CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE, pw_hash TEXT NOT NULL,
        role TEXT NOT NULL CHECK(role IN ('admin','member')), daily_quota INTEGER NOT NULL DEFAULT 10,
        created_at TEXT NOT NULL);
        INSERT INTO users(username,pw_hash,role,daily_quota,created_at) VALUES('old','h','admin',10,'2026-01-01');""")
    c.commit()
    c.close()
    db = DB(p)
    db.init()
    db.init()                                                        # 重复执行不出错
    u = db.get_user_by_name("old")
    assert u["pw_hash"] == "h" and u["session_ver"] == 0 and u["disabled"] == 0
    assert db.count_admins() == 1


def test_change_password(admin_client: Client):
    c = admin_client
    other = fresh(c.app)
    other.login("admin", ADMIN_PW)
    assert "改密码" in c.get("/tasks").text
    r = c.post("/me/password", {"old_password": "wrong-old", "password": "new-pass-456", "password2": "new-pass-456"})
    assert r.status_code == 400 and "旧密码不对" in r.text
    r = c.post("/me/password", {"old_password": ADMIN_PW, "password": "short", "password2": "short"})
    assert r.status_code == 400
    r = c.post("/me/password", {"old_password": ADMIN_PW, "password": "new-pass-456", "password2": "new-pass-456"})
    assert r.status_code == 303
    assert c.get("/tasks").status_code == 200                       # 这台设备继续登录着
    assert other.get("/tasks").status_code == 303                   # 其他设备失效
    _, r = login_from(c.app, "admin", ADMIN_PW, "203.0.113.1")
    assert r.status_code == 400
    _, r = login_from(c.app, "admin", "new-pass-456", "203.0.113.1")
    assert r.status_code == 303


def test_admin_disable_and_enable(admin_client: Client):
    c = admin_client
    m = member(c)
    uid = c.db.get_user_by_name("teacher")["id"]
    assert m.post(f"/admin/users/{uid}/disable", {"disabled": "1"}).status_code == 403   # 成员不能操作
    assert c.post(f"/admin/users/{uid}/disable", {"disabled": "1"}).status_code == 303
    assert m.get("/tasks").status_code == 303                       # 已登录的立刻失效
    assert m.get(f"/api/tasks/1").status_code == 401
    _, r = login_from(c.app, "teacher", "teacher-pass-1", "203.0.113.2")
    assert r.status_code == 403 and "停用" in r.text
    assert "已停用" in c.get("/admin").text
    assert c.post(f"/admin/users/{uid}/disable", {"disabled": "0"}).status_code == 303
    _, r = login_from(c.app, "teacher", "teacher-pass-1", "203.0.113.2")
    assert r.status_code == 303


def test_admin_cannot_disable_self_or_last_admin(admin_client: Client):
    c = admin_client
    aid = c.db.get_user_by_name("admin")["id"]
    r = c.post(f"/admin/users/{aid}/disable", {"disabled": "1"})
    assert r.status_code == 303 and not c.db.get_user(aid)["disabled"]
    # 第二个管理员停用唯一另一个能用的管理员：不允许
    code = c.make_invite(role="admin")
    a2 = fresh(c.app)
    a2.post("/register", {"code": code, "username": "admin2", "password": "admin2-pass-1", "password2": "admin2-pass-1"})
    a2id = c.db.get_user_by_name("admin2")["id"]
    assert a2.post(f"/admin/users/{aid}/disable", {"disabled": "1"}).status_code == 303
    assert c.db.get_user(aid)["disabled"] == 1                       # 还剩 admin2，可以停
    assert c.get("/tasks").status_code == 303
    a2.post(f"/admin/users/{aid}/disable", {"disabled": "0"})
    c.login("admin", ADMIN_PW)
    assert c.post(f"/admin/users/{a2id}/disable", {"disabled": "1"}).status_code == 303
    # 现在只剩 admin 一个能用的管理员：admin2 被停用了，不能再把它降级来绕过；admin 也不能停自己
    assert c.db.count_admins() == 1


def test_admin_reset_password(admin_client: Client):
    c = admin_client
    m = member(c)
    uid = c.db.get_user_by_name("teacher")["id"]
    assert m.post(f"/admin/users/{uid}/reset-password").status_code == 403
    r = c.post(f"/admin/users/{uid}/reset-password")
    assert r.status_code == 200 and "临时密码" in r.text and "只显示这一次" in r.text
    temp = re.search(r'data-copy-text="([A-Za-z0-9]{12})"', r.text).group(1)
    assert temp not in "".join(r.headers.get_list("set-cookie"))     # 不放进 cookie
    assert m.get("/tasks").status_code == 303                       # 旧登录失效
    _, r = login_from(c.app, "teacher", "teacher-pass-1", "203.0.113.3")
    assert r.status_code == 400
    _, r = login_from(c.app, "teacher", temp, "203.0.113.3")
    assert r.status_code == 303
    assert temp not in c.get("/admin").text                         # 刷新后就看不到了


# ============================================================ 3. 自带 Key 的自定义地址
@pytest.mark.parametrize("addr,ok", [
    ("8.8.8.8", True), ("2001:4860:4860::8888", True),
    ("127.0.0.1", False), ("10.1.2.3", False), ("192.168.1.10", False), ("172.16.0.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("240.0.0.1", False),
    ("::1", False), ("fe80::1", False), ("fd00::1", False), ("::ffff:127.0.0.1", False),
    ("::ffff:192.168.0.1", False), ("64:ff9b::7f00:1", False), ("2002:7f00:1::1", False), ("::", False),
])
def test_ip_public_check(addr, ok):
    import ipaddress
    assert model_creds._ip_is_public(ipaddress.ip_address(addr)) is ok


def test_resolve_checks_every_address(monkeypatch):
    def fake(host, port, type=0):
        return [(2, 1, 6, "", ("93.184.216.34", port)), (10, 1, 6, "", ("::1", port, 0, 0))]
    monkeypatch.setattr(model_creds.socket, "getaddrinfo", fake)
    with pytest.raises(model_creds.CredError, match="内网"):
        model_creds.resolve_public("evil.example.com", 443)


def test_custom_url_rejects_internal_without_connecting(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("不应该发起连接")
    monkeypatch.setattr(model_creds.socket, "create_connection", boom)
    for url in ("http://127.0.0.1:8100/v1", "http://192.168.1.5/v1", "https://[::1]/v1", "http://localhost/v1"):
        cred = model_creds.build_key_cred("custom", "m", "sk-test-0000-1111", url)
        with pytest.raises(model_creds.CredError):
            model_creds.test_key(cred)
    with pytest.raises(model_creds.CredError, match="用户名或密码"):
        model_creds.build_key_cred("custom", "m", "sk-test-0000-1111", "https://u:p@example.com/v1")


class _Handler(http.server.BaseHTTPRequestHandler):
    status = 302

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.send_response(self.status)
        self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
        body = b'{"error": {"message": "SECRET-INTERNAL-BANNER"}}'
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_custom_url_no_redirect_and_no_body_echo(monkeypatch):
    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = srv.server_address[1]
        # 假装这个域名解析到了公网地址，实际连到本机的测试服务器（只为测「不跟随跳转、不回显」）
        monkeypatch.setattr(model_creds, "resolve_public", lambda host, p: ["127.0.0.1"])
        cred = model_creds.build_key_cred("custom", "m", "sk-test-0000-1111", f"http://relay.example.com:{port}/v1")
        with pytest.raises(model_creds.CredError) as ei:
            model_creds.test_key(cred)
        msg = str(ei.value)
        assert "302" in msg and "跳转" in msg and "SECRET-INTERNAL-BANNER" not in msg
        _Handler.status = 500
        with pytest.raises(model_creds.CredError) as ei:
            model_creds.test_key(cred)
        assert "500" in str(ei.value) and "SECRET" not in str(ei.value)
    finally:
        _Handler.status = 302
        srv.shutdown()


def test_one_key_test_per_user_at_a_time(admin_client: Client, monkeypatch):
    m = member(admin_client)
    entered, release = threading.Event(), threading.Event()

    def slow(cred):
        entered.set()
        release.wait(10)
        return "测试通过"

    monkeypatch.setattr(model_creds, "test_key", slow)
    data = {"preset": "deepseek", "model_id": "", "api_key": "sk-member-secret-4321"}
    m.csrf()
    first = {}
    t = threading.Thread(target=lambda: first.setdefault("r", m.post("/me/model/key", data)))
    t.start()
    assert entered.wait(10)
    r = m.post("/me/model/key", data)
    assert r.status_code == 429 and "还没结束" in r.text
    release.set()
    t.join(10)
    assert first["r"].status_code == 303
    assert m.post("/me/model/key", data).status_code == 303          # 结束后可以再测


# ============================================================ 4/5. 批注
def _task_pdf(c: Client, **params) -> int:
    tid = int(c.new_task(**params).headers["location"].rsplit("/", 1)[1])
    c.worker.run_once()
    return next(a for a in c.db.list_artifacts(tid) if a["kind"] == "pdf")["id"]


def test_annotation_rects_validated(admin_client: Client):
    c = admin_client
    api = f"/api/artifacts/{_task_pdf(c)}/annotations"
    bad = ["[[NaN, 0.1, 0.1, 0.1]]", "[[Infinity, 0.1, 0.1, 0.1]]", "[[0.1, -Infinity, 0.1, 0.1]]",
           "[[1.5, 0.1, 0.1, 0.1]]", "[[0.1, 0.1, 0, 0.1]]", "[[0.1, 0.1, 0.1, -0.2]]", "[[0.1, 0.1, 0.1]]",
           '[["0.1", 0.1, 0.1, 0.1]]', "[[true, 0.1, 0.1, 0.1]]", "{}", "[[1e999, 0, 0.1, 0.1]]"]
    for rects in bad:
        r = c.post(api, {"page": "1", "quote": "x", "comment": "y", "rects": rects})
        assert r.status_code == 400, rects
    r = c.post(api, {"page": "1", "quote": "x", "comment": "y", "rects": "[[0, 0, 1, 1], [0.123456789, 0.5, 0.2, 0.03]]"})
    assert r.status_code == 200 and r.json()["annotation"]["rects"][1][0] == 0.12346


def test_annotation_list_tolerates_bad_rows(admin_client: Client):
    c = admin_client
    aid = _task_pdf(c)
    uid = c.db.get_user_by_name("admin")["id"]
    good = c.db.add_annotation(artifact_id=aid, user_id=uid, page=1, quote="q", comment="ok", rects=[[0.1, 0.1, 0.1, 0.1]])
    with sqlite3.connect(c.db.path) as con:                          # 旧版本写进去的坏数据
        for raw in ("[[NaN, 0, 0.1, 0.1]]", "[[Infinity, 0, 0.1, 0.1]]", "not json"):
            con.execute("INSERT INTO annotations(artifact_id,user_id,page,quote,comment,rects_json,status,created_at)"
                        " VALUES(?,?,2,'q','bad',?,'open','2026-12-01T00:00:00+08:00')", (aid, uid, raw))
    r = c.get(f"/api/artifacts/{aid}/annotations")
    assert r.status_code == 200
    anns = r.json()["annotations"]
    assert len(anns) == 4 and [a["rects"] for a in anns if a["id"] == good] == [[[0.1, 0.1, 0.1, 0.1]]]
    assert all(a["rects"] == [] for a in anns if a["id"] != good)
    assert valid_rects([[float("nan"), 0, 0.1, 0.1]]) is None


def test_annotation_resolve_permissions(admin_client: Client):
    c = admin_client
    m = member(c)
    m2 = member(c, "student2", "student-pass-2")
    c.post("/admin/chapters", {"plan": "1 | 基础 | 第一章 | teacher\n2 | 基础 | 第二章 | student2"})
    api = f"/api/artifacts/{_task_pdf(c, chapter=1)}/annotations"     # 管理员给第 1 章跑的任务
    ann = c.post(api, {"page": "1", "quote": "x", "comment": "管理员写的", "rects": "[]"}).json()["annotation"]
    lst = {u: cl.get(api).json()["annotations"][0]["can_resolve"] for u, cl in (("t", m), ("s", m2))}
    assert lst == {"t": True, "s": False}
    assert m2.post(f"/api/annotations/{ann['id']}/resolve").status_code == 403    # 别的章的负责人
    assert m.post(f"/api/annotations/{ann['id']}/resolve").json()["status"] == "resolved"  # 第 1 章负责人
    assert m.post(f"/api/annotations/{ann['id']}/resolve").json()["status"] == "open"
    # 已转任务的不能改回去
    c.db.update_annotation(ann["id"], status="used")
    assert c.post(f"/api/annotations/{ann['id']}/resolve").status_code == 409
    assert c.db.get_annotation(ann["id"])["status"] == "used"


def test_annotation_ids_only_own_or_own_chapter(admin_client: Client):
    c = admin_client
    m = member(c)
    m2 = member(c, "student2", "student-pass-2")
    api = f"/api/artifacts/{_task_pdf(c)}/annotations"               # 管理员的任务（没有章号）
    mine = m.post(api, {"page": "1", "quote": "a", "comment": "我的", "rects": "[]"}).json()["annotation"]["id"]
    theirs = m2.post(api, {"page": "2", "quote": "b", "comment": "别人的", "rects": "[]"}).json()["annotation"]["id"]
    form = m.get(f"/tasks/new?ann={mine},{theirs}").text
    assert "我的" in form and "别人的" not in form
    r = m.new_task(title="按批注修改", request="见批注", annotation_ids=f"{mine},{theirs}")
    assert r.status_code == 303
    assert c.db.get_annotation(mine)["status"] == "used"
    assert c.db.get_annotation(theirs)["status"] == "open"           # 别人的没被挂走


# ============================================================ 6. 合并竞态
def test_merge_holds_merging_state_and_blocks_cancel(admin_client: Client):
    c = admin_client
    m = member(c)
    tid = run_task_to_review(m, chapter=1)
    repo = c.app.state.repo
    real_merge = repo.merge
    seen = {}

    def merge_and_race(branch, msg):
        seen["status"] = c.db.get_status(tid)
        seen["cancel"] = m.post(f"/tasks/{tid}/cancel")              # 合并途中提交人点取消
        seen["reject"] = m.post(f"/tasks/{tid}/reject", {"feedback": "再改改"})
        seen["page"] = m.get(f"/tasks/{tid}").text
        return real_merge(branch, msg)

    repo.merge = merge_and_race
    assert c.post(f"/tasks/{tid}/approve").status_code == 303
    assert seen["status"] == "merging" and "合并中" in seen["page"]
    from urllib.parse import unquote
    assert "不能取消" in unquote(seen["cancel"].headers["set-cookie"])
    assert "只有待审核或失败的任务" in unquote(seen["reject"].headers["set-cookie"])
    assert c.db.get_task(tid)["status"] == "merged"
    assert not c.db.child_tasks(tid)


def test_merge_failure_rolls_back(admin_client: Client):
    c = admin_client
    tid = run_task_to_review(c)

    def fail(branch, msg):
        raise RepoError("合并冲突")

    c.app.state.repo.merge = fail
    c.post(f"/tasks/{tid}/approve")
    assert c.db.get_task(tid)["status"] == "awaiting_review"


def test_stuck_merging_recovered_on_startup(settings):
    app1 = create_app(settings)
    with TestClient(app1):
        db = app1.state.db
        uid = db.create_user("x", auth.hash_password("x-pass-1234"), "admin")
        tid = db.create_task(user_id=uid, kind="maintain", title="t", request="r")
        db.update_task(tid, status="merging", branch="booksmith/t")
    app2 = create_app(settings)
    with TestClient(app2):
        assert app2.state.db.get_status(tid) == "awaiting_review"
    assert main.STATUS_LABELS["merging"] == "合并中"
    js = (Path(main.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    assert 'merging: "合并中"' in js


# ============================================================ 7. 会 500 的地方
def test_non_ascii_cookie_and_csrf_do_not_500(admin_client: Client):
    c = admin_client
    raw = fresh(c.app)
    r = raw.tc.get(BASE + "/tasks", headers={"cookie": "bs_session=中文.签名".encode("utf-8")},
                   follow_redirects=False)
    assert r.status_code == 303
    r = c.tc.post(BASE + "/tasks/new", data={"csrf": "中文", "kind": "maintain", "title": "t", "request": "r"},
                  follow_redirects=False)
    assert r.status_code == 403
    assert auth.csrf_ok("é", "é") and not auth.csrf_ok("é", "e")
    assert c.app.state.signer.unsign("abc.é") is None


def test_non_ascii_setup_token(client: Client):
    r = client.post("/setup", {"token": "中文令牌", "username": "admin", "password": ADMIN_PW, "password2": ADMIN_PW})
    assert r.status_code == 400


def test_concurrent_register_same_name(admin_client: Client, monkeypatch):
    c = admin_client
    member(c)                                                        # teacher 已存在
    code = c.make_invite()
    monkeypatch.setattr(c.db, "get_user_by_name", lambda name: None)  # 模拟两人同时通过「名字没被占」的检查
    r = fresh(c.app).post("/register", {"code": code, "username": "teacher",
                                        "password": "x-pass-12345", "password2": "x-pass-12345"})
    assert r.status_code == 400 and "已被占用" in r.text
    assert c.db.get_invite(code)["used_by"] is None                  # 邀请码没被白白用掉
    with pytest.raises(UsernameTaken):
        c.db.create_user("TEACHER", "h", "member")


def test_quota_rechecked_right_before_create(admin_client: Client, monkeypatch):
    c = admin_client
    m = member(c)
    uid = c.db.get_user_by_name("teacher")["id"]
    c.post(f"/admin/users/{uid}", {"role": "member", "daily_quota": "1"})
    real = c.db.tasks_created_today
    calls = {"n": 0}

    def racy(user_id):
        calls["n"] += 1
        if calls["n"] == 1:                                          # 第一次数的时候还是 0 个
            c.db.create_task(user_id=uid, kind="maintain", title="并发进来的", request="r")
            return 0
        return real(user_id)

    monkeypatch.setattr(c.db, "tasks_created_today", racy)
    r = m.new_task()
    assert r.status_code == 429 and "额度已用完" in r.text
    assert len(c.db.list_tasks(user_id=uid)) == 1


# ============================================================ 8. SSE
def test_sse_limit_and_counter_release(admin_client: Client, monkeypatch):
    c = admin_client
    tid = run_task_to_review(c)                                      # 已结束的任务：流会自己结束
    monkeypatch.setattr(main, "SSE_MAX_PER_USER", 1)
    for _ in range(3):                                               # 每条结束后计数要减回去
        r = c.get(f"/api/tasks/{tid}/events")
        assert r.status_code == 200 and "event: done" in r.text
    monkeypatch.setattr(main, "SSE_MAX_PER_USER", 0)
    assert c.get(f"/api/tasks/{tid}/events").status_code == 429


def test_sse_max_duration_sends_reconnect(admin_client: Client, monkeypatch):
    c = admin_client
    tid = int(c.new_task().headers["location"].rsplit("/", 1)[1])   # 排队中：流本来不会结束
    monkeypatch.setattr(main, "SSE_MAX_SECONDS", -1)
    r = c.get(f"/api/tasks/{tid}/events")
    assert r.status_code == 200 and "event: reconnect" in r.text
    js = (Path(main.__file__).parent / "static" / "app.js").read_text(encoding="utf-8")
    assert 'addEventListener("reconnect"' in js


# ============================================================ 9. 章节检查
def test_chapter_check_uses_request_text(admin_client: Client):
    c = admin_client
    m = member(c)
    c.post("/admin/chapters", {"plan": "1 | 基础 | 第一章 | teacher\n3 | 基础 | 第三章 |"})
    r = m.new_task(title="改一下表格", request="请把第 3 章的表 3-1 换成新数据")
    assert r.status_code == 403 and "第 3 章" in r.text
    assert m.new_task(title="改一下表格", request="请把第 1 章的表 1-1 换成新数据").status_code == 303


# ============================================================ 10. 部署文档
def test_deploy_dir_has_no_real_addresses():
    deploy = Path(main.__file__).resolve().parents[1] / "deploy"
    ip = re.compile(r"\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b")
    for f in deploy.iterdir():
        if not f.is_file():
            continue
        text = f.read_text(encoding="utf-8", errors="replace")
        for mt in ip.finditer(text):
            a = tuple(int(x) for x in mt.groups())
            assert a[0] in (0, 127) or a[:2] in ((192, 0), (198, 51), (203, 0)), f"{f.name}: {mt.group(0)}"
        assert "/home/" not in text, f.name                          # 不暴露真实用户名
        # 不暴露别的私钥文件名（booksmith_book_deploy 是书稿同步用的部署密钥，config 是 ssh 配置文件）
        assert not re.search(r"\.ssh/(?!booksmith_tunnel\b|booksmith_book_deploy\b|authorized_keys\b|config\b)\w",
                             text), f.name
        for host in re.findall(r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|cn|me|net|org|io|top)\b", text):
            assert (host.endswith("example.com") or host == "letsencrypt.org"
                    or host in ("github.com", "ssh.github.com")), f"{f.name}: {host}"
    compose =(deploy / "compose.yaml").read_text(encoding="utf-8")
    assert "FORWARDED_ALLOW_IPS" in compose and "X-Forwarded-For" in compose
