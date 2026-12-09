"""账号、密码哈希、签名会话 cookie、CSRF、登录限速、setup token、邀请码。

会话：cookie `bs_session` = base64url(JSON{uid, iat, sv, sid}) + "." + HMAC-SHA256 签名，
HttpOnly + SameSite=Lax，path 为 BASE_PATH，有效期 14 天。
撤销：sv 要和 users.session_ver 一致（改密码、管理员重设密码时 +1，所有设备失效）；
sid 是这次登录的随机号，退出时记进 revoked_sessions，只让这一台设备失效。
旧版凭证没有 sv/sid：sv 按 0 算（老用户 session_ver 也是 0，所以不会被踢下线）。

CSRF：双提交 cookie。每个浏览器有一个随机的 `bs_csrf` cookie（HttpOnly），
页面把同一个值放进表单隐藏字段 `csrf`（或请求头 X-CSRF-Token），
所有改状态的 POST 都要求两者一致（hmac.compare_digest）。登录成功时轮换。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import deque

SESSION_COOKIE = "bs_session"
CSRF_COOKIE = "bs_csrf"
FLASH_COOKIE = "bs_flash"
SESSION_MAX_AGE = 14 * 24 * 3600

USERNAME_RE = re.compile(r"^[\w.\-]{2,32}$", re.UNICODE)
MIN_PASSWORD = 8


# ---------------- 密码 ----------------
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R,
                        p=_SCRYPT_P, maxmem=64 * 1024 * 1024, dklen=32)
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(dk).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt_b64, dk_b64 = stored.split("$")
        if algo != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
                            maxmem=64 * 1024 * 1024, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


# scrypt 每次约 16MB 内存、几十毫秒 CPU：放进线程跑（不卡事件循环），同时最多跑 4 个（树莓派内存有限）
_SCRYPT_SLOTS = threading.BoundedSemaphore(4)


def _guarded(fn, *args):
    with _SCRYPT_SLOTS:
        return fn(*args)


async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(_guarded, hash_password, password)


async def verify_password_async(password: str, stored: str) -> bool:
    return await asyncio.to_thread(_guarded, verify_password, password, stored)


def new_temp_password() -> str:
    """管理员给成员重设密码时生成的临时密码：12 位，去掉易混字符。"""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(12))


def str_equal(a: str | None, b: str | None) -> bool:
    """常数时间比较两个字符串。hmac.compare_digest(str, str) 遇到非 ASCII 字符会抛异常，先转成字节。"""
    if a is None or b is None:
        return False
    return hmac.compare_digest(a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass"))


# 用户不存在时也做一次哈希，避免靠响应时间枚举用户名
_DUMMY_HASH = hash_password("booksmith-dummy-password")


def validate_new_account(username: str, password: str, password2: str) -> str | None:
    if not USERNAME_RE.match(username or ""):
        return "用户名需 2–32 个字符，只能包含字母、数字、汉字、下划线、点或短横线。"
    if len(password or "") < MIN_PASSWORD:
        return f"密码至少 {MIN_PASSWORD} 位。"
    if password != password2:
        return "两次输入的密码不一致。"
    return None


# ---------------- 签名 ----------------
def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Signer:
    def __init__(self, secret: str):
        self.key = hashlib.sha256(("booksmith-session:" + secret).encode()).digest()

    def sign(self, payload: dict) -> str:
        body = _b64e(json.dumps(payload, separators=(",", ":")).encode())
        sig = _b64e(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def unsign(self, token: str | None, max_age: int = SESSION_MAX_AGE) -> dict | None:
        if not token or "." not in token:
            return None
        body, sig = token.rsplit(".", 1)
        try:
            expected = _b64e(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        except UnicodeEncodeError:
            return None
        if not str_equal(sig, expected):
            return None
        try:
            payload = json.loads(_b64d(body))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        try:
            if time.time() - float(payload.get("iat", 0)) > max_age:
                return None
        except (TypeError, ValueError):
            return None
        return payload


def new_session_token(signer: Signer, user_id: int, session_ver: int = 0) -> str:
    return signer.sign({"uid": user_id, "iat": int(time.time()), "sv": int(session_ver),
                        "sid": secrets.token_urlsafe(12)})


# 「这台设备以前登录成功过这个账号」的记号（见 main.login_submit）：只用来在有人对这个用户名
# 大量乱试时放行真用户，不能当登录凭证用。
KNOWN_DEVICE_COOKIE = "bs_known"
KNOWN_DEVICE_MAX_AGE = 180 * 24 * 3600


def new_known_device_token(signer: Signer, user_id: int) -> str:
    return signer.sign({"kd": user_id, "iat": int(time.time())})


def is_known_device(signer: Signer, token: str | None, user_id: int) -> bool:
    payload = signer.unsign(token, max_age=KNOWN_DEVICE_MAX_AGE)
    return bool(payload) and payload.get("kd") == user_id


def new_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def csrf_ok(cookie_value: str | None, submitted: str | None) -> bool:
    if not cookie_value or not submitted:
        return False
    return str_equal(cookie_value, submitted)


# ---------------- 登录限速 ----------------
class LoginLimiter:
    """按 key 记最近 window 秒内的失败时间。

    - retry_after(*keys, limit=)：任一 key 失败数到 limit 就返回要等的秒数（硬锁）。
    - delay(key)：按失败数给出递增的等待秒数（软限速，有上限），不锁死。
    - 只读查询不建条目；总条目数有上限，定期清掉过期的，超出上限时先丢最久没动的。
    """

    def __init__(self, max_failures: int = 5, window: int = 600, max_keys: int = 20000):
        self.max_failures = max_failures
        self.window = window
        self.max_keys = max_keys
        self._fails: dict[str, deque] = {}
        self._lock = threading.Lock()
        self._last_sweep = time.time()

    def _count(self, key: str, now: float) -> deque | None:
        q = self._fails.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self._fails[key]
            return None
        return q

    def _sweep(self, now: float) -> None:
        for k in list(self._fails):
            self._count(k, now)
        if len(self._fails) > self.max_keys:
            # 还是太多：按最后一次失败时间，丢掉最旧的
            for k, _ in sorted(self._fails.items(), key=lambda kv: kv[1][-1])[:len(self._fails) - self.max_keys]:
                del self._fails[k]
        self._last_sweep = now

    def failures(self, key: str) -> int:
        with self._lock:
            q = self._count(key, time.time())
            return len(q) if q else 0

    def retry_after(self, *keys: str, limit: int | None = None) -> int:
        limit = limit or self.max_failures
        now = time.time()
        wait = 0
        with self._lock:
            for k in keys:
                q = self._count(k, now)
                if q and len(q) >= limit:
                    wait = max(wait, int(self.window - (now - q[-limit])) + 1)
        return wait

    def delay(self, key: str, start: int = 5, cap: float = 8.0) -> float:
        """失败满 start 次后：1、2、4、8……秒，最多 cap 秒。"""
        n = self.failures(key)
        return 0.0 if n < start else float(min(2 ** (n - start), cap))

    def fail(self, *keys: str) -> None:
        now = time.time()
        with self._lock:
            if now - self._last_sweep > self.window or len(self._fails) >= self.max_keys:
                self._sweep(now)
            for k in keys:
                q = self._count(k, now)
                if q is None:
                    q = self._fails[k] = deque(maxlen=1000)
                q.append(now)

    def reset(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fails.pop(k, None)


# ---------------- setup token / 邀请码 ----------------
def new_setup_token() -> str:
    return secrets.token_urlsafe(18)


def new_invite_code() -> str:
    # 去掉易混字符，方便老师手抄
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    return f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
