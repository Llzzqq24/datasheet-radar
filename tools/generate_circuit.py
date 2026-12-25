"""把某个器件的手册要点卡 → 参考电路描述 → 可直接 invoke 的落图脚本。

用法：
    python tools/generate_circuit.py C382139 --out tmp/draw_C382139.js
    lceda-pro invoke --session <sid> --code-file tmp/draw_C382139.js

前提：该器件的手册已在 sidecar/_cache/ 下（否则先通过 /card 下载一次）。
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "sidecar"))

from card_build import build          # noqa: E402
from circuit_gen import generate      # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("code", help="立创 C 编号，例如 C382139")
    ap.add_argument("--pdf", help="手册路径（默认 sidecar/_cache/<code>.pdf）")
    ap.add_argument("--out", help="输出 JS 路径（默认 <code>.draw.js）")
    args = ap.parse_args()

    pdf = args.pdf or os.path.join(ROOT, "sidecar", "_cache", args.code + ".pdf")
    if not os.path.exists(pdf):
        raise SystemExit(f"找不到手册：{pdf}\n请先用扩展面板查询/读取一次（会缓存到 _cache）")

    card = build(args.code, pdf)
    spec = generate(card)
    if not spec.get("ok"):
        print(f"[{args.code}] 无法生成：{spec.get('message')}")
        print(f"  引脚数={len(card.pins)}  章节={list(card.sections)}")
        return 1

    print(f"[{args.code}] {spec['title']}")
    print(f"  器件 {len(spec['parts'])} 个、网络 {len(spec['nets'])} 条"
          + (f"，未匹配引脚 {len(spec['missing'])} 个" if spec.get("missing") else ""))
    for n in spec["nets"]:
        print(f"    {n['name']:<8} " + " ".join(n["pins"]))
    if spec.get("missing"):
        print("  未匹配: " + ", ".join(spec["missing"]))

    with open(os.path.join(HERE, "draw_circuit.js"), encoding="utf-8") as f:
        body = f.read()
    out = args.out or (args.code + ".draw.js")
    with open(out, "w", encoding="utf-8") as f:
        f.write("// 自动生成：date=" + __import__("time").strftime("%Y-%m-%d") + "\n")
        f.write("const SPEC = " + json.dumps(spec, ensure_ascii=False) + ";\n")
        f.write(body)
    print(f"\n落图脚本已写入：{os.path.abspath(out)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())