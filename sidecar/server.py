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
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

VERSION = "0.2.1"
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