"""手册雷达本地解析服务（sidecar）。

为什么需要它：
- 插件页面（渲染进程）直接下载数据手册会被 CDN 拦（403，CORS/防盗链），本地直连则正常；
- 反之客户端内部接口 `/api/eda/product/search` 只能从编辑器内调，本地直连被 WAF 拦（418）。
所以分工是：插件取 JSON → 传 pdfFileUrl 给 sidecar → sidecar 下载解析。

只依赖标准库 + PyMuPDF，避免再动环境。

启动：
    python sidecar/server.py                # 默认 127.0.0.1:8765
    set DS_SIDECAR_PORT=9000 && python sidecar/server.py
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

VERSION = "0.2.4"
# 8731 是刻意选的：8765 在 Windows 上常被别的程序占用，
# 实测面板连上 8765 却拿到别的服务的 JSON（字段全 undefined）。
DEFAULT_PORT = int(os.environ.get("DS_SIDECAR_PORT", "8731"))
HOST = "127.0.0.1"
STARTED_AT = time.time()

# 手册与解析结果的本地缓存（不入库）
CACHE_DIR = os.path.join(HERE, "_cache")
os.makedirs(CACHE_DIR, exist_ok=True)


def health() -> dict:
    info = {
        "ok": True,
        "service": "datasheet-radar-sidecar",
        "version": VERSION,
        "uptimeSec": round(time.time() - STARTED_AT, 1),
        "python": sys.version.split()[0],
        "cacheDir": CACHE_DIR,
    }
    try:
        import fitz
        info["pymupdf"] = getattr(fitz, "__version__", getattr(fitz, "VersionBind", "?"))
    except Exception as e:
        info["pymupdf"] = None
        info["pymupdfError"] = str(e)
    try:
        import importlib.util
        info["ocr"] = bool(importlib.util.find_spec("rapidocr_onnxruntime"))
    except Exception:
        info["ocr"] = False
    return info


ATT = "https://atta.szlcsc.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def _abs_pdf_url(u: str) -> str:
    return u if u.startswith("http") else ATT + u


def _download_pdf(url: str, dest: str, refresh: bool = False) -> str:
    """下载手册到缓存；返回 cached / downloaded。"""
    if not refresh and os.path.exists(dest) and os.path.getsize(dest) > 2000:
        return "cached"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=90) as r:
        data = r.read()
    if data[:4] != b"%PDF":
        raise ValueError("响应不是 PDF（可能被 CDN 拦截）")
    with open(dest, "wb") as f:
        f.write(data)
    return "downloaded"


def build_card(code: str, pdf: str, verify: bool = True, refresh: bool = False) -> dict:
    """下载 + 解析 + （可选）校验，返回要点卡。"""
    from card_build import build, verify_card

    t0 = time.time()
    url = _abs_pdf_url(pdf)
    path = os.path.join(CACHE_DIR, f"{code}.pdf")
    how = _download_pdf(url, path, refresh)
    t_dl = time.time() - t0

    t1 = time.time()
    card = build(code, path)
    t_build = time.time() - t1

    out = {
        "ok": True,
        "code": code,
        "pdf": url,
        "download": how,
        "pdfBytes": os.path.getsize(path),
        "ms": {"download": round(t_dl * 1000), "build": round(t_build * 1000)},
        "card": card.to_dict(),
    }

    if verify:
        t2 = time.time()
        out["verify"] = verify_card(card, path)
        out["ms"]["verify"] = round((time.time() - t2) * 1000)

    out["ms"]["total"] = round((time.time() - t0) * 1000)
    try:
        with open(os.path.join(CACHE_DIR, f"{code}.card.json"), "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    except Exception:
        pass
    return out


_TOKEN_SPLIT = None


def _candidate_tokens(tok: str) -> list[str]:
    """为一个检索词生成降级候选链。

    实测三种失败原因，都在这里兜住：
    1) 下标/上标：原文是 `TBAT_SHT` 一个词，表格抽取却拆成 `T BAT SHT`；
       → 去空白/下划线/竖线的紧凑形式，以及各段字母串，都能命中。
    2) 句子跨行：`page.search_for` 只在单行内匹配，整句必失败；
       → 逐级尝试前缀（12/8/6/4 字），首句片段通常落在第一行里。
    3) 区间/单位混排：`-0.3~0.3` 这类整体搜不到时，退到前半段。
    """
    import re as _re

    tok = (tok or "").strip()
    if not tok:
        return []
    out: list[str] = []

    def add(s):
        s = (s or "").strip()
        if len(s) >= 2 and s not in out:
            out.append(s)

    add(tok)
    compact = _re.sub(r"[\s_|]+", "", tok)
    add(compact)

    # 各段字母串（≥3 字符），应对上/下标被拆开的情况
    for part in _re.split(r"[\s_|]+", tok):
        if len(part) >= 3 and _re.search(r"[A-Za-z]", part):
            add(part)

    # 前缀降级
    for n in (12, 8, 6, 4):
        if len(tok) > n:
            add(tok[:n])
        if len(compact) > n:
            add(compact[:n])

    # 取第一个短句（逗号/顿号/分号前）
    head = _re.split(r"[，,、；;：:]", tok)[0]
    if head and head != tok:
        add(head)

    return out[:10]


def _sq(text: str) -> str:
    return re.sub(r"\s+", "", (text or "")).lower()


def _page_lines(page) -> list:
    """取页面的文本行及其包围盒（用于跨行定位）。"""
    import fitz

    lines = []
    try:
        d = page.get_text("dict")
    except Exception:
        return lines
    for block in d.get("blocks", []):
        for ln in block.get("lines", []):
            txt = "".join(s.get("text", "") for s in ln.get("spans", []))
            if txt.strip():
                lines.append((fitz.Rect(ln["bbox"]), txt))
    return lines


def _multiline_rects(page, tok: str, probe_len: int = 24, max_lines: int = 6) -> list:
    """跨行定位：把句子在"行序列"里找到，再按字符位置切出每行的矩形。

    这是修「易踩的坑只高亮前几个字」的关键——`search_for` 只在单行内匹配，
    而手册里一句话常跨 2–3 行。做法是把整页各行的去空白文本拼起来做子串查找，
    再把匹配区间映射回具体的行与横向偏移。
    """
    import fitz

    target = _sq(tok)
    if len(target) < 8:
        return []
    lines = _page_lines(page)
    if not lines:
        return []

    joined = ""
    spans = []
    for i, (rect, txt) in enumerate(lines):
        s = _sq(txt)
        spans.append((len(joined), len(joined) + len(s), i, s))
        joined += s

    pos = joined.find(target[:probe_len])
    if pos < 0:
        pos = joined.find(target[:12])
    if pos < 0:
        return []

    end = min(len(joined), pos + len(target))
    rects = []
    for start, stop, idx, s in spans:
        if stop <= pos:
            continue
        if start >= end:
            break
        rect, _ = lines[idx]
        a = max(0, pos - start)
        b = min(len(s), end - start)
        if b <= a:
            continue
        w = rect.width / max(1, len(s))
        rects.append(fitz.Rect(rect.x0 + a * w, rect.y0, rect.x0 + b * w, rect.y1))
        if len(rects) >= max_lines:
            break
    return rects


def _expand_rect_to_word(page, rect, max_gap: float = 3.0) -> list:
    """把"片段命中"扩展成它所在的完整词（含上下标被拆开的情况）。

    实测：`TBAT_SHT` 在 PDF 里是一个词，但表格抽取拆成了 `T BAT SHT`；
    降级搜索只能命中 `SHT` 片段，只框片段看起来像"没框到"。
    这里把命中矩形扩到包含它的整词，并把同一基线上间距极小的相邻词一并并入，
    使 `TBAT` 与 `_SHT` 这种被拆开的上下标合成一个框。
    """
    import fitz

    try:
        words = page.get_text("words")
    except Exception:
        return [rect]

    hit = []
    for w in words:
        wr = fitz.Rect(w[0], w[1], w[2], w[3])
        if wr.intersects(rect) or rect.contains(wr):
            hit.append((wr, w))
    if not hit:
        return [rect]

    # 取与命中矩形重叠最多的词作为锚点
    def _overlap(r0):
        try:
            inter = r0 & rect
            return inter.get_area() if inter else 0.0
        except Exception:
            return 0.0

    hit.sort(key=lambda t: -_overlap(t[0]))
    anchor, aw = hit[0]
    union = fitz.Rect(anchor)

    idx = words.index(aw)
    # 向右扩
    for j in range(idx + 1, len(words)):
        w = words[j]
        wr = fitz.Rect(w[0], w[1], w[2], w[3])
        if abs(wr.y0 - union.y0) > 4:
            break
        if wr.x0 - union.x1 > max_gap:
            break
        union |= wr
    # 向左扩
    for j in range(idx - 1, -1, -1):
        w = words[j]
        wr = fitz.Rect(w[0], w[1], w[2], w[3])
        if abs(wr.y0 - union.y0) > 4:
            break
        if union.x0 - wr.x1 > max_gap:
            break
        union |= wr

    return [union]


def _highlight_rects(page, tok: str) -> list:
    """一个检索词 → 要画的矩形列表。

    顺序：整词精确匹配 → 跨行整句定位 → 片段降级（取命中次数最少的片段，
    因为命中越少越可能唯一指向目标位置；命中后再扩展到完整词）。
    """
    tok = (tok or "").strip()
    if len(tok) < 2:
        return []
    try:
        rects = page.search_for(tok)
    except Exception:
        rects = []
    if rects:
        return rects[:3]

    rects = _multiline_rects(page, tok)
    if rects:
        return rects

    best: list = []
    for i, cand in enumerate(_candidate_tokens(tok)):
        if i == 0:
            continue
        try:
            rr = page.search_for(cand)
        except Exception:
            rr = []
        if rr and (not best or len(rr) < len(best)):
            best = rr
    if not best:
        return []
    # 片段命中后扩到完整词：`SHT` → `TBAT_SHT`，避免"只框了下标"
    return _expand_rect_to_word(page, best[0])


def render_page_png(pdf_path: str, page_no: int, tokens: list[str],
                    width: int = 1400, max_highlights: int = 8,
                    rects: list | None = None) -> tuple[bytes, int]:
    """把某页渲染成 PNG，并在命中位置画高亮框。

    为什么由 sidecar 渲染：面板（渲染进程）下载 PDF 会被 CDN 拦（403），
    而 sidecar 本地直连正常；渲染成图片后内嵌显示，等于把"点回原文"做成了可看的效果。

    返回 (png 字节, 实际高亮处数)。
    """
    import fitz

    doc = fitz.open(pdf_path)
    try:
        if not (1 <= page_no <= doc.page_count):
            raise ValueError(f"页码超出范围 1..{doc.page_count}")
        page = doc[page_no - 1]

        hits = 0
        if rects:
            # 优先用卡片里带的精确矩形：这是提取时的原始位置，
            # 不会出现"同名/同值命中别行"的问题。
            for r in rects:
                if hits >= max_highlights:
                    break
                try:
                    rr = fitz.Rect(float(r[0]), float(r[1]), float(r[2]), float(r[3]))
                except Exception:
                    continue
                if rr.is_empty or rr.width <= 0 or rr.height <= 0:
                    continue
                page.draw_rect(rr, color=(0.85, 0.1, 0.1), width=1.4,
                               fill=(1.0, 0.9, 0.2), fill_opacity=0.35,
                               overlay=True)
                hits += 1
        else:
            for tok in tokens:
                tok = (tok or "").strip()
                if len(tok) < 2:
                    continue
                for r in _highlight_rects(page, tok):
                    if hits >= max_highlights:
                        break
                    page.draw_rect(r, color=(0.85, 0.1, 0.1), width=1.4,
                                   fill=(1.0, 0.9, 0.2), fill_opacity=0.35,
                                   overlay=True)
                    hits += 1
                if hits >= max_highlights:
                    break

        scale = max(1.0, min(3.0, width / max(1.0, page.rect.width)))
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
        return pix.tobytes("png"), hits
    finally:
        doc.close()


_UI_STATE: dict = {"code": "", "pdf": "", "title": ""}


def build_circuit(code: str, pdf: str) -> dict:
    """要点卡 → 参考电路描述。"""
    from card_build import build
    from circuit_gen import generate

    path = os.path.join(CACHE_DIR, f"{code}.pdf")
    _download_pdf(_abs_pdf_url(pdf), path)
    card = build(code, path)
    spec = generate(card)
    spec["pdf"] = _abs_pdf_url(pdf)
    return spec


class Handler(BaseHTTPRequestHandler):
    server_version = "DatasheetRadar/0.2"

    def _cors(self):
        # 面板（编辑器内 iframe）与浏览器都可能跨源访问，统一放开
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")

    def _json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        if path == "/ui-state":
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b"{}"
            try:
                data = json.loads(body.decode("utf-8") or "{}")
            except Exception:
                data = {}
            if isinstance(data, dict):
                if data.get("code"):
                    _UI_STATE["code"] = str(data["code"])
                if data.get("pdf"):
                    _UI_STATE["pdf"] = str(data["pdf"])
                if "title" in data:
                    _UI_STATE["title"] = str(data.get("title") or "")
            self._json({"ok": True, "state": _UI_STATE})
            return
        self._json({"ok": False, "error": "not_found", "path": path}, 404)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        if path == "/ping":
            self._json(health())
            return

        if path == "/card":
            code = (qs.get("code") or [""])[0]
            pdf = (qs.get("pdf") or [""])[0]
            verify = (qs.get("verify") or ["1"])[0] in ("1", "true", "yes")
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            if not code:
                self._json({"ok": False, "error": "missing code"}, 400)
                return
            if not pdf:
                self._json({"ok": False, "error": "missing pdf url",
                            "hint": "由插件从器件接口取 pdfFileUrl 后传入"}, 400)
                return
            try:
                result = build_card(code, pdf, verify=verify, refresh=refresh)
                self._json(result, 200 if result.get("ok") else 200)
            except Exception as e:
                self._json({"ok": False, "error": "exception",
                            "message": f"{type(e).__name__}: {e}"}, 500)
            return

        if path == "/page.png":
            code = (qs.get("code") or [""])[0]
            pdf = (qs.get("pdf") or [""])[0]
            try:
                page_no = int((qs.get("page") or ["0"])[0])
            except ValueError:
                page_no = 0
            # 多个高亮词用重复的 hl= 参数传递（不用分隔符：区间值里本身含 "~"）
            tokens = [t for t in (qs.get("hl") or []) if t.strip()]
            try:
                width = int((qs.get("w") or ["1400"])[0])
            except ValueError:
                width = 1400

            if not code or not pdf or page_no < 1:
                self._json({"ok": False, "error": "need code, pdf, page"}, 400)
                return
            # 优先使用卡片里带的精确矩形（rects=JSON）
            raw_rects = (qs.get("rects") or [""])[0]
            rects: list = []
            if raw_rects:
                try:
                    parsed = json.loads(raw_rects)
                    if isinstance(parsed, list):
                        for r in parsed:
                            if isinstance(r, (list, tuple)) and len(r) >= 4:
                                rects.append([float(r[0]), float(r[1]), float(r[2]), float(r[3])])
                except Exception:
                    rects = []

            try:
                p = os.path.join(CACHE_DIR, f"{code}.pdf")
                _download_pdf(_abs_pdf_url(pdf), p)
                png, hits = render_page_png(p, page_no, tokens, width, rects=rects or None)
            except Exception as e:
                self._json({"ok": False, "error": "render_failed",
                            "message": f"{type(e).__name__}: {e}"}, 500)
                return

            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("X-Highlights", str(hits))
            self._cors()
            self.end_headers()
            self.wfile.write(png)
            return

        if path == "/ui-state":
            self._json({"ok": True, "state": _UI_STATE})
            return

        if path == "/circuit":
            code = (qs.get("code") or [""])[0] or _UI_STATE.get("code", "")
            pdf = (qs.get("pdf") or [""])[0] or _UI_STATE.get("pdf", "")
            if not code or not pdf:
                self._json({"ok": False, "error": "need code & pdf"}, 400)
                return
            try:
                self._json(build_circuit(code, pdf), 200)
            except Exception as e:
                self._json({"ok": False, "error": "exception",
                            "message": f"{type(e).__name__}: {e}"}, 500)
            return

        self._json({"ok": False, "error": "not_found", "path": path}, 404)

    def log_message(self, fmt, *args):
        sys.stderr.write("[sidecar] %s - %s\n" % (self.address_string(), fmt % args))


def serve(port=DEFAULT_PORT, block=True):
    httpd = ThreadingHTTPServer((HOST, port), Handler)
    print(f"手册雷达 sidecar v{VERSION} 已启动: http://{HOST}:{port}/ping")
    print(f"缓存目录: {CACHE_DIR}")
    if block:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n已停止")
    return httpd


def start_background(port=DEFAULT_PORT):
    httpd = serve(port, block=False)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, t


if __name__ == "__main__":
    serve()