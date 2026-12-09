"""真实流水线共用的小工具：路径与环境、秘密打码、编译、git、DeepSeek 余额、说明拼装。

环境变量（都有默认值，容器里一般不用改）：

| 变量 | 默认 | 含义 |
|---|---|---|
| BOOKSMITH_HOME | 本仓库根目录（容器里 /app） | 找 opencode/、skills/ 的基准 |
| BOOKSMITH_SKILLS_DIR | /skills 存在则用它，否则 $BOOKSMITH_HOME/skills | 技能来源（compose 只读挂载） |
| BOOKSMITH_OPENCODE_CONFIG | $BOOKSMITH_HOME/opencode/opencode.json | OpenCode 配置 |
| BOOKSMITH_OPENCODE_BIN | opencode | OpenCode 可执行文件 |
| BOOKSMITH_OPENCODE_HOME | $DATA_DIR/opencode | OpenCode 的 HOME/XDG 目录（会话库、日志、缓存） |
| BOOKSMITH_MODEL | deepseek/deepseek-flash | provider/model |
| BOOKSMITH_BUILD_PREFIX | 空 | 编译命令前缀。容器里为空（直接 sh tools/build_linux.sh）；
|                        |    | 在宿主机调试时可设成 `docker run --rm -v {workdir}:/book -w /book --user 1000:1000 -e HOME=/tmp booksmith-base` |
| BOOKSMITH_PPTMASTER_DIR | /opt/ppt-master | PPT Master 仓库位置 |
| BOOKSMITH_AGENT_TIMEOUT | 1800 | 单次 OpenCode 运行的超时（秒） |
| BOOKSMITH_AGENT_IDLE_TIMEOUT | 300 | OpenCode 开始以后多久没有任何进展算挂住（秒） |
| BOOKSMITH_AGENT_MIN_SECONDS | 300 | 离任务总时限不到这么多秒就不再开新会话 |
| BOOKSMITH_TASK_TIMEOUT | 5400 | 整个任务（含编译）的总时限（秒），到点记为失败、保留分支 |
| BOOKSMITH_BUILD_TIMEOUT | 1800 | 单次编译的超时（秒） |
| BOOKSMITH_SANDBOX | auto | 智能体和编译是否换成隔离用户运行（auto / off / required，见 sandbox.py） |
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from ..base import Ctx, PipelineCancelled

REPO_ROOT = Path(__file__).resolve().parents[3]          # BookSmith/

# ---------------------------------------------------------------- 路径
def env_path(name: str, default: Path) -> Path:
    v = os.environ.get(name, "").strip()
    return Path(v) if v else default


def booksmith_home() -> Path:
    return env_path("BOOKSMITH_HOME", REPO_ROOT)


def skills_dir() -> Path:
    v = os.environ.get("BOOKSMITH_SKILLS_DIR", "").strip()
    if v:
        return Path(v)
    if Path("/skills").is_dir():
        return Path("/skills")
    return booksmith_home() / "skills"


def data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "/data")).absolute()


def pptmaster_dir() -> Path:
    return env_path("BOOKSMITH_PPTMASTER_DIR", Path("/opt/ppt-master"))


def int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


# ---------------------------------------------------------------- 秘密打码
_SECRET_RE = re.compile(r"(sk-|tvly-|ghp_|gho_|ghu_|github_pat_)[A-Za-z0-9_\-]{6,}")
_EXTRA_SECRETS: set[str] = set()     # 当前任务提交人自己的 Key / 令牌（OpenCodeRunner 登记）


def add_secret(value: str) -> None:
    if value and len(value) >= 8:
        _EXTRA_SECRETS.add(value)


def mask(text: str) -> str:
    """隐藏已配置的模型和检索密钥，以及日志中其他疑似密钥的片段。"""
    if not text:
        return text
    for name in ("BOOKSMITH_MODEL_API_KEY", "DEEPSEEK_API_KEY", "TAVILY_API_KEY"):
        key = os.environ.get(name, "").strip()
        if len(key) >= 8:
            text = text.replace(key, "***")
    for key in list(_EXTRA_SECRETS):
        text = text.replace(key, "***")
    return _SECRET_RE.sub(lambda m: m.group(1) + "***", text)


# ---------------------------------------------------------------- 取消检查
def check_cancel(ctx: Ctx) -> None:
    if ctx.cancelled():
        raise PipelineCancelled()


# ---------------------------------------------------------------- 任务参数
def task_params(ctx: Ctx) -> dict:
    p = ctx.task.get("params")
    if isinstance(p, dict):
        return p
    try:
        return json.loads(ctx.task.get("params_json") or "{}")
    except (TypeError, ValueError):
        return {}


def task_chapter(ctx: Ctx) -> int | None:
    v = task_params(ctx).get("chapter")
    if v in (None, ""):
        # 退而求其次：从需求里找“第 N 章”
        m = re.search(r"第\s*([1-9]\d?)\s*章", (ctx.task.get("request") or "") + (ctx.task.get("title") or ""))
        return int(m.group(1)) if m else None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- 子进程（可取消、可超时）
@dataclass
class ProcResult:
    rc: int
    output: str
    seconds: float
    timed_out: bool = False


def _kill_tree(proc: subprocess.Popen) -> None:
    """杀整个进程组。隔离运行的进程属于另一个用户，直接 kill 会 EPERM，kill_group 会借隔离程序去杀。"""
    from .sandbox import kill_group
    try:
        if os.name == "posix":
            kill_group(proc.pid, signal.SIGTERM)
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                kill_group(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


# ---------------------------------------------------------------- 子进程环境（不带秘密）
# 名字里带这些词的变量一律不传：模型 Key、Tavily Key、SECRET_KEY、各种令牌和密码
_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE|AUTH|PRIVATE", re.I)
# 可能带令牌的仓库远程地址、模型服务地址（可能写成 https://user:token@host）
_DROP_NAMES = {"BOOK_GIT_REMOTE", "BOOKSMITH_MODEL_BASE_URL", "GIT_ASKPASS", "SSH_ASKPASS", "SSH_AUTH_SOCK"}
_URL_CRED_RE = re.compile(r"[a-z][a-z0-9+.-]*://[^/\s@]+@", re.I)


def subprocess_env(base: dict | None = None) -> dict:
    """流水线自己发起的子进程（编译、PPT 生成脚本）用的环境：从服务的环境里去掉秘密。
    PATH、LANG、TZ、TEXINPUTS、BOOKSMITH_PPTMASTER_* 这类编译和导出要用的照常传下去。"""
    env = {}
    for k, v in (os.environ if base is None else base).items():
        if (_SECRET_NAME_RE.search(k) or k in _DROP_NAMES or "REMOTE" in k.upper()
                or _URL_CRED_RE.search(v or "")):
            continue
        env[k] = v
    # TeX 写文件只许写当前目录 / 输出目录下、不许写点文件（texmf.cnf 默认就是 p，这里钉死）。
    # 读文件没有对应的开关：TeX Live 2026 起 openin_any 已是空操作，读的限制靠隔离用户（sandbox.py）。
    env["openout_any"] = "p"
    return env


def opencode_home() -> Path:
    return env_path("BOOKSMITH_OPENCODE_HOME", data_dir() / "opencode").resolve()


def run_proc(cmd: list[str] | str, cwd: Path, ctx: Ctx | None = None, timeout: int = 1800,
             env: dict | None = None, shell: bool = False, sandbox: bool | None = None) -> ProcResult:
    """运行命令，合并 stdout/stderr；每秒检查一次取消；超时杀整个进程组。
    env=None：用 subprocess_env()（不带 Key、令牌等秘密）。
    sandbox=None：有任务 worktree（ctx.workdir）时以隔离用户运行（见 sandbox.py），处理的是智能体写的内容。"""
    from .sandbox import open_sandbox
    if env is None:
        env = subprocess_env()
    workdir = getattr(ctx, "workdir", None) if ctx is not None else None
    if sandbox is None:
        sandbox = workdir is not None and not shell and isinstance(cmd, list)
    sb = open_sandbox(ctx, Path(workdir), home=opencode_home(), data=data_dir()) if sandbox and workdir else None
    if sb is not None and sb.active:
        cmd = sb.wrap(cmd)
        env = sb.env(env)
    try:
        return _run_proc(cmd, cwd, ctx, timeout, env, shell)
    finally:
        if sb is not None:
            sb.__exit__(None, None, None)


def _run_proc(cmd, cwd: Path, ctx: Ctx | None, timeout: int, env: dict | None, shell: bool) -> ProcResult:
    t0 = time.time()
    kw = {"start_new_session": True} if os.name == "posix" else {}
    proc = subprocess.Popen(cmd, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, env=env, shell=shell, **kw)
    chunks: list[bytes] = []

    import threading

    def reader():
        assert proc.stdout
        for line in proc.stdout:
            chunks.append(line)

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    timed_out = False
    try:
        while proc.poll() is None:
            if ctx is not None and ctx.cancelled():
                _kill_tree(proc)
                th.join(2)
                raise PipelineCancelled()
            if time.time() - t0 > timeout:
                timed_out = True
                _kill_tree(proc)
                break
            time.sleep(0.5)
    finally:
        if proc.poll() is None:      # 意外出错退出循环：同样杀掉（隔离用户的进程要借 kill_group 才杀得掉）
            _kill_tree(proc)
    th.join(5)
    out = b"".join(chunks).decode("utf-8", errors="replace")
    return ProcResult(proc.returncode if proc.returncode is not None else -9, mask(out),
                      time.time() - t0, timed_out)


# ---------------------------------------------------------------- 编译
@dataclass
class BuildResult:
    ok: bool              # 返回码 0
    rc: int
    output: str           # 完整输出（已打码）
    summary: str          # 错误摘要段落
    pdf: Path | None
    seconds: float
    log_path: Path | None = None
    target: str = ""

    @property
    def usable(self) -> bool:
        """有 PDF（rc 0 或 2：生成了 PDF 但有缺字/未定义引用）。"""
        return self.pdf is not None and self.pdf.is_file()


def build_cmd(workdir: Path, args: list[str]) -> list[str]:
    prefix = os.environ.get("BOOKSMITH_BUILD_PREFIX", "").strip()
    base = ["sh", "tools/build_linux.sh", *args]
    if not prefix:
        return base
    return shlex.split(prefix.replace("{workdir}", str(workdir))) + base


def extract_summary(output: str) -> str:
    i = output.find("错误摘要")
    if i >= 0:
        j = output.rfind("\n", 0, i)
        return output[j + 1:].strip()[-4000:]
    return output.strip()[-3000:]


def build(ctx: Ctx, workdir: Path, *, chapter: int | None = None, file: str | None = None,
          timeout: int | None = None) -> BuildResult:
    """chapter=None 且 file=None → 全书；chapter=N → 单章；file=路径 → 独立文档（习题等）。"""
    timeout = timeout or int_env("BOOKSMITH_BUILD_TIMEOUT", 1800)
    if file:
        args, target = ["--file", file], file
        stem = Path(file)
        pdf = workdir / stem.with_suffix(".pdf")
        log = workdir / stem.with_suffix(".log")
    elif chapter is not None:
        args, target = ["--chapter", str(chapter)], f"第 {chapter} 章"
        pdf = workdir / "_build" / f"ch{chapter}" / f"ch{chapter}.pdf"
        log = workdir / "_build" / f"ch{chapter}" / f"ch{chapter}.log"
    else:
        args, target = [], "全书"
        pdf = workdir / "main.pdf"
        log = workdir / "main.log"
    if pdf.exists():
        try:
            pdf.unlink()
        except OSError:
            pass
    # 编译的是智能体写的 TeX：以隔离用户运行，\input{/data/...} 之类读不到服务器上的秘密。
    # 设了 BOOKSMITH_BUILD_PREFIX（宿主机上借 docker run 调试）时不隔离：那是另一套环境。
    prefixed = bool(os.environ.get("BOOKSMITH_BUILD_PREFIX", "").strip())
    r = run_proc(build_cmd(workdir, args), workdir, ctx, timeout=timeout, sandbox=not prefixed)
    out = r.output
    if r.timed_out:
        out += f"\n编译超时（>{timeout}s），已终止。"
    # 脚本最后一行通常写出 PDF 路径；--file 的输出位置以脚本为准
    m = re.search(r"PDF：(\S+\.pdf)", out)
    if m and not pdf.is_file():
        cand = Path(m.group(1))
        parts = cand.parts
        # 容器里打印的是 /book/...，宿主机上要映射回 workdir：依次去掉前缀试
        for k in range(len(parts)):
            c = cand if k == 0 and cand.is_absolute() else workdir / Path(*parts[k:])
            if c.is_file():
                pdf, log = c, c.with_suffix(".log")
                break
    try:
        logs = Path(ctx.out_dir) / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        n = len(list(logs.glob("build-*.txt"))) + 1
        tag = re.sub(r"[^0-9A-Za-z]+", "_", file or (f"ch{chapter}" if chapter is not None else "full")).strip("_")
        (logs / f"build-{n:02d}-{tag}.txt").write_text(out, encoding="utf-8")
    except OSError:
        pass
    return BuildResult(ok=(r.rc == 0 and not r.timed_out), rc=r.rc, output=out,
                       summary=extract_summary(out), pdf=pdf if pdf.is_file() else None,
                       seconds=r.seconds, log_path=log if log.is_file() else None, target=target)


# ---------------------------------------------------------------- git
def git(workdir: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    from ...bookrepo import git as _git
    return _git(list(args), workdir, check=check)


def base_branch() -> str:
    return os.environ.get("BOOK_BASE_BRANCH", "master").strip() or "master"


def merge_base(workdir: Path) -> str:
    p = git(workdir, "merge-base", "HEAD", base_branch())
    return p.stdout.strip() if p.returncode == 0 else base_branch()


def head(workdir: Path) -> str:
    return git(workdir, "rev-parse", "HEAD").stdout.strip()


def commit_all(workdir: Path, message: str) -> bool:
    from ...bookrepo import BookRepo
    return BookRepo.commit_all(workdir, message)


def ensure_excludes(workdir: Path, patterns: list[str]) -> None:
    """把模式写进仓库的 info/exclude（worktree 共享主仓库的这个文件），不进提交、不改 .gitignore。"""
    p = git(workdir, "rev-parse", "--git-path", "info/exclude")
    if p.returncode != 0:
        return
    path = Path(p.stdout.strip())
    if not path.is_absolute():
        path = workdir / path
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    have = set(old.splitlines())
    add = [x for x in patterns if x not in have]
    if add:
        with path.open("a", encoding="utf-8", newline="\n") as f:
            if old and not old.endswith("\n"):
                f.write("\n")
            f.write("# BookSmith（流水线自动添加，勿提交）\n" if "# BookSmith" not in old else "")
            f.write("\n".join(add) + "\n")


# 编译产物、技能副本等，绝不进书稿提交
DEFAULT_EXCLUDES = [
    ".opencode/", "_build/", "*.aux", "*.log", "*.toc", "*.out", "*.synctex.gz", "*.idx", "*.ind",
    "*.ilg", "*.fls", "*.fdb_latexmk", "*.xdv", "main.pdf", "exercises/**/*.pdf",
    "slides/**/*.pptx", "slides/**/*.pdf", "slides/**/_work/", "chapters/*/build/",
    # Beamer / BibTeX / biblatex 的中间文件（课件和参考文献编译会留下）
    "*.nav", "*.snm", "*.vrb", "*.bbl", "*.blg", "*.bcf", "*.run.xml", "*.lof", "*.lot",
]


# ---------------------------------------------------------------- DeepSeek 余额（估算花费）
def deepseek_balance(key: str) -> float | None:
    if not key:
        return None
    try:
        req = urllib.request.Request("https://api.deepseek.com/user/balance",
                                     headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        for b in data.get("balance_infos", []):
            if b.get("currency") == "CNY":
                return float(b.get("total_balance"))
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- 产物
def copy_artifact(src: Path, out_dir: Path, name: str, kind: str) -> dict | None:
    if not src or not Path(src).is_file():
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / name
    if Path(src).resolve() != dst.resolve():
        shutil.copyfile(src, dst)
    return {"name": name, "path": str(dst), "kind": kind}


def write_artifact(out_dir: Path, name: str, text: str, kind: str = "md") -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / name
    p.write_text(mask(text), encoding="utf-8")
    return {"name": name, "path": str(p), "kind": kind}


def fmt_seconds(s: float) -> str:
    s = int(s)
    return f"{s // 60} 分 {s % 60} 秒" if s >= 60 else f"{s} 秒"


def truncate(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


USD_CNY = 7.2   # 估算用的汇率，只用来给人看个大概


@dataclass
class Usage:
    """累计一个任务里所有 OpenCode 运行的词元与花费。"""
    runs: int = 0
    input: int = 0
    output: int = 0
    reasoning: int = 0
    cache_read: int = 0
    cost_usd: float = 0.0
    balance_before: float | None = None
    balance_after: float | None = None
    seconds: float = 0.0
    web: dict | None = None            # 联网检索统计（OpenCodeRunner.websearch_stats()），None = 本任务不允许检索
    billing: str = ""                  # 谁付钱：free（OpenCode 免费模型）/ key / copilot / chatgpt（提交人自己的）/ server

    def add(self, r) -> None:
        self.runs += 1
        t = r.tokens
        self.input += t.get("input", 0)
        self.output += t.get("output", 0)
        self.reasoning += t.get("reasoning", 0)
        self.cache_read += t.get("cache_read", 0)
        self.cost_usd += r.cost
        self.seconds += r.seconds

    def spent_cny(self) -> float | None:
        if self.balance_before is None or self.balance_after is None:
            return None
        return round(self.balance_before - self.balance_after, 2)

    def markdown(self) -> str:
        spent = self.spent_cny()
        lines = [
            f"- 模型调用：{self.runs} 次会话，用时 {fmt_seconds(self.seconds)}",
            f"- 词元：输入 {self.input:,}（缓存命中 {self.cache_read:,}）、输出 {self.output:,}（其中思考 {self.reasoning:,}）",
        ]
        if self.billing == "free":
            lines.append("- 费用：用的是 OpenCode 免费模型，不花钱")
        elif self.billing in ("copilot", "chatgpt"):
            lines.append(f"- 费用：用提交人自己的 {'Copilot' if self.billing == 'copilot' else 'ChatGPT'} 账号额度")
        elif self.cost_usd:
            lines.append(f"- 费用：约 {self.cost_usd * USD_CNY:.2f} 元（按模型公开价估算，记在"
                         + ("提交人自己的 Key" if self.billing == "key" else "服务器配置的 Key") + " 上）")
        elif spent is not None:
            lines.append(f"- 费用：约 {spent:.2f} 元")
        w = self.web
        if w is not None:
            n = w.get("search", 0) + w.get("extract", 0)
            lines.append(f"- 联网检索（Tavily）：{n} 次（检索 {w.get('search', 0)}、读网页 {w.get('extract', 0)}"
                         + (f"，其中失败 {w['failed']}" if w.get("failed") else "") + f"；本任务上限 {w.get('limit', 0)}）")
            for x in (w.get("log") or [])[:40]:
                tag = "检索" if x.get("kind") == "search" else "读网页"
                lines.append(f"  - {tag}：{truncate(str(x.get('target', '')), 160)}" + ("" if x.get("ok") else "（失败）"))
        return "\n".join(lines)

    def as_dict(self) -> dict:
        return {"runs": self.runs, "input": self.input, "output": self.output, "reasoning": self.reasoning,
                "cache_read": self.cache_read, "cost_usd": round(self.cost_usd, 5),
                "spent_cny": self.spent_cny(), "seconds": round(self.seconds),
                **({"web_search": self.web.get("search", 0), "web_extract": self.web.get("extract", 0),
                    "web_failed": self.web.get("failed", 0)} if self.web is not None else {})}
