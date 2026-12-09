"""自检：改动前后的结构数量对比、引用可解析、改动文件清单、编译错误摘要。

- 数量对比按"单元"（每一章、front、exercises、slides）统计：章节数（\\chapter/\\section/\\subsection）、
  中文字符数、公式数、图数、表数、\\label 数、例题数。改动前 = 分支与 master 的 merge-base（git show 读），
  改动后 = worktree 当前文件。只统计被改动过的单元。
- "内容减少"：结构数量（节、图、表、公式、标签、例题）任一减少，或中文字数减少超过 5% 且超过 300 字。
  只作提示，不算问题：新书各章初稿是从旧书搬来的，改写时删掉重复、跑题的内容是正常的，由审核人看。
- 只有"改了不该改的文件"会让任务失败（blocking）；坏引用会交给智能体修一次，修不好也照样交审核，只在说明里提醒。
- 引用：在改动过的 .tex 里找 \\ref/\\eqref/\\autoref/\\cref/\\pageref 和 \\cite，对照全书（worktree）
  的 \\label 和 \\bibitem；找不到的就是坏引用（单章编译时跨章引用显示 ?? 是正常的，这里不受影响）。
  另读编译日志里的 undefined 警告，同样按"全书是否存在"过滤。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .common import git, merge_base

TEX_DIRS = ("chapters", "ch4", "front", "exercises", "slides")
SKIP_PARTS = {"notes", "review", "build", "_build", "_work", ".opencode"}

CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
COMMENT_RE = re.compile(r"(?<!\\)%.*")
EQ_ENVS = r"equation\*?|align\*?|gather\*?|multline\*?|eqnarray\*?|flalign\*?"
METRICS = {
    "chapters": re.compile(r"\\chapter\*?\s*[\[{]"),
    "sections": re.compile(r"\\(?:sub)?section\*?\s*[\[{]"),
    "equations": re.compile(r"\\begin\{(?:" + EQ_ENVS + r")\}|\\\["),
    "figures": re.compile(r"\\begin\{figure\*?\}"),
    "tables": re.compile(r"\\begin\{(?:table\*?|longtable)\}"),
    "labels": re.compile(r"\\label\{"),
    "examples": re.compile(r"\\begin\{example\}"),
}
LABELS_CN = {"chapters": "章", "sections": "节/小节", "equations": "公式", "figures": "图", "tables": "表",
             "labels": "标签", "examples": "例题", "cjk": "中文字数"}
REF_RE = re.compile(r"\\(?:ref|eqref|autoref|cref|Cref|pageref|nameref)\{([^}]+)\}")
CITE_RE = re.compile(r"\\cite[pt]?\*?(?:\[[^\]]*\])*\{([^}]+)\}")
LABEL_RE = re.compile(r"\\label\{([^}]+)\}")
BIBITEM_RE = re.compile(r"\\bibitem(?:\[[^\]]*\])?\{([^}]+)\}")
EXAMPLE_LABEL_RE = re.compile(r"\\begin\{example\}(?:\[[^\]]*\])?\{([^}]+)\}")


def unit_of(path: str) -> str | None:
    p = Path(path)
    parts = p.parts
    if not parts or p.suffix != ".tex" or SKIP_PARTS & set(parts):
        return None
    if parts[0] == "chapters" and len(parts) >= 2:
        return parts[1]                       # ch5
    if parts[0] == "ch4":
        return "ch4"
    if parts[0] in ("front", "exercises", "slides"):
        return parts[0] if len(parts) < 3 else f"{parts[0]}/{parts[1]}"
    if parts[0] == "tex":
        return None                           # 旧稿，不统计
    if len(parts) == 1:
        return "root"                         # main.tex 等
    return None


def strip_comments(text: str) -> str:
    return "\n".join(COMMENT_RE.sub("", line) for line in text.splitlines())


def stats_of(text: str) -> dict:
    t = strip_comments(text)
    d = {k: len(r.findall(t)) for k, r in METRICS.items()}
    d["cjk"] = len(CJK_RE.findall(t))
    return d


def add_stats(a: dict, b: dict) -> dict:
    keys = set(a) | set(b)
    return {k: a.get(k, 0) + b.get(k, 0) for k in keys}


# ---------------------------------------------------------------- 改动清单
def changes(workdir: Path, base: str | None = None) -> list[tuple[str, str, str | None]]:
    """[(状态, 路径, 改名前的路径)]：相对 merge-base 的已提交改动 + 未提交改动 + 未跟踪文件。
    用 -z 输出解析（带引号、换行、制表符的怪文件名也不会拆错或被转义成别的路径）；
    识别改名/搬动（状态 R，第三项是旧路径），按目录重组时搬动的文件不再被当成新增。"""
    base = base or merge_base(workdir)
    seen: dict[str, tuple[str, str | None]] = {}
    toks = (git(workdir, "diff", "--name-status", "-z", "-M", base).stdout or "").split("\0")
    i = 0
    while i < len(toks):
        st = toks[i]
        if not st:
            i += 1
            continue
        if st[0] in "RC" and i + 2 < len(toks):
            old, new = toks[i + 1], toks[i + 2]
            i += 3
            seen[new] = ("R" if st[0] == "R" else "A", old if st[0] == "R" else None)
        elif i + 1 < len(toks):
            seen[toks[i + 1]] = (st[0], None)
            i += 2
        else:
            break
    for path in (git(workdir, "ls-files", "--others", "--exclude-standard", "-z").stdout or "").split("\0"):
        if path:
            seen.setdefault(path, ("A", None))
    return sorted(((st, path, old) for path, (st, old) in seen.items()), key=lambda x: x[1])


def changed_files(workdir: Path, base: str | None = None) -> list[tuple[str, str]]:
    """[(状态, 路径)]。改名/搬动的文件记两条：旧路径（D）和新路径（R），这样禁改清单、章节分工对两头都查。"""
    out: dict[str, str] = {}
    for st, path, old in changes(workdir, base):
        out[path] = st
        if old:
            out.setdefault(old, "D")
    return sorted(((st, p) for p, st in out.items()), key=lambda x: x[1])


def files_at(workdir: Path, rev: str) -> list[str]:
    p = git(workdir, "ls-tree", "-r", "--name-only", rev, "--", *TEX_DIRS, "main.tex")
    return [x for x in p.stdout.splitlines() if x.endswith(".tex")]


def read_at(workdir: Path, rev: str, path: str) -> str:
    p = git(workdir, "show", f"{rev}:{path}")
    return p.stdout if p.returncode == 0 else ""


def unit_stats(workdir: Path, units: set[str], rev: str | None) -> dict[str, dict]:
    """rev=None 读 worktree；否则读 git 里的版本。"""
    out: dict[str, dict] = {u: {} for u in units}
    if rev is None:
        for d in TEX_DIRS:
            for f in (workdir / d).rglob("*.tex") if (workdir / d).is_dir() else []:
                rel = f.relative_to(workdir).as_posix()
                u = unit_of(rel)
                if u in units:
                    out[u] = add_stats(out[u], stats_of(f.read_text(encoding="utf-8", errors="replace")))
        for f in workdir.glob("*.tex"):
            if "root" in units:
                out["root"] = add_stats(out["root"], stats_of(f.read_text(encoding="utf-8", errors="replace")))
    else:
        for rel in files_at(workdir, rev):
            u = unit_of(rel)
            if u in units:
                out[u] = add_stats(out[u], stats_of(read_at(workdir, rev, rel)))
    return out


# ---------------------------------------------------------------- 引用
def all_labels_and_keys(workdir: Path) -> tuple[set[str], set[str]]:
    labels, keys = set(), set()
    for d in ("chapters", "ch4", "front", "appendix", "tex"):
        root = workdir / d
        if not root.is_dir():
            continue
        for f in root.rglob("*.tex"):
            if SKIP_PARTS & set(f.relative_to(workdir).parts):
                continue
            t = strip_comments(f.read_text(encoding="utf-8", errors="replace"))
            labels.update(LABEL_RE.findall(t))
            labels.update(EXAMPLE_LABEL_RE.findall(t))
            keys.update(k.strip() for k in BIBITEM_RE.findall(t))
    return labels, keys


def refs_in(text: str) -> tuple[set[str], set[str]]:
    t = strip_comments(text)
    refs = set()
    for m in REF_RE.findall(t):
        refs.update(x.strip() for x in m.split(",") if x.strip())
    cites = set()
    for m in CITE_RE.findall(t):
        cites.update(x.strip() for x in m.split(",") if x.strip())
    return refs, cites


UNDEF_REF_RE = re.compile(r"LaTeX Warning: Reference [`'‘]([^'’]+)['’] on page \d+ undefined")
UNDEF_CIT_RE = re.compile(r"LaTeX Warning: Citation [`'‘]([^'’]+)['’] on page \d+ undefined")


def undefined_in_log(log_text: str) -> tuple[set[str], set[str]]:
    return set(UNDEF_REF_RE.findall(log_text)), set(UNDEF_CIT_RE.findall(log_text))


# ---------------------------------------------------------------- 汇总
@dataclass
class CheckReport:
    changed: list[tuple[str, str]] = field(default_factory=list)
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    shrink: list[str] = field(default_factory=list)       # 内容减少的描述（只作提示）
    bad_refs: list[str] = field(default_factory=list)
    bad_cites: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)    # 改了不该改的文件
    log_undefined: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    structure: list[str] = field(default_factory=list)    # 这次改动新引入的结构硬伤（导语挂在标题前等）

    @property
    def ok(self) -> bool:
        """没有需要智能体修的问题（内容减少不算问题）。"""
        return not (self.bad_refs or self.bad_cites or self.forbidden or self.structure)

    @property
    def blocking(self) -> bool:
        """改了不该改的文件：这种结果不能交审核。"""
        return bool(self.forbidden)

    def warnings(self) -> list[str]:
        """不挡交审核、但要提醒审核人的问题。"""
        return [p for p in self.problems() if not p.startswith("改动了不允许改的文件")]

    def problems(self) -> list[str]:
        out = []
        if self.bad_refs:
            out.append("找不到标签的引用：" + "、".join(sorted(self.bad_refs)[:20]))
        if self.bad_cites:
            out.append("找不到文献条目的 \\cite：" + "、".join(sorted(self.bad_cites)[:20]))
        out += [f"结构问题：{s}" for s in self.structure]
        out += [f"改动了不允许改的文件：{f}" for f in self.forbidden]
        return out

    def markdown(self) -> str:
        lines = ["| 检查 | 结果 |", "|---|---|"]
        lines.append(f"| 改动文件 | {len(self.changed)} 个 |")
        lines.append("| 内容数量 | " + ("没有减少" if not self.shrink else
                                      "有减少（只作提示，改写旧书初稿时删减是正常的）：" + "；".join(self.shrink)) + " |")
        ref_problems = [p for p in self.problems() if p.startswith(("找不到标签", "找不到文献"))]
        lines.append("| 引用可解析 | " + ("改动文件中的 \\ref / \\cite 均能在全书找到" if not ref_problems
                                        else "⚠ " + "；".join(ref_problems)) + " |")
        if self.log_undefined:
            lines.append("| 编译日志 | 有全书中也找不到的未定义引用：" + "、".join(self.log_undefined[:10]) + " |")
        if self.forbidden:
            lines.append("| 禁改文件 | ⚠ " + "、".join(self.forbidden) + " |")
        out = "\n".join(lines)
        if self.before or self.after:
            out += "\n\n**数量对比（改动前 → 改动后）**\n\n| 单元 | " + " | ".join(LABELS_CN[k] for k in LABELS_CN) + " |\n"
            out += "|---|" + "---|" * len(LABELS_CN) + "\n"
            for u in sorted(set(self.before) | set(self.after)):
                b, a = self.before.get(u, {}), self.after.get(u, {})
                cells = []
                for k in LABELS_CN:
                    x, y = b.get(k, 0), a.get(k, 0)
                    cells.append(f"{x}" if x == y else f"{x} → **{y}**")
                out += f"| {u} | " + " | ".join(cells) + " |\n"
        if self.changed:
            out += "\n**改动文件**\n\n" + "\n".join(f"- `{st}` {p}" for st, p in self.changed[:60])
            if len(self.changed) > 60:
                out += f"\n- ……共 {len(self.changed)} 个"
        if self.notes:
            out += "\n\n" + "\n".join(f"- {n}" for n in self.notes)
        return out


# 不许改的文件。figs/ 不限制：新书的图在各章 chapters/chN/figs/ 和顶层 figs/ 都有，任务常要加图、改图；
# 改别人章里的图由章节分工检查拦，顶层 figs/ 是公共目录。
FORBIDDEN = ("bookstyle.sty", "bookbook.sty", "pandoc-shim.tex", "fonts.tex", "tools/", "素材/", ".github/")
# 不论在哪一层目录都不许改：git 的属性、忽略规则、子模块（.gitattributes 能配 filter/diff 驱动，.gitignore 能藏文件）
FORBIDDEN_NAMES = (".gitattributes", ".gitignore", ".gitmodules")

# main.tex 里引入各章的行：\chapterfile{N}（编译脚本按它找章），或直接 \input/\include chapters/chN/...
_MAIN_CH_RE = re.compile(r"\\chapterfile\{\s*(\d+)\s*\}|\\(?:input|include)\{\s*chapters/ch0*(\d+)/")


def main_chapters(text: str) -> set[int]:
    """main.tex 里（注释以外）引入了哪些章。"""
    return {int(a or b) for a, b in _MAIN_CH_RE.findall(strip_comments(text or ""))}


def run_checks(workdir: Path, *, allow_shrink: bool = False, build_logs: list[str] | None = None,
               allowed_forbidden: tuple[str, ...] = (), base: str | None = None,
               allowed_chapters: list[int] | None = None) -> CheckReport:
    base = base or merge_base(workdir)
    rep = CheckReport()
    detail = changes(workdir, base)
    renamed_from = {p: old for _, p, old in detail if old}
    rep.changed = changed_files(workdir, base)
    units = {u for _, p in rep.changed if (u := unit_of(p))}
    if units:
        rep.before = unit_stats(workdir, units, base)
        rep.after = unit_stats(workdir, units, None)
        for u in sorted(units):
            b, a = rep.before.get(u, {}), rep.after.get(u, {})
            if not b:
                continue  # 新增单元
            for k in METRICS:
                if a.get(k, 0) < b.get(k, 0):
                    rep.shrink.append(f"{u} 的{LABELS_CN[k]} {b[k]} → {a.get(k, 0)}")
            bc, ac = b.get("cjk", 0), a.get("cjk", 0)
            if bc and bc - ac > max(300, bc * 0.05):
                rep.shrink.append(f"{u} 的中文字数 {bc} → {ac}（减少 {bc - ac}）")

    # 不该动的文件
    for st, p in rep.changed:
        if any(p == f or (f.endswith("/") and p.startswith(f)) for f in FORBIDDEN) and \
                not any(p == f or p.startswith(f) for f in allowed_forbidden):
            rep.forbidden.append(p)
        if Path(p).name == "ACCEPTED":
            rep.forbidden.append(p)
        if Path(p).name in FORBIDDEN_NAMES and not any(p == f or p.startswith(f) for f in allowed_forbidden):
            rep.forbidden.append(p)
        if p.startswith(("tex/",)) or "/notes/" in p and not p.endswith((".md",)) or "/review/" in p:
            rep.forbidden.append(p)
    from ...chapters import outside
    rep.forbidden += [f"{p}（不是提交人负责的章）" for p in outside([p for _, p in rep.changed], allowed_chapters)]
    # main.tex 里删掉（或注释掉、改掉）引入某章的行，那一整章就从书里消失了：只许删自己负责的章
    if any(p == "main.tex" for _, p in rep.changed):
        mt = workdir / "main.tex"
        now = main_chapters(mt.read_text(encoding="utf-8", errors="replace")) if mt.is_file() else set()
        gone = sorted(main_chapters(read_at(workdir, base, "main.tex")) - now)
        if gone:
            if allowed_chapters is None:
                rep.notes.append("main.tex 去掉了" + "、".join(f"第 {n} 章" for n in gone) + "的引入行（请审核人确认）")
            else:
                rep.forbidden += [f"main.tex 去掉了第 {n} 章的引入行（不是提交人负责的章）"
                                  for n in gone if n not in set(allowed_chapters)]
    rep.forbidden = sorted(set(rep.forbidden))

    # 引用
    labels, keys = all_labels_and_keys(workdir)
    for st, p in rep.changed:
        f = workdir / p
        if st == "D" or not p.endswith(".tex") or not f.is_file():
            continue
        if p.startswith("exercises/") or p.startswith("slides/"):
            continue  # 独立文档不能引用书稿标签（技能已规定），不在这里查
        refs, cites = refs_in(f.read_text(encoding="utf-8", errors="replace"))
        rep.bad_refs += [r for r in refs if r not in labels and "#" not in r]
        rep.bad_cites += [c for c in cites if c not in keys]
    rep.bad_refs = sorted(set(rep.bad_refs))
    rep.bad_cites = sorted(set(rep.bad_cites))
    # 结构：只报这次改动新引入的（master 上原来就有的不算）
    for st, p in rep.changed:
        if st == "D" or not _structure_target(p) or not (workdir / p).is_file():
            continue
        now = structure_issues((workdir / p).read_text(encoding="utf-8", errors="replace"))
        # 搬动/改名的文件拿旧路径的内容做基线：原来就有的问题不算这次引入的
        old_path = renamed_from.get(p, p)
        old = structure_issues(read_at(workdir, base, old_path)) if st != "A" else set()
        for issue in sorted(now - old):
            if issue == "lead":
                rep.structure.append(f"{p} 第一个标题之前有正文或图，编译后会接到上一小节末尾"
                                     "（把它移到这个文件第一个标题下面，或改写成上一级的导语）")
            elif issue == "empty-para":
                rep.structure.append(f"{p} 有空的 \\paragraph 标题后面紧跟另一个 \\paragraph（删掉空的那个，或改成真正的小节）")
            else:
                rep.structure.append(f"{p} 的 \\label{{{issue.split(':', 1)[1]}}} 挂在 \\paragraph 上，"
                                     "引用会变成上一级的编号（改用 \\subsubsection，或把标签挂到有编号的标题上）")
    for log in build_logs or []:
        r, c = undefined_in_log(log)
        rep.log_undefined += [x for x in r if x not in labels] + [x for x in c if x not in keys]
    rep.log_undefined = sorted(set(rep.log_undefined))
    return rep


HEADING_RE = re.compile(r"\\(?:section|subsection|subsubsection|paragraph)\*?\s*[\[{]")
PARA_LABEL_RE = re.compile(r"\\paragraph\*?\{[^{}]*\}\s*\\label\{([^}]+)\}")
EMPTY_PARA_RE = re.compile(r"\\paragraph\*?\{[^{}]*\}\s*(?:\\label\{[^}]*\}\s*)*\\paragraph\*?\{")


def structure_issues(text: str) -> set[str]:
    r"""一个章节文件里的结构硬伤（只看注释以外的内容）：
    - lead：第一个标题之前有正文（≥20 个汉字）或图——这个文件被 \input 到上一小节后面时，这些内容会接到上一小节末尾；
    - para-label:<标签>：\label 挂在没有编号的 \paragraph 上，引用会变成上一级的编号；
    - empty-para：空的 \paragraph 标题后面紧跟另一个 \paragraph。"""
    t = strip_comments(text)
    out: set[str] = set()
    m = HEADING_RE.search(t)
    if m:
        pre = t[:m.start()]
        if len(CJK_RE.findall(pre)) >= 20 or "\\begin{figure" in pre or re.search(r"\\input\{[^}]*fig", pre):
            out.add("lead")
    out |= {f"para-label:{x}" for x in PARA_LABEL_RE.findall(t)}
    if EMPTY_PARA_RE.search(t):
        out.add("empty-para")
    return out


def _structure_target(p: str) -> bool:
    """只查各章的正文文件：不查 chapter.tex、章首导语 00-*、参考文献 99-*、图、notes。"""
    parts = Path(p).parts
    if len(parts) != 3 or parts[0] != "chapters" or not p.endswith(".tex"):
        return False
    name = parts[2]
    return name != "chapter.tex" and not name.startswith(("00", "99"))


def compile_error_digest(build_output: str, limit: int = 2500) -> str:
    """给模型看的编译错误摘要：错误摘要段 + 最后几行。"""
    from .common import extract_summary
    s = extract_summary(build_output)
    return s[-limit:]
