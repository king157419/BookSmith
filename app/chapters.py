"""章节分工：哪一章归谁负责。

- 管理员在「管理」页用一段文本维护分工表，每行一章：`章号 | 部分 | 标题 | 用户名`（用户名可以先空着）。
- 分工表为空时不做任何限制（旧书照常用）。
- 分工表不为空时，成员只能给自己负责的章提任务；智能体只能改这些章的文件
  （chapters/chN/、ch4/、exercises/chNN/、slides/chNN/）。前言、main.tex、参考文献、图片目录等公共文件不受限。
- 管理员不受限制。
"""
from __future__ import annotations

import posixpath
import re

_CH_PATH = re.compile(r"^(?:chapters|exercises|slides)/ch0*(\d+)(?:/|$)")
_SPLIT = re.compile(r"\s*[|｜\t]\s*")


def chapter_of_path(path: str) -> int | None:
    """书稿里的文件属于第几章；公共文件返回 None。
    路径应来自 `git ... -z`（原样、不转义）；这里再规范化一次（去掉 ./、重复的 /），免得写法不同绕过分章检查。"""
    p = posixpath.normpath((path or "").replace("\\", "/"))
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    m = _CH_PATH.match(p)
    if m:
        return int(m.group(1))
    if p == "ch4" or p.startswith("ch4/"):
        return 4
    return None


def parse_plan(text: str, user_ids: dict[str, int]) -> tuple[list[dict], list[str]]:
    """把管理页的文本解析成分工行。user_ids：小写用户名 → id。返回（行，错误列表）。"""
    rows: list[dict] = []
    errors: list[str] = []
    seen: set[int] = set()
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cells = _SPLIT.split(line)
        cells += [""] * (4 - len(cells))
        if len(cells) > 4:
            errors.append(f"第 {i} 行多了一列：{line}")
            continue
        num_s, part, title, uname = (c.strip() for c in cells)
        num_s = re.sub(r"^第\s*|\s*章$", "", num_s)
        if not num_s.isdigit() or not 0 <= int(num_s) <= 99:
            errors.append(f"第 {i} 行的章号应为 0–99 的整数：{line}")
            continue
        num = int(num_s)
        if num in seen:
            errors.append(f"第 {num} 章写了两次")
            continue
        if len(part) > 40 or len(title) > 80:
            errors.append(f"第 {i} 行的部分名或标题太长")
            continue
        owner = None
        if uname:
            owner = user_ids.get(uname.lower())
            if owner is None:
                errors.append(f"第 {i} 行的用户名「{uname}」不存在（可以先空着，等对方注册后再填）")
                continue
        seen.add(num)
        rows.append({"num": num, "part": part, "title": title, "owner_id": owner})
    rows.sort(key=lambda r: r["num"])
    return rows, errors


def format_plan(rows: list[dict]) -> str:
    return "\n".join(f"{r['num']} | {r['part']} | {r['title']} | {r.get('username') or ''}" for r in rows)


def allowed_for(db, user: dict | None) -> list[int] | None:
    """用户能改的章号；None 表示不受限制（管理员，或还没有分工表）。"""
    if not user or user.get("role") == "admin" or not db.has_chapter_plan():
        return None
    return db.chapters_of(user["id"])


def outside(paths, allowed: list[int] | None) -> list[str]:
    """paths 里不在 allowed 范围内的章节文件。"""
    if allowed is None:
        return []
    ok = set(allowed)
    return [p for p in paths if (n := chapter_of_path(p)) is not None and n not in ok]


def label(nums: list[int]) -> str:
    return "、".join(f"第 {n} 章" for n in nums)
