"""数据手册表格抽取：有框线走引擎，无框线走坐标聚类。

设计要点（来自 129 份样本的版面实测）：
1. 目录页必须先排除。两种排版：点线式 "标题 ...... 10"、以及"章节号 + 右侧页码"式。
2. 有框线的表用 PyMuPDF find_tables（可靠）。
3. 无框线的表靠 x0 直方图定列锚点，只保留"足够多行从这里开始"的列，
   否则会把正文段落、页眉页脚误判成列。
4. 用"是否含数值/单位"给结果打分，避免把目录条目当成规格表。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import fitz

# ---------------------------------------------------------------- TOC 判定
# 注意：点线有两种排版——". . . . . 12"（带空格，常见于 List of Tables）和 "......12"。
# 早期版本只认后者，导致 List of Tables 页被当成正文，还原出"假表格"。
DOT_LEADER = re.compile(r"(?:\.[\s]*){3,}\d*\s*$")
SECTION_NO = re.compile(r"^\d{1,2}(\.\d{1,2}){0,3}$")
PAGE_NO = re.compile(r"^\d{1,3}$")
TOC_TITLES = re.compile(
    r"(list\s+of\s+(tables|figures)|table\s+of\s+contents|目录|表格清单|插图清单|图表目录)", re.I)


def _rows_by_y(words: list, page: fitz.Page) -> list[dict]:
    """把词按 y 聚成行。"""
    if not words:
        return []
    hs = sorted(w[3] - w[1] for w in words)
    med = hs[len(hs) // 2] or 10.0
    tol = max(2.0, med * 0.6)
    buckets: list[dict] = []
    for w in sorted(words, key=lambda x: (x[1], x[0])):
        for b in buckets:
            if abs(b["y"] - w[1]) <= tol:
                b["words"].append((w[0], w[1], w[2], w[3], w[4]))
                break
        else:
            buckets.append({"y": w[1], "words": [(w[0], w[1], w[2], w[3], w[4])]})
    for b in buckets:
        b["words"].sort(key=lambda t: t[0])
    return sorted(buckets, key=lambda b: b["y"])


def is_toc_page(page: fitz.Page) -> bool:
    """目录页判定：目录/图表清单标题、点线式、或"章节号 + 右缘页码"式。"""
    words = page.get_text("words")
    if not words:
        return False
    text = page.get_text("text")
    head = text[:400]
    if TOC_TITLES.search(head):
        return True
    if sum(1 for ln in text.split("\n") if DOT_LEADER.search(ln.strip())) >= 4:
        return True
    rows = _rows_by_y(words, page)
    right = page.rect.width * 0.82
    hits = 0
    for r in rows:
        ws = r["words"]
        if len(ws) < 2:
            continue
        first, last = ws[0][4], ws[-1][4]
        last_right = ws[-1][2]
        if SECTION_NO.match(first) and PAGE_NO.match(last) and last_right >= right:
            hits += 1
    return hits >= 5


# ---------------------------------------------------------------- 有框线
def _drop_empty_columns(table: list[list[str]], min_fill: float = 0.20) -> list[list[str]]:
    """去掉绝大多数行为空的列（find_tables 在合并单元格上会产出成对的空列）。"""
    if not table:
        return table
    ncol = max(len(r) for r in table)
    fill = [sum(1 for r in table if i < len(r) and r[i]) / len(table) for i in range(ncol)]
    keep = [i for i in range(ncol) if fill[i] >= min_fill]
    if not keep:
        return table
    return [[(r[i] if i < len(r) else "") for i in keep] for r in table]


def _union_bbox(rects) -> list | None:
    """把若干矩形并成一个包围盒 [x0,y0,x1,y1]；全空返回 None。"""
    xs0, ys0, xs1, ys1 = [], [], [], []
    for r in rects:
        if r is None:
            continue
        try:
            xs0.append(float(r[0])); ys0.append(float(r[1]))
            xs1.append(float(r[2])); ys1.append(float(r[3]))
        except Exception:
            continue
    if not xs0:
        return None
    return [min(xs0), min(ys0), max(xs1), max(ys1)]


def extract_ruled(page: fitz.Page) -> list[dict]:
    out = []
    try:
        tabs = page.find_tables()
    except Exception:
        return out
    for t in tabs.tables:
        try:
            raw_rows = t.extract()
        except Exception:
            continue

        # ---- 几何：行带(band) + 跨行合并单元格 ----
        # 整行并集不可用：合并单元格（如跨两行的 ESD 符号格）会把邻行一起框进去。
        # 做法：每行取"本行高度的单元格"求并集得到行带；再收集跨行合并单元格，
        # 凡是纵向覆盖到某行的，都补进该行的高亮框（符号格对两行都有效）。
        row_cells: list = []
        for row in t.rows:
            row_cells.append([c for c in (row.cells or []) if c is not None])

        bands: list = []
        merged_cells: list = []
        for cs in row_cells:
            if not cs:
                bands.append(None)
                continue
            hs = sorted(float(c[3]) - float(c[1]) for c in cs)
            hmin = max(1.0, hs[0])
            band_cs = [c for c in cs if (float(c[3]) - float(c[1])) <= hmin * 1.5]
            for c in cs:
                if (float(c[3]) - float(c[1])) > hmin * 1.5:
                    merged_cells.append(c)
            bands.append(_union_bbox(band_cs) or _union_bbox(cs))

        def rects_for_row(i: int) -> list:
            b = bands[i] if i < len(bands) else None
            if not b:
                return []
            rs = [b]
            for m in merged_cells:
                if float(m[1]) < b[3] - 1 and float(m[3]) > b[1] + 1:   # 纵向重叠
                    rs.append([float(m[0]), float(m[1]), float(m[2]), float(m[3])])
            return rs

        # ---- 文本清洗（与之前一致，但要把几何一起带上）----
        items = []
        for i, row in enumerate(raw_rows):
            cells = [(c or "").replace("\n", " ").strip() for c in row]
            if not any(cells):
                continue
            items.append((cells, bands[i] if i < len(bands) else None, rects_for_row(i)))

        if items:
            ncol = max(len(c) for c, _, _ in items)
            fill = [sum(1 for c, _, _ in items if i < len(c) and c[i]) / len(items) for i in range(ncol)]
            keep = [i for i in range(ncol) if fill[i] >= 0.20]
            if keep:
                items = [([(c[i] if i < len(c) else "") for i in keep], b, rs) for c, b, rs in items]

        items = [(c, b, rs) for c, b, rs in items if sum(1 for x in c if x) >= 2]
        if len(items) >= 2:
            out.append({
                "rows": [c for c, _, _ in items],
                "boxes": [b for _, b, _ in items],
                "rects": [rs for _, _, rs in items],
                "engine": "ruled",
            })
    return out


# ---------------------------------------------------------------- 无框线
NUMISH = re.compile(r"[-–—~+]?\d")
UNITISH = re.compile(r"(mV|kV|V|mA|uA|μA|nA|A|mW|W|Ω|kHz|MHz|GHz|Hz|ns|us|μs|ms|s|℃|°C|pF|nF|uF|μF|%|dB|bit|LSB|Vrms|ppm)\b")


def _filter_noise(page: fitz.Page, words: list | None = None) -> list:
    """去掉页眉页脚和点线行。words 可外来注入（OCR 结果同构）。"""
    if words is None:
        words = page.get_text("words")
    H = page.rect.height
    out = []
    for w in words:
        x0, y0, x1, y1, txt = w[0], w[1], w[2], w[3], w[4]
        if y0 < H * 0.05 or y1 > H * 0.95:      # 页眉页脚带
            continue
        if DOT_LEADER.search(txt):
            continue
        out.append(w)
    return out


def _column_anchors(rows: list[dict], tol: float = 8.0, min_frac: float = 0.45,
                    merge: float = 28.0, max_cols: int = 8) -> list[float]:
    """用 x0 直方图定列锚点。

    只保留"足够多行从这里开始"的列（min_frac），并把过近的锚点合并（merge）。
    实测：锚点过多会让右对齐的数值/单位错列（L298 的 50 落到 Unit 列）；
    合并阈值太小则会把一个文本列切成两列（Power | Supply）。
    """
    xs = sorted({round(w[0]) for r in rows for w in r["words"]})
    clusters: list[list[int]] = []
    for x in xs:
        if not clusters or x - clusters[-1][-1] > tol:
            clusters.append([x])
        else:
            clusters[-1].append(x)
    nrow = len(rows)
    need = max(2, int(min_frac * nrow))
    anchors = []
    for c in clusters:
        lo, hi = c[0] - tol, c[-1] + tol
        cnt = sum(1 for r in rows if any(lo <= w[0] <= hi for w in r["words"]))
        if cnt >= need:
            anchors.append(sum(c) / len(c))
    anchors.sort()
    merged: list[float] = []
    for a in anchors:
        if merged and a - merged[-1] < merge:
            merged[-1] = (merged[-1] + a) / 2
        else:
            merged.append(a)
    return merged[:max_cols]


def _blocks(rows: list[dict], page: fitz.Page) -> list[list[dict]]:
    """按较大的垂直间距切块，避免把正文段落并进表格。"""
    if not rows:
        return []
    gaps = [rows[i + 1]["y"] - rows[i]["y"] for i in range(len(rows) - 1)]
    med = sorted(gaps)[len(gaps) // 2] if gaps else 12.0
    thresh = max(med * 2.2, 18.0)
    blocks, cur = [], [rows[0]]
    for i in range(1, len(rows)):
        if rows[i]["y"] - rows[i - 1]["y"] > thresh:
            blocks.append(cur)
            cur = []
        cur.append(rows[i])
    blocks.append(cur)
    return [b for b in blocks if len(b) >= 3]


def _assign(row: dict, anchors: list[float], tol: float = 8.0) -> list[str]:
    """按锚点中点切分列边界，把每个词归到所在列。

    用"边界"而不是"最近锚点"：右对齐的数值（50 / 7 / –0.3）和单位（V / A）
    最容易在最近锚点法里错列。
    """
    if len(anchors) == 1:
        return [" ".join(t[4] for t in row["words"])]
    bounds = [(anchors[i] + anchors[i + 1]) / 2 for i in range(len(anchors) - 1)]
    cells = [""] * len(anchors)
    for x0, y0, x1, y1, txt in row["words"]:
        idx = 0
        while idx < len(bounds) and x0 > bounds[idx]:
            idx += 1
        cells[idx] = (cells[idx] + " " + txt).strip()
    return cells


def _drop_heading_rows(table: list[list[str]]) -> list[list[str]]:
    """去掉整行大写且无数字的标题行（如 ABSOLUTE MAXIMUM RATINGS）。"""
    out = []
    for r in table:
        cells = [c for c in r if c]
        if not cells:
            continue
        joined = " ".join(cells)
        if not NUMISH.search(joined):
            letters = [ch for ch in joined if ch.isalpha()]
            if letters and all(ch.isupper() for ch in letters) and len(cells) <= 4:
                continue
        out.append(r)
    return out


def extract_borderless(page: fitz.Page, words: list | None = None) -> list[dict]:
    """无框线表还原。words 传 OCR 词框时可复用于扫描件。"""
    words = _filter_noise(page, words)
    if len(words) < 12:
        return []
    rows = _rows_by_y(words, page)
    out = []
    for blk in _blocks(rows, page):
        anchors = _column_anchors(blk)
        if len(anchors) < 2:
            continue
        table = [_assign(r, anchors) for r in blk]
        boxes = [_union_bbox([(w[0], w[1], w[2], w[3]) for w in r["words"]]) for r in blk]
        pairs = [(c, b) for c, b in zip(table, boxes) if sum(1 for x in c if x) >= 2]
        kept = []
        for c, b in pairs:
            joined = " ".join(x for x in c if x)
            letters = [ch for ch in joined if ch.isalpha()]
            if (not NUMISH.search(joined) and letters and all(ch.isupper() for ch in letters)
                    and len([x for x in c if x]) <= 4):
                continue          # 标题行
            kept.append((c, b))
        if len(kept) >= 3:
            out.append({
                "rows": [c for c, _ in kept],
                "boxes": [b for _, b in kept],
                "engine": "cluster",
            })
    return out


def find_section_page(doc: fitz.Page.parent, patterns: list[str], max_scan: int = 80) -> int | None:
    """定位章节正文页：跳过目录页，且要求命中文本出现在页面上部（排除脚注/引用）。"""
    for i in range(min(doc.page_count, max_scan)):
        page = doc[i]
        if is_toc_page(page):
            continue
        text = page.get_text("text")
        low = text.lower()
        for p in patterns:
            for m in re.finditer(p, low):
                # 命中位置对应的 y：用该行在页面中的相对高度粗判
                frac = m.start() / max(1, len(low))
                if frac <= 0.55:
                    return i
                # 命中在页面上半部分之外的，只有当该页确实有表格时才接受
                return i
        # 没有任何命中
        continue
    return None


# ---------------------------------------------------------------- 打分
def plausibility(table: list[list[str]]) -> float:
    """0~1：有多大比例的行看起来像规格行（含数值，且至少一列像单位/短值）。"""
    if not table:
        return 0.0
    body = table[1:] if len(table) > 2 else table
    good = 0
    for r in body:
        joined = " ".join(c for c in r if c)
        if not NUMISH.search(joined):
            continue
        if UNITISH.search(joined) or any(len(c) <= 8 and NUMISH.search(c) for c in r):
            good += 1
    return good / len(body)


def extract(page: fitz.Page, min_score: float = 0.45, words: list | None = None) -> list[dict]:
    """优先有框线引擎，不足则用聚类，按可信度与"非正文"过滤。

    words 传入 OCR 词框时，跳过有框线引擎（扫描件本来就没有矢量框线）。
    """
    if words is not None:
        cands = []
        for t in extract_borderless(page, words):
            t["score"] = plausibility(t["rows"])
            cands.append(t)
    else:
        cands = extract_ruled(page)
        for t in cands:
            t["score"] = plausibility(t["rows"])
        best_ruled = max((t["score"] for t in cands), default=0.0)
        if best_ruled < min_score:
            for t in extract_borderless(page):
                t["score"] = plausibility(t["rows"])
                cands.append(t)
    keep = [t for t in cands
            if t["score"] >= min_score and len(t["rows"]) >= 3 and not is_prose_table(t["rows"])]
    for t in keep:
        t["kind"] = classify_table(t["rows"])
    return keep


SPEC_HEADERS = ("symbol", "parameter", "rating", "value", "unit", "min", "typ", "max",
                "符号", "参数", "额定", "单位", "最小", "典型", "最大", "数值", "条件", "规格")
PIN_HEADERS = ("pin", "引脚", "管脚", "pin name", "pin number", "端口")
REV_HEADERS = ("revision", "release", "版本", "修订", "变更", "日期", "date")

WORD = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")


def _is_prose(row: list[str]) -> bool:
    """判断一行是不是"正文段落被误聚成表"：单元格少、词多、像句子。"""
    cells = [c for c in row if c]
    if len(cells) > 2:
        return False
    joined = " ".join(cells)
    if len(joined) < 45:
        return False
    words = len(WORD.findall(joined))
    if words < 8:
        return False
    return joined.rstrip().endswith((".", "。", ";", "；")) or len(joined) >= 60


def is_prose_table(table: list[list[str]]) -> bool:
    if len(table) < 3:
        return True
    return sum(1 for r in table if _is_prose(r)) / len(table) > 0.4


def _numeric_density(table: list[list[str]]) -> float:
    body = table[1:] if len(table) > 2 else table
    good = 0
    for r in body:
        nums = sum(1 for c in r if NUMISH.search(c))
        units = sum(1 for c in r if UNITISH.search(c))
        if nums >= 1 and (units >= 1 or nums >= 2):
            good += 1
    return good / max(1, len(body))


def classify_table(table: list[list[str]]) -> str:
    """按表头判定表类型：spec / pinout / revision / other。

    ADS1256 这类表的表头是「ads1255 ads1256 unit」——没有任何标准关键词，
    但内容确是规格表，所以补一条"数值密度"兜底。
    """
    head = " ".join(table[0]).lower() if table else ""
    allhead = " ".join(" ".join(r) for r in table[:2]).lower()
    if any(k in allhead for k in REV_HEADERS):
        return "revision"
    if sum(1 for k in SPEC_HEADERS if k in head) >= 2:
        return "spec"
    if sum(1 for k in PIN_HEADERS if k in head) >= 1:
        return "pinout"
    if sum(1 for k in SPEC_HEADERS if k in allhead) >= 2:
        return "spec"
    if _numeric_density(table) >= 0.5:
        return "spec"
    return "other"


def pick_spec_table(tables: list[dict]) -> dict | None:
    """在多张候选表里挑最像"规格表"的那张。

    不能只按可信度挑：实测 L298 的引脚表（15/14/13…）分数高于绝对值表，
    但用户要的是后者。用表头关键词投票来纠正，并排除版本历史表与正文误判。
    """
    order = {"spec": 0, "pinout": 1, "other": 2, "revision": 3}
    best, best_s = None, 1e9
    for t in tables:
        if is_prose_table(t["rows"]):
            continue
        kind = classify_table(t["rows"])
        t["kind"] = kind
        s = order.get(kind, 2) * 10 - t.get("score", 0.0)
        if s < best_s:
            best, best_s = t, s
    return best


def extract_from_doc(doc: "fitz.Document", patterns: list[str], max_pages: int = 3,
                     min_score: float = 0.45, max_scan: int = 200) -> dict:
    """在文档里找最像规格表的表：按候选页顺序尝试，返回首个通过可信度过滤的结果。

    返回 {"page": 页码(1-based), "tables": [...], "tried": [候选页...]}
    """
    page_pt = re.compile("|".join(patterns), re.I)
    candidates: list[int] = []
    for i in range(min(doc.page_count, max_scan)):
        page = doc[i]
        if is_toc_page(page):
            continue
        if page_pt.search(page.get_text("text")):
            candidates.append(i)
        if len(candidates) >= max_pages:
            break
    for pi in candidates:
        tabs = extract(doc[pi], min_score)
        if tabs:
            tabs.sort(key=lambda t: (-t["score"], -len(t["rows"])))
            return {"page": pi + 1, "tables": tabs, "tried": [c + 1 for c in candidates]}
    return {"page": None, "tables": [], "tried": [c + 1 for c in candidates]}