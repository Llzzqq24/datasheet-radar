"""功能测试：4 个端到端案例（含 1 个负例），自动下载数据手册后断言。

运行：
    python tests/test_cases.py

说明：
- 手册来自公开 CDN，仓库不保存 PDF，避免版权与体积问题。
- 首次运行会下载到 tests/_cache/（已在 .gitignore 中）。
- 全部案例都选立创 CDN（atta.szlcsc.com）上的手册：原厂站点（ti.com 等）偶发连不上，
  放进自动化测试会造成误报。
- 无网络时案例标记 SKIP，不算失败。
"""
import os
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "sidecar"))

from card_build import build, verify_card  # noqa: E402

CACHE = os.path.join(HERE, "_cache")
ATT = "https://atta.szlcsc.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

CASES = [
    {
        "code": "C382139",
        "url": ATT + "/upload/public/pdf/source/20190327/C382139_EC85960E6FE3E26856C240C81751A184.pdf",
        "why": "中文短手册（7 页）+ 有框线表：验证绝对值表与引脚说明",
        "expect": {"min_items": 10, "min_validity": 0.70, "needs_any": ["absolute_max", "key_params"]},
    },
    {
        "code": "C15051",
        "url": ATT + "/upload/public/pdf/source/20240315/437CA6FCECC7F1E554266F7D3B71CA0D.pdf",
        "why": "无框线表格（17 页）：坐标聚类补回，验证 borderless 通路",
        "expect": {"min_items": 10, "min_validity": 0.60, "needs_any": ["key_params", "absolute_max"]},
    },
    {
        "code": "C5947",
        "url": ATT + "/upload/public/pdf/source/20240724/C3A3241CA190230F407C83CEC4244600.pdf",
        "why": "英文多列手册（21 页）：跨语言 + 多列表格",
        "expect": {"min_items": 10, "min_validity": 0.60, "needs_any": ["absolute_max", "key_params"]},
    },
    {
        "code": "C55381751",
        "url": ATT + "/upload/public/pdf/source/20260728/FBB9D83DA620AAAD3D38DA94F40AC4B3.pdf",
        "why": "负例：功率电感手册没有规格章节，必须优雅降级而不是编造",
        "expect": {"max_items": 8},
    },
]


def fetch(code, url, retries=2):
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, code + ".pdf")
    if os.path.exists(path) and os.path.getsize(path) > 2000:
        return path, "cached"
    last = "unknown"
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                data = r.read()
            if data[:4] != b"%PDF":
                last = "不是 PDF"
                continue
            open(path, "wb").write(data)
            return path, "downloaded"
        except Exception as e:
            last = type(e).__name__
            time.sleep(1)
    return None, last


def main():
    rows, failed, skipped = [], 0, 0
    for c in CASES:
        t0 = time.time()
        path, how = fetch(c["code"], c["url"])
        if not path:
            print(f"  SKIP  {c['code']}  下载失败（{how}）——无网络时属预期")
            skipped += 1
            continue
        card = build(c["code"], path)
        v = verify_card(card, path)
        exp = c["expect"]
        problems = []
        if "min_items" in exp and v["total"] < exp["min_items"]:
            problems.append(f"条目 {v['total']} < {exp['min_items']}")
        if "max_items" in exp and v["total"] > exp["max_items"]:
            problems.append(f"条目 {v['total']} > {exp['max_items']}（负例不应编造）")
        if "min_validity" in exp and v["validity"] < exp["min_validity"]:
            problems.append(f"页码归属 {v['validity']:.0%} < {exp['min_validity']:.0%}")
        if "needs_any" in exp and not any(getattr(card, k) for k in exp["needs_any"]):
            problems.append(f"缺少 {exp['needs_any']} 中任一字段")
        status = "PASS" if not problems else "FAIL"
        if problems:
            failed += 1
        rows.append((c["code"], status, v["total"], v["validity"], how,
                     round(time.time() - t0, 1), "; ".join(problems), c["why"]))

    print(f"\n{'code':<11}{'结果':<6}{'条目':>5}{'页码归属':>9}{'取数':>11}{'耗时':>7}  说明")
    print("-" * 106)
    for code, st, n, val, how, sec, prob, why in rows:
        print(f"{code:<11}{st:<6}{n:>5}{val:>8.0%}{how:>11}{sec:>6.1f}s  {why}")
        if prob:
            print(f"{'':<11}└─ {prob}")

    print(f"\n通过 {len(rows)-failed}/{len(rows)}，跳过 {skipped}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())