"""BookSmith 网页入口（FastAPI）。

BASE_PATH 方案：路由本身不带前缀（/tasks、/static/...），由最外层的 PrefixMiddleware
在路由之前把请求路径里的 BASE_PATH 前缀剥掉（有就剥，没有就原样），所以
"带前缀"（直连 :8100/booksmith/...，或 nginx proxy_pass 不带末尾斜杠）和
"已被剥掉前缀"（nginx `proxy_pass http://127.0.0.1:8100/;`）两种请求都能处理。
页面里生成的所有链接、重定向、静态资源 URL、cookie path 一律带 BASE_PATH 前缀。
"""
from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import secrets
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote, unquote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData, UploadFile

from . import auth, chapters, model_creds, pipelines
from .bookrepo import BookRepo, RepoError
from .config import Settings, load_dotenv
from .db import ACTIVE_STATUSES, DB, FINAL_STATUSES, KINDS, TZ, UsernameTaken, parse_ts, valid_rects
from .render import clean_summary, parse_diff, render_markdown
from .worker import Worker

log = logging.getLogger("booksmith")

APP_DIR = Path(__file__).resolve().parent

STATUS_LABELS = {
    "queued": "排队中", "running": "进行中", "awaiting_outline": "待确认大纲",
    "awaiting_review": "待审核", "merging": "合并中", "merged": "已合并", "rejected": "已打回",
    "failed": "失败", "cancelled": "已取消",
}
KIND_LABELS = {"maintain": "维护", "exercises": "习题", "slides": "课件", "newchapter": "出新"}
KIND_HINTS = {
    "maintain": "按需求修改已有内容：更新数据、修错、统一术语、按老师批注改。",
    "exercises": "根据章节出题，产出学生版（无答案）和教师版（含答案与解析）PDF。",
    "slides": "根据章节做一讲课件（PPTX + PDF 预览），可上传参考模板。",
    "newchapter": "检索资料写新的一节或一章：先出大纲给你确认，确认后再写正文。",
}
# 课件风格：(值, 显示名)。值与 app/pipelines/real/slides.py 的 STYLES 一致
SLIDE_STYLES = [("pptmaster-template", "默认模板（套用服务器上的课件模板）"),
                ("pptmaster-default", "简洁（PPT Master 默认风格）"),
                ("beamer", "学术（Beamer，PDF 为主）")]
SLIDE_STYLE_VALUES = [v for v, _ in SLIDE_STYLES]
ROLE_LABELS = {"admin": "管理员", "member": "成员"}
CANCELLABLE = ("queued", "running", "awaiting_outline", "awaiting_review")
TITLE_MAX = 300
CONTINUABLE = ("awaiting_review", "failed")   # 可以写意见让智能体在同一分支上接着改

SSE_MAX_PER_USER = 6            # 每个用户同时最多开几条进度推送连接
SSE_MAX_SECONDS = 30 * 60       # 每条连接最长多久；到点让浏览器自动重连（顺便重新核对登录状态）

ALLOWED_UPLOAD_EXT = {".pdf", ".pptx", ".potx", ".ppt", ".docx", ".doc", ".png", ".jpg",
                      ".jpeg", ".txt", ".md", ".tex", ".zip"}


# =====================================================================
# BASE_PATH 前缀处理 + 安全响应头（纯 ASGI 中间件，不影响 SSE 流式输出）
# =====================================================================
class PrefixMiddleware:
    SECURITY_HEADERS = [
        (b"x-content-type-options", b"nosniff"),
        (b"x-frame-options", b"SAMEORIGIN"),
        (b"referrer-policy", b"same-origin"),
        (b"content-security-policy",
         b"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
         b"frame-src 'self'; frame-ancestors 'self'; object-src 'none'; base-uri 'self'; "
         b"form-action 'self'"),
    ]

    def __init__(self, app, base_path: str = ""):
        self.app = app
        self.base = base_path

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        base = self.base
        path: str = scope.get("path", "")
        if base and (path == base or path.startswith(base + "/")):
            scope = dict(scope)
            new = path[len(base):] or "/"
            scope["path"] = new
            raw = scope.get("raw_path")
            if isinstance(raw, (bytes, bytearray)) and raw.startswith(base.encode()):
                scope["raw_path"] = bytes(raw[len(base.encode()):]) or b"/"
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                for k, v in self.SECURITY_HEADERS:
                    if k not in present:
                        headers.append((k, v))
                message = dict(message)
                message["headers"] = headers
            await send(message)

        return await self.app(scope, receive, send_wrapper)


class LoginRequired(Exception):
    pass


# =====================================================================
# 应用工厂
# =====================================================================
INVITE_NEEDED = "注册需要管理员发的邀请码；管理员请直接从登录页登录。"


def create_app(settings: Settings | None = None) -> FastAPI:
    if settings is None:
        load_dotenv()
        settings = Settings.from_env()
    BASE = settings.base_path

    db = DB(settings.db_path)
    repo = BookRepo(settings.book_repo_dir, settings.worktrees_dir,
                    settings.book_base_branch, settings.book_git_remote)
    worker = Worker(settings, db, repo)
    creds = worker.creds
    flows = model_creds.DeviceFlows()
    limiter = auth.LoginLimiter()
    key_tests: set[int] = set()            # 正在测试「自带 Key」的用户：同一用户同时只许一个
    sse_conns: dict[int, int] = {}         # 每个用户当前开着的进度推送连接数

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        db.init()
        app.state.signer = auth.Signer(settings.resolve_secret())
        pipelines.load_pipelines(settings.pipelines)
        interrupted = db.fail_interrupted()
        if interrupted:
            log.warning("上次中断的任务已标记失败：%s", interrupted)
        # 合并到一半服务重启：退回待审核，管理员重新点一次「通过」即可（分支已合并过的话 git 会直接成功）
        for t in db.list_tasks(status="merging", limit=1000):
            if db.update_task(t["id"], expect_status="merging", status="awaiting_review"):
                db.add_event(t["id"], "合并", "服务重启时这个任务正在合并，已退回待审核，请重新点「通过」。", "warn")
                log.warning("任务 #%s 停在合并中，已退回待审核", t["id"])
        try:
            repo.check()
        except RepoError as e:
            log.warning("%s（任务会失败，直到配置好 BOOK_REPO_DIR）", e)
        if db.count_users() == 0:
            app.state.setup_token = auth.new_setup_token()
            msg = (f"\n{'=' * 64}\nBookSmith 首次启动：还没有任何账号。\n"
                   f"一次性 setup token：{app.state.setup_token}\n"
                   f"打开 {BASE}/setup 输入它，设置管理员账号密码。\n{'=' * 64}")
            log.warning(msg)
        else:
            app.state.setup_token = None
            log.info("已有管理员，setup 入口已关闭（之后请从 %s/login 登录）。", BASE)
        if settings.start_worker:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="BookSmith", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.settings = settings
    app.state.db = db
    app.state.repo = repo
    app.state.worker = worker
    app.state.limiter = limiter
    app.state.setup_token = None
    app.add_middleware(PrefixMiddleware, base_path=BASE)
    app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")

    templates = Jinja2Templates(directory=APP_DIR / "templates")
    env = templates.env
    env.globals.update(base=BASE, STATUS_LABELS=STATUS_LABELS, KIND_LABELS=KIND_LABELS,
                       KIND_HINTS=KIND_HINTS, ROLE_LABELS=ROLE_LABELS, KINDS=KINDS,
                       SLIDE_STYLES=SLIDE_STYLES, KEY_PRESETS=model_creds.KEY_PRESETS,
                       COPILOT_MODELS=model_creds.COPILOT_MODELS, CHATGPT_MODELS=model_creds.CHATGPT_MODELS,
                       # 静态文件版本号：更新部署后浏览器不会用旧的 app.js / style.css
                       asset_v=str(int(max(f.stat().st_mtime for f in (APP_DIR / "static").glob("*.*")))))
    env.filters["markdown"] = render_markdown
    env.filters["clean_summary"] = clean_summary
    env.filters["ts"] = lambda s: (s or "")[:16].replace("T", " ")
    env.filters["filesize"] = _filesize

    # ------------------------------------------------------------- helpers
    def url(path: str = "/") -> str:
        return BASE + path

    def cookie_path() -> str:
        return BASE or "/"

    def is_https(request: Request) -> bool:
        return (request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "").lower() == "https")

    def set_cookie(resp: Response, request: Request, key: str, value: str, max_age: int | None = None):
        resp.set_cookie(key, value, max_age=max_age, path=cookie_path(), httponly=True,
                        samesite="lax", secure=is_https(request))

    def session_payload(request: Request) -> dict | None:
        return request.app.state.signer.unsign(request.cookies.get(auth.SESSION_COOKIE))

    def user_from_session(request: Request) -> dict | None:
        """按登录凭证查用户（不缓存）：签名、版本号、是否已退出、账号是否停用都要过。"""
        payload = session_payload(request)
        if not payload or not isinstance(payload.get("uid"), int):
            return None
        user = db.get_user(payload["uid"])
        if user is None or user.get("disabled"):
            return None
        if payload.get("sv", 0) != user.get("session_ver", 0):
            return None                      # 改过密码、被重设或停用过：旧凭证作废
        sid = payload.get("sid")
        if isinstance(sid, str) and db.session_revoked(sid):
            return None                      # 这台设备已经退出登录
        return user

    def current_user(request: Request) -> dict | None:
        if hasattr(request.state, "user"):
            return request.state.user
        user = user_from_session(request)
        request.state.user = user
        return user

    def require_user(request: Request) -> dict:
        user = current_user(request)
        if user is None:
            raise LoginRequired()
        return user

    def require_admin(request: Request) -> dict:
        user = require_user(request)
        if user["role"] != "admin":
            raise HTTPException(403, "只有管理员可以进行此操作。")
        return user

    def require_api_user(request: Request) -> dict:
        user = current_user(request)
        if user is None:
            raise HTTPException(401, "请先登录。")
        return user

    def can_view(user: dict, task: dict) -> bool:
        # 内部小团队：登录用户都能查看全部任务（只读），方便同学之间互看、互评
        return True

    def can_edit(user: dict, task: dict) -> bool:
        """取消、确认大纲、打回重做：只有任务提交人和管理员可以。"""
        return user["role"] == "admin" or task["user_id"] == user["id"]

    def model_missing(user_id: int) -> bool:
        """真实流水线下，没配自己的模型、服务器也没设免费模型时，必须先配模型才能提交。
        硬规矩：任何情况下（包括管理员、BOOKSMITH_SHARED_MODEL=all）都不用服务器上的 Key 给任务垫付，和 worker 一致。"""
        if settings.pipelines != "real" or settings.member_default_model:
            return False
        return creds.get(user_id) is None

    def model_options(user_id: int) -> tuple[list[tuple[str, str]], str]:
        """新建任务页的模型下拉框：(值, 显示名) 列表和默认值。像 Claude 一样每个任务可以选模型。"""
        from .pipelines.real.opencode_runner import free_models
        cred = creds.get(user_id)
        opts: list[tuple[str, str]] = []
        default = ""
        if cred:
            mode = cred.get("mode")
            cur = cred.get("model", "").partition("/")[2]
            if mode in ("copilot", "chatgpt"):
                who = "我的 Copilot" if mode == "copilot" else "我的 ChatGPT"
                names = (cred.get("available") or model_creds.COPILOT_MODELS) if mode == "copilot"                     else model_creds.CHATGPT_MODELS
                for m in dict.fromkeys([cur, *names]):
                    if m:
                        opts.append((f"mine:{m}", f"{m}（{who}）"))
                default = f"mine:{cur}"
            else:
                opts.append(("mine", f"{cur or cred.get('model', '')}（我的 Key，花我自己的钱）"))
                default = "mine"
        if settings.member_default_model:
            opts.append(("free", "免费模型 · 自动挑能用的"))
            for m in free_models(settings.member_default_model):
                opts.append((f"free:{m}", f"{m.partition('/')[2] or m}（免费）"))
            default = default or "free"
        return opts, default

    def chapter_ctx(user: dict) -> dict:
        allowed = chapters.allowed_for(db, user)
        if allowed is None:
            return {"my_chapters": None}
        rows = {r["num"]: r for r in db.list_chapters()}
        return {"my_chapters": [rows[n] for n in allowed if n in rows]}

    def touched_chapters(parsed, owner_id: int) -> list[dict]:
        """diff 涉及的章，以及每章的负责人；标出不是提交人负责的章。"""
        nums: set[int] = set()
        for f in parsed.files:
            for path in (f.old, f.new):
                n = chapters.chapter_of_path(path) if path and path != "/dev/null" else None
                if n is not None:
                    nums.add(n)
        if not nums:
            return []
        plan = {r["num"]: r for r in db.list_chapters()}
        owner = db.get_user(owner_id)
        allowed = chapters.allowed_for(db, owner)
        out = []
        for n in sorted(nums):
            r = plan.get(n) or {}
            out.append({"num": n, "title": r.get("title", ""), "username": r.get("username") or "",
                        "foreign": allowed is not None and n not in allowed})
        return out

    PURGED_TEXT = "文件已过期清理（任务结束超过 30 天，PDF 已删除；说明和改动对比还在）。"
    NEED_MODEL = "请先在「我的模型」里填自己的 API Key，或登录 GitHub Copilot / ChatGPT 账号。"

    def load_task(user: dict, task_id: int, edit: bool = False) -> dict:
        task = db.get_task(task_id)
        if task is None or not can_view(user, task):
            raise HTTPException(404, "任务不存在，或你没有权限查看。")
        if edit and not can_edit(user, task):
            raise HTTPException(403, "这是别人的任务，只能查看，不能操作。")
        return task

    def redirect(path: str, flash: str | None = None, request: Request | None = None,
                 level: str = "ok") -> RedirectResponse:
        resp = RedirectResponse(url(path), status_code=303)
        if flash and request is not None:
            set_cookie(resp, request, auth.FLASH_COOKIE, quote(f"{level}|{flash}"), max_age=60)
        return resp

    def render(request: Request, name: str, ctx: dict | None = None, status_code: int = 200) -> HTMLResponse:
        csrf = request.cookies.get(auth.CSRF_COOKIE)
        new_csrf = None
        if not csrf:
            csrf = new_csrf = auth.new_csrf_token()
        flash = None
        raw_flash = request.cookies.get(auth.FLASH_COOKIE)
        if raw_flash:
            level, _, text = unquote(raw_flash).partition("|")
            flash = {"level": level if level in ("ok", "error", "warn") else "ok", "text": text}
        context = {"user": current_user(request), "csrf": csrf, "flash": flash,
                   "path": request.url.path}
        context.update(ctx or {})
        resp = templates.TemplateResponse(request, name, context, status_code=status_code)
        if new_csrf:
            set_cookie(resp, request, auth.CSRF_COOKIE, new_csrf, max_age=30 * 24 * 3600)
        if raw_flash:
            resp.delete_cookie(auth.FLASH_COOKIE, path=cookie_path())
        resp.headers["Cache-Control"] = "no-store"
        return resp

    async def read_form(request: Request, max_bytes: int | None = None) -> FormData:
        limit = max_bytes or 1024 * 1024
        try:
            clen = int(request.headers.get("content-length") or 0)
        except ValueError:
            clen = 0
        if clen > limit + 1024 * 1024:
            raise HTTPException(413, f"上传内容太大（上限 {_filesize(limit)}）。")
        form = await request.form(max_files=20, max_fields=200)
        submitted = form.get("csrf") or request.headers.get("x-csrf-token")
        if not auth.csrf_ok(request.cookies.get(auth.CSRF_COOKIE), submitted):
            raise HTTPException(403, "安全校验（CSRF）失败，请刷新页面后重试。")
        return form

    def client_ip(request: Request) -> str:
        """限速用的来源地址。

        部署是 浏览器 → 入口（Caddy/nginx）→ SSH 隧道 → 容器：入口会把真实来源写进（或追加到）
        X-Forwarded-For 的最后一项，所以取**最后一个**值；最左边的是访客自己能随便填的，不能用。
        没有这个头（直连）时用连接对端。不用 request.client：uvicorn 信任 "*" 时它取的是最左边的值。
        """
        fwd = request.headers.get("x-forwarded-for", "")
        last = fwd.split(",")[-1].strip() if fwd else ""
        if last:
            return last[:64]
        scope_client = request.scope.get("client")
        return scope_client[0] if scope_client else "?"

    def login_response(request: Request, user: dict, next_path: str) -> RedirectResponse:
        resp = RedirectResponse(next_path, status_code=303)
        signer = request.app.state.signer
        set_cookie(resp, request, auth.SESSION_COOKIE,
                   auth.new_session_token(signer, user["id"], user.get("session_ver", 0)),
                   max_age=auth.SESSION_MAX_AGE)
        set_cookie(resp, request, auth.CSRF_COOKIE, auth.new_csrf_token(), max_age=30 * 24 * 3600)
        set_cookie(resp, request, auth.KNOWN_DEVICE_COOKIE, auth.new_known_device_token(signer, user["id"]),
                   max_age=auth.KNOWN_DEVICE_MAX_AGE)
        return resp

    def safe_next(n: str | None) -> str:
        default = url("/tasks")
        if not n or not n.startswith((BASE or "") + "/") or n.startswith("//") or "\\" in n:
            return default
        return n

    # --------------------------------------------------------- error pages
    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        target = BASE + request.url.path
        if request.url.query:
            target += "?" + request.url.query
        return RedirectResponse(url("/login") + "?next=" + quote(target, safe=""), status_code=303)

    @app.exception_handler(HTTPException)
    async def _http_error(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/") or "text/html" not in request.headers.get("accept", "text/html"):
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
        return render(request, "error.html", {"code": exc.status_code, "message": exc.detail},
                      status_code=exc.status_code)

    @app.exception_handler(404)
    async def _not_found(request: Request, exc):
        detail = getattr(exc, "detail", None)
        if not detail or detail == "Not Found":
            detail = "页面不存在。"
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": detail}, status_code=404)
        return render(request, "error.html", {"code": 404, "message": detail}, status_code=404)

    # ------------------------------------------------------------- basics
    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "worker_task": worker.current_task_id}

    @app.get("/help")
    async def help_page(request: Request):
        return render(request, "help.html", {})

    @app.get("/")
    async def index(request: Request):
        if db.count_users() == 0:
            return RedirectResponse(url("/setup"), status_code=303)
        if current_user(request):
            return RedirectResponse(url("/tasks"), status_code=303)
        return RedirectResponse(url("/login"), status_code=303)

    # --------------------------------------------------------------- setup
    @app.get("/setup")
    async def setup_page(request: Request):
        if db.count_users() > 0:
            # 不静默跳转：用户常拿着日志里那行早已作废的 token 来这里，说清楚该去登录
            return render(request, "setup_done.html", {})
        return render(request, "setup.html", {})

    @app.post("/setup")
    async def setup_submit(request: Request):
        form = await read_form(request)
        if db.count_users() > 0 or not request.app.state.setup_token:
            return render(request, "setup_done.html", {}, 409)
        ip = client_ip(request)
        wait = limiter.retry_after("setup:" + ip)
        if wait:
            return render(request, "setup.html", {"error": f"尝试次数过多，请 {wait} 秒后再试。"}, 429)
        token = str(form.get("token", "")).strip()
        username = str(form.get("username", "")).strip()
        password = str(form.get("password", ""))
        password2 = str(form.get("password2", ""))
        if not auth.str_equal(token, request.app.state.setup_token):
            limiter.fail("setup:" + ip)
            return render(request, "setup.html", {"error": "setup token 不正确（看服务启动日志）。",
                                                  "username": username}, 400)
        err = auth.validate_new_account(username, password, password2)
        if err:
            return render(request, "setup.html", {"error": err, "username": username}, 400)
        pw_hash = await auth.hash_password_async(password)
        if db.count_users() > 0 or not request.app.state.setup_token:    # 等哈希的时候别人抢先建好了
            return render(request, "setup_done.html", {}, 409)
        try:
            uid = db.create_user(username, pw_hash, "admin", settings.default_quota)
        except UsernameTaken:
            return render(request, "setup_done.html", {}, 409)
        request.app.state.setup_token = None
        log.warning("管理员账号已创建：%s。setup token 已作废（日志里上面那行旧 token 不能再用），"
                    "之后请从 %s/login 登录。", username, BASE)
        resp = login_response(request, db.get_user(uid), url("/tasks"))
        set_cookie(resp, request, auth.FLASH_COOKIE, quote("ok|管理员账号已创建。下一步：在「管理」里生成邀请码。"), 60)
        return resp

    # --------------------------------------------------------------- login
    @app.get("/login")
    async def login_page(request: Request, next: str | None = None):
        if db.count_users() == 0:
            return RedirectResponse(url("/setup"), status_code=303)
        if current_user(request):
            return RedirectResponse(safe_next(next), status_code=303)
        return render(request, "login.html", {"next": next or ""})

    @app.post("/login")
    async def login_submit(request: Request):
        form = await read_form(request)
        username = str(form.get("username", "")).strip()
        password = str(form.get("password", ""))
        next_path = safe_next(str(form.get("next", "")))
        # 限速分三层（理由见 auth.LoginLimiter 和交接说明）：
        #   1. 用户名+来源地址：5 次硬锁 10 分钟 —— 挡住从一个地址猜一个账号；
        #   2. 来源地址：30 次硬锁 —— 挡住从一个地址换着用户名乱试；
        #   3. 用户名（不分地址）：失败满 5 次后每次多等 1、2、4、8 秒（封顶 8 秒），满 50 次才硬锁，
        #      而且这个硬锁对「以前在这台设备上登录成功过这个账号」的浏览器不生效。
        # 这样别人从别的地址乱试，挡不住真用户从自己的地址/设备用正确密码登录；同时对同一用户名的猜测
        # 仍有成本（换地址也绕不过第 3 层，50 次/10 分钟封顶）。
        ip, name = client_ip(request), username.lower()
        pair_key, ip_key, user_key = f"pair:{name}|{ip}", "ip:" + ip, "user:" + name
        user = db.get_user_by_name(username) if username else None
        known = bool(user) and auth.is_known_device(request.app.state.signer,
                                                     request.cookies.get(auth.KNOWN_DEVICE_COOKIE), user["id"])
        wait = max(limiter.retry_after(pair_key), limiter.retry_after(ip_key, limit=30),
                   0 if known else limiter.retry_after(user_key, limit=50))
        if wait:
            return render(request, "login.html", {"error": f"登录失败次数过多，请 {wait} 秒后再试。",
                                                  "username": username, "next": next_path}, 429)
        if not known:
            pause = limiter.delay(user_key)
            if pause:
                await asyncio.sleep(pause)
        ok = await auth.verify_password_async(password, user["pw_hash"] if user else auth._DUMMY_HASH)
        if not user or not ok:
            limiter.fail(pair_key, ip_key, user_key)
            return render(request, "login.html", {"error": "用户名或密码错误。", "username": username,
                                                  "next": next_path}, 400)
        if user.get("disabled"):
            return render(request, "login.html", {"error": "这个账号已被管理员停用，有问题请联系管理员。",
                                                  "username": username, "next": next_path}, 403)
        limiter.reset(pair_key)
        return login_response(request, user, next_path)

    @app.post("/logout")
    async def logout(request: Request):
        await read_form(request)
        payload = session_payload(request)
        if payload and isinstance(payload.get("uid"), int):
            sid = payload.get("sid")
            if isinstance(sid, str):
                # 只让这台设备的凭证失效
                db.revoke_session(sid[:64], int(payload.get("iat", 0)) + auth.SESSION_MAX_AGE)
            else:
                # 旧版凭证没有 sid，没法单独作废：只能让这个账号所有设备都重新登录（只会发生一次）
                u = db.get_user(payload["uid"])
                if u and payload.get("sv", 0) == u.get("session_ver", 0):
                    db.bump_session_ver(u["id"])
        resp = RedirectResponse(url("/login"), status_code=303)
        resp.delete_cookie(auth.SESSION_COOKIE, path=cookie_path())
        return resp

    # ------------------------------------------------------------ 改密码
    @app.get("/me/password")
    async def password_page(request: Request):
        require_user(request)
        return render(request, "password.html", {})

    @app.post("/me/password")
    async def password_submit(request: Request):
        user = require_user(request)
        form = await read_form(request)
        old = str(form.get("old_password", ""))
        new, new2 = str(form.get("password", "")), str(form.get("password2", ""))
        key = f"pw:{user['id']}"
        wait = limiter.retry_after(key)
        if wait:
            return render(request, "password.html", {"error": f"旧密码输错次数过多，请 {wait} 秒后再试。"}, 429)
        if not await auth.verify_password_async(old, user["pw_hash"]):
            limiter.fail(key)
            return render(request, "password.html", {"error": "旧密码不对。"}, 400)
        err = auth.validate_new_account(user["username"], new, new2)
        if err:
            return render(request, "password.html", {"error": err}, 400)
        if new == old:
            return render(request, "password.html", {"error": "新密码不能和旧密码一样。"}, 400)
        db.set_password(user["id"], await auth.hash_password_async(new))
        limiter.reset(key)
        log.info("%s 修改了自己的密码", user["username"])
        # 其他设备的登录全部失效；这台设备换一张新凭证，继续登录着
        resp = login_response(request, db.get_user(user["id"]), url("/tasks"))
        set_cookie(resp, request, auth.FLASH_COOKIE, quote("ok|密码已修改。其他设备上的登录都已失效，需要用新密码重新登录。"), 60)
        return resp

    # ------------------------------------------------------------ register
    @app.get("/register")
    async def register_page(request: Request, code: str = ""):
        return render(request, "register.html", {"code": code})

    @app.post("/register")
    async def register_submit(request: Request):
        form = await read_form(request)
        code = str(form.get("code", "")).strip().upper()
        username = str(form.get("username", "")).strip()
        password = str(form.get("password", ""))
        password2 = str(form.get("password2", ""))
        ctx = {"code": code, "username": username}
        ip = client_ip(request)
        wait = limiter.retry_after("invite:" + ip)
        if wait:
            return render(request, "register.html", {**ctx, "error": f"尝试次数过多，请 {wait} 秒后再试。"}, 429)
        if not code:
            return render(request, "register.html", {**ctx, "error": INVITE_NEEDED}, 400)
        err = auth.validate_new_account(username, password, password2)
        if err:
            return render(request, "register.html", {**ctx, "error": err}, 400)
        if db.get_user_by_name(username):
            return render(request, "register.html", {**ctx, "error": "这个用户名已被占用。"}, 400)
        try:
            uid = db.register_with_invite(code, username, await auth.hash_password_async(password),
                                          settings.default_quota)
        except UsernameTaken:       # 两个人同时注册同一个名字
            return render(request, "register.html", {**ctx, "error": "这个用户名已被占用。"}, 400)
        if uid is None:
            limiter.fail("invite:" + ip)
            return render(request, "register.html", {**ctx, "error": "邀请码无效、已被使用或已过期。" + INVITE_NEEDED}, 400)
        resp = login_response(request, db.get_user(uid), url("/tasks"))
        set_cookie(resp, request, auth.FLASH_COOKIE, quote("ok|注册成功，欢迎使用 BookSmith。"), 60)
        return resp

    # --------------------------------------------------------------- tasks
    @app.get("/tasks")
    async def task_list(request: Request, status: str = "", scope: str = ""):
        user = require_user(request)
        show_all = scope == "all"
        st = status if status in STATUS_LABELS else ""
        tasks = db.list_tasks(user_id=None if show_all else user["id"], status=st or None)
        used = db.tasks_created_today(user["id"])
        return render(request, "tasks.html", {
            "tasks": tasks, "status": st, "scope": "all" if show_all else "",
            "used_today": used, "quota": user["daily_quota"],
        })

    @app.get("/tasks/new")
    async def new_task_page(request: Request, kind: str = "maintain", ann: str = ""):
        user = require_user(request)
        used = db.tasks_created_today(user["id"])
        form = {"kind": kind if kind in KINDS else "maintain", "count": 10}
        ids = [int(x) for x in ann.split(",") if x.strip().isdigit()][:100]
        anns = [a for a in db.annotations_by_ids(ids) if a["status"] == "open" and can_manage_annotation(user, a)]
        if anns:
            form.update(kind="maintain", title="按批注修改书稿",
                        request=annotations_text(anns, "请按下面这些批注修改书稿（页码是批注时那版全书 PDF 的页码，"
                                                       "以引用的原文为准定位）："),
                        annotation_ids=",".join(str(a["id"]) for a in anns))
        return render(request, "new_task.html", {
            "form": form, "used_today": used, "quota": user["daily_quota"],
            "max_upload": _filesize(settings.max_upload_bytes), "model_missing": model_missing(user["id"]),
            **chapter_ctx(user), **dict(zip(("model_opts", "model_default"), model_options(user["id"]))),
        })

    @app.post("/tasks/new")
    async def new_task_submit(request: Request):
        user = require_user(request)
        form = await read_form(request, settings.max_upload_bytes)
        values = {k: str(form.get(k, "")).strip()
                  for k in ("kind", "title", "request", "chapter", "count", "style", "pages", "sections",
                            "annotation_ids", "confirm_dup", "model")}
        used = db.tasks_created_today(user["id"])
        model_opts, model_default = model_options(user["id"])
        page_ctx = {"form": values, "used_today": used, "quota": user["daily_quota"],
                    "max_upload": _filesize(settings.max_upload_bytes), **chapter_ctx(user),
                    "model_opts": model_opts, "model_default": model_default}

        def fail(msg: str, code: int = 400, **extra):
            return render(request, "new_task.html", {**page_ctx, "error": msg, **extra}, code)

        kind = values["kind"]
        if kind not in KINDS:
            return fail("请选择一种能力。")
        title = values["title"]
        if not (1 <= len(title) <= TITLE_MAX):
            return fail(f"标题必填，最多 {TITLE_MAX} 字（长的目录、要求写进需求描述）。")
        req_text = values["request"]
        if len(req_text) > 20000:
            return fail("需求描述太长（最多 20000 字）。")
        if not req_text:
            return fail("请写需求描述：想改什么、改成什么样。")
        params: dict = {}
        if values["chapter"]:
            # 章节号框是可以写多行的文本框：可以写「12」「12、13」，也可以直接粘贴一段目录
            if len(values["chapter"]) > 3000:
                return fail("章节号那一栏写得太长了，详细目录请写进需求描述。")
            nums = chapters_from_text(values["chapter"])
            if not nums:
                return fail("章节号那一栏没认出章号：写成「12」或「12、13」，或者「第 12 章」。")
            params["chapter"] = nums[0]
            if len(nums) > 1:
                params["chapters"] = nums
            if not re.fullmatch(r"[\s\d,，、;；和及第章/-]*", values["chapter"]):
                params["chapter_text"] = values["chapter"]      # 粘贴了目录：原样交给智能体
        elif (ch := chapter_from_text(title)) is not None:
            params["chapter"] = ch          # 章节号没填：按标题里的「第 N 章」「6.1 节」识别
        elif kind in ("exercises", "slides"):
            return fail("出习题和课件需要填写章节号（或在标题里写明「第 N 章」）。")
        if kind == "exercises":
            try:
                cnt = int(values["count"] or 10)
                assert 1 <= cnt <= 50
                params["count"] = cnt
            except (ValueError, AssertionError):
                return fail("题目数量应为 1–50。")
        if kind == "slides":
            style = values["style"] or SLIDE_STYLE_VALUES[0]
            if style not in SLIDE_STYLE_VALUES:
                return fail("课件风格无效。")
            params["style"] = style
            try:
                pages = int(values["pages"] or 12)
                assert 2 <= pages <= 40
                params["pages"] = pages
            except (ValueError, AssertionError):
                return fail("课件页数应为 2–40。")
        if kind in ("slides", "exercises") and values["sections"]:
            if len(values["sections"]) > 40:
                return fail("范围写得太长（例如 5.1-5.3）。")
            params["sections"] = values["sections"]
        allowed = chapters.allowed_for(db, user)
        if allowed is not None:
            check_nums = params.get("chapters") or [params.get("chapter")]
            if params.get("chapter") is None:
                # 章节号没填、标题里也认不出：按需求正文里写的「第 N 章」查，免得绕过「只能改自己的章」
                check_nums = [int(n) for n in re.findall(r"第\s*(\d{1,2})\s*章", req_text)]
            ch = next((n for n in check_nums if n is not None and n not in allowed), None)
            if ch is not None:
                row = next((r for r in db.list_chapters() if r["num"] == ch), None)
                who = (f"由 {row['username']} 负责" if row and row["username"] else "还没有分给任何人")
                return fail(f"第 {ch} 章{who}。你只能给自己负责的章提任务"
                            f"（{chapters.label(allowed) or '你还没有分到章'}）；对别的章有意见，"
                            "可以在「书稿批注」里写批注，由负责人来改。", 403)
            if not allowed:
                return fail("你还没有分到负责的章节，暂时不能提交任务。请联系管理员在「管理 → 章节分工」里给你分配。", 403)
        if values["model"]:
            if values["model"] not in {v for v, _ in model_opts}:
                return fail("选的模型现在用不了，请重新选一个。")
            params["model"] = values["model"]
        if used >= user["daily_quota"]:
            return fail(f"今天的任务额度已用完（{used}/{user['daily_quota']}），明天再来或联系管理员。", 429)
        if model_missing(user["id"]):
            return fail(NEED_MODEL)
        if params.get("chapter") is not None and values["confirm_dup"] != "1":
            dups = db.open_tasks_for_chapter(kind, params["chapter"], user["id"])
            if dups:
                return fail(f"第 {params['chapter']} 章已经有{KIND_LABELS.get(kind, kind)}任务在进行，先看看是不是重复了。",
                            409, dup_tasks=dups)

        uploads = [f for f in form.getlist("attachments") if isinstance(f, UploadFile) and f.filename]
        total = 0
        for f in uploads:
            ext = Path(f.filename).suffix.lower()
            if ext not in ALLOWED_UPLOAD_EXT:
                return fail(f"不支持的附件类型：{f.filename}（允许 {' '.join(sorted(ALLOWED_UPLOAD_EXT))}）")
            total += f.size or 0
        if total > settings.max_upload_bytes:
            return fail(f"附件总大小超过 {_filesize(settings.max_upload_bytes)}。", 413)
        if uploads:
            up_dir = settings.data_dir / "uploads" / secrets.token_hex(8)
            up_dir.mkdir(parents=True, exist_ok=True)
            atts, used_names = [], set()
            for f in uploads:
                name = _safe_filename(f.filename, used_names)
                dest = up_dir / name
                with dest.open("wb") as out:
                    while chunk := await f.read(1024 * 1024):
                        out.write(chunk)
                atts.append({"name": name, "path": str(dest.resolve()), "size": dest.stat().st_size})
            params["attachments"] = atts

        # 上面写附件时有 await，别的请求可能插进来建了任务：这里再数一次额度，和建任务之间不再 await，
        # 单进程的事件循环里这两步就是原子的（uvicorn 只有 1 个进程）
        used = db.tasks_created_today(user["id"])
        if used >= user["daily_quota"]:
            if params.get("attachments"):
                shutil.rmtree(Path(params["attachments"][0]["path"]).parent, ignore_errors=True)
            return fail(f"今天的任务额度已用完（{used}/{user['daily_quota']}），明天再来或联系管理员。", 429)
        tid = db.create_task(user_id=user["id"], kind=kind, title=title, request=req_text, params=params)
        db.add_event(tid, "新建", f"{user['username']} 新建了任务")
        ann_ids = [int(x) for x in values["annotation_ids"].split(",") if x.strip().isdigit()][:100]
        for a in db.annotations_by_ids(ann_ids):
            # 只收自己的批注，或自己负责的章上的批注；别人的批注不能挂到自己的任务上
            if a["status"] == "open" and can_manage_annotation(user, a):
                db.update_annotation(a["id"], status="used", used_in_task=tid, expect_status="open")
        worker.wake()
        ahead = db.queue_position(tid) - 1 + db.running_count()
        return redirect(f"/tasks/{tid}", f"任务已提交，前面还有 {ahead} 个任务，轮到它会自动开始。" if ahead
                        else "任务已提交，马上开始。", request)

    @app.get("/tasks/{task_id}")
    async def task_detail(request: Request, task_id: int):
        user = require_user(request)
        task = load_task(user, task_id)
        artifacts = db.list_artifacts(task_id)
        diff_art = next((a for a in artifacts if a["kind"] == "diff"), None)
        parsed = None
        if diff_art and Path(diff_art["path"]).is_file():
            parsed = parse_diff(Path(diff_art["path"]).read_text(encoding="utf-8", errors="replace"))
        pdfs = [a for a in artifacts if a["kind"] == "pdf" and not a.get("purged_at")]
        events = db.events_after(task_id, 0, limit=2000)
        parent = db.get_task(task["parent_id"]) if task.get("parent_id") else None
        children = db.child_tasks(task_id)
        merge_info = next((e["message"] for e in reversed(events) if e["step"] == "合并"), None)
        touched = touched_chapters(parsed, task["user_id"]) if parsed else []
        plan_ev = next((e for e in reversed(events) if e["level"] == "plan"), None)
        return render(request, "task_detail.html", {
            "touched": touched,
            "plan": _json_or_none(plan_ev["message"]) if plan_ev else None,
            "shown_events": [view_event(e) for e in events if e["level"] != "plan"],
            "task": task, "artifacts": artifacts, "diff": parsed, "diff_art": diff_art,
            "pdfs": pdfs, "events": events, "parent": parent, "children": children,
            "last_event_id": events[-1]["id"] if events else 0,
            "queue_pos": db.queue_position(task_id) if task["status"] == "queued" else None,
            "running_now": db.running_count() if task["status"] == "queued" else 0,
            "is_owner": task["user_id"] == user["id"],
            "can_edit": can_edit(user, task),
            "can_review": user["role"] == "admin" and task["status"] == "awaiting_review",
            "can_reject": task["status"] in CONTINUABLE and bool(task.get("branch")) and can_edit(user, task),
            "outcome": outcome_line(task),
            "can_cancel": task["status"] in CANCELLABLE and can_edit(user, task),
            "merge_info": merge_info,
            "attachments": task["params"].get("attachments", []),
        })

    # ------------------------------------------------------- 我的模型
    def model_page(request: Request, user: dict, error: str | None = None, status_code: int = 200,
                   form: dict | None = None):
        cred = creds.get(user["id"])
        flow = flows.get(user["id"])
        return render(request, "model.html", {
            "cred": cred, "cred_text": model_creds.describe(cred),
            "flow": {"kind": flow["kind"], "user_code": flow["user_code"],
                     "verify_url": flow["verify_url"]} if flow else None,
            "error": error, "form": form or {}, "is_admin": user["role"] == "admin",
            "must_configure": settings.pipelines == "real" and not settings.member_default_model,
            "free_default": (settings.member_default_model.partition("/")[2] or settings.member_default_model)
                            if settings.pipelines == "real" else "",
        }, status_code)

    @app.get("/me/model")
    async def my_model(request: Request):
        return model_page(request, require_user(request))

    @app.post("/me/model/key")
    async def my_model_key(request: Request):
        user = require_user(request)
        form = await read_form(request)
        vals = {k: str(form.get(k, "")).strip() for k in ("preset", "model_id", "api_key", "base_url")}
        if user["id"] in key_tests:
            vals.pop("api_key")
            return model_page(request, user, "上一次测试还没结束，请等它出结果再试。", 429, vals)
        key_tests.add(user["id"])
        try:
            cred = model_creds.build_key_cred(vals["preset"], vals["model_id"], vals["api_key"], vals["base_url"])
            note = await asyncio.to_thread(model_creds.test_key, cred)
        except model_creds.CredError as e:
            vals.pop("api_key")
            return model_page(request, user, str(e), 400, vals)
        finally:
            key_tests.discard(user["id"])
        creds.save(user["id"], cred)
        return redirect("/me/model", f"已保存：{model_creds.describe(cred)}（{note}）。之后你提交的任务都用它。", request)

    @app.post("/me/model/login/{kind}")
    async def my_model_login(request: Request, kind: str):
        user = require_user(request)
        await read_form(request)
        if kind not in ("copilot", "chatgpt"):
            raise HTTPException(404, "不支持的登录方式。")
        try:
            await asyncio.to_thread(flows.start, user["id"], kind)
        except model_creds.CredError as e:
            return model_page(request, user, str(e), 502)
        return redirect("/me/model")

    @app.post("/me/model/login-cancel")
    async def my_model_login_cancel(request: Request):
        user = require_user(request)
        await read_form(request)
        flows.cancel(user["id"])
        return redirect("/me/model")

    @app.get("/api/me/model/poll")
    async def my_model_poll(request: Request):
        user = require_api_user(request)
        state, cred, msg = await asyncio.to_thread(flows.poll, user["id"])
        if state == "done" and cred:
            default = model_creds.COPILOT_MODELS[0] if cred["mode"] == "copilot" else model_creds.CHATGPT_MODELS[1]
            if cred["mode"] == "copilot":
                avail = await asyncio.to_thread(model_creds.copilot_models, cred["auth"]["refresh"])
                if avail is not None:
                    cred["available"] = avail
                    default = model_creds.pick_copilot_model(avail) or default
            cred["model"] = f"{cred['provider']}/{default}"
            creds.save(user["id"], cred)
            msg = f"登录成功：{model_creds.describe(cred)}"
            if cred.get("available") == []:
                msg += "。但这个 GitHub 账号没有可用的 Copilot 模型（可能没开通 Copilot），任务会失败，建议改填 API Key。"
        return {"state": state, "message": msg}

    @app.post("/me/model/choose")
    async def my_model_choose(request: Request):
        user = require_user(request)
        form = await read_form(request)
        cred = creds.get(user["id"])
        model_id = str(form.get("model_id", "")).strip()
        if not cred or cred["mode"] not in ("copilot", "chatgpt"):
            return redirect("/me/model", "请先登录账号。", request, "error")
        if not model_id or len(model_id) > 80 or any(c.isspace() for c in model_id):
            return redirect("/me/model", "模型 ID 格式不对。", request, "error")
        if cred["mode"] == "copilot" and cred.get("available") and model_id not in cred["available"]:
            return redirect("/me/model", f"你的 Copilot 账号用不了 {model_id}，请从列表里选。", request, "error")
        cred["model"] = f"{cred['provider']}/{model_id}"
        creds.save(user["id"], cred)
        return redirect("/me/model", f"已改用 {model_id}。", request)

    @app.post("/me/model/delete")
    async def my_model_delete(request: Request):
        user = require_user(request)
        await read_form(request)
        creds.delete(user["id"])
        flows.cancel(user["id"])
        return redirect("/me/model", "已删除你保存的模型配置。", request)

    # ------------------------------------------------------- 书稿与批注
    @app.get("/book")
    async def book_page(request: Request):
        require_user(request)
        art = db.latest_book_pdf()
        return render(request, "book.html", {
            "art": art, "older": db.open_book_annotations_elsewhere(art["id"]) if art else [],
            "book_task": db.get_task(art["task_id"]) if art else None,
            "chapter_plan": db.list_chapters(),
        })

    def can_manage_annotation(user: dict, a: dict, cache: dict | None = None) -> bool:
        """能不能把这条批注标为已处理/重新打开、挂到自己的任务上：批注作者、管理员、对应章的负责人。

        「对应章」：任务 PDF 上的批注 = 那个任务的提交人和它所写章节的负责人；
        全书 PDF 上的批注看不出属于哪一章（页码和章没有对应表），有分工表时任何一章的负责人都算，
        没有分工表时大家本来就都能改所有章，所以都算。"""
        if user["role"] == "admin" or a["user_id"] == user["id"]:
            return True
        cache = {} if cache is None else cache          # 列表接口一次查很多条：分工和任务只查一遍
        if "allowed" not in cache:
            cache["allowed"] = chapters.allowed_for(db, user)
        allowed = cache["allowed"]
        if a.get("artifact_name") == "全书.pdf":
            return allowed is None or bool(allowed)
        tid = a.get("task_id")
        if tid and ("task", tid) not in cache:
            cache[("task", tid)] = db.get_task(tid)
        task = cache.get(("task", tid)) if tid else None
        if task is None:
            return False
        if task["user_id"] == user["id"]:
            return True
        nums = task["params"].get("chapters") or [task["params"].get("chapter")]
        return allowed is not None and any(n in allowed for n in nums if n is not None)

    def ann_json(a: dict, user: dict, cache: dict | None = None) -> dict:
        return {"id": a["id"], "page": a["page"], "quote": a["quote"], "comment": a["comment"],
                "rects": a["rects"], "status": a["status"], "username": a["username"],
                "used_in_task": a.get("used_in_task"),
                "created_at": (a["created_at"] or "")[:16].replace("T", " "),
                "can_delete": user["role"] == "admin" or a["user_id"] == user["id"],
                "can_resolve": a["status"] != "used" and can_manage_annotation(user, a, cache)}

    def load_pdf_artifact(user: dict, artifact_id: int) -> dict:
        art = db.get_artifact(artifact_id)
        if art is None or art["kind"] != "pdf":
            raise HTTPException(404, "PDF 不存在。")
        load_task(user, art["task_id"])
        return art

    @app.get("/api/artifacts/{artifact_id}/annotations")
    async def ann_list(request: Request, artifact_id: int):
        user = require_api_user(request)
        load_pdf_artifact(user, artifact_id)
        cache: dict = {}
        return {"annotations": [ann_json(a, user, cache) for a in db.list_annotations(artifact_id)]}

    @app.post("/api/artifacts/{artifact_id}/annotations")
    async def ann_create(request: Request, artifact_id: int):
        user = require_api_user(request)
        form = await read_form(request)
        load_pdf_artifact(user, artifact_id)
        quote_ = " ".join(str(form.get("quote", "")).split())[:2000]
        comment = str(form.get("comment", "")).strip()[:4000]
        try:
            page = int(str(form.get("page", "0")))
            # json 默认认 NaN / Infinity，这里一律当错误；坐标必须是 0～1 的有限数、宽高大于 0
            rects = valid_rects(json.loads(str(form.get("rects", "[]")), parse_constant=_reject_constant))
            assert 1 <= page <= 5000 and rects is not None
        except (ValueError, AssertionError, TypeError):
            raise HTTPException(400, "批注位置无效。")
        if not comment:
            raise HTTPException(400, "请写批注内容。")
        aid = db.add_annotation(artifact_id=artifact_id, user_id=user["id"], page=page, quote=quote_,
                                comment=comment, rects=rects)
        return {"annotation": ann_json(db.get_annotation(aid), user)}

    @app.post("/api/annotations/{ann_id}/delete")
    async def ann_delete(request: Request, ann_id: int):
        user = require_api_user(request)
        await read_form(request)
        a = db.get_annotation(ann_id)
        if a is None:
            raise HTTPException(404, "批注不存在。")
        if user["role"] != "admin" and a["user_id"] != user["id"]:
            raise HTTPException(403, "只能删除自己的批注。")
        db.delete_annotation(ann_id)
        return {"ok": True}

    @app.post("/api/annotations/{ann_id}/resolve")
    async def ann_resolve(request: Request, ann_id: int):
        user = require_api_user(request)
        await read_form(request)
        a = db.get_annotation(ann_id)
        if a is None:
            raise HTTPException(404, "批注不存在。")
        if not can_manage_annotation(user, a):
            raise HTTPException(403, "只有批注作者、对应章节的负责人或管理员可以改批注状态。")
        if a["status"] == "used":
            raise HTTPException(409, "这条批注已经转成任务，不能再改状态。")
        new = "resolved" if a["status"] == "open" else "open"
        if not db.update_annotation(ann_id, status=new, expect_status=a["status"]):
            raise HTTPException(409, "批注状态已经变了，请刷新页面。")
        return {"ok": True, "status": new}

    @app.post("/tasks/{task_id}/cancel")
    async def task_cancel(request: Request, task_id: int):
        user = require_user(request)
        await read_form(request)
        task = load_task(user, task_id, edit=True)
        prev = task["status"]
        if prev not in CANCELLABLE or not db.update_task(task_id, expect_status=CANCELLABLE, status="cancelled"):
            return redirect(f"/tasks/{task_id}", "当前状态不能取消。", request, "error")
        db.add_event(task_id, "取消", f"{user['username']} 取消了任务", "warn")
        if prev != "running":  # 运行中的由 worker 收尾
            repo.remove_worktree(task_id)
        return redirect(f"/tasks/{task_id}", "任务已取消。", request)

    @app.get("/tasks/{task_id}/outline")
    async def outline_page(request: Request, task_id: int):
        user = require_user(request)
        task = load_task(user, task_id, edit=True)
        if task["status"] != "awaiting_outline":
            return redirect(f"/tasks/{task_id}")
        return render(request, "outline.html", {"task": task,
                                                "outline": task.get("outline") or task.get("summary") or ""})

    @app.post("/tasks/{task_id}/outline")
    async def outline_submit(request: Request, task_id: int):
        user = require_user(request)
        form = await read_form(request)
        task = load_task(user, task_id, edit=True)
        outline = str(form.get("outline", "")).strip()
        if not outline or len(outline) > 20000:
            return render(request, "outline.html", {"task": task, "outline": outline,
                                                    "error": "大纲不能为空，最多 20000 字。"}, 400)
        if not db.update_task(task_id, expect_status="awaiting_outline", outline=outline, status="queued"):
            return redirect(f"/tasks/{task_id}", "任务不在待确认大纲状态。", request, "error")
        db.add_event(task_id, "大纲", f"{user['username']} 确认了大纲，重新排队写正文")
        worker.wake()
        return redirect(f"/tasks/{task_id}", "大纲已确认，任务重新排队。", request)

    @app.post("/tasks/{task_id}/approve")
    async def task_approve(request: Request, task_id: int):
        user = require_admin(request)
        await read_form(request)
        task = load_task(user, task_id)
        if task["status"] != "awaiting_review" or not task.get("branch"):
            return redirect(f"/tasks/{task_id}", "只有待审核的任务可以通过。", request, "error")
        # 先把状态原子地占成「合并中」：合并期间取消、打回、再点一次通过都会因为状态不对而失败
        if not db.update_task(task_id, expect_status="awaiting_review", status="merging"):
            return redirect(f"/tasks/{task_id}", "任务状态已经变了（可能刚被取消、打回或正在合并），请刷新。",
                            request, "error")
        msg = (f"BookSmith: 合并任务 #{task_id} {task['title']}\n\n"
               f"类型：{KIND_LABELS.get(task['kind'], task['kind'])}；提交人：{task.get('username')}；"
               f"审核通过：{user['username']}")
        try:
            sha = await asyncio.to_thread(repo.merge, task["branch"], msg)
        except BaseException as e:
            db.update_task(task_id, expect_status="merging", status="awaiting_review")
            if not isinstance(e, RepoError):
                raise
            db.add_event(task_id, "合并", f"合并失败：{e}", "error")
            return redirect(f"/tasks/{task_id}", f"合并失败：{e}", request, "error")
        if not db.update_task(task_id, expect_status="merging", status="merged"):
            log.error("任务 #%s 已合并（%s），但状态不在「合并中」，没能改成已合并", task_id, sha[:12])
        db.add_event(task_id, "合并", f"{user['username']} 审核通过，已合并进 {settings.book_base_branch}：{sha[:12]}")
        note = "已合并进 master。"
        if settings.book_git_remote:
            try:
                await asyncio.to_thread(repo.push)
                db.add_event(task_id, "推送", f"已推送到 {settings.book_git_remote}")
                note += " 已推送到远程。"
            except RepoError as e:
                db.add_event(task_id, "推送", str(e), "error")
                note += f" 但推送失败：{e}"
        repo.remove_worktree(task_id)
        repo.delete_branch(task["branch"])
        return redirect(f"/tasks/{task_id}", note, request, "ok" if "失败" not in note else "warn")

    @app.post("/tasks/{task_id}/reject")
    async def task_reject(request: Request, task_id: int):
        user = require_user(request)
        form = await read_form(request)
        task = load_task(user, task_id, edit=True)
        feedback = compose_feedback(str(form.get("feedback", "")), str(form.get("line_comments", "")))
        if task["status"] not in CONTINUABLE or not task.get("branch"):
            return redirect(f"/tasks/{task_id}", "只有待审核或失败的任务可以写意见继续修改。", request, "error")
        if not feedback or len(feedback) > 30000:
            return redirect(f"/tasks/{task_id}", "请填写修改意见，或在改动对比里逐行写意见（总共最多 30000 字）。",
                            request, "error")
        if user["role"] != "admin":
            used = db.tasks_created_today(user["id"])
            if used >= user["daily_quota"]:
                return redirect(f"/tasks/{task_id}", "今天的任务额度已用完，不能再提意见重做。", request, "error")
        if model_missing(task["user_id"]):
            return redirect(f"/tasks/{task_id}", "提交人还没有配置自己的模型。" + NEED_MODEL, request, "error")
        was_failed = task["status"] == "failed"
        if not db.update_task(task_id, expect_status=CONTINUABLE, status="rejected", feedback=feedback):
            return redirect(f"/tasks/{task_id}", "任务状态已变化，请刷新。", request, "error")
        child = db.create_task(user_id=task["user_id"], kind=task["kind"], title=task["title"],
                               request=task["request"], params=task["params"], parent_id=task_id,
                               branch=task["branch"], outline=task.get("outline"), feedback=feedback)
        verb = "继续修改" if was_failed else "打回"
        db.add_event(task_id, verb, f"{user['username']} {verb}，意见已转为子任务 #{child}", "warn")
        db.add_event(child, "提交", f"由任务 #{task_id} {verb}生成，在同一分支 {task['branch']} 上接着改"
                                    "（上一轮已经写好的内容都保留）")
        repo.remove_worktree(task_id)
        worker.wake()
        return redirect(f"/tasks/{child}", f"已{verb}，意见已作为新一轮任务排队。", request)

    # ---------------------------------------------------------- artifacts
    def _send_file(path: Path, name: str, download: bool) -> FileResponse:
        media = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if name.endswith(".diff"):
            media = "text/plain; charset=utf-8"
        return FileResponse(path, media_type=media, filename=name,
                            content_disposition_type="attachment" if download else "inline",
                            headers={"Cache-Control": "private, no-store"})

    @app.get("/tasks/{task_id}/artifacts/{artifact_id}")
    async def artifact_get(request: Request, task_id: int, artifact_id: int, download: int = 0):
        user = require_api_user(request)
        load_task(user, task_id)
        art = db.get_artifact(artifact_id)
        if art is None or art["task_id"] != task_id:
            raise HTTPException(404, "产物不存在。")
        if art.get("purged_at"):
            raise HTTPException(410, PURGED_TEXT)
        path = Path(art["path"]).resolve()
        allowed_root = (settings.tasks_dir / str(task_id)).resolve()
        if allowed_root not in path.parents or not path.is_file():
            raise HTTPException(404, "产物文件不存在。")
        return _send_file(path, art["name"], bool(download))

    @app.get("/tasks/{task_id}/inputs/{index}")
    async def input_get(request: Request, task_id: int, index: int):
        user = require_api_user(request)
        task = load_task(user, task_id)
        atts = task["params"].get("attachments", [])
        if not (0 <= index < len(atts)):
            raise HTTPException(404, "附件不存在。")
        path = Path(atts[index]["path"]).resolve()
        if (settings.data_dir / "uploads").resolve() not in path.parents:
            raise HTTPException(404, "附件文件不存在。")
        if not path.is_file():
            if task["status"] in FINAL_STATUSES and not path.exists():
                raise HTTPException(410, "附件已过期清理（任务结束超过 30 天）。")
            raise HTTPException(404, "附件文件不存在。")
        return _send_file(path, atts[index]["name"], True)

    # ---------------------------------------------------------------- API
    @app.get("/api/tasks/{task_id}")
    async def api_task(request: Request, task_id: int):
        user = require_api_user(request)
        task = load_task(user, task_id)
        return {
            "id": task["id"], "kind": task["kind"], "title": task["title"], "status": task["status"],
            "status_label": STATUS_LABELS.get(task["status"]), "branch": task["branch"],
            "parent_id": task["parent_id"], "summary": task["summary"],
            "artifacts": [{"id": a["id"], "name": a["name"], "kind": a["kind"],
                           "purged": bool(a.get("purged_at")),
                           "url": url(f"/tasks/{task_id}/artifacts/{a['id']}")}
                          for a in db.list_artifacts(task_id)],
            "children": [c["id"] for c in db.child_tasks(task_id)],
            "cost": _json_or_none(task.get("cost_json")),
        }

    @app.get("/api/tasks/{task_id}/events")
    async def api_events(request: Request, task_id: int, after: int = 0):
        user = require_api_user(request)
        load_task(user, task_id)
        uid = user["id"]
        if sse_conns.get(uid, 0) >= SSE_MAX_PER_USER:
            raise HTTPException(429, "同时打开的任务页面太多了，关掉几个再看。")
        try:
            last = int(request.headers.get("last-event-id") or after or 0)
        except ValueError:
            last = 0

        async def stream():
            # 计数放在生成器里：连接没真正开始（客户端提前断开）就不会计数，也就不会漏减
            sse_conns[uid] = sse_conns.get(uid, 0) + 1
            try:
                async for chunk in stream_body():
                    yield chunk
            finally:
                left = sse_conns.get(uid, 1) - 1
                if left > 0:
                    sse_conns[uid] = left
                else:
                    sse_conns.pop(uid, None)

        async def stream_body():
            nonlocal last
            yield "retry: 3000\n\n"
            last_status = None
            ticks = 0
            started = asyncio.get_running_loop().time()
            while True:
                if await request.is_disconnected():
                    break
                if ticks and ticks % 60 == 0 and user_from_session(request) is None:
                    break                   # 已退出、改了密码或被停用：不再推送
                if asyncio.get_running_loop().time() - started > SSE_MAX_SECONDS:
                    # 到点主动断开；前端收到 reconnect 会马上重连（带上 Last-Event-ID，不会丢事件）
                    yield "event: reconnect\ndata: {}\n\n"
                    break
                evs = db.events_after(task_id, last)
                for e in evs:
                    last = e["id"]
                    payload = {"id": e["id"], "ts": e["ts"], "step": e["step"],
                               "level": e["level"], "message": e["message"]}
                    if e["level"] in MD_LEVELS:          # 智能体说的话、思考：Markdown 渲染好再发（markdown-it 不放行原始 HTML）
                        payload["html"] = str(render_markdown(e["message"]))
                    yield f"id: {e['id']}\nevent: log\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                status = db.get_status(task_id)
                # 排队时前面的任务做完，位置会变：状态没变也要重发
                ahead = db.queue_position(task_id) - 1 + db.running_count() if status == "queued" else None
                if (status, ahead) != last_status:
                    last_status = (status, ahead)
                    info = {"status": status, "label": STATUS_LABELS.get(status, status)}
                    if status == "queued":
                        info["queue_pos"] = db.queue_position(task_id)
                        info["ahead"] = ahead
                    yield f"event: status\ndata: {json.dumps(info, ensure_ascii=False)}\n\n"
                if status not in ACTIVE_STATUSES and not evs:
                    yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
                    break
                ticks += 1
                if ticks % 15 == 0:
                    yield ": ping\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(stream(), media_type="text/event-stream", headers={
            "Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"})

    # --------------------------------------------------------------- admin
    def admin_ctx(request: Request) -> dict:
        invites = db.list_invites()
        nowdt = datetime.now(TZ)
        for inv in invites:
            exp = parse_ts(inv["expires_at"])
            inv["state"] = ("used" if inv["used_by"] else
                            "expired" if exp and exp < nowdt else "active")
        plan = db.list_chapters()
        return {"users": db.list_users(), "invites": invites,
                "new_code": request.query_params.get("new"),
                "chapter_plan": plan, "plan_text": chapters.format_plan(plan)}

    @app.get("/admin")
    async def admin_page(request: Request):
        require_admin(request)
        return render(request, "admin.html", admin_ctx(request))

    @app.post("/admin/users/{user_id}/disable")
    async def admin_disable_user(request: Request, user_id: int):
        admin = require_admin(request)
        form = await read_form(request)
        target = db.get_user(user_id)
        if target is None:
            raise HTTPException(404, "用户不存在。")
        disable = str(form.get("disabled", "1")) == "1"
        if disable:
            if target["id"] == admin["id"]:
                return redirect("/admin#users", "不能停用你自己的账号。", request, "error")
            if target["role"] == "admin" and not target["disabled"] and db.count_admins() <= 1:
                return redirect("/admin#users", "至少要保留一个能用的管理员。", request, "error")
        db.set_disabled(user_id, disable)
        log.info("%s %s了用户 %s", admin["username"], "停用" if disable else "启用", target["username"])
        return redirect("/admin#users", f"已停用 {target['username']}，他的登录已全部失效。" if disable
                        else f"已重新启用 {target['username']}。", request)

    @app.post("/admin/users/{user_id}/reset-password")
    async def admin_reset_password(request: Request, user_id: int):
        admin = require_admin(request)
        await read_form(request)
        target = db.get_user(user_id)
        if target is None:
            raise HTTPException(404, "用户不存在。")
        if target["id"] == admin["id"]:
            return redirect("/admin#users", "改自己的密码请点右上角的「改密码」。", request, "error")
        temp = auth.new_temp_password()
        db.set_password(user_id, await auth.hash_password_async(temp))
        log.info("%s 重设了用户 %s 的密码", admin["username"], target["username"])
        # 临时密码只在这一次的页面上显示（不放进网址、不放进 cookie、不写日志）
        return render(request, "admin.html", {**admin_ctx(request),
                                              "temp_password": {"username": target["username"], "value": temp}})

    @app.post("/admin/chapters")
    async def admin_save_chapters(request: Request):
        admin = require_admin(request)
        form = await read_form(request)
        text = str(form.get("plan", ""))
        if len(text) > 20000:
            return redirect("/admin#chapters", "分工表太长。", request, "error")
        users = {u["username"].lower(): u["id"] for u in db.list_users()}
        rows, errors = chapters.parse_plan(text, users)
        if errors:
            return redirect("/admin#chapters", "分工表没有保存：" + "；".join(errors[:5]), request, "error")
        db.replace_chapters(rows)
        log.info("%s 更新了章节分工（%d 章）", admin["username"], len(rows))
        return redirect("/admin#chapters", f"章节分工已保存，共 {len(rows)} 章。" if rows else
                        "章节分工已清空，不再限制谁能改哪一章。", request)

    @app.post("/admin/users/{user_id}")
    async def admin_update_user(request: Request, user_id: int):
        admin = require_admin(request)
        form = await read_form(request)
        target = db.get_user(user_id)
        if target is None:
            raise HTTPException(404, "用户不存在。")
        role = str(form.get("role", target["role"]))
        if role not in ROLE_LABELS:
            return redirect("/admin", "角色无效。", request, "error")
        try:
            quota = int(str(form.get("daily_quota", target["daily_quota"])))
            assert 0 <= quota <= 1000
        except (ValueError, AssertionError):
            return redirect("/admin", "额度应为 0–1000 的整数。", request, "error")
        if target["role"] == "admin" and role != "admin" and not target["disabled"] and db.count_admins() <= 1:
            return redirect("/admin", "至少要保留一个管理员。", request, "error")
        db.update_user(user_id, role=role, daily_quota=quota)
        log.info("%s 修改了用户 %s：role=%s quota=%s", admin["username"], target["username"], role, quota)
        return redirect("/admin", f"已更新 {target['username']}。", request)

    @app.post("/admin/invites")
    async def admin_create_invite(request: Request):
        admin = require_admin(request)
        form = await read_form(request)
        role = str(form.get("role", "member"))
        if role not in ROLE_LABELS:
            role = "member"
        try:
            days = int(str(form.get("days", "7")))
        except ValueError:
            days = 7
        expires = None
        if days > 0:
            expires = (datetime.now(TZ) + timedelta(days=min(days, 365))).isoformat(timespec="seconds")
        code = auth.new_invite_code()
        db.create_invite(code, role, admin["id"], expires)
        return redirect(f"/admin?new={quote(code)}#invites", f"邀请码已生成：{code}", request)

    @app.post("/admin/invites/{code}/delete")
    async def admin_delete_invite(request: Request, code: str):
        require_admin(request)
        await read_form(request)
        ok = db.delete_invite(code)
        return redirect("/admin#invites", "邀请码已作废。" if ok else "邀请码不存在或已被使用。",
                        request, "ok" if ok else "error")

    return app


def compose_feedback(text: str, line_comments: str) -> str:
    """把总体意见和改动对比里的逐行意见合成一份给智能体的修改意见。

    line_comments 是前端传来的 JSON 数组：{file, side: "new"|"old", line, quote, comment}。
    side=new 的行号是分支里（改动后）文件的行号；side=old 表示意见写在被删掉的行上。
    """
    text = (text or "").strip()
    try:
        items = json.loads(line_comments) if line_comments.strip() else []
    except (json.JSONDecodeError, AttributeError):
        items = []
    rows = []
    for it in items[:200] if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        comment = str(it.get("comment", "")).strip()[:4000]
        file = str(it.get("file", "")).strip()[:300]
        if not comment or not file:
            continue
        try:
            line = int(it.get("line") or 0)
        except (TypeError, ValueError):
            line = 0
        quote = " ".join(str(it.get("quote", "")).split())[:200]
        where = (f"被删掉的原第 {line} 行" if it.get("side") == "old" else f"第 {line} 行") if line else "某处"
        rows.append(f"{len(rows) + 1}. `{file}` {where}" + (f"：「{quote}」" if quote else "") +
                    f"\n   意见：{comment}")
    if not rows:
        return text
    head = ("## 逐行意见（审核人在改动对比里逐行写的；行号是你这条分支上文件现在的行号，"
            "“被删掉的原第 N 行”指 master 上原文件的行号。行号可能因你修改而偏移，以引用的原文为准定位）")
    return ((text + "\n\n") if text else "") + head + "\n\n" + "\n".join(rows)


_CH_RE = (re.compile(r"第\s*(\d{1,2})\s*章"),
          re.compile(r"(?<![A-Za-z0-9.\-])(\d{1,2})\.\d{1,2}(?:\.\d{1,2})?\s*(?:节|小节)"),   # 「6.1 节」
          re.compile(r"^\s*(\d{1,2})\.\d{1,2}(?:\.\d{1,2})?(?![\d.])"))                       # 标题开头的「12.3 …」


def chapters_from_text(text: str) -> list[int]:
    """章节号栏：「12」「12、13」「第 12 章」或一段目录（「12.1 …」「13.2 …」）→ [12, 13]，去重保序。"""
    text = text or ""
    # 有「第 N 章」或「12.1」这样的节号时只认它们（目录正文里的「Top 5」之类的数字不算章号）；
    # 否则（只写了「12、13」）认所有一两位数
    strong = r"第\s*(\d{1,2})\s*章|(?<![A-Za-z0-9.\-])(\d{1,2})\.\d{1,2}(?:\.\d{1,2})?(?![0-9.])"
    found = list(re.finditer(strong, text)) or list(re.finditer(r"(?<![A-Za-z0-9.\-])(\d{1,2})(?![0-9.])", text))
    nums: list[int] = []
    for m in found:
        n = int(next(g for g in m.groups() if g))
        if 0 <= n <= 99 and n not in nums:
            nums.append(n)
    return nums


def chapter_from_text(text: str) -> int | None:
    """从标题里认章号：先找「第 N 章」，没有再找「6.1 节」「12.3」这样的节号。认不出返回 None。"""
    for rx in _CH_RE:
        m = rx.search(text or "")
        if m:
            n = int(m.group(1))
            return n if 0 <= n <= 99 else None
    return None


# 旧任务的工具调用记录没有 level=tool，按前缀认出来，让「简洁」视图也能把它们折叠
MD_LEVELS = ("say", "think")    # 这两类是模型写的文字，常带 Markdown（标题、列表、表格），要渲染
_TOOL_PREFIX = ("读 ", "改 ", "写 ", "运行 ", "搜索 ", "列目录 ", "读技能 ", "联网检索 ", "读网页 ", "更新待办")


def view_event(e: dict) -> dict:
    """进度流水里的一条事件 → 页面显示用：cls 决定三种视图（简洁/思考/详细）里显示不显示。"""
    e = dict(e)
    lv = e.get("level") or "info"
    if lv == "info" and str(e.get("message", "")).startswith(_TOOL_PREFIX):
        lv = "tool"
    e["cls"] = lv
    if lv in MD_LEVELS:
        e["html"] = render_markdown(str(e.get("message") or ""))
    if e.get("step") == "提交" and str(e.get("message", "")).endswith("提交了任务"):   # 旧记录：不是 git 提交
        e["step"], e["message"] = "新建", e["message"].replace("提交了任务", "新建了任务")
    return e


def outcome_line(task: dict) -> str:
    """说明里第一行以 ✅ / ❌ 开头的结论（流水线写的），没有就空。用于页面顶部的"下一步"卡片。"""
    for line in clean_summary(task.get("summary")).splitlines():
        line = line.strip()
        if line.startswith(("✅", "❌")):
            return line
    return ""


def _reject_constant(name: str):
    """json.loads 遇到 NaN / Infinity / -Infinity 时调用：一律当格式错误。"""
    raise ValueError(f"不接受 {name}")


def _json_or_none(text):
    try:
        return json.loads(text) if text else None
    except (TypeError, ValueError):
        return None


def annotations_text(anns: list[dict], head: str) -> str:
    """把批注整理成给智能体看的修改意见（新建维护任务、打回重做都用这个格式）。"""
    lines = [head, ""]
    for i, a in enumerate(anns, 1):
        q = a["quote"] if len(a["quote"]) <= 200 else a["quote"][:200] + "……"
        lines.append(f"{i}. 第 {a['page']} 页「{q}」：{a['comment']}（{a['username']}）")
    return "\n".join(lines)


def _filesize(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def _safe_filename(name: str, used: set) -> str:
    base = Path(name.replace("\\", "/")).name
    base = re.sub(r'[\x00-\x1f<>:"/\\|?*]', "_", base).strip().lstrip(".") or "file"
    stem, ext = Path(base).stem[:80], Path(base).suffix[:10]
    candidate, i = f"{stem}{ext}", 1
    while candidate.lower() in used:
        i += 1
        candidate = f"{stem}-{i}{ext}"
    used.add(candidate.lower())
    return candidate


def _lazy_app():
    """uvicorn app.main:app 时才读环境变量、建应用。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app()


def __getattr__(name):  # PEP 562：`from app.main import app` / `uvicorn app.main:app`
    if name == "app":
        a = _lazy_app()
        globals()["app"] = a
        return a
    raise AttributeError(name)
