"""规则版要点卡构建 + 引用有效性校验。

设计原则：
1. 卡片里每一条都带页码，且页码来自真实的"这一页有这个东西"，不是模型编的。
2. 校验是幂等的、可复现的：任意第三方跑一遍 verify_card 就能判断卡片是否可信。
3. 模型版只需要产出同结构的 JSON，就能直接用同一个校验器打分——这是"规则 vs 模型"对拍的基础。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from typing import Any

import fitz

from table_extract import (SPEC_HEADERS, PIN_HEADERS, classify_table, extract,
                           extract_from_doc, is_toc_page, pick_spec_table)

SECTIONS = {
    "absolute_max": ["绝对最大", "最大额定", "极限参数", "absolute maximum", "absolute max", "maximum ratings"],
    "electrical": ["电气特性", "电特性", "推荐工作条件", "electrical characteristics", "recommended operating"],
    "pinout": ["引脚功能", "引脚说明", "引脚定义", "管脚", "pin function", "pin configuration", "pin description"],
    "application": ["典型应用", "应用电路", "应用信息", "typical application", "application circuit", "application information"],
    "layout": ["布局", "布线", "layout", "pcb design"],
}

NUM = re.compile(r"[-–—~+]?\d+(?:\.\d+)?")
GOTCHA_HINT = re.compile(r"(注意|必须|不得超过|不能|否则|会进入|将导致|小于|大于|禁止|only if|must not|do not exceed)")


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def norm_num(token: str) -> str:
    return token.replace("–", "-").replace("—", "-").replace("~", "-").strip()


@dataclass
class Citation:
    page: int
    quote: str


@dataclass
class Card:
    code: str
    pages: int
    sections: dict = field(default_factory=dict)
    absolute_max: list = field(default_factory=list)
    key_params: list = field(default_factory=list)
    pins: list = field(default_factory=list)
    gotchas: list = field(default_factory=list)
    table_kind: str = ""
    confidence: float = 0.0
    notes: list = field(default_factory=list)

    def to_dict(self):
        return asdict(self)


def _pin_density(rows: list[list[str]]) -> float:
    """行首是纯数字（脚号）的比例，用来判定一张表是不是引脚表。"""
    body = rows[1:] if len(rows) > 2 else rows
    if not body:
        return 0.0
    hit = 0
    for r in body:
        cells = [c.strip() for c in r if c and c.strip()]
        if cells and re.fullmatch(r"\d{1,3}[A-Za-z]?", cells[0]):
            hit += 1
    return hit / len(body)


def _rows_to_items(rows: list[list[str]], page: int, limit: int = 24) -> list[dict]:
    out = []
    for r in rows[:limit]:
        cells = [c.strip() for c in r if c and c.strip()]
        if len(cells) < 2:
            continue
        nums = [c for c in cells if NUM.search(c)]
        out.append({"cells": cells, "page": page,
                    "numeric": bool(nums)})
    return out


def build(code: str, pdf_path: str, max_scan: int = 200) -> Card:
    doc = fitz.open(pdf_path)
    card = Card(code=code, pages=doc.page_count)

    texts = []
    for i in range(doc.page_count):
        texts.append(doc[i].get_text("text"))
    sq = [squash(t) for t in texts]

    # 章节定位（跳过目录页）
    for name, pats in SECTIONS.items():
        hits = []
        for i, s in enumerate(sq):
            if any(squash(p) in s for p in pats):
                if not is_toc_page(doc[i]):
                    hits.append(i + 1)
            if len(hits) >= 3:
                break
        if hits:
            card.sections[name] = hits

    # 表格：绝对值 / 电气特性 优先，其次引脚
    table_pages = []
    for key in ("absolute_max", "electrical", "pinout"):
        for p in card.sections.get(key, [])[:2]:
            table_pages.append((key, p))

    best_tbl, best_page, best_key = None, None, None
    for key, p in table_pages:
        tabs = extract(doc[p - 1])
        if not tabs:
            continue
        t = pick_spec_table(tabs)
        if not t:
            continue
        if best_tbl is None or (t.get("kind") in ("spec", "pinout") and best_tbl.get("kind") not in ("spec", "pinout")):
            best_tbl, best_page, best_key = t, p, key
        if t.get("kind") == "spec":
            best_tbl, best_page, best_key = t, p, key
            break

    if best_tbl:
        kind = best_tbl.get("kind", "other")
        card.table_kind = kind
        card.confidence = round(float(best_tbl.get("score", 0.0)), 2)
        items = _rows_to_items(best_tbl["rows"][1:] if len(best_tbl["rows"]) > 1 else best_tbl["rows"], best_page)
        if kind == "pinout" or best_key == "pinout":
            card.pins = items
        elif best_key == "absolute_max":
            card.absolute_max = items
        else:
            card.key_params = items
        # 同一页若还有另一张表，补到关键参数
        if kind == "spec" and best_key == "absolute_max" and not card.key_params:
            for p in card.sections.get("electrical", [])[:2]:
                tabs = extract(doc[p - 1])
                t = pick_spec_table(tabs) if tabs else None
                if t and t.get("kind") == "spec":
                    card.key_params = _rows_to_items(t["rows"][1:], p)
                    break

    # 引脚表独立抽取：主表常被 spec 表占据，不能指望 pick_spec_table 顺带选中
    for p in card.sections.get("pinout", [])[:3]:
        tabs = extract(doc[p - 1])
        if not tabs:
            continue
        for t in sorted(tabs, key=lambda t: -t.get("score", 0)):
            if t.get("kind") == "pinout" or _pin_density(t["rows"]) >= 0.5:
                card.pins = _rows_to_items(t["rows"], p, limit=16)
                break
        if card.pins:
            break

    # 易踩坑：在应用/电气章节页里找含"必须/注意/否则"等强约束的句子
    for key in ("application", "absolute_max", "electrical"):
        for p in card.sections.get(key, [])[:3]:
            for line in texts[p - 1].split("\n"):
                ln = line.strip()
                if 12 <= len(ln) <= 120 and GOTCHA_HINT.search(ln):
                    card.gotchas.append({"text": ln, "page": p})
                    if len(card.gotchas) >= 8:
                        break
            if len(card.gotchas) >= 8:
                break

    if not card.sections:
        card.notes.append("未定位到任何标准章节，仅返回基础信息")
    doc.close()
    return card


# ------------------------------------------------------------------ 校验
WORD_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")


UNITS = {"v", "a", "ma", "ua", "mv", "w", "mw", "hz", "khz", "mhz", "s", "ms", "us", "ns",
         "c", "f", "pf", "nf", "uf", "ohm", "db", "bit", "lsb", "ppm", "%"}


def _any_nums(cells: list[str], limit: int = 4) -> list[str]:
    out = []
    for c in cells:
        for n in NUM.findall(c):
            n = norm_num(n)
            if n not in out:
                out.append(n)
    return out[:limit]


def _strict_adjacency(words: list, keys: list[str], nums: list[str],
                      dy_max: float = 9.0, dx_max: float = 150.0) -> bool:
    """符号与数值必须紧邻（同一行带、水平方向不跨越太远）。"""
    key_pts, num_pts = [], []
    for w in words:
        x0, y0, x1, y1, txt = w[0], w[1], w[2], w[3], w[4]
        sq = squash(txt)
        if any(squash(k) == sq or squash(k) in sq for k in keys):
            key_pts.append((x0, y0))
        if any(sq == squash(n) or sq.startswith(squash(n)) for n in nums):
            num_pts.append((x0, y0))
    for kx, ky in key_pts:
        for nx, ny in num_pts:
            if abs(ny - ky) <= dy_max and abs(nx - kx) <= dx_max:
                return True
    return False


def verify_item(page_words: list, page_sq: str, page: int, cells: list[str],
                kind: str = "cell") -> tuple[bool | None, bool]:
    """校验单条。返回 (是否通过 | None=无法校验, 是否有区分度)。

    - kind="quote"：引用句类（gotchas），按去空白子串匹配，取句中最长片段
    - kind="cell" ：表格行，符号与数值需紧邻；没有数值时退化为符号出现
    """
    if kind == "quote":
        text = " ".join(cells)
        sq = squash(text)
        probe = sq[:18] if len(sq) >= 18 else sq
        if len(probe) < 8:
            return None, False
        return (probe in page_sq), False

    keys = _distinct_keys(cells)
    nums = _any_nums(cells)
    if not keys and not nums:
        return None, False
    if keys and nums:
        return _strict_adjacency(page_words, keys, nums), False
    # 只有符号或只有数值：退化为"该页是否出现"
    hay = page_sq
    ok = any(squash(k) in hay for k in keys) or any(squash(n) in hay for n in nums)
    return ok, False


def _row_index(doc) -> list:
    """每页重建表格后，把所有行压成"去空白字符串"，作为该页的事实索引。

    按行判定而不是按词坐标判定：多列表格里符号/最小/典型/最大值/单位横向分散，
    几何邻近会系统性误杀（实测把模型版从 78% 误判到 35%）；
    而"这一行里同时有符号和这个数"才是语义正解。
    """
    idx = []
    for i in range(doc.page_count):
        rows = []
        try:
            for t in extract(doc[i]):
                for r in t["rows"]:
                    rows.append(squash(" ".join(r)))
        except Exception:
            pass
        for ln in doc[i].get_text("text").split("\n"):
            s = squash(ln)
            if s:
                rows.append(s)
        idx.append(rows)
    return idx


def verify_card(card: Card, pdf_path: str, control: bool = True) -> dict:
    """校验卡片里每条结论的页码归属（按"该页是否有一行能支持它"判定）。

    validity      ：声称的页码能否支持这条结论
    discrimination：同一条在远离的对照页上是否不再成立
    """
    doc = fitz.open(pdf_path)
    row_idx = _row_index(doc)
    doc.close()
    npg = len(row_idx)

    def supported(rows: list, cells: list, kind: str):
        if kind == "quote":
            probe = squash(" ".join(cells))[:18]
            if len(probe) < 8:
                return None
            return any(probe in r for r in rows)
        keys = _distinct_keys(cells)
        nums = _any_nums(cells)
        if not keys and not nums:
            return None
        need = []
        if keys:
            need.append(squash(keys[0]))
        if nums:
            need.append(squash(nums[0]))
        for r in rows:
            if all(t in r for t in need):
                return True
        if not nums:
            return any(squash(k) in r for k in keys for r in rows)
        return False

    checks = []

    def run(items, bucket, kind):
        for it in items:
            page = it.get("page") or 0
            cells = it.get("cells") or ([it.get("text")] if it.get("text") else [])
            if not (1 <= page <= npg):
                continue
            ok = supported(row_idx[page - 1], cells, kind)
            if ok is None:
                continue
            disc = False
            if control and npg >= 4:
                ctrl = ((page + max(3, npg // 3) - 1) % npg) + 1
                if ctrl != page:
                    disc = supported(row_idx[ctrl - 1], cells, kind) is False
            checks.append({"bucket": bucket, "page": page, "ok": ok, "disc": disc,
                           "sample": (cells[0][:40] if cells else "")})

    run(card.absolute_max, "absolute_max", "cell")
    run(card.key_params, "key_params", "cell")
    run(card.pins, "pins", "cell")
    run(card.gotchas, "gotchas", "quote")

    total = len(checks)
    ok = sum(1 for c in checks if c["ok"])
    disc = sum(1 for c in checks if c["ok"] and c["disc"])
    per_bucket = {}
    for b in ("absolute_max", "key_params", "pins", "gotchas"):
        sub = [c for c in checks if c["bucket"] == b]
        per_bucket[b] = {"n": len(sub), "ok": sum(1 for c in sub if c["ok"]),
                         "disc": sum(1 for c in sub if c["ok"] and c["disc"])}
    return {"code": card.code, "total": total, "ok": ok,
            "validity": round(ok / total, 3) if total else 0.0,
            "discriminating": disc,
            "discrimination": round(disc / total, 3) if total else 0.0,
            "per_bucket": per_bucket,
            "failed": [c for c in checks if not c["ok"]][:6]}


def _distinct_keys(cells: list[str], limit: int = 4) -> list[str]:
    out = []
    for c in cells:
        for t in WORD_RE.findall(c):
            if len(t) >= 3 and squash(t) not in UNITS and t not in out:
                out.append(t)
    return out[:limit]

