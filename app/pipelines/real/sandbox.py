"""智能体隔离：OpenCode（及它启动的所有子进程）和流水线发起的编译换成另一个用户（默认 uid 1001）运行。

为什么是换用户（2026-12-09 在树莓派上查过）：
- 内核没编进 Landlock（`# CONFIG_SECURITY_LANDLOCK is not set`，landlock_create_ruleset 返回 ENOSYS），
  活动 LSM 只有 capability，AppArmor 没启用；
- 容器不是 root、没有 CAP_SYS_ADMIN，Docker 默认 seccomp 下 unshare(CLONE_NEWUSER) 返回 EPERM，bwrap 用不了；
- TeX Live 2026 把 openin_any 改成了空操作（texmf.cnf 原文："as of 2026, openin_any no longer has any effect"），
  `\\input{/绝对路径}`、`\\openin` 在任何设置下都能读；
所以只剩 uid：服务（uid 1000）的凭据目录 0700、签名密钥和数据库 0600，换成 uid 1001 后内核直接拒绝；
别的用户的 /proc/<pid>/environ、mem、fd 也读不到（实测 Permission denied）。

做法：
- 镜像里装一个 setuid 小程序（scripts/bs_sandbox.c → /usr/local/libexec/booksmith/bs-sandbox），
  只接受服务用户调用，换成固定的 uid 1001 / gid 1000、设 no_new_privs、umask 002，再 exec 目标命令。
  智能体和服务同组（gid 1000），这样双方都能读写 worktree、清理对方建的文件；所以真正要保密的文件必须
  只给属主（0600 / 0700），组权限一律不给。
- 每次启动隔离进程前（prepare）：
  - 收紧 DATA_DIR：目录本身去掉组写；直接放在里面的文件（数据库、备份、secret_key、日志）改 0600；
    子目录改 0700，只有 worktrees（0750）和 OpenCode 的 HOME（组可读写）例外；
    worktrees 下当前任务的目录 01770（组可写 + sticky，智能体换不掉 .git 指针文件），其他任务的目录 0700；
  - 当前 worktree 整棵树给组读写；书稿主仓库的 .git 里只放开提交需要的部分（objects 下的目录、
    当前分支的 refs/logs、当前 worktree 的元数据），config、hooks、info、packed-refs、其他 worktree 的元数据
    以及主克隆的工作区一律去掉组写——否则智能体写 hooks 或 core.fsmonitor，服务或宿主机下次跑 git 时就会执行它；
  - OpenCode 的 HOME 给组读写（会话库、缓存、字体缓存都在这里）。
- 运行结束后（finish）：核对 worktree 的 .git 指针、元数据里的 commondir / gitdir 没被换掉，换了就改回并记一条提醒。
- 服务杀不了别的用户的进程（kill 返回 EPERM）：kill_group 遇到 EPERM 就借 bs-sandbox 以同一身份去杀。
- 开发机（Windows）、没装 bs-sandbox 的环境：自动降级为不隔离，在任务进度里记一条提醒（Windows 上不提醒）。

环境变量：
| 变量 | 默认 | 含义 |
|---|---|---|
| BOOKSMITH_SANDBOX | auto | auto：能用就用，不能用就降级并提醒；off：不隔离；required：不能隔离就不跑任务 |
| BOOKSMITH_SANDBOX_HELPER | /usr/local/libexec/booksmith/bs-sandbox | 隔离程序位置 |
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
from pathlib import Path

DEFAULT_HELPER = "/usr/local/libexec/booksmith/bs-sandbox"
_HEX2 = re.compile(r"^[0-9a-f]{2}$")

# 智能体（含它跑的 git）要用的 git 设置：经环境变量传给 git，属于"命令行级"配置，书稿仓库里的 config 改不掉它。
# safe.directory：仓库属主是服务用户，没有它 git 会报 dubious ownership；
# core.sharedRepository=group：新建的对象目录组可写，服务和智能体都能继续写；
# 其余几项关掉会执行外部程序或后台改仓库的功能（提交后的自动维护会去锁 .git/packed-refs，隔离用户没有这个权限）。
AGENT_GIT_CONFIG = (("safe.directory", "*"), ("core.sharedRepository", "group"), ("gc.auto", "0"),
                    ("maintenance.auto", "false"), ("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"))


def git_config_env(pairs=AGENT_GIT_CONFIG) -> dict:
    env = {"GIT_CONFIG_COUNT": str(len(pairs))}
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = k
        env[f"GIT_CONFIG_VALUE_{i}"] = v
    return env


def mode() -> str:
    m = os.environ.get("BOOKSMITH_SANDBOX", "").strip().lower()
    return m if m in ("auto", "off", "required") else "auto"


def helper_path() -> str:
    return os.environ.get("BOOKSMITH_SANDBOX_HELPER", "").strip() or DEFAULT_HELPER


class SandboxUnavailable(RuntimeError):
    pass


# ---------------------------------------------------------------- 能不能用（结果缓存）
_PROBE: dict = {}


def probe(refresh: bool = False) -> tuple[bool, str, int | None]:
    """(能用, 不能用的原因, 隔离用户的 uid)。"""
    if refresh or "r" not in _PROBE:
        _PROBE["r"] = _probe()
    return _PROBE["r"]


def _probe() -> tuple[bool, str, int | None]:
    if os.name != "posix":
        return False, "不是 Linux（开发机），不做隔离", None
    if mode() == "off":
        return False, "BOOKSMITH_SANDBOX=off，已关闭隔离", None
    h = helper_path()
    try:
        st = os.stat(h)
    except OSError:
        return False, f"找不到隔离程序 {h}（镜像需要按新 Dockerfile 重建）", None
    if st.st_uid != 0 or not st.st_mode & stat.S_ISUID:
        return False, f"{h} 不是 root 属主的 setuid 程序", None
    if os.getuid() == 0:
        return False, "服务以 root 运行，隔离程序只接受服务用户", None
    try:
        p = subprocess.run([h, "id", "-u"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"隔离程序启动失败：{e}", None
    out = (p.stdout or "").strip()
    if p.returncode != 0 or not out.isdigit():
        return False, f"隔离程序自检失败：{(p.stderr or out).strip()[:200]}", None
    uid = int(out)
    if uid == os.getuid() or uid == 0:
        return False, f"隔离程序换出的 uid 是 {uid}，没有起到隔离作用", None
    return True, "", uid


def _uid_of(path) -> int | None:
    try:
        return os.lstat(path).st_uid
    except OSError:
        return None


# ---------------------------------------------------------------- 杀进程组
def kill_group(pgid: int, sig: int) -> bool:
    """杀整个进程组。隔离用户的进程服务直接杀不了（EPERM），借 bs-sandbox 以同一身份去杀。返回是否发出了信号。"""
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        ok, _, _ = probe()
        if not ok:
            return False
        try:
            p = subprocess.run([helper_path(), sys.executable, "-I", "-c",
                                "import os,sys; os.killpg(int(sys.argv[1]), int(sys.argv[2]))", str(pgid), str(int(sig))],
                               capture_output=True, timeout=15, stdin=subprocess.DEVNULL)
            return p.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


# ---------------------------------------------------------------- 服务接手前：隔离用户建的文件补上组读写
# 以隔离用户运行：把它自己建的目录补 g+rwx、文件补 g+rw（属主可执行的同时 g+x）；不跟随符号链接，别人的文件不动。
_HAND_BACK_CODE = """import os,stat,sys
me=os.getuid()
def fix(p,isdir):
    try:
        st=os.lstat(p)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or st.st_uid!=me:
        return
    m=stat.S_IMODE(st.st_mode)
    n=m|(0o070 if isdir else 0o060)
    if not isdir and m&0o100:
        n|=0o010
    if n!=m:
        try:
            os.chmod(p,n)
        except OSError:
            pass
for root in sys.argv[1:]:
    for d,ds,fs in os.walk(root,onerror=lambda e:None,followlinks=False):
        fix(d,True)
        for f in fs:
            fix(os.path.join(d,f),False)
"""


def hand_back(*paths) -> None:
    """服务要在这些目录里自己动手之前调用（提交半成品、合并主干、审稿后 reset/clean、删 worktree）：
    智能体（隔离用户）偶尔会建出只有它自己能读写的文件或目录（0600/0700，比如先写临时文件再改名），
    服务虽然同组也读不了、删不掉，git add / reset / worktree remove 就会报权限错误。这里借 bs-sandbox 以隔离用户
    给它自己的文件补上组读写。别的任务的 worktree 根目录可能被收紧成 0700（见 _harden_data），先给组放开读和进入。
    不能隔离（开发机、没装隔离程序）时什么都不做。"""
    ok, _, _ = probe()
    if not ok:
        return
    roots = []
    for p in paths:
        if not p:
            continue
        p = Path(p)
        if p.is_dir() and not p.is_symlink():
            _chmod(p, add=0o050)
            roots.append(str(p))
    if not roots:
        return
    try:
        subprocess.run([helper_path(), sys.executable, "-I", "-c", _HAND_BACK_CODE, *roots],
                       capture_output=True, timeout=300, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        pass


# ---------------------------------------------------------------- 改权限的小工具（只改自己的文件，不跟随符号链接）
def _chmod(p, *, add: int = 0, remove: int = 0, exact: int | None = None, mirror_x: bool = False) -> None:
    try:
        st = os.lstat(p)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode) or st.st_uid != os.getuid():
        return
    m = stat.S_IMODE(st.st_mode)
    if exact is not None:
        new = exact
    else:
        new = (m | add) & ~remove
        if mirror_x and m & 0o100:
            new |= 0o010
    if new != m:
        try:
            os.chmod(p, new)
        except OSError:
            pass


def _walk(root: Path):
    """os.walk，不跟随符号链接；读不了的目录跳过。"""
    return os.walk(root, topdown=True, onerror=lambda e: None, followlinks=False)


def _grant_tree(root: Path, skip: set[str] = frozenset()) -> None:
    """整棵树给组读写（目录 g+rwx，文件 g+rw，属主可执行的文件同时 g+x）。"""
    for d, dirs, files in _walk(root):
        _chmod(d, add=0o070)
        for f in files:
            p = os.path.join(d, f)
            if p in skip:
                continue
            _chmod(p, add=0o060, mirror_x=True)


def _revoke_tree(root: Path, prune: set[str] = frozenset()) -> None:
    """整棵树去掉组和其他人的写权限（prune 里的目录不进去）。"""
    for d, dirs, files in _walk(root):
        _chmod(d, remove=0o022)
        dirs[:] = [x for x in dirs if os.path.join(d, x) not in prune]
        for f in files:
            _chmod(os.path.join(d, f), remove=0o022)


# ---------------------------------------------------------------- 一次隔离运行
class Sandbox:
    """with open_sandbox(...) as sb: cmd = sb.wrap(cmd)；sb.active 为 False 时什么都不做。"""

    def __init__(self, ctx=None, workdir: Path | None = None, *, home: Path | None = None,
                 data: Path | None = None, active: bool = False, uid: int | None = None):
        self.ctx = ctx
        self.workdir = Path(workdir).resolve() if workdir else None
        self.home = Path(home).resolve() if home else None
        self.data = Path(data).resolve() if data else None
        self.active = active
        self.uid = uid
        self.notes: list[str] = []
        self._snap: dict[str, bytes | None] = {}

    # ---- 命令与环境
    def wrap(self, cmd: list[str]) -> list[str]:
        return [helper_path(), *cmd] if self.active else list(cmd)

    def env(self, env: dict) -> dict:
        """隔离进程的环境：HOME 指到组可写的 OpenCode HOME（字体缓存等），加上 git 设置。"""
        if not self.active:
            return env
        env = dict(env)
        if self.home:
            env["HOME"] = str(self.home)
        env.update(git_config_env())
        return env

    # ---- 运行前
    def prepare(self) -> None:
        if not self.active:
            return
        if self.data and self.data.is_dir():
            self._harden_data()
        if self.home:
            self.home.mkdir(parents=True, exist_ok=True)
            _grant_tree(self.home)
        if self.workdir and self.workdir.is_dir():
            self._grant_worktree()

    def _harden_data(self) -> None:
        data = self.data
        _chmod(data, remove=0o022)
        keep = {}
        if self.home and self.home.parent == data:
            keep[self.home.name] = None              # 下面 _grant_tree 处理
        wt_root = self.workdir.parent if self.workdir and self.workdir.parent.parent == data else None
        if wt_root is not None:
            keep[wt_root.name] = 0o750
        try:
            children = list(os.scandir(data))
        except OSError:
            return
        for e in children:
            try:
                if e.is_symlink():
                    continue
                if e.is_file():
                    _chmod(e.path, exact=0o600)      # 数据库及其 -wal/-shm、备份、secret_key、日志
                elif e.is_dir():
                    if e.name in keep:
                        if keep[e.name] is not None:
                            _chmod(e.path, exact=keep[e.name])
                    else:
                        _chmod(e.path, exact=0o700)  # credentials、tasks、uploads、slide-templates……
            except OSError:
                continue
        if wt_root is not None:
            for e in os.scandir(wt_root):
                if e.is_dir(follow_symlinks=False) and Path(e.path).resolve() != self.workdir:
                    _chmod(e.path, exact=0o700)      # 别的任务的 worktree：进不去

    def _git_paths(self) -> tuple[Path, Path, str] | None:
        try:
            p = subprocess.run(["git", "-C", str(self.workdir), "rev-parse", "--path-format=absolute",
                                "--git-dir", "--git-common-dir", "--symbolic-full-name", "HEAD"],
                               capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        lines = (p.stdout or "").splitlines()
        if p.returncode != 0 or len(lines) < 3:
            return None
        return Path(lines[0]).resolve(), Path(lines[1]).resolve(), lines[2].strip()

    def _grant_worktree(self) -> None:
        wd = self.workdir
        dotgit = wd / ".git"
        _grant_tree(wd, skip={str(dotgit)})
        _chmod(wd, exact=0o1770)                    # sticky：智能体能新建、改文件，但删不掉、换不掉服务的文件（.git 指针）
        _chmod(dotgit, exact=0o644)
        gp = self._git_paths()
        if gp is None:
            return
        gitdir, common, ref = gp
        self._snapshot(dotgit, gitdir / "commondir", gitdir / "gitdir", gitdir / "config.worktree")
        if gitdir == common:                         # 不是 linked worktree（测试或单仓库）：只收紧 config/hooks
            _revoke_tree(common, prune={str(common / "objects")})
            self._grant_objects(common)
            return
        # 主仓库：先整体收紧，再放开提交需要的部分
        _revoke_tree(common, prune={str(common / "objects")})
        self._grant_objects(common)
        _grant_tree(gitdir)
        for f in ("commondir", "gitdir"):
            _chmod(gitdir / f, remove=0o022)
        if ref.startswith("refs/heads/"):
            for base in (common, common / "logs"):
                parent = (base / ref).parent
                try:
                    parent.mkdir(parents=True, exist_ok=True)
                except OSError:
                    continue
                _chmod(parent, add=0o070)
                _chmod(base / ref, add=0o060)
        # 主克隆的工作区（宿主机同步脚本在这里跑 git status）：智能体不需要写
        top = common.parent
        if (top / ".git").resolve() == common and top != wd:
            _revoke_tree(top, prune={str(common), str(wd)})

    @staticmethod
    def _grant_objects(common: Path) -> None:
        obj = common / "objects"
        if not obj.is_dir():
            return
        _chmod(obj, add=0o070)
        for e in os.scandir(obj):
            if e.is_dir(follow_symlinks=False):
                if _HEX2.match(e.name):
                    _chmod(e.path, add=0o070)        # 新提交的松散对象写在这里
                else:
                    _revoke_tree(Path(e.path))       # pack、info（alternates）不给写

    def _snapshot(self, *paths: Path) -> None:
        for p in paths:
            try:
                self._snap[str(p)] = p.read_bytes() if p.is_file() and not p.is_symlink() else None
            except OSError:
                self._snap[str(p)] = None

    # ---- 文件交接（OpenCode 自己要读写的私有文件）
    def share(self, path: Path, mode_: int) -> None:
        """服务写的私有文件（如模型 Key 的临时文件）给组读：智能体本来就要用它。"""
        if self.active:
            _chmod(path, exact=mode_)

    def handover(self, path: Path, mode_: int = 0o640) -> None:
        """把服务写的文件换成隔离用户持有：OpenCode 写 auth.json 后会 chmod 0600（属主不是自己就报错）；
        websearch.py 只认属主自己的 0600 key 文件。mode_=0o600 时服务之后读不了，用完由 discard 删掉。"""
        if not self.active or not path.is_file() or _uid_of(path) != os.getuid():
            return
        _chmod(path, exact=0o640)
        _chmod(path.parent, add=0o070)
        self._as_agent("import os,shutil,sys\np=sys.argv[1]\nt=p+'.bs-handover'\nshutil.copyfile(p,t)\n"
                       "os.chmod(t,int(sys.argv[2],8))\nos.replace(t,p)", str(path), oct(mode_))

    def discard(self, path: Path) -> None:
        """运行后删掉交给隔离用户的文件（服务是目录属主，删得掉）；下次运行前会重新写。"""
        if self.active and _uid_of(path) == self.uid:
            try:
                path.unlink()
            except OSError:
                pass

    def reclaim(self, path: Path) -> None:
        """运行后：隔离用户持有的文件改成组可读，服务才能读回（比如刷新后的登录令牌）。"""
        if self.active and path.is_file() and _uid_of(path) == self.uid:
            self._as_agent("import os,sys\nos.chmod(sys.argv[1],0o640)", str(path))

    def _as_agent(self, code: str, *args: str) -> None:
        try:
            subprocess.run([helper_path(), sys.executable, "-I", "-c", code, *args], capture_output=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass

    # ---- 运行后
    def finish(self) -> list[str]:
        """核对 git 指针文件没被换掉；换了就恢复。返回给进度看的提醒。"""
        if not self.active:
            return []
        for path, old in self._snap.items():
            p = Path(path)
            try:
                cur = p.read_bytes() if p.is_file() and not p.is_symlink() else None
            except OSError:
                cur = None
            owner_ok = cur is None or _uid_of(p) == os.getuid()
            if cur == old and owner_ok:
                continue
            try:
                if p.exists() or p.is_symlink():
                    p.unlink()
                if old is not None:
                    p.write_bytes(old)
                self.notes.append(f"隔离检查：{p.name} 在运行中被改动，已恢复原样")
            except OSError as e:
                self.notes.append(f"隔离检查：{p} 被改动，恢复失败（{e}），请人工检查")
        return self.notes

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for n in self.finish():
            _log(self.ctx, n)
        return False


_WARNED: set = set()


def _log(ctx, msg: str) -> None:
    if ctx is None or not hasattr(ctx, "log"):
        return
    try:
        ctx.log("准备", msg)
    except Exception:
        pass


def open_sandbox(ctx, workdir: Path | None, *, home: Path | None = None, data: Path | None = None) -> Sandbox:
    """准备一次隔离运行。不能隔离时返回 active=False 的 Sandbox（BOOKSMITH_SANDBOX=required 时抛 SandboxUnavailable）。"""
    ok, why, uid = probe()
    if not ok:
        if mode() == "required":
            raise SandboxUnavailable(f"要求隔离运行，但{why}")
        tid = (getattr(ctx, "task", None) or {}).get("id") if ctx is not None else None
        if os.name == "posix" and mode() != "off" and (tid, why) not in _WARNED:
            _WARNED.add((tid, why))
            _log(ctx, f"⚠ 未启用智能体隔离（智能体和编译能读到服务器上的凭据文件）：{why}")
        return Sandbox(ctx, workdir, home=home, data=data, active=False)
    sb = Sandbox(ctx, workdir, home=home, data=data, active=True, uid=uid)
    try:
        sb.prepare()
    except Exception as e:                       # 准备失败：不能让任务跑不起来
        if mode() == "required":
            raise SandboxUnavailable(f"隔离准备失败：{e}") from e
        _log(ctx, f"⚠ 隔离准备失败，本次不隔离：{e}")
        return Sandbox(ctx, workdir, home=home, data=data, active=False)
    return sb
