"""从要点卡生成"参考电路描述"（供 EDA Source API 落图）。

设计：
- 按引脚名识别器件族（充电 IC / 555），套用模板；
- 模板里的主芯片引脚用**引脚名**引用，落图前再解析成引脚号（不同厂家编号不同）；
- 外围阻容用固定的 0805 库器件（C 编号已验证可用）；
- 认不出族的器件返回 `family=None`，由调用方决定是否退化为"引脚骨架"。
"""
from __future__ import annotations

import re

# 常用外围器件（C 编号来自立创，已在 555 板验证可放置）
LIB = {
    "R_1K": "C17513", "R_2K": "C17604", "R_3K3": "C26010",
    "R_10K": "C17414", "R_220": "C17557", "R_100K": "C149504",
    "C_100N": "C49678", "C_1U": "C15849", "C_10U": "C15850",
    "LED": "C2295", "HDR2": "C225499",
}


def _norm(name: str) -> str:
    return re.sub(r"[^A-Z0-9#]", "", (name or "").upper())


def pin_map(card) -> dict:
    """引脚名(规范化) → 引脚号。"""
    out = {}
    for it in card.pins:
        c = it.get("cells") or []
        if len(c) >= 2 and re.match(r"^\d{1,3}", str(c[0]).strip()):
            out[_norm(str(c[1]))] = str(c[0]).strip()
    return out


def detect_family(card) -> str | None:
    names = set(pin_map(card))
    if {"PROG", "BAT", "CHRG", "STDBY"} <= names or {"PROG", "TEMP", "CE"} <= names:
        return "charger"
    if {"TRIG", "THRES", "DISCH", "OUT"} <= names or {"TRIG", "THRES", "DISCH", "RESET"} <= names:
        return "timer555"
    return None


# ---- 模板：pins 用 (位号, 脚名或固定脚号) 表示 ----
CHARGER = {
    "title": "锂电池充电电路（TP4056 类参考电路）",
    "parts": [
        ("U1", "main", None, "主芯片"),
        ("C1", "C_10U", "10uF", "输入去耦"),
        ("C2", "C_10U", "10uF", "电池端去耦"),
        ("R1", "R_1K", "1k", "CHRG 指示灯限流"),
        ("R2", "R_1K", "1k", "STDBY 指示灯限流"),
        ("R3", "R_2K", "2k", "PROG 充电电流设定（约 600mA）"),
        ("LED1", "LED", "红灯", "充电中指示"),
        ("LED2", "LED", "红灯", "充满指示"),
        ("J1", "HDR2", "2P", "电池接口"),
    ],
    "nets": [
        ("VBUS", [("U1", "VCC"), ("U1", "CE"), ("C1", "1"), ("R1", "1"), ("R2", "1")]),
        ("GND", [("U1", "GND"), ("U1", "TEMP"), ("C1", "2"), ("C2", "2"),
                 ("R3", "2"), ("J1", "2"), ("LED1", "2"), ("LED2", "2")]),
        ("PROG", [("U1", "PROG"), ("R3", "1")]),
        ("VBAT", [("U1", "BAT"), ("C2", "1"), ("J1", "1")]),
        ("CHRG_N", [("U1", "CHRG"), ("LED1", "1")]),
        ("STDBY_N", [("U1", "STDBY"), ("LED2", "1")]),
    ],
    "notes": [
        "RPROG 与充电电流关系见手册公式（TP4056: RPROG = 1100V / IBAT）",
        "TEMP 直接接地 = 关闭电池温度检测",
        "LED 阳极经 1k 接 VBUS，阴极接 CHRG/STDBY（开漏，低有效）",
    ],
}

TIMER555 = {
    "title": "555 无稳态振荡电路（参考电路）",
    "parts": [
        ("U1", "main", None, "555 定时器"),
        ("R1", "R_10K", "10k", "Ra"),
        ("R2", "R_3K3", "3.3k", "Rb"),
        ("C1", "C_100N", "100nF", "定时电容"),
        ("C2", "C_100N", "100nF", "电源去耦"),
        ("R3", "R_220", "220R", "LED 限流"),
        ("LED1", "LED", "红灯", "输出指示"),
    ],
    "nets": [
        ("VDD", [("U1", "VDD"), ("U1", "RESET"), ("R1", "1"), ("C2", "1")]),
        ("GND", [("U1", "GND"), ("C1", "2"), ("C2", "2"), ("LED1", "2")]),
        ("DISCH", [("U1", "DISCH"), ("R1", "2"), ("R2", "1")]),
        ("THRES", [("U1", "THRES"), ("U1", "TRIG"), ("R2", "2"), ("C1", "1")]),
        ("OUT", [("U1", "OUT"), ("R3", "1")]),
        ("LED_A", [("R3", "2"), ("LED1", "1")]),
    ],
    "notes": [
        "f ≈ 1.44 / ((R1 + 2·R2) · C1)，按模板取值约 870Hz",
        "RESET 接 VDD 避免复位；CONT 可外接电容或悬空",
    ],
}

TEMPLATES = {"charger": CHARGER, "timer555": TIMER555}


def generate(card) -> dict:
    """要点卡 → 电路描述。"""
    family = detect_family(card)
    if not family:
        return {"ok": False, "error": "unsupported_family",
                "message": "未识别器件族（目前支持充电 IC 与 555），无法生成参考电路"}
    tpl = TEMPLATES[family]
    pm = pin_map(card)

    parts = []
    for ref, kind, value, role in tpl["parts"]:
        if kind == "main":
            continue
        parts.append({"ref": ref, "kind": kind, "cid": LIB[kind], "value": value, "role": role})

    nets, missing = [], []
    for name, conns in tpl["nets"]:
        pins = []
        for ref, pin in conns:
            if ref == "U1":
                no = pm.get(_norm(pin))
                if not no:
                    missing.append(f"{name}:U1.{pin}")
                    continue
                pins.append(f"U1.{no}")
            else:
                pins.append(f"{ref}.{pin}")
        if pins:
            nets.append({"name": name, "pins": pins})

    return {
        "ok": True,
        "family": family,
        "title": tpl["title"],
        "code": card.code,
        "parts": parts,
        "nets": nets,
        "missing": missing,
        "notes": tpl["notes"],
    }