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
ASCII_END = re.compile(r"[A-Za-z0-9]$")
ASCII_START = re.compile(r"^[A-Za-z0-9]")
PIN_TEXT = re.compile(
    r"([A-Z][A-Z0-9_#/\-]{1,14})\s*[（(]\s*(?:PIN|Pin|pin)?\s*(\d{1,2})\s*[)）]\s*[:：]?\s*")


def _merge_wrapped(lines: list[str]) -> str:
    """把 PDF 里被折行的同一段落重新拼成一行。

    中文按原样拼接，英文词之间补一个空格。
    """
    out = ""
    for raw in lines:
        ln = raw.strip()
        if not ln:
            continue
        if not out:
            out = ln
        elif ASCII_END.search(out) and ASCII_START.match(ln):
            out += " " + ln
        else:
            out += ln
    return out


HEADINGS = set()
for _pats in SECTIONS.values():
    for _p in _pats:
        HEADINGS.add(_p)
HEADINGS |= {"概述", "特点", "应用", "说明", "功能描述", "引脚描述",
             "features", "description", "general description", "overview"}
_HEADING_PREFIX = re.compile(
    r"^(?:" + "|".join(sorted((re.escape(h) for h in HEADINGS), key=len, reverse=True)) + r")\s*[:：]?\s*",
    re.I)


def _strip_heading(text: str) -> str:
    """剥掉句首粘连的章节标题（如"引脚功能TEMP(PIN1):…"）。"""
    prev = None
    cur = text
    for _ in range(3):
        if prev == cur:
            break
        prev = cur
        cur = _HEADING_PREFIX.sub("", cur, count=1).strip()
    return cur


def page_sentences(page, drop: set | None = None) -> list[str]:
    """按"整页 → 合并折行 → 切成句子"取文本。

    为什么不用 blocks：PDF 的**文本块边界也会切断句子**（实测出现"眠模式，…"这种
    从词中间开始的碎片）。整页按阅读顺序取行再合并，切句后再要求句子有结尾标点，
    可以同时解决"一句话拆成多行"和"半句碎片"两个问题。

    drop：需要在切句前剔除的重复行（页眉/页脚），否则它们会和正文首句粘在一起。
    """
    out = []
    try:
        text = page.get_text("text")
    except Exception:
        return out
    lines = []
    for raw in text.split("\n"):
        if drop and squash(raw) in drop:
            continue
        lines.append(raw)
    merged = _merge_wrapped(lines)
    for s in re.split(r"(?<=[。；;！!？?])", merged):
        s = _strip_heading(s.strip())
        if s:
            out.append(s)
    return out


def repeated_lines(pages_text: list[str], min_ratio: float = 0.5, max_len: int = 60) -> set:
    """找出在多页重复出现的短行（页眉/页脚/水印）。"""
    from collections import Counter

    counter: Counter = Counter()
    for t in pages_text:
        for ln in t.split("\n"):
            s = squash(ln)
            if s and len(s) <= max_len:
                counter[s] += 1
    total = max(1, len(pages_text))
    need = max(3, int(total * min_ratio))
    return {s for s, k in counter.items() if k >= need}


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


# 条件类词：出现在首列时，说明它是上一行"符号"下的续行（合并单元格）
COND_HEADS = {"mm", "hbm", "cdm", "dc", "ac", "typ", "max", "min", "peak",
              "连续", "峰值", "典型", "最大", "最小", "非重复"}


def _merge_condition_rows(rows: list[list[str]]) -> list[list[str]]:
    """把"条件续行"归并到上一行的符号下。

    实测 TP4056 的绝对值表里 `ESD` 与 `MM` 被拆成两行，且第二行首列是**空的**
    （原表符号列是合并单元格）：`['ESD','HBM','2000','V']` + `['','MM','200','V']`。
    正确读法是同一符号下的两档条件（ESD 的 HBM / MM）。
    只对白名单里的条件词生效，避免把 `VDD`、`VCC` 这类真符号误并。
    """
    out: list[list[str]] = []
    for raw in rows:
        cells = [c.strip() if c else "" for c in raw]
        if out:
            prev_sym = out[-1][0].strip() if out[-1] else ""
            # 形如 ['', 'MM', '200', 'V']：首列为空，第二列是条件词
            if cells and not cells[0] and len(cells) >= 3 and cells[1].lower() in COND_HEADS and prev_sym:
                cells = [f"{prev_sym}|{cells[1]}"] + cells[2:]
            # 形如 ['MM', '200', 'V']：首列本身就是条件词
            elif cells and cells[0].lower() in COND_HEADS and prev_sym and len(cells) >= 2:
                cells[0] = f"{prev_sym}|{cells[0]}"
        out.append(cells)
    return out


def _rows_to_items(rows: list[list[str]], page: int, limit: int = 24, boxes=None, rects=None) -> list[dict]:
    """表格行 → 条目，并带上高亮几何。

    - bbox ：本行行带（不含跨行合并单元格）
    - rects：本行行带 + 纵向覆盖到本行的合并单元格（如 ESD 符号格）
    带上坐标是为了回显高亮时"直接画这个框"，而不是回页面搜关键词——
    实测搜关键词会命中同名/同值的其他行（PROG 命中 I PROG、200 命中 1200/2000）。
    """
    out = []
    merged = _merge_condition_rows(rows)
    if not boxes:
        boxes = [None] * len(merged)
    for i, (r, b) in enumerate(zip(merged, boxes)):
        cells = [c.strip() for c in r if c and c.strip()]
        if len(cells) < 2:
            continue
        nums = [c for c in cells if NUM.search(c)]
        item = {"cells": cells, "page": page, "numeric": bool(nums)}
        if b:
            item["bbox"] = [round(float(x), 1) for x in b]
        if rects and i < len(rects) and rects[i]:
            item["rects"] = [[round(float(x), 1) for x in rr] for rr in rects[i]]
        out.append(item)
    return out[:limit]


def _page_lines(page) -> list:
    """页面的文本行及其包围盒（用于给文本型条目定位高亮框）。"""
    lines = []
    try:
        d = page.get_text("dict")
    except Exception:
        return lines
    for block in d.get("blocks", []):
        for ln in block.get("lines", []):
            txt = "".join(s.get("text", "") for s in ln.get("spans", []))
            if txt.strip():
                lines.append((ln["bbox"], txt))
    return lines


def _match_rects(lines: list, text: str, max_lines: int = 6) -> list:
    """把一句话在"行序列"里定位，返回覆盖到的每一行的矩形 [x0,y0,x1,y1]。

    与 server 里跨行高亮同一套算法：句子常跨 2–3 行，单行 search 匹配不到。
    """
    target = squash(text)
    if len(target) < 6 or not lines:
        return []
    joined = ""
    spans = []
    for i, (bbox, t) in enumerate(lines):
        s = squash(t)
        spans.append((len(joined), len(joined) + len(s), i, s))
        joined += s
    pos = joined.find(target[:24])
    if pos < 0:
        pos = joined.find(target[:12])
    if pos < 0:
        return []
    end = min(len(joined), pos + len(target))
    out = []
    for start, stop, i, s in spans:
        if stop <= pos:
            continue
        if start >= end:
            break
        x0, y0, x1, y1 = lines[i][0]
        a = max(0, pos - start)
        b = min(len(s), end - start)
        if b <= a:
            continue
        w = (x1 - x0) / max(1, len(s))
        out.append([round(x0 + a * w, 1), round(y0, 1), round(x0 + b * w, 1), round(y1, 1)])
        if len(out) >= max_lines:
            break
    return out


def _normalize_pins(pins: list[dict]) -> list[dict]:
    """统一引脚条目为 [脚号, 脚名, 描述]。

    有些手册的引脚表是"名字在前、编号在后"（如 TLC555 的中文版），
    这里把顺序翻过来；脚号不是数字的行（表头、分类）保留原样。
    """
    num_ok = re.compile(r"^\d{1,3}[A-Za-z]?$")
    out = []
    for it in pins:
        c = list(it.get("cells") or [])
        if len(c) >= 2:
            a, b = c[0].strip(), c[1].strip()
            if not num_ok.match(a) and num_ok.match(b):
                c[0], c[1] = b, a
        it["cells"] = c
        out.append(it)
    return out


def build(code: str, pdf_path: str, max_scan: int = 200) -> Card:
    doc = fitz.open(pdf_path)
    card = Card(code=code, pages=doc.page_count)
    _line_cache: dict = {}

    def _locate(page_no: int, text: str) -> list:
        if page_no not in _line_cache:
            _line_cache[page_no] = _page_lines(doc[page_no - 1])
        return _match_rects(_line_cache[page_no], text)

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
        rows_all = best_tbl["rows"]
        boxes_all = best_tbl.get("boxes") or []
        rects_all = best_tbl.get("rects") or []
        head = len(rows_all) > 1
        box_aligned = len(boxes_all) == len(rows_all)
        rects_aligned = len(rects_all) == len(rows_all)
        items = _rows_to_items(
            rows_all[1:] if head else rows_all,
            best_page,
            boxes=(boxes_all[1:] if head and box_aligned else boxes_all) if boxes_all else None,
            rects=(rects_all[1:] if head and rects_aligned else rects_all) if rects_all else None,
        )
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
                    tb = t.get("boxes") or []
                    tr = t["rows"]
                    trc = t.get("rects") or []
                    card.key_params = _rows_to_items(
                        tr[1:],
                        p,
                        boxes=(tb[1:] if len(tb) == len(tr) else [None] * len(tr[1:])) if tb else None,
                        rects=(trc[1:] if len(trc) == len(tr) else None) if trc else None,
                    )
                    break

    # 引脚表独立抽取：主表常被 spec 表占据，不能指望 pick_spec_table 顺带选中
    for p in card.sections.get("pinout", [])[:3]:
        tabs = extract(doc[p - 1])
        if not tabs:
            continue
        for t in sorted(tabs, key=lambda t: -t.get("score", 0)):
            if t.get("kind") == "pinout" or _pin_density(t["rows"]) >= 0.5:
                card.pins = _rows_to_items(t["rows"], p, limit=16,
                                           boxes=t.get("boxes") or None,
                                           rects=t.get("rects") or None)
                break
        if card.pins:
            break

    # 页眉/页脚：多页重复的短行，切句前先剔除，否则会和正文首句粘连
    noise = repeated_lines(texts)

    # 引脚说明的文本回退：很多国产手册把引脚写成段落（"TEMP(PIN1):电池温度检测输入端…"）
    if not card.pins:
        seen_pins = set()
        for p in card.sections.get("pinout", [])[:3]:
            for s in page_sentences(doc[p - 1], noise):
                # 一句里常并排多个引脚的标题（"GND(PIN3):电源地VCC(PIN4):输入电压正端…"），
                # 逐个匹配并切成各自的小段，不能只 match 第一个。
                matches = list(PIN_TEXT.finditer(s))
                for mi, m in enumerate(matches):
                    name, no = m.group(1), m.group(2)
                    start = m.end()
                    end = matches[mi + 1].start() if mi + 1 < len(matches) else len(s)
                    desc = s[start:end].strip()
                    desc = re.split(r"[A-Z][A-Z0-9_#/\-]{1,14}\s*[（(]\s*(?:PIN|Pin|pin)?\s*\d{1,2}\s*[)）]", desc)[0].strip()
                    if not desc or len(desc) < 2:
                        continue
                    key = (no, name)
                    if key in seen_pins:
                        continue
                    seen_pins.add(key)
                    item = {"cells": [no, name, desc[:120]], "page": p, "numeric": bool(NUM.search(desc))}
                    rects = _locate(p, s)
                    if rects:
                        item["rects"] = rects
                    card.pins.append(item)
                    if len(card.pins) >= 16:
                        break
                if len(card.pins) >= 16:
                    break
            if card.pins:
                break

    # 易踩坑：按句子匹配强约束，而不是按行（行会被折行切碎）
    seen_gotcha = set()
    for key in ("application", "absolute_max", "electrical"):
        for p in card.sections.get(key, [])[:3]:
            for s in page_sentences(doc[p - 1], noise):
                if not (14 <= len(s) <= 160):
                    continue
                if not s.endswith(("。", "；", ";", "！", "!", "？", "?")):
                    continue          # 丢掉没有结尾标点的碎片（多为块边界切断的半句）
                if re.match(r"^(否则|但是|而且|并且|因此|所以|以及|而|且|并)", s):
                    continue          # 以上下文连词开头的半句，离开上文不可读
                if PIN_TEXT.match(s):
                    continue          # 引脚说明已经单独成表，不混进"易踩的坑"
                if not GOTCHA_HINT.search(s):
                    continue
                sig = squash(s)[:16]
                if sig in seen_gotcha:
                    continue
                seen_gotcha.add(sig)
                g = {"text": s, "page": p}
                rects = _locate(p, s)
                if rects:
                    g["rects"] = rects
                card.gotchas.append(g)
                if len(card.gotchas) >= 8:
                    break
            if len(card.gotchas) >= 8:
                break

    card.pins = _normalize_pins(card.pins)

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


def _rows_index_of(doc, page_1based: int) -> list:
    """单页的事实索引：表格行 + 文本行 + **合并后的整句**。

    必须有整句：文字型条目（引脚说明、易踩的坑）是跨行的一句话，
    只索引单行的话，引用探针永远找不到，会系统性误判为"页码不支持"。
    """
    page = doc[page_1based - 1]
    rows: list = []
    try:
        for t in extract(page):
            for r in t["rows"]:
                rows.append(squash(" ".join(r)))
    except Exception:
        pass
    try:
        for ln in page.get_text("text").split("\n"):
            s = squash(ln)
            if s:
                rows.append(s)
    except Exception:
        pass
    try:
        for s in page_sentences(page):
            q = squash(s)
            if q:
                rows.append(q)
    except Exception:
        pass
    return rows


def _row_index(doc) -> list:
    """每页的事实索引（全量版本，评测脚本用）。

    按行判定而不是按词坐标判定：多列表格里符号/最小/典型/最大值/单位横向分散，
    几何邻近会系统性误杀（实测把模型版从 78% 误判到 35%）。
    """
    return [_rows_index_of(doc, i + 1) for i in range(doc.page_count)]


def verify_card(card: Card, pdf_path: str, control: bool = True) -> dict:
    """校验卡片里每条结论的页码归属（按"该页是否有一行能支持它"判定）。

    validity      ：声称的页码能否支持这条结论
    discrimination：同一条在远离的对照页上是否不再成立

    性能：只对**被引用的页**做表格重建（按需 + 缓存），
    避免为一张卡片把上百页手册全部重解析一遍。
    """
    doc = fitz.open(pdf_path)
    npg = doc.page_count
    cache: dict = {}

    def rows_for(page: int) -> list:
        if page not in cache:
            cache[page] = _rows_index_of(doc, page)
        return cache[page]

    def supported(page: int, cells: list, kind: str):
        if not (1 <= page <= npg):
            return None
        rows = rows_for(page)
        if kind == "quote":
            # 用最长单元格做探针：引脚类条目是 ["脚号","脚名","描述"]，
            # 拼起来的前缀（"1temp…"）和原文（"TEMP(PIN1):…"）对不上；
            # 取描述本身才是原文里的连续片段。
            longest = max(cells, key=len) if cells else ""
            probe = squash(longest)[:18]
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
            # 文字型条目（引脚说明从段落里抽的）按"引用句"校验更合理：
            # 它不是表格行，用"符号+数值同行"去卡会系统性误判。
            k = kind
            if kind == "cell" and cells and len(cells[-1]) > 24:
                k = "quote"
            ok = supported(page, cells, k)
            if ok is None:
                continue
            disc = False
            if control and npg >= 4:
                ctrl = ((page + max(3, npg // 3) - 1) % npg) + 1
                if ctrl != page:
                    disc = supported(ctrl, cells, k) is False
            checks.append({"bucket": bucket, "page": page, "ok": ok, "disc": disc,
                           "sample": (cells[0][:40] if cells else "")})

    try:
        run(card.absolute_max, "absolute_max", "cell")
        run(card.key_params, "key_params", "cell")
        run(card.pins, "pins", "cell")
        run(card.gotchas, "gotchas", "quote")
    finally:
        doc.close()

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

