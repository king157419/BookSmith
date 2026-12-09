"""调用 OpenCode（v1.19.x）执行一个"任务步骤"，把 JSON 事件流转成 ctx.log 进度。

用法：
    runner = OpenCodeRunner(ctx, usage)
    runner.prepare(["booksmith-book", "booksmith-maintain"])   # 技能复制进 worktree/.opencode/skills
    r = runner.run(prompt, title="维护#12 改稿")
    if r.ok: ...

设计要点（见 docs/04 与调研结论）：
- 每个步骤一个新会话（不用 -c/-s 续接）：DeepSeek 思考模式下带工具的长会话偶发
  "reasoning_content 必须回传" 的 400 错误，短会话 + 失败换新会话重试最稳。
- `opencode run --format json --dir <worktree> -m <provider/model> --title ...`，
  stdin 接 /dev/null（否则 opencode 会把 stdin 内容拼进消息）。
- HOME/XDG 目录隔离在 BOOKSMITH_OPENCODE_HOME 下，配置用 OPENCODE_CONFIG 指定，
  关掉自动更新、LSP 下载、读取 ~/.claude 的兼容逻辑；只把必要的环境变量传给子进程。
- 事件（v1.19.6 实测）：每行一个 JSON，type ∈ step_start / tool_use / text / reasoning /
  step_finish / error。step_finish.part 带 tokens{input,output,reasoning,cache{read,write}} 和 cost。
  tool_use 只在工具结束（completed / error）时发出。
- 取消：每 0.5 秒查一次 ctx.cancelled()，杀整个进程组；总超时与"无事件"超时同样杀进程。
  "无事件"判定（BOOKSMITH_AGENT_IDLE_TIMEOUT，默认 300 秒）开头和中途都生效；工具事件要等工具结束才发，
  所以智能体自己跑编译时，_build/ 和 *.log 的修改时间也算"有进展"，不会把正在编译的会话误杀。
- 任务总时限：ctx.deadline 到了就杀进程、抛 TaskTimedOut；剩下的时间不到 BOOKSMITH_AGENT_MIN_SECONDS
  （默认 300 秒）时不再开新会话。免费模型没响应、中途挂住或超时都直接换下一个免费模型，不在坏模型上原地重试。
- 没有提交人自己的模型、且 ctx.forbid_server_model 为真时（worker 总是这样设），直接报错，绝不用服务器 .env 里的 Key。
- 原始事件流（已打码）存到 out_dir/logs/opencode-NN.jsonl，便于事后排查。
- 联网检索（web_search=True，只给 maintain / newchapter）：TAVILY_API_KEY 同样写成隔离 HOME 下的 0600 文件，
  不进子进程环境；模型只能通过白名单里的 `python3 /app/scripts/websearch.py search|extract ...` 调用。
  每个任务开始时重置 ~/.booksmith/websearch.json（次数上限 + 调用记录），收尾时读出来记进说明和 cost。
  不允许检索的任务：删掉 tavily.key，并用 OPENCODE_PERMISSION 把这两条放行规则改成 deny
  （OpenCode 合并配置时同名键保留原位置，所以后面的 "*>*" 等拒绝规则仍然生效）。
- 隔离（sandbox.py）：OpenCode 经 bs-sandbox 以隔离用户（uid 1001）启动，它跑的 bash / git / 编译都继承这个身份，
  读不到凭据目录、签名密钥、数据库和服务进程的 /proc。模型 Key 临时文件给组读；auth.json、tavily.key
  交给隔离用户持有（OpenCode 会 chmod auth.json，websearch.py 只认属主自己的 0600 key），运行后改回 / 删掉。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from ..base import Ctx, PipelineCancelled, TaskTimedOut
from .common import (DEFAULT_EXCLUDES, Usage, _kill_tree, add_secret, booksmith_home, data_dir,
                     ensure_excludes, env_path, int_env, mask, skills_dir, truncate)
from .sandbox import git_config_env, open_sandbox

WEBSEARCH_SCRIPT = "/app/scripts/websearch.py"
PLAN_STATUSES = ("pending", "in_progress", "completed", "cancelled")
WEBSEARCH_RULES = (f"python3 {WEBSEARCH_SCRIPT} search *", f"python3 {WEBSEARCH_SCRIPT} extract *")
# 提示词整个走命令行参数：Linux 单个参数最长 128 KiB（MAX_ARG_STRLEN），超了 exec 报 E2BIG。
# 超过这个字节数时，完整提示词写进 worktree 的 .opencode/task-prompt.md，命令行里只留开头一段。
PROMPT_ARG_LIMIT = 100_000
PROMPT_HEAD_BYTES = 60_000
PROMPT_FILE = ".opencode/task-prompt.md"

# 模型密钥通过 OpenCode 配置引用私有文件，避免被 bash 工具继承。
PASS_ENV = ("PATH", "LANG", "LC_ALL", "TZ", "TERM",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
            "BOOKSMITH_BUILD_PREFIX", "NPM_CONFIG_REGISTRY", "TEXINPUTS")


@dataclass
class RunResult:
    ok: bool
    text: str = ""                       # 模型最后一条消息的文字（通常是给审核人的说明）
    all_text: list[str] = field(default_factory=list)
    session_id: str | None = None
    tokens: dict = field(default_factory=dict)
    cost: float = 0.0
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    error: str | None = None
    returncode: int | None = None
    seconds: float = 0.0
    attempts: int = 1
    no_response: bool = False            # 从启动到结束一个事件都没收到（模型服务没响应）
    stalled: bool = False                # 被"没有进展"或单次超时杀掉（模型中途挂住、原地打转）
    events_path: Path | None = None
    edited_files: list[str] = field(default_factory=list)


# OpenCode 自带的免费模型：限时免费，服务时好时坏。成员默认用第一个，没响应就按顺序换下一个
DEFAULT_FREE_MODELS = ("opencode/deepseek-v4.1-flash-free", "opencode/glm-5.3-flash-free",
                       "opencode/nemotron-3.5-lightning-free", "opencode/mimo-v2.6-flash-free")
# 最近一次能用的免费模型：30 分钟内的新任务直接从它开始，不再先等坏掉的那个
_FREE_PREF: dict = {"model": None, "until": 0.0}


def opencode_home() -> Path:
    """OpenCode 的隔离 HOME（会话库、auth.json 都在这下面）。"""
    return env_path("BOOKSMITH_OPENCODE_HOME", data_dir() / "opencode").resolve()


def auth_file_path(home: Path) -> Path:
    return Path(home) / ".local" / "share" / "opencode" / "auth.json"


def auth_marker_path(home: Path) -> Path:
    return Path(home) / ".local" / "share" / "opencode" / "auth.owner.json"


def refresh_hash(token) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest() if isinstance(token, str) and token else ""


def free_models(first: str, prefer_recent: bool = True) -> list[str]:
    """免费模型的尝试顺序。prefer_recent=False：成员明确选了 first，就先用它，只有它不行才换。"""
    env = os.environ.get("BOOKSMITH_FREE_MODELS", "").strip()
    pool = [m.strip() for m in env.split(",") if m.strip()] if env else list(DEFAULT_FREE_MODELS)
    order = [first] + [m for m in pool if m != first]
    pref = _FREE_PREF["model"]
    if prefer_recent and pref and time.time() < _FREE_PREF["until"] and pref in order:
        order.remove(pref)
        order.insert(0, pref)
    return order


class OpenCodeRunner:
    def __init__(self, ctx: Ctx, usage: Usage | None = None, *, model: str | None = None,
                 timeout: int | None = None, idle_timeout: int | None = None,
                 permission: dict | None = None, web_search: bool = False, web_limit: int | None = None):
        self.ctx = ctx
        self.usage = usage or Usage()
        self.workdir = Path(ctx.workdir)
        bundled_config = booksmith_home() / "opencode" / "opencode.json"
        self.config = env_path("BOOKSMITH_OPENCODE_CONFIG", bundled_config).resolve()
        # 提交人自己的模型（「我的模型」页面配置）优先；没有就用服务器 .env 里的
        self.cred = getattr(ctx, "model", None) or None
        self.save_cred = getattr(ctx, "save_model", None)
        self.oauth = self.cred if self.cred and self.cred.get("mode") in ("copilot", "chatgpt") else None
        self.free_queue: list[str] = []
        if self.cred and self.cred.get("mode") == "free" and not model:
            # pinned：成员在新建任务时明确选了这个免费模型（free:<模型>），不被「最近能用的」悄悄换掉
            self.free_queue = free_models(self.cred["model"], prefer_recent=not self.cred.get("pinned"))
        if not self.cred and getattr(ctx, "forbid_server_model", False):
            # 用户定的硬规矩：任何情况下都不用服务器上的 Key 给成员垫付
            raise ValueError("没有可用的模型：提交人没有配置自己的模型，而服务器的 Key 不给任务用。")
        if self.cred:
            selected = model or (self.free_queue[0] if self.free_queue else self.cred["model"])
            self.base_url = self.cred.get("base_url", "") if self.cred.get("mode") == "key" else ""
            self.api_key = self.cred.get("api_key", "") if self.cred.get("mode") == "key" else ""
            for v in (self.api_key, *((self.oauth or {}).get("auth") or {}).values()):
                if isinstance(v, str):
                    add_secret(v)
        else:
            selected = model or os.environ.get("BOOKSMITH_MODEL", "").strip()
            self.base_url = os.environ.get("BOOKSMITH_MODEL_BASE_URL", "").strip()
            # 旧部署只配了 DEEPSEEK_API_KEY：默认 DeepSeek 时沿用它
            self.api_key = (os.environ.get("BOOKSMITH_MODEL_API_KEY", "").strip()
                            or (os.environ.get("DEEPSEEK_API_KEY", "").strip() if not selected or selected.startswith("deepseek/") else ""))
        if self.base_url and not selected:
            raise ValueError("设置模型服务地址时，请同时填写 BOOKSMITH_MODEL=服务商/模型ID")
        self.model = selected or "deepseek/deepseek-flash"
        self.provider, _, self.model_id = self.model.partition("/")
        if not self.provider or not self.model_id:
            raise ValueError("BOOKSMITH_MODEL 格式应为 服务商/模型ID")
        if self.base_url:
            url = urlsplit(self.base_url)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError("BOOKSMITH_MODEL_BASE_URL 应为完整的 HTTP(S) API 地址")
        elif self.provider in ("custom", "byok") and self.config == bundled_config.resolve():
            raise ValueError("custom 模型需要填写 BOOKSMITH_MODEL_BASE_URL")
        self.use_deepseek_balance = (
            self.provider == "deepseek" and self.config == bundled_config.resolve()
            and self.base_url in ("", "https://api.deepseek.com")
        )
        self.bin = os.environ.get("BOOKSMITH_OPENCODE_BIN") or "opencode"
        self.home = opencode_home()
        self.timeout = timeout or int_env("BOOKSMITH_AGENT_TIMEOUT", 1800)
        # 开始以后多久没有任何进展（事件、编译输出）就算挂住；开头和中途一样判
        self.idle_timeout = idle_timeout or int_env("BOOKSMITH_AGENT_IDLE_TIMEOUT", 300)
        # 启动后多久一个事件都没有就算"模型没响应"（正常情况几秒到几十秒就有第一个事件）
        self.first_event_timeout = int_env("BOOKSMITH_AGENT_FIRST_EVENT_TIMEOUT", 180)
        # 离任务总时限不到这么多秒时，不再开新的智能体会话
        self.min_session_seconds = int_env("BOOKSMITH_AGENT_MIN_SECONDS", 300)
        self.deadline = getattr(ctx, "deadline", None)
        self.web_search = web_search
        self.web_limit = web_limit or int_env("BOOKSMITH_WEBSEARCH_LIMIT", 25)
        perm = dict(permission or {})          # 追加的权限规则（OPENCODE_PERMISSION，覆盖配置里的同名项）
        if not web_search:
            bash = dict(perm.get("bash") or {})
            for rule in WEBSEARCH_RULES:
                bash[rule] = "deny"
            perm["bash"] = bash
        self.permission = perm or None
        self.log_dir = Path(ctx.out_dir) / "logs"
        self._n = 0

    # ------------------------------------------------------------ 准备 worktree
    def prepare(self, skills: list[str]) -> None:
        """把需要的技能复制到 worktree/.opencode/skills/，并把 .opencode/ 和编译产物加进 info/exclude。"""
        src_root = skills_dir()
        dst_root = self.workdir / ".opencode" / "skills"
        if dst_root.exists():
            shutil.rmtree(dst_root, ignore_errors=True)
        dst_root.mkdir(parents=True, exist_ok=True)
        missing = []
        for name in skills:
            src = src_root / name
            if not (src / "SKILL.md").is_file():
                missing.append(name)
                continue
            shutil.copytree(src, dst_root / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        ensure_excludes(self.workdir, DEFAULT_EXCLUDES)
        self.reset_websearch()
        if missing:
            self.ctx.log("准备", f"找不到技能（已跳过）：{', '.join(missing)}（技能目录 {src_root}）")
        else:
            self.ctx.log("准备", f"已加载技能：{', '.join(skills)}")

    # ------------------------------------------------------------ 环境
    def _env(self, key_dir: Path) -> dict:
        env = {k: os.environ[k] for k in PASS_ENV if k in os.environ}
        env["PATH"] = env.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
        env["LANG"] = env.get("LANG") or "C.UTF-8"
        h = self.home
        for sub in ("", ".config", ".local/share", ".cache", ".local/state"):
            (h / sub).mkdir(parents=True, exist_ok=True)
        env.update({
            "HOME": str(h),
            "XDG_CONFIG_HOME": str(h / ".config"),
            "XDG_DATA_HOME": str(h / ".local/share"),
            "XDG_CACHE_HOME": str(h / ".cache"),
            "XDG_STATE_HOME": str(h / ".local/state"),
            "OPENCODE_CONFIG": str(self.config),
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
            "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            # 模型在 bash 里 git commit 需要身份（隔离的 HOME 里没有 ~/.gitconfig）
            "GIT_AUTHOR_NAME": "BookSmith", "GIT_AUTHOR_EMAIL": "booksmith@localhost",
            "GIT_COMMITTER_NAME": "BookSmith", "GIT_COMMITTER_EMAIL": "booksmith@localhost",
            "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
            # 不读 /etc/gitconfig；git 设置走命令行级（safe.directory、关掉 hooks / fsmonitor 等，见 sandbox.py）
            "GIT_CONFIG_NOSYSTEM": "1",
            **git_config_env(),
        })
        self._key_dir = key_dir            # 隔离运行时要给隔离用户读（模型 Key 的临时文件在这里）
        if os.name == "nt":
            # OpenCode 使用的 Bun 在 Windows 上需要 SystemRoot 才能发起 HTTP 请求。
            env.update(SystemRoot=os.environ["SYSTEMROOT"], USERPROFILE=str(h),
                       TEMP=tempfile.gettempdir(), TMP=tempfile.gettempdir())
        if not self.oauth:
            # 内置插件里有 Copilot / ChatGPT 的登录插件：账号登录的运行必须加载它们，其余一律关掉
            env["OPENCODE_DISABLE_DEFAULT_PLUGINS"] = "1"
        if self.permission:
            env["OPENCODE_PERMISSION"] = json.dumps(self.permission)
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(self._model_config(key_dir))
        self._write_search_key(h)
        return env

    def _model_config(self, key_dir: Path) -> dict:
        if self.oauth:
            # 账号登录：凭据在 auth.json（见 _auth_file），由内置登录插件接管请求
            return {"model": self.model, "small_model": self.model}
        options = {}
        provider = {"options": options}
        if self.base_url:
            options["baseURL"] = self.base_url
        if self.provider in ("custom", "byok") and self.base_url:
            provider["npm"] = "@ai-sdk/openai-compatible"
            provider["models"] = {self.model_id: {"name": self.model_id, "tool_call": True}}
        elif self.provider == "deepseek" and self.cred and self.model_id != "deepseek-flash":
            provider["models"] = {self.model_id: {"name": self.model_id, "tool_call": True}}

        if self.api_key:
            key_file = key_dir / "model.key"
            self._write_secret(key_file, self.api_key)
            options["apiKey"] = "{file:" + key_file.resolve().as_posix() + "}"
        return {"model": self.model, "small_model": self.model, "provider": {self.provider: provider}}

    @staticmethod
    def _secret_dir(home: Path) -> Path:
        d = home / ".booksmith"
        d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
        return d

    @staticmethod
    def _write_secret(f: Path, key: str) -> None:
        if f.is_symlink():
            f.unlink()
        if not f.is_file() or f.read_text(encoding="utf-8").strip() != key:
            fd = os.open(str(f), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(key)
        try:
            os.chmod(f, 0o600)
        except OSError:
            pass

    # ------------------------------------------------------------ 账号登录的 auth.json
    def _auth_file(self) -> Path:
        return auth_file_path(self.home)

    def _write_auth(self) -> None:
        """账号登录：只写这一个人的这一条；其他运行确保没有残留。
        旁边再写一个「这份 auth.json 属于谁」的标记（不含令牌，只有 refresh 的哈希）：
        容器中途被杀时，worker 下次启动靠它把 OpenCode 轮换后的令牌存回原主（见 Worker.recover_leftover_auth）。"""
        f = self._auth_file()
        marker = auth_marker_path(self.home)
        if f.exists() or f.is_symlink():
            f.unlink()
        if marker.exists() or marker.is_symlink():
            marker.unlink()
        if self.oauth:
            f.parent.mkdir(parents=True, exist_ok=True)
            auth = self.oauth.get("auth") or {}
            self._write_secret(marker, json.dumps({
                "user_id": (self.ctx.task or {}).get("user_id"), "mode": self.oauth.get("mode"),
                "provider": self.provider, "account": self.oauth.get("account") or "",
                "account_id": auth.get("accountId") or "", "refresh_sha": refresh_hash(auth.get("refresh"))}))
            self._write_secret(f, json.dumps({self.provider: self.oauth["auth"]}))

    def _collect_auth(self) -> None:
        """运行后：OpenCode 可能刷新了令牌（ChatGPT 的 refresh token 会轮换），存回提交人的凭据，然后删掉文件。"""
        f = self._auth_file()
        try:
            if self.oauth:
                try:
                    entry = json.loads(f.read_text(encoding="utf-8")).get(self.provider)
                except (OSError, ValueError, AttributeError):
                    entry = None
                if isinstance(entry, dict) and entry.get("refresh") and entry != self.oauth["auth"]:
                    self.oauth["auth"] = entry
                    for v in entry.values():
                        if isinstance(v, str):
                            add_secret(v)
                    if self.save_cred:
                        try:
                            self.save_cred(self.oauth)
                        except Exception as e:  # 存不回去：下次可能要重新登录
                            self.ctx.log("准备", f"保存刷新后的登录信息失败：{e}")
        finally:
            for p in (f, auth_marker_path(self.home)):
                if p.exists() or p.is_symlink():
                    p.unlink()

    def _write_search_key(self, home: Path) -> None:
        d = self._secret_dir(home)
        tf = d / "tavily.key"
        tkey = os.environ.get("TAVILY_API_KEY", "").strip()
        if self.web_search and tkey:
            self._write_secret(tf, tkey)
        elif tf.exists() or tf.is_symlink():
            tf.unlink()            # 不允许检索的任务：连 key 文件都不留

    # ------------------------------------------------------------ 联网检索的次数与记录
    def _websearch_state(self) -> Path:
        return self._secret_dir(self.home) / "websearch.json"

    def reset_websearch(self) -> None:
        """每个任务开始时调用一次（prepare 里）：清零次数、写入上限。"""
        p = self._websearch_state()
        shutil.rmtree(p.parent / "extract-cache", ignore_errors=True)    # 页面缓存只在本任务内有效
        p.write_text(json.dumps({"limit": self.web_limit if self.web_search else 0, "used": 0, "log": []}),
                     encoding="utf-8")

    def websearch_stats(self) -> dict:
        try:
            st = json.loads(self._websearch_state().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            st = {}
        log = st.get("log") or []
        return {"enabled": self.web_search, "limit": st.get("limit", 0),
                "search": sum(1 for x in log if x.get("kind") == "search"),
                "extract": sum(1 for x in log if x.get("kind") == "extract"),
                "failed": sum(1 for x in log if not x.get("ok")),
                "log": [{"kind": x.get("kind"), "target": mask(str(x.get("target", ""))), "ok": bool(x.get("ok"))}
                        for x in log]}

    # ------------------------------------------------------------ 事件 → 进度
    def _emit(self, step: str, msg: str, level: str) -> None:
        """带类别写进度：tool=工具调用，say=模型说的话，think=模型的思考。网页按「简洁/思考/详细」三种视图筛选。"""
        try:
            self.ctx.log(step, msg, level)
        except TypeError:                     # 老的 log 回调只收两个参数
            self.ctx.log(step, msg)

    def _describe_tool(self, part: dict, step: str) -> None:
        tool = part.get("tool", "?")
        st = part.get("state", {}) or {}
        inp = st.get("input", {}) or {}
        status = st.get("status")
        rel = lambda p: os.path.relpath(p, self.workdir) if p and os.path.isabs(p) else (p or "")
        if tool in ("read",):
            msg = f"读 {rel(inp.get('filePath'))}"
        elif tool in ("edit", "write", "patch", "multiedit"):
            f = rel(inp.get("filePath"))
            msg = f"{'写' if tool == 'write' else '改'} {f}"
            if status == "completed" and f:
                self._edited.add(f)
        elif tool == "bash" and (inp.get("command") or "").startswith(f"python3 {WEBSEARCH_SCRIPT} "):
            cmd = (inp.get("command") or "").split(WEBSEARCH_SCRIPT, 1)[1].strip()
            what = "读网页" if cmd.startswith("extract") else "联网检索"
            msg = f"{what} {truncate(cmd.split(' ', 1)[1] if ' ' in cmd else cmd, 120)}"
            ex = (st.get("metadata") or {}).get("exit")
            if ex not in (None, 0):
                msg += f"（失败，返回 {ex}）"
        elif tool == "bash":
            msg = f"运行 {truncate(inp.get('command', ''), 120)}"
            ex = (st.get("metadata") or {}).get("exit")
            if ex not in (None, 0):
                msg += f"（返回 {ex}）"
        elif tool in ("grep", "glob"):
            msg = f"搜索 {truncate(inp.get('pattern', ''), 80)}"
        elif tool == "list":
            msg = f"列目录 {rel(inp.get('path'))}"
        elif tool == "skill":
            msg = f"读技能 {inp.get('name', '')}"
        elif tool == "todowrite" and status == "completed" and getattr(self.ctx, "plan", None):
            todos = [{"content": mask(truncate(str(t.get("content", "")), 200)),
                      "status": t.get("status") if t.get("status") in PLAN_STATUSES else "pending"}
                     for t in (inp.get("todos") or [])[:30] if isinstance(t, dict)]
            self.ctx.plan(todos)
            return
        elif tool in ("todowrite", "todoread"):
            todos = inp.get("todos") or []
            msg = "更新待办：" + "；".join(truncate(t.get("content", ""), 30) for t in todos[:5]) if todos else "更新待办"
        else:
            msg = f"{tool} {truncate(json.dumps(inp, ensure_ascii=False), 100)}"
        if status == "error":
            err = truncate(str(st.get("error", "")), 160)
            msg += f" —— 未执行：{err}"
        self._emit(step, mask(msg), "tool")

    # ------------------------------------------------------------ 时限与进展
    def _time_left(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.time()

    def _deadline_passed(self) -> bool:
        left = self._time_left()
        return left is not None and left <= 0

    def _workdir_activity(self) -> float:
        """工作目录里编译相关文件最近一次被改的时间（_build/ 下和顶层的 .log/.aux/.pdf）。"""
        newest = 0.0
        try:
            cands = list(self.workdir.glob("*.log")) + list(self.workdir.glob("*.aux")) + list(self.workdir.glob("*.pdf"))
            build = self.workdir / "_build"
            if build.is_dir():
                for i, p in enumerate(build.rglob("*")):
                    if i > 2000:
                        break
                    cands.append(p)
            for p in cands:
                try:
                    newest = max(newest, p.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            pass
        return newest

    # ------------------------------------------------------------ 超长提示词
    def _prompt_arg(self, prompt: str) -> str:
        """提示词不长就原样返回；超过 PROMPT_ARG_LIMIT 字节时把完整提示词写进 .opencode/task-prompt.md，
        返回开头一段加一句「先读完整说明」。.opencode/ 在 info/exclude 里，不会进提交；智能体只读不写。"""
        f = self.workdir / PROMPT_FILE
        raw = prompt.encode("utf-8")
        if len(raw) <= PROMPT_ARG_LIMIT:
            try:
                if f.is_file() or f.is_symlink():
                    f.unlink()             # 上一次的长提示词别留着，免得智能体读到旧任务
            except OSError:
                pass
            return prompt
        f.parent.mkdir(parents=True, exist_ok=True)
        if f.is_symlink():
            f.unlink()
        f.write_text(prompt, encoding="utf-8")
        head = raw[:PROMPT_HEAD_BYTES].decode("utf-8", errors="ignore")
        return (head + "\n\n……（任务说明太长，命令行里只放了开头这一段）\n\n"
                f"**完整的任务说明在 {PROMPT_FILE}，先读完再动手。**（用读文件工具读，它很长，可以分几段读。）")

    # ------------------------------------------------------------ 单次运行
    def _run_once(self, prompt: str, title: str, files: list[Path], step: str, env: dict) -> RunResult:
        self._n += 1
        self.log_dir.mkdir(parents=True, exist_ok=True)
        ev_path = self.log_dir / f"opencode-{self._n:02d}.jsonl"
        err_path = self.log_dir / f"opencode-{self._n:02d}.stderr.txt"
        # --thinking：把模型的思考过程也作为 reasoning 事件输出（网页「思考」视图要用；不加就没有）
        cmd = [self.bin, "run", "--format", "json", "--thinking", "--dir", str(self.workdir), "-m", self.model,
               "--title", title]
        for f in files:
            cmd += ["-f", str(f)]
        cmd += ["--", self._prompt_arg(prompt)]
        kw = {"start_new_session": True} if os.name == "posix" else {}
        t0 = time.time()
        res = RunResult(ok=False, events_path=ev_path)
        tokens = {"input": 0, "output": 0, "reasoning": 0, "cache_read": 0, "cache_write": 0}
        self._edited: set[str] = set()
        last_event = [time.time()]
        got_event = [False]
        finish_reason = [None]
        cur_texts: dict[str, str] = {}
        errors: list[str] = []
        # 隔离：OpenCode 和它启动的 bash / git / 编译都以隔离用户运行，读不到凭据目录、签名密钥、数据库（见 sandbox.py）
        sb = open_sandbox(self.ctx, self.workdir, home=self.home, data=data_dir())
        tavily_key = self.home / ".booksmith" / "tavily.key"
        if sb.active:
            kd = getattr(self, "_key_dir", None)
            if kd:
                sb.share(Path(kd), 0o750)
                sb.share(Path(kd) / "model.key", 0o640)
            if self.oauth:
                sb.handover(self._auth_file())   # OpenCode 刷新令牌后要自己 chmod 这个文件
            sb.handover(tavily_key, 0o600)       # websearch.py 只认属主自己的 0600 key 文件
            cmd = sb.wrap(cmd)
        try:
            proc = subprocess.Popen(cmd, cwd=str(self.workdir), env=env, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        except FileNotFoundError:
            res.error = f"找不到 OpenCode 可执行文件：{self.bin}"
            sb.__exit__(None, None, None)
            return res

        stderr_chunks: list[bytes] = []

        def read_err():
            assert proc.stderr
            for line in proc.stderr:
                stderr_chunks.append(line)

        def read_out():
            assert proc.stdout
            with ev_path.open("w", encoding="utf-8") as evf:
                for raw in proc.stdout:
                    last_event[0] = time.time()
                    got_event[0] = True
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    evf.write(mask(line) + "\n")
                    evf.flush()
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    try:
                        handle(ev)
                    except Exception as e:  # 解析失败不影响运行
                        self.ctx.log(step, f"（事件解析出错：{e}）")

        def handle(ev: dict) -> None:
            t = ev.get("type")
            part = ev.get("part") or {}
            if ev.get("sessionID") and not res.session_id:
                res.session_id = ev["sessionID"]
            if t == "step_start":
                res.steps += 1
                cur_texts.clear()
            elif t == "tool_use":
                res.tool_calls += 1
                if (part.get("state") or {}).get("status") == "error":
                    res.tool_errors += 1
                self._describe_tool(part, step)
            elif t == "text":
                txt = mask(part.get("text") or "")
                cur_texts[part.get("id", "")] = txt
                if txt.strip():
                    res.all_text.append(txt)
                    self._emit(step, truncate(txt.strip(), 800), "say")
            elif t == "reasoning":
                txt = mask(part.get("text") or "").strip()
                if txt:
                    self._emit(step, truncate(txt, 600), "think")
            elif t == "step_finish":
                tk = part.get("tokens") or {}
                tokens["input"] += int(tk.get("input") or 0)
                tokens["output"] += int(tk.get("output") or 0)
                tokens["reasoning"] += int(tk.get("reasoning") or 0)
                c = tk.get("cache") or {}
                tokens["cache_read"] += int(c.get("read") or 0)
                tokens["cache_write"] += int(c.get("write") or 0)
                res.cost += float(part.get("cost") or 0)
                finish_reason[0] = part.get("reason")
                if cur_texts:
                    res.text = "\n".join(v for v in cur_texts.values() if v.strip())
            elif t == "error":
                err = ev.get("error") or part.get("error") or ev
                msg = err.get("data", {}).get("message") if isinstance(err, dict) else None
                msg = msg or (err.get("message") if isinstance(err, dict) else None) or json.dumps(err, ensure_ascii=False)
                errors.append(mask(str(msg)))
                self.ctx.log(step, f"模型调用出错：{truncate(mask(str(msg)), 300)}")

        th_o = threading.Thread(target=read_out, daemon=True)
        th_e = threading.Thread(target=read_err, daemon=True)
        th_o.start()
        th_e.start()
        killed = None
        last_probe = 0.0
        try:
            while proc.poll() is None:
                if self.ctx.cancelled():
                    _kill_tree(proc)
                    if self._deadline_passed():
                        raise TaskTimedOut("任务总时限到了")
                    raise PipelineCancelled()
                now = time.time()
                if self._deadline_passed():
                    _kill_tree(proc)
                    raise TaskTimedOut("任务总时限到了")
                if now - t0 > self.timeout:
                    killed = f"超时（>{self.timeout}s）"
                    res.stalled = True
                    _kill_tree(proc)
                    break
                if not got_event[0] and now - t0 > min(self.first_event_timeout, self.idle_timeout):
                    killed = f"{int(now - t0)}s 内模型没有任何响应"
                    _kill_tree(proc)
                    break
                if got_event[0] and now - last_event[0] > self.idle_timeout:
                    # 工具事件要等工具结束才发：智能体自己在跑编译时看 _build/ 和日志有没有在动
                    if now - last_probe > 15:
                        last_probe = now
                        last_event[0] = max(last_event[0], self._workdir_activity())
                    if now - last_event[0] > self.idle_timeout:
                        killed = f"{self.idle_timeout}s 没有任何进展"
                        res.stalled = True
                        _kill_tree(proc)
                        break
                time.sleep(0.5)
        finally:
            if proc.poll() is None:              # 循环里意外出错（不是正常结束）：别把隔离用户的进程留在后台
                _kill_tree(proc)
            th_o.join(10)
            th_e.join(5)
            err_text = mask(b"".join(stderr_chunks).decode("utf-8", errors="replace"))
            err_path.write_text(err_text, encoding="utf-8")
            if self.oauth:
                sb.reclaim(self._auth_file())        # 刷新后的令牌改回服务可读，_collect_auth 才能存回去
            sb.discard(tavily_key)                   # 下次运行前 _env 会重新写
            sb.__exit__(None, None, None)

        res.returncode = proc.returncode
        res.seconds = time.time() - t0
        res.tokens = tokens
        res.edited_files = sorted(self._edited)
        res.no_response = not got_event[0]
        if killed:
            res.error = killed
        elif errors:
            res.error = errors[-1]
        elif proc.returncode != 0:
            res.error = f"opencode 返回码 {proc.returncode}：{truncate(err_text.strip()[-500:], 500)}"
        elif finish_reason[0] not in ("stop", "end_turn", None) and not res.text:
            res.error = f"会话没有正常结束（最后一步 reason={finish_reason[0]}）"
        elif res.steps == 0:
            res.error = "没有收到任何模型事件：" + truncate(err_text.strip()[-500:], 500)
        res.ok = res.error is None
        return res

    # ------------------------------------------------------------ 带重试
    def run(self, prompt: str, *, title: str, step: str = "智能体", files: list[Path] | None = None,
            retries: int = 2) -> RunResult:
        """新会话执行 prompt；失败（API 400、超时、无事件……）换新会话重试，最多 retries 次。"""
        files = [Path(f) for f in (files or [])]
        attempt = 0
        last: RunResult | None = None
        while True:
            attempt += 1
            left = self._time_left()
            if left is not None and left < self.min_session_seconds:
                # 快到总时限了：开了新会话也做不完，直接按超时收尾
                self._emit(step, f"离任务总时限只剩 {max(0, int(left))} 秒，不再开新的智能体会话", "warn")
                raise TaskTimedOut("剩下的时间不够再开一个智能体会话")
            p = prompt
            if last is not None:
                p = (f"（这是接着上一次的新会话。上一次会话中途出错：{truncate(last.error or '', 300)}。"
                     "工作目录里可能已经有上一次留下的部分改动：先用 git status 和 git diff 看清现状，"
                     "在此基础上继续完成，不要重复已经做完的部分。）\n\n" + prompt)
            self.ctx.log(step, f"启动 OpenCode 会话（{self.model}，第 {attempt} 次）" if attempt > 1
                         else f"启动 OpenCode 会话（{self.model}）")
            with tempfile.TemporaryDirectory(prefix="booksmith-model-") as key_dir:
                env = self._env(Path(key_dir))
                self._write_auth()
                try:
                    r = self._run_once(p, title if attempt == 1 else f"{title}（重试{attempt - 1}）", files, step, env)
                finally:
                    self._collect_auth()
            r.attempts = attempt
            self.usage.add(r)
            tk = r.tokens
            self.ctx.log(step, f"会话结束：{'成功' if r.ok else '失败'}，{r.steps} 步、{r.tool_calls} 次工具调用，"
                               f"用时 {int(r.seconds)}s，词元 入{tk.get('input', 0):,}/缓存{tk.get('cache_read', 0):,}"
                               f"/出{tk.get('output', 0):,}" + ("" if r.ok else f"；原因：{truncate(r.error or '', 200)}"))
            if r.ok and self.free_queue:
                _FREE_PREF.update(model=self.model, until=time.time() + 1800)
            # 免费模型一步都没走（没响应，或一开口就报服务器错误）、中途挂住或单次超时：
            # 这个免费模型现在不好用，换下一个，不在它上面原地重试（总时长由任务总时限兜底）
            if not r.ok and (r.no_response or r.steps == 0 or r.stalled) and self._next_free_model(step):
                attempt -= 1          # 换模型不算一次重试
                # 中途挂住的：工作目录里可能有半截改动，下一个模型的提示词要先交代清楚
                last = r if (r.steps > 0 or r.tool_calls > 0) else None
                continue
            if r.ok or attempt > retries:
                return r
            last = r
            time.sleep(min(10 * attempt, 30))

    def _next_free_model(self, step: str) -> bool:
        """免费模型没响应：换列表里的下一个。没有可换的返回 False。"""
        if not self.free_queue or self.model not in self.free_queue:
            return False
        i = self.free_queue.index(self.model)
        if i + 1 >= len(self.free_queue):
            self.ctx.log(step, "所有免费模型都没有响应。可以稍后重试，或在「我的模型」里配一个自己的模型。")
            return False
        old, self.model = self.model, self.free_queue[i + 1]
        self.provider, _, self.model_id = self.model.partition("/")
        if _FREE_PREF["model"] == old:
            _FREE_PREF.update(model=None, until=0.0)
        self.ctx.log(step, f"免费模型 {old.partition('/')[2]} 现在不可用（没响应或报错），换成 {self.model_id} 继续")
        return True
