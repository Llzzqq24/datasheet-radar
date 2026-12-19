"""核心纯函数单元测试：不需要任何 PDF、不需要联网。

运行：
    python tests/test_core.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sidecar"))

from table_extract import (  # noqa: E402
    DOT_LEADER, TOC_TITLES, classify_table, plausibility, is_prose_table, _drop_empty_columns,
)
from card_build import _distinct_keys, _any_nums, squash, Card  # noqa: E402

CASES = []


def case(name):
    def deco(fn):
        CASES.append((name, fn))
        return fn
    return deco


@case("squash 去掉所有空白并转小写（OCR 吞空格后仍能匹配）")
def _():
    assert squash("Absolute Maximum\nRatings") == "absolutemaximumratings"
    assert squash("绝对 最大 额定值") == "绝对最大额定值"


@case("点线正则同时识别 '......12' 与带空格的 '. . . . . 12'")
def _():
    assert DOT_LEADER.search("Absolute Maximum Ratings ...... 10")
    assert DOT_LEADER.search("Absolute Maximum Ratings . . . . . 10")
    assert not DOT_LEADER.search("Absolute Maximum Ratings")


@case("目录标题识别（List of Tables 不能被当成正文表）")
def _():
    assert TOC_TITLES.search("List of Tables")
    assert TOC_TITLES.search("表格清单")
    assert not TOC_TITLES.search("Absolute Maximum Ratings")


@case("表格类型分类：spec / pinout / revision")
def _():
    spec = [["Symbol", "Parameter", "Min", "Max", "Unit"], ["VCC", "Supply", "2", "5.5", "V"]]
    assert classify_table(spec) == "spec"
    pin = [["Pin", "Name", "Description"], ["1", "VCC", "power"], ["2", "GND", "ground"]]
    assert classify_table(pin) == "pinout"
    rev = [["Revision", "Date", "Description"], ["1.0", "2010", "initial release"]]
    assert classify_table(rev) == "revision"


@case("无关键词表头但有数值密度时仍判为 spec（ADS1256 那类）")
def _():
    t = [["ads1255", "ads1256", "unit"], ["0.5", "0.6", "V"], ["1.2", "1.3", "mA"], ["3.3", "3.4", "V"]]
    assert classify_table(t) == "spec"


@case("正文段落不能被当成表")
def _():
    prose = [["The figure below shows a typical connection bus-powered application using the device."],
             ["This paragraph explains the recommended layout of the power supply decoupling network."],
             ["Another long sentence that is clearly body text rather than a table row I think."]]
    assert is_prose_table(prose) is True


@case("可信度打分：规格行得高分，纯文字得低分")
def _():
    good = [["Symbol", "Parameter", "Value", "Unit"], ["VCC", "Supply", "5.5", "V"], ["IDD", "Current", "1.2", "mA"]]
    bad = [["note"], ["this row has no numbers at all"], ["just words here"]]
    assert plausibility(good) >= 0.6
    assert plausibility(bad) <= 0.2


@case("合并单元格产生的空列要被剔除")
def _():
    t = [["VCC", "", "5", "", "V", ""], ["GND", "", "0", "", "V", ""], ["IO", "", "1", "", "A", ""]]
    out = _drop_empty_columns(t)
    assert all(any(c for c in row) for row in out)
    assert len(out[0]) == 3


@case("关键词提取会滤掉纯单位，数值提取保留短数字")
def _():
    keys = _distinct_keys(["VCC", "V", "Supply voltage"])
    assert "VCC" in keys and "v" not in [k.lower() for k in keys]
    nums = _any_nums(["7", "0.776"])
    assert "7" in nums and "0.776" in nums


@case("Card 可序列化，字段齐全")
def _():
    c = Card(code="C0", pages=3)
    d = c.to_dict()
    for k in ("code", "pages", "absolute_max", "key_params", "pins", "gotchas", "table_kind"):
        assert k in d, k


def main():
    ok = 0
    for name, fn in CASES:
        try:
            fn()
            print(f"  PASS  {name}")
            ok += 1
        except AssertionError as e:
            print(f"  FAIL  {name}  {e}")
        except Exception as e:
            print(f"  ERROR {name}  {type(e).__name__}: {e}")
    print(f"\n{ok}/{len(CASES)} 通过")
    return 0 if ok == len(CASES) else 1


if __name__ == "__main__":
    raise SystemExit(main())