"""离线对账用法：python3 model/test_price_audit.py 002749.json 600900.json。

参数是保存好的腾讯日线响应，顺序为国光股份、长江电力。逐项输出与旧 fixture 的差值。
"""
import json
import sys
import unittest
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from unittest.mock import patch

import score
import tencent

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_END = "2026-11-05"


def _arithmetic_adjust(raw, events):
    """复现旧 fixture 的算术前复权，价格四舍五入到分。"""
    terms = [(ex, Decimal(str(cash)), Decimal(str(shares)))
             for ex, cash, shares in sorted(events) if ex <= raw[-1][0]]

    def adjust(day, value):
        price = Decimal(str(value))
        for ex, cash, shares in terms:
            if day < ex:
                price = (price - cash) / (1 + shares)
        return float(price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    return [(day, adjust(day, close), adjust(day, high)) for day, close, high in raw]


def _compare(stats, fixture, months):
    high, vol, closes = stats
    expected = fixture["closes"]
    if len(closes) != len(expected) or len(closes) != len(months):
        raise ValueError("月收盘价数量与旧 fixture 不同，无法逐月对账")
    return {
        "high36": {"腾讯": high, "旧值": fixture["high36"], "差值": high - fixture["high36"]},
        "vol": {"腾讯": vol, "旧值": fixture["vol"], "差值": vol - fixture["vol"]},
        "closes": [{"月份": month, "腾讯": new, "旧值": old, "差值": new - old}
                   for month, new, old in zip(months, closes, expected)],
    }


def audit(code, payload):
    fixture = json.loads((FIXTURES / f"{code}.json").read_text(encoding="utf-8"))
    div_rows = fixture["source"]["dividend_main"]
    raw = [r for r in tencent.parse_daily(payload, code) if r[0] <= FIXTURE_END]
    if not raw or raw[-1][:2] != (FIXTURE_END, fixture["price"]):
        raise ValueError("末日收盘价与旧 fixture 不匹配")
    months = sorted({day[:7] for day, _, _ in raw})[-37:]
    with patch.object(tencent, "daily", return_value=raw):
        ratio_stats = score.price_stats(code, div_rows)
    arithmetic_stats = score.stats_from_daily(_arithmetic_adjust(raw, score.ex_events(div_rows)))
    return {"代码": code, "截止日": FIXTURE_END, "对齐后的日线数": len(raw),
            "等比前复权": _compare(ratio_stats, fixture, months),
            "算术前复权": _compare(arithmetic_stats, fixture, months)}


class PriceProviderTests(unittest.TestCase):
    def test_tencent_daily_uses_existing_dividend_adjustment(self):
        raw = [("2026-01-30", 10, 11), ("2026-02-27", 9, 10)]
        divs = [{"EX_DIVIDEND_DATE": "2026-02-27", "ASSIGN_PROGRESS": "实施方案", "IMPL_PLAN_PROFILE": "10派10元"}]
        with patch.object(tencent, "daily", return_value=raw) as daily:
            self.assertEqual(score.price_stats("002749", divs), (None, None, [9.0, 9]))
        daily.assert_called_once_with("002749")

    def test_arithmetic_adjustment_rounds_half_up(self):
        raw = [("2026-01-30", 10.19, 12.05), ("2026-02-27", 9, 10)]
        actual = _arithmetic_adjust(raw, [("2026-02-27", 0.2, 0.2)])
        self.assertEqual(actual, [("2026-01-30", 8.33, 9.88), raw[1]])

    def test_score_fetch_falls_back_to_tencent_and_keeps_financial_veto(self):
        with patch.object(score, "rows", return_value=[]), patch.object(score, "dividend_rows", return_value=[]), \
             patch.object(tencent, "daily", return_value=[]), patch.object(tencent, "quotes", return_value={
                 "600000": {"name": "浦发银行", "price": 10.27, "mv": 342_051_000_000}
             }) as quotes, patch.object(score.Path, "read_text", return_value='{"sh.600000":{"industry":"J66货币金融服务"}}'):
            data = score.fetch("600000")
        quotes.assert_called_once_with(["600000"])
        self.assertEqual((data["name"], data["price"], data["mv"], data["industry"]),
                         ("浦发银行", 10.27, 342_051_000_000, "银行"))


if __name__ == "__main__":
    if len(sys.argv) == 3:
        results = []
        for code, filename in zip(("002749", "600900"), sys.argv[1:]):
            payload = json.loads(Path(filename).read_text(encoding="utf-8"))
            results.append(audit(code, payload))
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        unittest.main()
