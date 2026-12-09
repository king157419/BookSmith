"""每人自己的模型：自带 API Key，或用自己的 GitHub Copilot / ChatGPT 会员账号登录。

存储：DATA_DIR/credentials/<用户id>.json（0600），不进数据库、不进日志、页面只显示末四位。
服务器管理员技术上能读到这些文件——这一点在「我的模型」页面上明说。

三种方式（cred["mode"]）：
- "key"：服务商预设 + 模型 ID + API Key。除 DeepSeek 外都按「兼容 OpenAI 的接口」接入 OpenCode。
- "copilot"：GitHub 设备码登录（OpenCode v1.19.3 plugin/github-copilot/copilot.ts 同款参数），
  得到的 GitHub token 直接用，不过期、不刷新。auth.json 条目：{"type":"oauth","refresh":t,"access":t,"expires":0}
- "chatgpt"：ChatGPT Plus/Pro 设备码登录（plugin/openai/codex.ts 的 headless 方式）。
  refresh token 会轮换：每次运行后要把 OpenCode 写回的 auth.json 存回来（见 OpenCodeRunner）。

设备码流程不开后台线程：网页每隔几秒调一次 poll，服务器只向对方发一次请求。
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import os
import secrets
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ---------------------------------------------------------------- 服务商预设（自带 Key）
# (id, 显示名, 接口地址, 默认模型, 获取 Key 的地方)
KEY_PRESETS = [
    ("deepseek", "DeepSeek", "https://api.deepseek.com", "deepseek-flash", "platform.deepseek.com"),
    ("kimi", "Kimi（月之暗面）", "https://api.moonshot.cn/v1", "kimi-k2-turbo-preview", "platform.moonshot.cn"),
    ("qwen", "通义千问（阿里云百炼）", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", "bailian.console.aliyun.com"),
    ("zhipu", "智谱 GLM", "https://open.bigmodel.cn/api/paas/v4", "glm-4.6", "open.bigmodel.cn"),
    ("siliconflow", "硅基流动", "https://api.siliconflow.cn/v1", "deepseek-ai/DeepSeek-V3", "cloud.siliconflow.cn"),
    ("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "openai/gpt-4.1-mini", "openrouter.ai"),
    ("custom", "其他（兼容 OpenAI 接口）", "", "", ""),
]
PRESET_BY_ID = {p[0]: p for p in KEY_PRESETS}

COPILOT_CLIENT_ID = "Ov23li8tweQw6odWQebz"
COPILOT_MODELS = ["gpt-4.1", "gpt-5.4-mini", "gpt-5.4", "claude-sonnet-5.5"]
# 账号实际能用的模型里，默认挑哪个（越靠前越优先）
COPILOT_PREFERRED = ["claude-sonnet-5.5", "gpt-5.4", "gpt-5.5", "claude-sonnet-4.6", "gpt-5.4-mini", "gpt-4.1"]
COPILOT_API = "https://api.githubcopilot.com"
COPILOT_API_VERSION = "2026-06-01"   # 与 OpenCode v1.19.x plugin/github-copilot/copilot.ts 一致
CHATGPT_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CHATGPT_ISSUER = "https://auth.openai.com"
CHATGPT_MODELS = ["gpt-5.4-mini", "gpt-5.4", "gpt-5.5"]

MODE_LABELS = {"key": "自带 API Key", "copilot": "GitHub Copilot 账号", "chatgpt": "ChatGPT 会员账号"}
UA = "booksmith/1.0"


class CredError(Exception):
    pass


# ---------------------------------------------------------------- 存储
class CredStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()

    def _path(self, user_id: int) -> Path:
        return self.root / f"{int(user_id)}.json"

    def get(self, user_id: int) -> dict | None:
        try:
            d = json.loads(self._path(user_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) and d.get("mode") in MODE_LABELS else None

    def save(self, user_id: int, cred: dict) -> None:
        with self._lock:
            self._write(user_id, cred)

    def _write(self, user_id: int, cred: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.root, 0o700)
        except OSError:
            pass
        p = self._path(user_id)
        # 临时文件名带随机后缀：可能有不止一个 CredStore 实例同时写（各自的锁互不相干）
        tmp = p.with_name(f"{p.name}.{secrets.token_hex(6)}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({**cred, "updated_at": int(time.time())}, fh, ensure_ascii=False)
            os.replace(tmp, p)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass

    @staticmethod
    def same_login(a: dict | None, b: dict | None) -> bool:
        """两份凭据是不是同一种登录方式、同一服务商、同一账号（不比模型和令牌）。"""
        if not a or not b:
            return False
        if a.get("mode") != b.get("mode") or a.get("provider") != b.get("provider"):
            return False
        if (a.get("account") or "") != (b.get("account") or ""):
            return False
        aid, bid = (a.get("auth") or {}).get("accountId"), (b.get("auth") or {}).get("accountId")
        return not (aid and bid and aid != bid)

    def update_if_same(self, user_id: int, ref: dict, fields: dict | None = None, *,
                       auth: dict | None = None, expect_refresh: str | None = None) -> bool:
        """后台任务回存用：重新读当前文件，只有登录方式、服务商、账号都没变才写；文件不在了就放弃。
        fields：要改的顶层字段（如 available）；auth：只更新其中的令牌字段（refresh / access / expires），
        不动模型。expect_refresh 给了时，当前文件里的 refresh 必须还是它（期间用户重新登录过就不覆盖）。
        返回是否写入。"""
        with self._lock:
            cur = self.get(user_id)
            if cur is None or not self.same_login(cur, ref):
                return False
            new = dict(cur)
            new.pop("updated_at", None)
            if auth:
                old_auth = dict(cur.get("auth") or {})
                if expect_refresh is not None and old_auth.get("refresh") != expect_refresh:
                    return False
                for k in ("refresh", "access", "expires"):
                    if k in auth:
                        old_auth[k] = auth[k]
                new["auth"] = old_auth
            for k, v in (fields or {}).items():
                new[k] = v
            self._write(user_id, new)
            return True

    def delete(self, user_id: int) -> None:
        with self._lock:
            try:
                self._path(user_id).unlink()
            except FileNotFoundError:
                pass


def describe(cred: dict | None) -> str:
    """给页面看的一行说明，不含任何密钥内容（Key 只露末四位）。"""
    if not cred:
        return ""
    mode = cred.get("mode")
    model = cred.get("model", "").partition("/")[2] or cred.get("model", "")
    if mode == "key":
        name = PRESET_BY_ID.get(cred.get("preset", ""), (None, cred.get("preset", "")))[1]
        key = cred.get("api_key", "")
        return f"{name} · {model} · Key 末四位 {key[-4:] if len(key) >= 8 else '****'}"
    if mode == "copilot":
        return f"GitHub Copilot（{cred.get('account') or '已登录'}）· {model}"
    if mode == "chatgpt":
        return f"ChatGPT 会员（{cred.get('account') or '已登录'}）· {model}"
    if mode == "free":
        return f"OpenCode 免费模型 · {model}"
    return ""


def free_cred(model: str) -> dict:
    """OpenCode 自带的免费模型（opencode/xxx-free），不需要 Key，也不需要登录。"""
    return {"mode": "free", "provider": "opencode", "model": model}


def secrets_of(cred: dict | None) -> list[str]:
    """日志打码用：这份凭据里所有不能出现在页面上的值。"""
    if not cred:
        return []
    vals = [cred.get("api_key", "")]
    auth = cred.get("auth") or {}
    vals += [auth.get("refresh", ""), auth.get("access", "")]
    return [v for v in vals if isinstance(v, str) and len(v) >= 8]


# ---------------------------------------------------------------- HTTP 小工具
def _http(method: str, url: str, *, json_body: dict | None = None, form: dict | None = None,
          headers: dict | None = None, timeout: int = 20) -> tuple[int, dict | str]:
    h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        h["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        h["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise CredError(f"连不上 {urllib.parse.urlsplit(url).hostname}：{getattr(e, 'reason', e)}") from e
    text = raw.decode("utf-8", errors="replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def copilot_models(token: str) -> list[str] | None:
    """这个 Copilot 账号实际能用的模型 ID（按 OpenCode 插件同样的规则筛：没被策略禁用、能调工具、
    在模型选择器里开着）。OpenCode 运行时只认这些，选了别的会在发请求前就报 "Unexpected server error"。
    查不到（网络问题等）返回 None；账号没开通 Copilot 返回空列表。"""
    try:
        status, body = _http("GET", f"{COPILOT_API}/models", timeout=10, headers={
            "Authorization": "Bearer " + token, "User-Agent": "opencode/1.19.6",
            "X-GitHub-Api-Version": COPILOT_API_VERSION})
    except CredError:
        return None
    if status in (401, 403, 404):
        return []
    if status != 200 or not isinstance(body, dict) or not isinstance(body.get("data"), list):
        return None
    out = []
    for m in body["data"]:
        if not isinstance(m, dict) or not m.get("model_picker_enabled") or not isinstance(m.get("id"), str):
            continue
        if (m.get("policy") or {}).get("state") == "disabled":
            continue
        caps = m.get("capabilities") or {}
        limits, supports = caps.get("limits") or {}, caps.get("supports") or {}
        if not supports.get("tool_calls") or limits.get("max_output_tokens") is None                 or limits.get("max_prompt_tokens") is None:
            continue
        if m["id"] not in out:
            out.append(m["id"])
    return out


def pick_copilot_model(available: list[str], current: str | None = None) -> str | None:
    """current 能用就留着，否则按偏好挑一个；一个都没有返回 None。"""
    if current and current in available:
        return current
    for m in COPILOT_PREFERRED:
        if m in available:
            return m
    return available[0] if available else None


def _err_text(body) -> str:
    if isinstance(body, dict):
        e = body.get("error")
        if isinstance(e, dict):
            return str(e.get("message") or e.get("code") or e)[:200]
        return str(e or body.get("message") or body.get("error_description") or body)[:200]
    return str(body)[:200]


# ---------------------------------------------------------------- 自带 Key
def build_key_cred(preset: str, model_id: str, api_key: str, base_url: str = "") -> dict:
    p = PRESET_BY_ID.get(preset)
    if p is None:
        raise CredError("请选择服务商。")
    model_id = model_id.strip() or p[3]
    base = (base_url.strip() if preset == "custom" else p[2]).rstrip("/")
    api_key = api_key.strip()
    if not model_id:
        raise CredError("请填写模型 ID。")
    if len(model_id) > 120 or any(c.isspace() for c in model_id):
        raise CredError("模型 ID 格式不对（不能有空格）。")
    if not base.startswith(("https://", "http://")):
        raise CredError("请填写完整的接口地址（以 https:// 开头）。")
    if preset == "custom":
        _split_custom_url(base)          # 只查格式；解析域名、查地址在 test_key 里做
    if not (8 <= len(api_key) <= 400) or any(c.isspace() for c in api_key):
        raise CredError("API Key 格式不对。")
    provider = "deepseek" if preset == "deepseek" else "byok"
    return {"mode": "key", "preset": preset, "provider": provider, "base_url": base,
            "model": f"{provider}/{model_id}", "api_key": api_key}


# ---------------------------------------------------------------- 自定义地址：只许连公网
# 公网 http 也允许（有人用 http 的自建中转），但内网、本机、链路本地、保留地址一律拒绝。
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _split_custom_url(url: str) -> tuple[str, str, int, str]:
    """返回 (scheme, host, port, path)。格式不对抛 CredError。"""
    if len(url) > 500 or any(c.isspace() or ord(c) < 32 for c in url):
        raise CredError("接口地址格式不对。")
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError as e:
        raise CredError("接口地址格式不对。") from e
    if u.scheme not in ("http", "https") or not u.hostname:
        raise CredError("请填写完整的接口地址（以 https:// 开头）。")
    if u.username is not None or u.password is not None:
        raise CredError("接口地址里不能带用户名或密码。")
    return u.scheme, u.hostname, port or (443 if u.scheme == "https" else 80), u.path or "/"


def _ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _ip_is_public(ip.ipv4_mapped)
        if ip in _NAT64:
            return _ip_is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None and not _ip_is_public(ip.sixtofour):
            return False
        if ip.teredo is not None:
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_private
                                 or ip.is_reserved or ip.is_unspecified)


def resolve_public(host: str, port: int) -> list[str]:
    """解析域名，所有地址都必须是公网地址（IPv4、IPv6 都查），否则抛 CredError。返回地址列表。"""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError) as e:
        raise CredError(f"解析不了接口地址里的域名 {host}。") from e
    ips = []
    for info in infos:
        addr = info[4][0].split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError as e:
            raise CredError("接口地址解析出了无法识别的地址。") from e
        if not _ip_is_public(ip):
            raise CredError("接口地址指向内网、本机或保留地址，不允许使用。请填服务商的公网地址。")
        if addr not in ips:
            ips.append(addr)
    if not ips:
        raise CredError(f"解析不了接口地址里的域名 {host}。")
    return ips


def ensure_public_base_url(cred: dict | None) -> None:
    """任务运行前再查一次：自带 Key 的自定义接口地址，解析出来必须全是公网地址（保存时查过，但域名之后可能被改指到内网）。
    内置服务商的固定地址不查。不通过抛 CredError（错误信息是给同学看的大白话）。"""
    if not cred or cred.get("mode") != "key":
        return
    base = str(cred.get("base_url") or "").strip().rstrip("/")
    if not base:
        return
    preset = PRESET_BY_ID.get(str(cred.get("preset") or ""))
    if preset is not None and preset[0] != "custom" and base == str(preset[2]).rstrip("/"):
        return
    _scheme, host, port, _path = _split_custom_url(base)
    resolve_public(host, port)


class _PinnedHTTP(http.client.HTTPConnection):
    """连到事先查过的 IP（防止查完地址后域名又被解析到内网），Host 头仍是原域名。"""

    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, port, ip, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _custom_post(url: str, api_key: str, payload: dict, timeout: int = 30) -> int:
    """向成员自填的地址发一次 POST，只返回状态码。不跟随跳转、不读响应内容。"""
    scheme, host, port, path = _split_custom_url(url)
    query = urllib.parse.urlsplit(url).query
    ip = resolve_public(host, port)[0]
    cls = _PinnedHTTPS if scheme == "https" else _PinnedHTTP
    conn = cls(host, port, ip, timeout)
    body = json.dumps(payload).encode()
    try:
        conn.request("POST", path + (f"?{query}" if query else ""), body=body, headers={
            "User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json",
            "Authorization": "Bearer " + api_key})
        return conn.getresponse().status
    except ssl.SSLError as e:
        raise CredError(f"和 {host} 建立 HTTPS 连接失败（证书或协议不对）。") from e
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise CredError(f"连不上 {host}（{type(e).__name__}）。") from e
    finally:
        conn.close()


def test_key(cred: dict) -> str:
    """发一个极小的请求，确认 Key 和模型 ID 能用。成功返回说明，失败抛 CredError。"""
    model_id = cred["model"].partition("/")[2]
    payload = {"model": model_id, "max_tokens": 8, "messages": [{"role": "user", "content": "回复 ok"}]}
    if cred.get("preset") == "custom":
        # 地址是成员自己填的：只许连公网地址、不跟随跳转、不回显对方的响应内容
        status = _custom_post(cred["base_url"] + "/chat/completions", cred["api_key"], payload)
        if status == 200:
            return "测试通过"
        hint = {401: "Key 无效或没有权限", 403: "Key 无效或没有权限", 402: "账户余额不足",
                400: "模型 ID 可能写错了", 404: "模型 ID 或接口地址可能写错了"}.get(status)
        if hint is None and 300 <= status < 400:
            hint = "接口地址发生了跳转，请直接填跳转后的地址（以 /v1 之类结尾）"
        raise CredError(f"接口返回 {status}：{hint or '测试没通过'}。")
    status, body = _http("POST", cred["base_url"] + "/chat/completions", timeout=30,
                         headers={"Authorization": "Bearer " + cred["api_key"]}, json_body=payload)
    if status == 200:
        return "测试通过"
    if status in (401, 403):
        raise CredError(f"Key 无效或没有权限（{status}）：{_err_text(body)}")
    if status == 402:
        raise CredError("账户余额不足，请先充值。")
    if status in (400, 404):
        raise CredError(f"模型 ID 可能写错了（{status}）：{_err_text(body)}")
    raise CredError(f"服务商返回 {status}：{_err_text(body)}")


# ---------------------------------------------------------------- 设备码登录
def _jwt_claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def device_start(kind: str) -> dict:
    """返回 {"kind","user_code","verify_url","interval","expires_at", 以及内部字段}。"""
    if kind == "copilot":
        status, body = _http("POST", "https://github.com/login/device/code",
                             json_body={"client_id": COPILOT_CLIENT_ID, "scope": "read:user"})
        if status != 200 or not isinstance(body, dict) or "device_code" not in body:
            raise CredError(f"GitHub 没有返回登录码：{_err_text(body)}")
        return {"kind": kind, "user_code": body["user_code"],
                "verify_url": body.get("verification_uri") or "https://github.com/login/device",
                "device_code": body["device_code"], "interval": int(body.get("interval") or 5) + 3,
                "expires_at": time.time() + int(body.get("expires_in") or 900)}
    if kind == "chatgpt":
        status, body = _http("POST", f"{CHATGPT_ISSUER}/api/accounts/deviceauth/usercode",
                             json_body={"client_id": CHATGPT_CLIENT_ID})
        if status != 200 or not isinstance(body, dict) or "device_auth_id" not in body:
            raise CredError(f"OpenAI 没有返回登录码（{status}）：{_err_text(body)}")
        return {"kind": kind, "user_code": body.get("user_code") or body.get("usercode"),
                "verify_url": f"{CHATGPT_ISSUER}/codex/device", "device_auth_id": body["device_auth_id"],
                "interval": int(body.get("interval") or 5) + 3, "expires_at": time.time() + 900}
    raise CredError("不支持的登录方式。")


def device_poll(flow: dict) -> dict | None:
    """查一次。还在等用户输入码 → None；成功 → 凭据 dict（不含 model）；失败 → 抛 CredError。"""
    if time.time() > flow["expires_at"]:
        raise CredError("登录码已过期，请重新开始。")
    if flow["kind"] == "copilot":
        status, body = _http("POST", "https://github.com/login/oauth/access_token",
                             json_body={"client_id": COPILOT_CLIENT_ID, "device_code": flow["device_code"],
                                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if isinstance(body, dict) and body.get("access_token"):
            tok = body["access_token"]
            account = ""
            st, me = _http("GET", "https://api.github.com/user", headers={"Authorization": "Bearer " + tok})
            if st == 200 and isinstance(me, dict):
                account = str(me.get("login") or "")
            return {"mode": "copilot", "provider": "github-copilot", "account": account,
                    "auth": {"type": "oauth", "refresh": tok, "access": tok, "expires": 0}}
        err = body.get("error") if isinstance(body, dict) else None
        if err == "authorization_pending":
            return None
        if err == "slow_down":
            flow["interval"] = int(body.get("interval") or flow["interval"] + 5) + 3
            return None
        if err == "access_denied":
            raise CredError("你在 GitHub 上拒绝了授权。")
        raise CredError(f"GitHub 登录失败：{_err_text(body)}")

    if flow["kind"] == "chatgpt":
        status, body = _http("POST", f"{CHATGPT_ISSUER}/api/accounts/deviceauth/token",
                             json_body={"device_auth_id": flow["device_auth_id"], "user_code": flow["user_code"]})
        if status in (403, 404):
            return None
        if status != 200 or not isinstance(body, dict) or "authorization_code" not in body:
            raise CredError(f"OpenAI 登录失败（{status}）：{_err_text(body)}")
        st, tok = _http("POST", f"{CHATGPT_ISSUER}/oauth/token", form={
            "grant_type": "authorization_code", "code": body["authorization_code"],
            "redirect_uri": f"{CHATGPT_ISSUER}/deviceauth/callback", "client_id": CHATGPT_CLIENT_ID,
            "code_verifier": body.get("code_verifier", "")})
        if st != 200 or not isinstance(tok, dict) or not tok.get("refresh_token"):
            raise CredError(f"OpenAI 换取令牌失败（{st}）：{_err_text(tok)}")
        claims = {}
        for t in (tok.get("id_token"), tok.get("access_token")):
            claims = _jwt_claims(t or "")
            if claims:
                break
        auth_claims = claims.get("https://api.openai.com/auth") or {}
        account_id = claims.get("chatgpt_account_id") or auth_claims.get("chatgpt_account_id")
        if not account_id:
            orgs = claims.get("organizations") or []
            account_id = orgs[0].get("id") if orgs and isinstance(orgs[0], dict) else None
        auth = {"type": "oauth", "refresh": tok["refresh_token"], "access": tok.get("access_token", ""),
                "expires": int(time.time() * 1000) + int(tok.get("expires_in") or 3600) * 1000}
        if account_id:
            auth["accountId"] = account_id
        return {"mode": "chatgpt", "provider": "openai", "account": str(claims.get("email") or ""), "auth": auth}
    raise CredError("不支持的登录方式。")


class DeviceFlows:
    """进行中的设备码登录，按用户 id 存在内存里（uvicorn 只有 1 个进程）。"""

    def __init__(self):
        self._flows: dict[int, dict] = {}
        self._lock = threading.Lock()

    def start(self, user_id: int, kind: str) -> dict:
        flow = device_start(kind)
        flow["next_poll"] = time.time() + flow["interval"]
        with self._lock:
            self._flows[user_id] = flow
        return flow

    def get(self, user_id: int) -> dict | None:
        with self._lock:
            return self._flows.get(user_id)

    def poll(self, user_id: int) -> tuple[str, dict | None, str]:
        """返回 (状态, 凭据, 说明)。状态：none / pending / done / error。"""
        with self._lock:
            flow = self._flows.get(user_id)
        if flow is None:
            return "none", None, "没有进行中的登录。"
        if time.time() < flow["next_poll"]:
            return "pending", None, "等你在对方网站输入登录码……"
        try:
            cred = device_poll(flow)
        except CredError as e:
            self.cancel(user_id)
            return "error", None, str(e)
        flow["next_poll"] = time.time() + flow["interval"]
        if cred is None:
            return "pending", None, "等你在对方网站输入登录码……"
        self.cancel(user_id)
        return "done", cred, "登录成功"

    def cancel(self, user_id: int) -> None:
        with self._lock:
            self._flows.pop(user_id, None)
