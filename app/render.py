"""服务端渲染辅助：安全 Markdown、unified diff 解析。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from markdown_it import MarkdownIt
from markupsafe import Markup

# html=False：原始 HTML 一律转义；markdown-it 自带 validateLink，拦截 javascript:/vbscript:/data: 链接
_md = MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False})
_md.enable(["table", "strikethrough"])


def render_markdown(text: str | None) -> Markup:
    return Markup(_md.render(text or ""))


# 结果说明里不给大家看的段落（2026-11-30 用户定）：逐文件改动清单（看 diff 就行）、自检过程、commit hash、
# 后续修复会话。标题里含这些词的整段去掉（到下一个同级或更高级标题为止）。
_DROP_SECTION = re.compile(r"自检|流水线|^提交$|改了什么|改动文件|新增/改动的文件|^编译$|后续修复会话|内容与引用")
_OLD_TITLE = re.compile(r"^## \S+ #\d+：")          # 旧格式开头的「## 维护 #15：标题」
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*$")


def clean_summary(text: str | None) -> str:
    """把结果说明整理成给人看的样子：去掉重复标题、「智能体的说明」小标题、文件清单、自检、提交等段落，
    去掉 DeepSeek 余额那一行。新旧格式都适用，可以重复调用。"""
    out: list[str] = []
    skip_level = 0
    in_code = False
    for line in (text or "").splitlines():
        if line.lstrip().startswith("```"):
            in_code = not in_code
        m = None if in_code else _HEADING.match(line)
        if m:
            level, title = len(m.group(1)), m.group(2)
            if skip_level and level > skip_level:
                continue
            skip_level = 0
            if _OLD_TITLE.match(line) or title in ("智能体的说明", "智能体说明"):
                continue
            if _DROP_SECTION.search(title):
                skip_level = level
                continue
        elif skip_level:
            continue
        if not in_code:
            s = line.strip()
            if s.startswith("⚠ 自检提醒") or "余额变化" in s:
                continue
            if s.startswith("✅") and ("自检" in s or "编译通过" in s):
                line = "✅ 写好了，PDF 能正常生成。" if "新内容" in s else "✅ 改好了，PDF 能正常生成。"
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


@dataclass
class DiffLine:
    kind: str      # add | del | ctx | hunk | meta
    text: str
    old_no: int | None = None   # 旧文件行号（del / ctx）
    new_no: int | None = None   # 新文件行号（add / ctx）


@dataclass
class DiffFile:
    old: str
    new: str
    lines: list[DiffLine] = field(default_factory=list)
    added: int = 0
    removed: int = 0
    binary: bool = False
    truncated: bool = False
    hidden_lines: int = 0

    @property
    def name(self) -> str:
        if self.new == "/dev/null":
            return self.old
        if self.old not in (self.new, "/dev/null"):
            return f"{self.old} → {self.new}"
        return self.new

    @property
    def status(self) -> str:
        if self.old == "/dev/null":
            return "新增"
        if self.new == "/dev/null":
            return "删除"
        if self.old != self.new:
            return "重命名"
        return "修改"


@dataclass
class ParsedDiff:
    files: list[DiffFile]
    truncated: bool
    total_added: int
    total_removed: int


def _strip_prefix(p: str) -> str:
    p = p.strip()
    if p.startswith('"') and p.endswith('"'):
        p = p[1:-1]
    if p.startswith(("a/", "b/")):
        return p[2:]
    return p


HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_diff(text: str, max_lines_per_file: int = 800, max_total_lines: int = 4000) -> ParsedDiff:
    files: list[DiffFile] = []
    cur: DiffFile | None = None
    shown_total = 0
    any_trunc = False
    old_no = new_no = 0
    for raw in (text or "").splitlines():
        if raw.startswith("diff --git "):
            parts = raw[len("diff --git "):].split(" b/", 1)
            old = _strip_prefix(parts[0])
            new = _strip_prefix("b/" + parts[1]) if len(parts) > 1 else old
            cur = DiffFile(old=old, new=new)
            files.append(cur)
            continue
        if cur is None:
            continue
        if raw.startswith("--- "):
            p = raw[4:].strip()
            cur.old = "/dev/null" if p == "/dev/null" else _strip_prefix(p)
            continue
        if raw.startswith("+++ "):
            p = raw[4:].strip()
            cur.new = "/dev/null" if p == "/dev/null" else _strip_prefix(p)
            continue
        if raw.startswith("new file mode"):
            cur.old = "/dev/null"
            continue
        if raw.startswith("deleted file mode"):
            cur.new = "/dev/null"
            continue
        if raw.startswith("rename from "):
            cur.old = raw[len("rename from "):]
            continue
        if raw.startswith("rename to "):
            cur.new = raw[len("rename to "):]
            continue
        if raw.startswith("Binary files") or raw.startswith("GIT binary patch"):
            cur.binary = True
            continue
        if raw.startswith(("index ", "similarity index", "old mode", "new mode", "dissimilarity")):
            continue
        o = n = None
        if raw.startswith("@@"):
            kind = "hunk"
            m = HUNK_RE.match(raw)
            if m:
                old_no, new_no = int(m.group(1)), int(m.group(2))
        elif raw.startswith("+"):
            kind = "add"
            cur.added += 1
            n, new_no = new_no, new_no + 1
        elif raw.startswith("-"):
            kind = "del"
            cur.removed += 1
            o, old_no = old_no, old_no + 1
        elif raw.startswith("\\"):
            kind = "meta"
        else:
            kind = "ctx"
            o, n, old_no, new_no = old_no, new_no, old_no + 1, new_no + 1
        if len(cur.lines) >= max_lines_per_file or shown_total >= max_total_lines:
            cur.truncated = True
            cur.hidden_lines += 1
            any_trunc = True
            continue
        cur.lines.append(DiffLine(kind, raw, o, n))
        shown_total += 1
    return ParsedDiff(files=files, truncated=any_trunc,
                      total_added=sum(f.added for f in files),
                      total_removed=sum(f.removed for f in files))
