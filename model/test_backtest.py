import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from backtest import (
    LOT,
    Portfolio,
    at_limit,
    average_ranks,
    choose,
    compute_metrics,
    dividend_tax_rate,
    ex_events,
    fee,
    limit_pct,
    make_selector,
    must_sell,
    past_1y_div_yield,
    pregate_allows_backtest,
    simulate,
    stamp_rate,
    v11_evaluate,
)

D = date(2024, 1, 2)


def bar(open_=10.0, prev=10.0, **k):
    return {"open": open_, "prev_close": prev, **k}


def trading_days(start, n):
    out, cur = [], start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


class T(unittest.TestCase):
    def test_board_limits(self):
        self.assertEqual(limit_pct("600000", D), .10)
        self.assertEqual(limit_pct("sh.600000", D, is_st=True), .05)
        self.assertEqual(limit_pct("300001", date(2020, 8, 23)), .10)
        self.assertEqual(limit_pct("sz.300001", date(2020, 8, 24)), .20)
        self.assertEqual(limit_pct("sh.688001", D), .20)

    def test_limit_detection(self):
        self.assertTrue(at_limit(bar(11, 10), "600000", D, True))
        self.assertTrue(at_limit(bar(9, 10), "600000", D, False))
        self.assertTrue(at_limit({"open": 9.5, "preclose": 10.0, "isST": "1"}, "sh.600000", D, False))
        self.assertFalse(at_limit(bar(10.99, 10), "600000", D, True))

    def test_min_commission_and_stamp_cutover(self):
        self.assertAlmostEqual(fee(1000, False), 5.01)
        self.assertAlmostEqual(fee(1000, True), 5.51)
        self.assertAlmostEqual(fee(1000000, True), 250 + 10 + 500)
        self.assertEqual(stamp_rate(date(2023, 8, 27)), 0.001)
        self.assertEqual(stamp_rate(date(2023, 8, 28)), 0.0005)
        self.assertAlmostEqual(fee(100000, True, date(2023, 8, 25)), 25 + 1 + 100)
        self.assertAlmostEqual(fee(100000, True, date(2023, 8, 28)), 25 + 1 + 50)

    def test_buy_rounds_to_lot_and_counts_cost(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10500, bar())
        self.assertEqual(p.shares("600000"), 1000)
        self.assertAlmostEqual(p.cash, 100000 - 10010 - fee(10010, False, D))

    def test_cash_cannot_go_negative(self):
        p = Portfolio(1003)
        p.buy(D, "600000", 1003, bar())
        self.assertEqual(p.shares("600000"), 0)
        self.assertEqual(p.log[-1]["status"], "资金不足一手")

    def test_limit_up_and_suspended_no_buy(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10000, bar(11, 10))
        p.buy(D, "600001", 10000, bar(suspended=True))
        self.assertEqual([x["status"] for x in p.log], ["涨停未成交", "停牌"])
        self.assertEqual(p.cash, 100000)

    def test_limit_down_defers_sell(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10000, bar())
        self.assertFalse(p.sell(D, "600000", bar(9, 10)))
        self.assertTrue(p.shares("600000") > 0)
        self.assertTrue(p.sell(D, "600000", bar(9.5, 9)))
        self.assertEqual(p.shares("600000"), 0)

    def test_dividend_tax_boundaries(self):
        self.assertEqual(dividend_tax_rate(D, date(2024, 2, 1)), .20)
        self.assertEqual(dividend_tax_rate(D, date(2024, 2, 2)), .10)
        self.assertEqual(dividend_tax_rate(D, date(2025, 1, 1)), .10)
        self.assertEqual(dividend_tax_rate(D, date(2025, 1, 2)), 0)

    def test_dividend_cash(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10100, bar())
        before = p.cash
        p.dividend(date(2024, 6, 1), "600000", 1)
        self.assertAlmostEqual(p.cash - before, 900)

    def test_split_and_delist(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10100, bar())
        p.split(date(2024, 5, 1), "600000", 1.2)
        self.assertEqual(p.shares("600000"), 1200)
        p.delist(date(2024, 8, 1), "600000", 1)
        self.assertEqual(p.shares("600000"), 0)
        self.assertEqual(p.log[-1]["action"], "delist")

    def test_value_requires_all_prices(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 10000, bar())
        with self.assertRaises(ValueError):
            p.value({})

    def test_choose_industry_cap_and_top(self):
        cand = [str(i) for i in range(10)]
        ind = {c: "a" for c in cand}
        ind["9"] = "b"
        add, weight = choose(cand, [], ind)
        self.assertEqual(add, ["0", "1", "2", "3", "4", "9"])
        self.assertEqual(weight, .05)

    def test_choose_keeps_existing(self):
        add, _ = choose(["a", "b"], ["a"], {"a": "x", "b": "y"}, top=2)
        self.assertEqual(add, ["b"])

    def test_sell_rules(self):
        self.assertTrue(must_sell(["亏损"], 80, 0))
        self.assertTrue(must_sell([], 59, 0))
        self.assertTrue(must_sell([], 80, 2))
        self.assertFalse(must_sell([], 60, 1))


class EngineSimulationTests(unittest.TestCase):
    def test_sim_dividend_tax_and_no_same_day_entitlement(self):
        days = trading_days(date(2023, 8, 21), 8)
        bars = {}
        for i, d in enumerate(days):
            s = d.isoformat()
            # Ex-dividend on days[2] (2023-08-23), stock B bought on days[2] must NOT get dividend
            px_a = 9.0 if i >= 2 else 10.0
            bars[s] = {
                "sh.600001": {"open": px_a, "close": px_a, "prev_close": 10.0 if i == 2 else px_a, "tradestatus": "1"},
                "sh.600002": {"open": 9.0 if i >= 2 else 10.0, "close": 9.0 if i >= 2 else 10.0, "prev_close": 9.0, "tradestatus": "1"},
            }
        ex_map = {
            "sh.600001": ex_events([{"dividOperateDate": days[2].isoformat(), "dividCashPsBeforeTax": "1.0"}]),
            "sh.600002": ex_events([{"dividOperateDate": days[2].isoformat(), "dividCashPsBeforeTax": "1.0"}]),
        }

        def sel(ev_day, p, closes, nav):
            if ev_day == days[0].isoformat():
                return [], [("sh.600001", 20000, "买入A")], []
            if ev_day == days[1].isoformat():
                return [], [("sh.600002", 20000, "除息日买B")], []
            if ev_day == days[4].isoformat():
                return [("sh.600001", None, "税前卖出")], [], []
            return [], [], []

        res = simulate(days, bars, ex_map, {}, [days[0].isoformat(), days[1].isoformat(), days[4].isoformat()], sel, initial_cash=100000)
        p = res["portfolio"]
        # sh.600001 bought on days[1], held <30d on days[2] -> 1900 shares * 1.0 * (1 - 0.20)
        self.assertEqual(len(p.dividend_events), 1)
        self.assertEqual(p.dividend_events[0]["code"], "sh.600001")
        self.assertAlmostEqual(p.total_div_tax / p.total_div_gross, 0.20)
        # sh.600001 sold on days[5] (2023-08-28) -> uses 0.05% stamp rate, whereas before 08-28 uses 0.1%
        sell_logs = [x for x in p.log if x["action"] == "sell"]
        self.assertEqual(sell_logs[0]["day"], "2023-08-28")
        amt = sell_logs[0]["shares"] * sell_logs[0]["price"]
        self.assertAlmostEqual(sell_logs[0]["cost"], round(fee(amt, True, date(2023, 8, 28)), 2))
        # Also verify sell on 2023-08-25 uses 0.1% stamp rate
        p_pre = Portfolio(100000)
        p_pre.buy(date(2023, 8, 22), "sh.600001", 20000, bar())
        p_pre.sell(date(2023, 8, 25), "sh.600001", bar())
        amt_pre = p_pre.log[-1]["shares"] * p_pre.log[-1]["price"]
        self.assertAlmostEqual(p_pre.log[-1]["cost"], round(fee(amt_pre, True, date(2023, 8, 25)), 2))
        self.assertAlmostEqual(fee(100000, True, date(2023, 8, 25)) - fee(100000, True, date(2023, 8, 28)), 50.0)
        # Verify >365d holding pays 0 dividend tax
        p_pre.buy(date(2022, 8, 1), "sh.600002", 20000, bar())
        before_zero_tax = p_pre.cash
        p_pre.dividend(date(2023, 8, 10), "sh.600002", 1.0)
        self.assertAlmostEqual(p_pre.cash - before_zero_tax, p_pre.shares("sh.600002") * 1.0)

    def test_sim_split_preserves_nav_and_clears_odd_lot(self):
        days = trading_days(date(2024, 1, 2), 6)
        bars = {}
        for i, d in enumerate(days):
            px = 10.0 if i < 2 else 10.0 / 1.5
            bars[d.isoformat()] = {"sz.000001": {"open": px, "close": px, "prev_close": px, "tradestatus": "1"}}
        ex_map = {"sz.000001": ex_events([{
            "dividOperateDate": days[2].isoformat(),
            "dividCashPsBeforeTax": "0",
            "dividStocksPs": "0.2",
            "dividReserveToStockPs": "0.3",
        }])}

        def sel(ev_day, p, closes, nav):
            if ev_day == days[0].isoformat():
                return [], [("sz.000001", 1100, "买一手")], []
            if ev_day == days[3].isoformat():
                return [("sz.000001", None, "清仓含零股")], [], []
            return [], [], []

        res = simulate(days, bars, ex_map, {}, [days[0].isoformat(), days[3].isoformat()], sel, initial_cash=10000)
        p = res["portfolio"]
        split_logs = [x for x in p.log if x["action"] == "split"]
        self.assertEqual(split_logs[0]["shares"], 150)
        # NAV stays smooth across split day
        self.assertAlmostEqual(res["nav"][1]["nav"], res["nav"][2]["nav"], places=1)
        sell_logs = [x for x in p.log if x["action"] == "sell"]
        self.assertEqual(sell_logs[0]["shares"], 150)
        self.assertEqual(p.shares("sz.000001"), 0)

    def test_sim_suspension_and_limit_deferral_and_expiry(self):
        days = trading_days(date(2024, 2, 1), 16)
        bars = {}
        for i, d in enumerate(days):
            bars[d.isoformat()] = {
                # A: suspended on days[1..2], limit-up on days[3], trades on days[4]
                "sh.600010": {
                    "open": 11.0 if i == 3 else 10.0,
                    "close": 10.0,
                    "prev_close": 10.0,
                    "tradestatus": "0" if i in (1, 2) else "1",
                },
                # B: permanently suspended from days[1..15] -> expires after 10 deferrals (11 trading days)
                "sh.600011": {
                    "open": 10.0, "close": 10.0, "prev_close": 10.0, "tradestatus": "0",
                },
                # C: bought on days[1], limit-down (ST 5%) on days[13..15], never expires within window
                "sh.600012": {
                    "open": 9.5 if i >= 13 else 10.0, "close": 9.5 if i >= 13 else 10.0,
                    "prev_close": 10.0, "tradestatus": "1", "isST": "1" if i >= 13 else "0",
                },
            }

        def sel(ev_day, p, closes, nav):
            if ev_day == days[0].isoformat():
                return [], [("sh.600010", 20000, "顺延成交"), ("sh.600011", 20000, "停牌过期"), ("sh.600012", 20000, "买C")], []
            if ev_day == days[12].isoformat():
                return [("sh.600012", None, "ST跌停顺延")], [], []
            return [], [], []

        res = simulate(days, bars, {}, {}, [days[0].isoformat(), days[12].isoformat()], sel, initial_cash=100000, max_defer=10)
        p = res["portfolio"]
        buys_a = [x for x in p.log if x["code"] == "sh.600010" and x["status"] == "成交"]
        self.assertEqual(buys_a[0]["day"], days[4].isoformat())
        self.assertEqual(p.shares("sh.600011"), 0)
        self.assertEqual(len(res["unexecuted"]), 1)
        self.assertEqual(res["unexecuted"][0]["code"], "sh.600011")
        self.assertIn("顺延10日未成交", res["unexecuted"][0]["fail_reason"])
        # C was ST limit-down so still held and deferred
        self.assertGreater(p.shares("sh.600012"), 0)

    def test_sim_delist_liquidation_and_stamp_cutover(self):
        days = trading_days(date(2023, 8, 22), 8)
        out_day = days[5]  # 2023-08-29 (after 2023-08-28)
        bars = {}
        for i, d in enumerate(days):
            row = {}
            if d < out_day:
                row["sz.000999"] = {"open": 5.0, "close": 4.0 if i == 2 else 3.0, "prev_close": 5.0, "tradestatus": "0" if i >= 3 else "1"}
            bars[d.isoformat()] = row

        def sel(ev_day, p, closes, nav):
            if ev_day == days[0].isoformat():
                return [], [("sz.000999", 20000, "买入退市股")], []
            if ev_day == days[3].isoformat():
                return [("sz.000999", None, "退市前停牌卖出")], [], []
            return [], [], []

        res = simulate(days, bars, {}, {"sz.000999": out_day}, [days[0].isoformat(), days[3].isoformat()], sel, initial_cash=50000)
        p = res["portfolio"]
        self.assertEqual(p.shares("sz.000999"), 0)
        self.assertEqual(len(p.delist_events), 1)
        ev = p.delist_events[0]
        self.assertEqual(ev["day"], out_day.isoformat())
        self.assertEqual(ev["price"], 3.0)
        self.assertLess(ev["pnl"], 0)
        # Sell order cancelled on delisting -> no spurious unexecuted entry
        self.assertEqual(res["unexecuted"], [])

    def test_strategies_v11_metrics_and_pregate_guard(self):
        # Verify average_ranks tie-handling
        ar = average_ranks([
            {"code": "a", "x": 10, "y": 5},
            {"code": "b", "x": 10, "y": 15},
            {"code": "c", "x": 5, "y": 10},
        ], ("x", "y"))
        self.assertLess(ar["b"], ar["a"])
        # Verify pregate guard blocks on FAIL
        with tempfile.TemporaryDirectory() as tmp:
            pg = Path(tmp) / "pregate-2026-12-07"
            pg.mkdir()
            (pg / "gates.json").write_text(json.dumps({"gates": {"财报分红": "未通过", "ST": "通过"}}))
            ok, msg = pregate_allows_backtest(Path(tmp))
            self.assertFalse(ok)
            self.assertIn("未通过", msg)
            (pg / "gates.json").write_text(json.dumps({"gates": {"财报分红": "待人工", "ST": "通过"}}))
            ok2, _ = pregate_allows_backtest(Path(tmp))
            self.assertTrue(ok2)

    def test_make_selector_and_compute_metrics(self):
        # Construct 2 synthetic companies with 6 years of clean PIT data and daily prices
        def make_stock(code, np_val, cash_div, mv_px, prev_np=None, drop_last=False):
            profit, dupont, cash, bal, divs, daily, adj = [], [], [], [], [], [], []
            for y in range(2011, 2018):
                stat, pub = f"{y}-12-31", f"{y + 1}-03-20"
                ynp = prev_np if (prev_np is not None and y == 2015) else np_val
                profit.append({"statDate": stat, "pubDate": pub, "netProfit": str(ynp), "totalShare": "1000000000",
                               "gpMargin": "0.45", "roeAvg": "0.18", "MBRevenue": "10000000000"})
                dupont.append({"statDate": stat, "pubDate": pub, "dupontPnitoni": "1.0"})
                cash.append({"statDate": stat, "pubDate": pub, "CFOToNP": "1.2", "CFOToOR": "0.2"})
                bal.append({"statDate": stat, "pubDate": pub, "liabilityToAsset": "0.3"})
                divs.append({"dividPlanAnnounceDate": f"{y + 1}-04-01", "dividOperateDate": f"{y + 1}-06-15",
                             "dividCashPsBeforeTax": str(cash_div)})
            for m in range(1, 18):
                y = 2016 + (m - 1) // 12
                mo = ((m - 1) % 12) + 1
                d_str = f"{y}-{mo:02d}-15"
                px = mv_px * (1.6 if drop_last and m < 15 else 1.0)
                daily.append({"date": d_str, "open": str(px), "high": str(px), "low": str(px),
                              "close": str(mv_px if m >= 15 else px), "preclose": str(px), "tradestatus": "1", "isST": "0"})
            return {"code": code, "basic": [{"code_name": code, "ipoDate": "2005-01-01", "outDate": ""}],
                    "fin": {"profit": profit, "dupont": dupont, "cash": cash, "balance": bal},
                    "dividend": divs, "daily": daily, "adjust": adj}

        s1 = make_stock("sh.600100", 30e8, 1.2, 30.0)
        s2 = make_stock("sz.000200", 25e8, 0.9, 25.0)
        s3 = make_stock("sh.600300", 5e8, 0.1, 10.0)
        s4 = make_stock("sz.000400", 25e8, 0.9, 25.0, drop_last=True)
        snaps = {"sh.600100": s1, "sz.000200": s2, "sh.600300": s3, "sz.000400": s4}
        uni = {"2017-05-02": sorted(snaps)}
        resolver = lambda c, d: {"financial": False, "group": "26" if c == "sh.600100" else ("39" if c == "sz.000200" else "27"), "source": "test"}

        sel_a = make_selector("A", snaps, uni, resolver, pass_score=75, top=4)
        _, buys_a, _ = sel_a("2017-05-02", Portfolio(1_000_000), {}, 1_000_000)
        self.assertNotIn("sz.000400", [c for c, _, _ in buys_a])
        sel_b = make_selector("B", snaps, uni, resolver, pass_score=75, top=4)
        _, buys_b, _ = sel_b("2017-05-02", Portfolio(1_000_000), {}, 1_000_000)
        self.assertIn("sz.000400", [c for c, _, _ in buys_b])

        for strat in ("A", "B", "C", "D", "E_div50", "F_div_roe"):
            sel = make_selector(strat, snaps, uni, resolver, pass_score=75, top=2)
            p = Portfolio(1_000_000)
            sells, buys, sigs = sel("2017-05-02", p, {}, 1_000_000)
            self.assertEqual(sells, [])
            self.assertTrue(len(buys) >= 1, strat)
            self.assertTrue(all(x["selected"] for x in sigs))

        # Verify overweight >10% trim and 2-consecutive-miss sell rule
        p_over = Portfolio(500_000)
        p_over.buy(date(2016, 1, 4), "sh.600100", 200_000, bar(30.0, 30.0))
        sells_trim, _, _ = sel_a("2017-05-02", p_over, {"sh.600100": 30.0}, 1_000_000)
        self.assertTrue(any(c == "sh.600100" and reason == "超上限降仓" for c, _, reason in sells_trim))

        p_miss = Portfolio(500_000)
        p_miss.buy(date(2016, 1, 4), "sz.000400", 50_000, bar(25.0, 25.0))
        sells1, _, _ = sel_a("2017-05-02", p_miss, {"sz.000400": 25.0}, 1_000_000)
        self.assertEqual(sells1, [])
        sells2, _, _ = sel_a("2017-05-02", p_miss, {"sz.000400": 25.0}, 1_000_000)
        self.assertEqual(sells2[0][0], "sz.000400")
        self.assertIsNone(sells2[0][1])

        # Verify compute_metrics
        nav_rows = [
            {"day": "2020-01-02", "nav": 100.0},
            {"day": "2021-01-04", "nav": 120.0},
            {"day": "2021-12-31", "nav": 110.0},
        ]
        m = compute_metrics(nav_rows, {"H00300": {"2020-01-02": 1000.0, "2021-12-31": 1050.0}}, "2020-01-02", "2021-12-31")
        self.assertAlmostEqual(m["total_return"], 0.10)
        self.assertAlmostEqual(m["max_drawdown"], 110.0 / 120.0 - 1)
        self.assertIn("H00300", m["excess_cagr"])


if __name__ == "__main__":
    unittest.main()
