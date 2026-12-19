"""规则版 vs 模型版对拍：同一套校验器给两边同时打分。

用法：
  python compare.py <rule_cards.json> <model_card_dir>

模型卡只需要是同样结构的 JSON（字段名一致），无论它来自哪家模型、哪个平台。
评分口径与 card_build.verify_card 完全一致，保证可比。
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from card_build import verify_card, Card  # noqa: E402

PDFDIR = r"C:\Users\12827\OneDrive\文档\deepseek-harness\default-workspace\tmp\pd\pdfs_all"


def as_card(d: dict) -> Card:
    c = Card(code=d.get("code", "?"), pages=d.get("pages", 0))
    for k in ("sections", "absolute_max", "key_params", "pins", "gotchas", "notes"):
        setattr(c, k, d.get(k) or ({} if k == "sections" else []))
    c.table_kind = d.get("table_kind", "")
    c.confidence = d.get("confidence", 0.0)
    return c


def _sq(s: str) -> str:
    return "".join(s.split()).lower()


NUMRE = __import__("re").compile(r"[-–—~+]?\d+(?:\.\d+)?")


def _nums(cells: list[str]) -> tuple:
    vals = set()
    for c in cells:
        for n in NUMRE.findall(c):
            vals.add(n.replace("–", "-").replace("—", "-").replace("~", "-"))
    return tuple(sorted(vals))


def symbol_map(card: Card) -> dict:
    """绝对最大值：以第 1 个单元格（符号）为键，值取该行的**数值集合**。

    不能比整行字符串：规则版是 ["Supply","7","V"]，模型版可能是
    ["Supply","Supply voltage","7","V"]，多一个参数名就判成不一致了。
    """
    out = {}
    for it in card.absolute_max:
        cells = [c for c in (it.get("cells") or []) if c and c.strip()]
        if len(cells) >= 2:
            out[_sq(cells[0])] = _nums(cells[1:])
    return out


def align(sr: dict, sm: dict) -> list[tuple[str, str]]:
    """符号对齐：规则版和模型版对"符号"的写法常不同（Supply vs Supply voltage），
    用双向子串匹配，避免直接比对键导致"共有符号=0"。"""
    pairs, used = [], set()
    for kr, vr in sr.items():
        hit = None
        if kr in sm:
            hit = kr
        else:
            for km in sm:
                if km and kr and (kr in km or km in kr):
                    hit = km
                    break
        if hit and hit not in used:
            used.add(hit)
            pairs.append((vr, sm[hit]))
    return pairs


def compare_one(code: str, rule: Card, model: Card) -> dict:
    pdf = os.path.join(PDFDIR, code + ".pdf")
    vr = verify_card(rule, pdf)
    vm = verify_card(model, pdf)
    sr, sm = symbol_map(rule), symbol_map(model)
    pairs = align(sr, sm)
    agree = sum(1 for a, b in pairs if a == b)
    return {
        "code": code,
        "rule_items": vr["total"], "rule_valid": vr["validity"], "rule_disc": vr["discrimination"],
        "model_items": vm["total"], "model_valid": vm["validity"], "model_disc": vm["discrimination"],
        "rule_symbols": len(sr), "model_symbols": len(sm), "shared_symbols": len(pairs),
        "value_agree": agree,
        "value_agree_rate": round(agree / len(pairs), 3) if pairs else None,
        "model_failed": vm["failed"][:3],
        "sample_pairs": pairs[:4],
    }


if __name__ == "__main__":
    rule_path, model_dir = sys.argv[1], sys.argv[2]
    rules = {r["code"]: as_card(r["card"]) for r in json.load(open(rule_path, encoding="utf-8"))}
    rows = []
    for fn in sorted(os.listdir(model_dir)):
        if not fn.endswith(".json"):
            continue
        d = json.load(open(os.path.join(model_dir, fn), encoding="utf-8"))
        code = d.get("code") or fn[:-5]
        if code not in rules:
            print(f"skip {code}（无对应规则卡）")
            continue
        rows.append(compare_one(code, rules[code], as_card(d)))

    print(f"\n{'code':<11}{'规则条目':>8}{'规则有效':>9}{'模型条目':>8}{'模型有效':>9}{'共有符号':>8}{'值一致':>8}")
    print("-" * 68)
    for r in rows:
        rate = r["value_agree_rate"]
        rate_s = f"{rate:.0%}" if rate is not None else "-"
        print(f"{r['code']:<11}{r['rule_items']:>8}{r['rule_valid']:>9.0%}{r['model_items']:>8}"
              f"{r['model_valid']:>9.0%}{r['shared_symbols']:>8}{rate_s:>8}")
    if rows:
        print(f"\n规则版平均引用有效性 {sum(r['rule_valid'] for r in rows)/len(rows):.1%}")
        print(f"模型版平均引用有效性 {sum(r['model_valid'] for r in rows)/len(rows):.1%}")
        agree_rates = [r["value_agree_rate"] for r in rows if r["value_agree_rate"] is not None]
        if agree_rates:
            print(f"共有符号上的取值一致率 {sum(agree_rates)/len(agree_rates):.1%}")