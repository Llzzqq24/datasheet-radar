"""扫描件（无文本层）OCR 通路。

核心思路：OCR 引擎返回的是"框 + 文本"，和 PyMuPDF 的 words 结构本质相同。
所以 OCR 结果统一转成 (x0, y0, x1, y1, text) 的词坐标（换算回 PDF 点），
直接喂给 table_extract 的聚类函数即可复用同一套表格还原逻辑，不需要第二套实现。

引擎：RapidOCR（onnxruntime，离线，随包携带中英文模型，无需联网/无需 tesseract）。
"""
from __future__ import annotations

import os
import re

import fitz
import numpy as np

_ENGINE = None
# 每进程线程数。16 核上开 8 个 worker × 2 线程最优；
# 不限线程时 onnxruntime 会在每个进程里起满线程，实测把 5s/页拖到 31s/页。
_THREADS = os.environ.get("DS_OCR_THREADS", "2")


def _engine():
    global _ENGINE
    if _ENGINE is None:
        for var in ("OMP_NUM_THREADS", "ORT_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
            os.environ.setdefault(var, _THREADS)
        from rapidocr_onnxruntime import RapidOCR
        try:
            _ENGINE = RapidOCR(intra_op_num_threads=int(_THREADS))
        except TypeError:
            _ENGINE = RapidOCR()
    return _ENGINE


# ---------------------------------------------------------------- 判定
def text_chars(page: fitz.Page) -> int:
    return len(page.get_text("text").strip())


def is_scanned_page(page: fitz.Page, min_chars: int = 60) -> bool:
    """文本层几乎为空的页视为扫描页（判定阈值来自 129 份样本的字符/页分布）。"""
    return text_chars(page) < min_chars and bool(page.get_images(full=True))


def is_scanned_doc(doc: "fitz.Document", sample: int = 12, min_chars: int = 60) -> bool:
    if doc.page_count == 0:
        return False
    avg = sum(text_chars(doc[i]) for i in range(min(doc.page_count, sample))) / min(doc.page_count, sample)
    return avg < min_chars


# ---------------------------------------------------------------- 渲染 + OCR
def _page_bgr(page: fitz.Page, dpi: int) -> tuple[np.ndarray, float]:
    pix = page.get_pixmap(dpi=dpi, colorspace=fitz.csRGB, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    bgr = arr[:, :, ::-1].copy() if pix.n == 3 else arr[:, :, :3][:, :, ::-1].copy()
    return bgr, dpi / 72.0


def _normalize(result):
    """兼容 RapidOCR 不同版本的返回结构，统一成 [(box, text, score), ...]。"""
    if result is None:
        return []
    if hasattr(result, "boxes") and hasattr(result, "txts"):
        boxes = result.boxes if result.boxes is not None else []
        txts = result.txts if result.txts is not None else []
        scores = getattr(result, "scores", None) or [1.0] * len(txts)
        return list(zip(boxes, txts, scores))
    out = []
    for item in result:
        if isinstance(item, (list, tuple)) and len(item) == 3:
            out.append((item[0], item[1], item[2]))
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((item[0], item[1], 1.0))
    return out


def ocr_words(page: fitz.Page, dpi: int = 200, min_score: float = 0.5) -> list[tuple]:
    """OCR 一页，返回 (x0, y0, x1, y1, text) —— 坐标已换算回 PDF 点。"""
    img, scale = _page_bgr(page, dpi)
    res, _ = _engine()(img)
    words = []
    for box, txt, score in _normalize(res):
        if score is not None and score < min_score:
            continue
        txt = (txt or "").strip()
        if not txt:
            continue
        xs = [p[0] / scale for p in box]
        ys = [p[1] / scale for p in box]
        words.append((min(xs), min(ys), max(xs), max(ys), txt))
    return words


def text_from_words(words: list[tuple]) -> str:
    """把词框按 y 聚行还原成文本（尽量贴近 get_text 的阅读顺序）。"""
    if not words:
        return ""
    hs = sorted(w[3] - w[1] for w in words)
    tol = max(2.0, hs[len(hs) // 2] * 0.6)
    rows: list[dict] = []
    for w in sorted(words, key=lambda t: (t[1], t[0])):
        for r in rows:
            if abs(r["y"] - w[1]) <= tol:
                r["w"].append(w)
                break
        else:
            rows.append({"y": w[1], "w": [w]})
    lines = []
    for r in sorted(rows, key=lambda r: r["y"]):
        r["w"].sort(key=lambda t: t[0])
        parts = []
        for i, w in enumerate(r["w"]):
            if i and re.search(r"[A-Za-z0-9]$", parts[-1]) and re.match(r"^[A-Za-z0-9]", w[4]):
                parts.append(" ")
            parts.append(w[4])
        lines.append("".join(parts))
    return "\n".join(lines)


def squash(text: str) -> str:
    """去空白并转小写。

    OCR 会吞掉英文词间空格（"AbsoluteMaximumRatings"），
    而中文本来就没有空格，所以关键词匹配统一走"无空白"形式。
    """
    return re.sub(r"\s+", "", text).lower()


def ocr_text(page: fitz.Page, dpi: int = 200, min_score: float = 0.5) -> str:
    return text_from_words(ocr_words(page, dpi, min_score))


def doc_text_with_ocr(doc: "fitz.Document", dpi: int = 200, max_ocr_pages: int = 40,
                      min_chars: int = 60) -> dict:
    """逐页取文本；无文本层的页用 OCR 补齐。返回 {pages: [...], ocr_pages: [...]}。"""
    pages, ocr_pages = [], []
    for i in range(min(doc.page_count, max_ocr_pages)):
        page = doc[i]
        t = page.get_text("text")
        if len(t.strip()) < min_chars:
            t = ocr_text(page, dpi)
            ocr_pages.append(i + 1)
        pages.append(t)
    return {"pages": pages, "ocr_pages": ocr_pages}