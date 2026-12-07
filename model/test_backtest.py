import csv
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import backtest as bt
from backtest import (
    ETF_ANNUAL_FEE,
    ETF_CODE,
    ETF_SLIPPAGE,
    LOT,
    SLIPPAGE,
    Portfolio,
    at_limit,
    average_ranks,
    build_etf_nav,
    choose,
    compute_metrics,
    dividend_tax_rate,
    etf_fee,
    ex_events,
    fee,
    limit_pct,
    make_selector,
    must_sell,
    past_1y_div_yield,
    pit_price_stats,
    precompute_market,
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

    def test_split_float_precision_and_duplicate_ex_events(self):
        p = Portfolio(100000)
        p.buy(D, "600000", 1100, bar())
        p.split(date(2024, 5, 1), "600000", 1.15)
        self.assertEqual(p.shares("600000"), 115)

        dup_rows = [
            {"dividPlanAnnounceDate": "2021-04-10", "dividPlanDate": "", "dividOperateDate": "2021-06-28",
             "dividCashPsBeforeTax": "", "dividStocksPs": "0.2", "dividReserveToStockPs": "0.2"},
            {"dividPlanAnnounceDate": "2021-04-10", "dividPlanDate": "2021-06-20", "dividOperateDate": "2021-06-28",
             "dividCashPsBeforeTax": "0.161", "dividStocksPs": "0.2", "dividReserveToStockPs": "0.2"},
        ]
        evs = ex_events(dup_rows)
        self.assertEqual(len(evs), 1)
        self.assertAlmostEqual(evs[0][1], 0.161)
        self.assertAlmostEqual(evs[0][2], 1.4)
        snap = {
            "fin": {"profit": [{"statDate": "2021-03-31", "pubDate": "2021-04-28", "totalShare": "1000000"}]},
            "dividend": dup_rows,
        }
        self.assertAlmostEqual(past_1y_div_yield(snap, "2021-09-01", 10_000_000.0), 0.161 * 1_000_000 / 10_000_000.0 * 100)

    def test_pit_price_stats_no_baseline_jump(self):
        daily = []
        for m in range(1, 20):
            y = 2016 + (m - 1) // 12
            mo = ((m - 1) % 12) + 1
            dt = f"{y}-{mo:02d}-15"
            px = 2.60 if dt < "2017-06-08" else 2.00
            daily.append({"date": dt, "open": str(px), "high": str(px), "close": str(px), "preclose": str(px)})
        d = {
            "daily": daily,
            "adjust": [{"dividOperateDate": "2017-06-08", "backAdjustFactor": "4.269642"}],
            "dividend": [{"dividPlanAnnounceDate": "2017-04-20", "dividPlanDate": "2017-06-01",
                          "dividOperateDate": "2017-06-08", "dividReserveToStockPs": "0.3"}],
        }
        _, vol, dd = pit_price_stats(d, "2018-01-02")
        self.assertIsNotNone(vol)
        self.assertLess(vol, 5.0)
        self.assertLess(dd, 5.0)

    def test_grade_with_pass_score_80_demotes_78(self):
        self.assertEqual(bt.grade_with_pass(78.05, [], [], pass_score=75), "合格")
        self.assertEqual(bt.grade_with_pass(78.05, [], [], pass_score=80), "观察")
        self.assertEqual(bt.grade_with_pass(71.0, [], [], pass_score=70), "合格")
        self.assertEqual(bt.grade_with_pass(55.0, [], [], pass_score=70), "放弃")


class EndToEndRunnerTests(unittest.TestCase):
    def _build_synthetic_env(self, root: Path):
        pit_dir = root / "pit"
        res_dir = root / "results"
        out_dir = res_dir / "backtest-v11-test"
        cache_dir = root / "csindex"
        hist_dir = root / "hist"
        pit_dir.mkdir(parents=True)
        res_dir.mkdir(parents=True)
        cache_dir.mkdir(parents=True)
        hist_dir.mkdir(parents=True)

        # Build calendar across dev (2017-05-02 .. 2021-12-31) and oos (2022-01-01 .. 2023-09-15)
        eval_days = ["2017-05-02", "2017-09-01", "2021-05-06", "2022-05-05", "2022-09-01", "2023-05-04"]
        cal_dates = set(eval_days)
        # Add monthly dates + T+1/T+2 after every eval day + dividend ex-date + delist date + end
        for y in range(2016, 2024):
            for mo in range(1, 13):
                for dom in (1, 10, 20):
                    dt = date(y, mo, dom)
                    while dt.weekday() >= 5:
                        dt += timedelta(days=1)
                    if date(2016, 1, 4) <= dt <= date(2023, 9, 15):
                        cal_dates.add(dt.isoformat())
        for ed in eval_days:
            d0 = date.fromisoformat(ed)
            for k in range(1, 4):
                dk = d0 + timedelta(days=k)
                while dk.weekday() >= 5:
                    dk += timedelta(days=1)
                cal_dates.add(dk.isoformat())
        for special in ("2016-01-04", "2017-05-03", "2017-05-04", "2017-06-15", "2017-09-04",
                        "2021-12-31", "2022-01-04", "2022-06-15", "2023-08-29", "2023-09-15"):
            cal_dates.add(special)
        cal = sorted(d for d in cal_dates if "2017-05-02" <= d <= "2023-09-15")
        all_bars_dates = sorted(cal_dates)

        def write_stock(code, np_val, cash_div, mv_px, out_dt="", drop_last=False,
                        lookahead_trap=False, tplus1_open=None, suspend_day=None,
                        special_split_day=None, ind_name="C27医药制造业", roe="0.20"):
            profit, dupont, cash, bal, divs, daily = [], [], [], [], [], []
            for y in range(2011, 2024):
                stat, pub = f"{y}-12-31", f"{y + 1}-03-20"
                profit.append({"statDate": stat, "pubDate": pub, "netProfit": str(np_val), "totalShare": "1000000000",
                               "gpMargin": "0.50", "roeAvg": roe, "MBRevenue": "12000000000"})
                dupont.append({"statDate": stat, "pubDate": pub, "dupontPnitoni": "1.0"})
                cash.append({"statDate": stat, "pubDate": pub, "CFOToNP": "1.2", "CFOToOR": "0.25"})
                bal.append({"statDate": stat, "pubDate": pub, "liabilityToAsset": "0.25"})
                if cash_div > 0:
                    divs.append({"dividPlanAnnounceDate": f"{y + 1}-04-01",
                                 "dividPlanDate": f"{y + 1}-06-10",
                                 "dividOperateDate": f"{y + 1}-06-15",
                                 "dividCashPsBeforeTax": str(cash_div),
                                 "dividStocksPs": "0.2" if (special_split_day and y == 2021) else "0.0"})
            if lookahead_trap:
                # 2016Q1 announced cleanly before 2017-05-02; 2017Q1 loss announced ON 2017-05-02 (NOT strictly < 2017-05-02)
                # Must NOT affect 2017-05-02 signal, MUST trigger TTM loss veto sell on 2017-09-01.
                profit.append({"statDate": "2016-03-31", "pubDate": "2016-04-20", "netProfit": str(np_val * 0.25),
                               "totalShare": "1000000000", "gpMargin": "0.50", "roeAvg": roe, "MBRevenue": "3000000000"})
                dupont.append({"statDate": "2016-03-31", "pubDate": "2016-04-20", "dupontPnitoni": "1.0"})
                profit.append({"statDate": "2017-03-31", "pubDate": "2017-05-02", "netProfit": "-9000000000",
                               "totalShare": "1000000000", "gpMargin": "0.50", "roeAvg": "-0.50", "MBRevenue": "1000000000"})
                dupont.append({"statDate": "2017-03-31", "pubDate": "2017-05-02", "dupontPnitoni": "1.0"})

            for dt in all_bars_dates:
                if out_dt and dt >= out_dt:
                    continue
                px = mv_px * (1.8 if drop_last and dt < "2017-04-01" else 1.0)
                op = tplus1_open if (tplus1_open and dt == "2017-05-03") else px
                ts = "0" if (suspend_day and dt == suspend_day) else "1"
                daily.append({"date": dt, "open": str(op), "high": str(px), "low": str(px),
                              "close": str(px), "preclose": str(px), "tradestatus": ts, "isST": "0"})
            obj = {"code": code, "basic": [{"code_name": code, "ipoDate": "2005-01-01", "outDate": out_dt}],
                   "fin": {"profit": profit, "dupont": dupont, "cash": cash, "balance": bal},
                   "dividend": divs, "daily": daily, "adjust": []}
            (pit_dir / f"{code}.json").write_text(json.dumps(obj))
            return ind_name

        specs = [
            ("sh.600101", 30e8, 1.2, 30.0, {"lookahead_trap": True, "ind_name": "C27医药制造业"}),
            ("sz.000202", 28e8, 1.1, 24.0, {"tplus1_open": 25.5, "ind_name": "C39计算机", "special_split_day": True}),
            ("sh.600303", 26e8, 1.0, 26.0, {"suspend_day": "2017-05-03", "ind_name": "C26化学原料"}),
            ("sz.000404", 24e8, 0.9, 25.0, {"drop_last": True, "ind_name": "B06煤炭"}),
            ("sh.600505", 22e8, 0.8, 22.0, {"ind_name": "C35专用设备", "roe": "0.14"}),
            ("sh.600606", 20e8, 0.7, 21.0, {"out_dt": "2022-06-15", "ind_name": "C34通用设备"}),
            ("sz.000707", 5e8, 0.1, 10.0, {"ind_name": "C36汽车"}),
        ]
        ind_map = {}
        for c, npv, divv, px, kw in specs:
            ind_name = write_stock(c, npv, divv, px, **kw)
            ind_map[c] = {"code": c, "industry": ind_name}
        (pit_dir / "industry.json").write_text(json.dumps(ind_map))

        uni = {d: [s[0] for s in specs if not (d >= "2022-06-15" and s[0] == "sh.600606")] for d in eval_days}
        (pit_dir / "universe.json").write_text(json.dumps(uni))

        # Benchmark cache (CSI format)
        for bcode, base in (("H00300", 4000.0), ("H00922", 6000.0)):
            rows = [{"indexCode": bcode, "tradeDate": d.replace("-", ""), "close": round(base + i * 2.0, 2)}
                    for i, d in enumerate(cal)]
            (cache_dir / f"{bcode}-{cal[0].replace('-', '')}-{cal[-1].replace('-', '')}.json").write_text(
                json.dumps({"data": rows})
            )

        # Pregate dir with waived items matching docs/PREGATE_WAIVERS.json + 1 TODO ST
        pg = res_dir / "pregate-2026-12-07"
        pg.mkdir(parents=True)
        (pg / "gates.json").write_text(json.dumps({
            "gates": {"财报分红": "未通过", "ST": "通过", "覆盖率": "通过", "基准": "通过"}
        }))
        (pg / "annual.csv").write_text(
            "code,year,pub_check,profit_check,dividend_check\n"
            "sz.002013,2019,通过,通过,未通过\n"
            "sh.688560,2022,通过,通过,未通过\n"
        )
        (pg / "st.csv").write_text("code,id,check\nsh.600515,1209878698,待人工\n")
        (pg / "coverage.json").write_text(json.dumps([{"day": d, "insufficient_pct": 1.0, "gate": "通过"} for d in eval_days]))
        return pit_dir, res_dir, out_dir, cache_dir, hist_dir

    def test_g_matches_a_stock_selection_and_shares_with_etf_fill(self):
        with tempfile.TemporaryDirectory() as tmp:
            pit_dir, res_dir, _, cache_dir, hist_dir = self._build_synthetic_env(Path(tmp))
            resolve_ind = bt.load_industry_resolver(pit_dir, hist_dir)
            data = precompute_market(pit_dir, resolve_ind, progress=False)
            # 覆盖首轮调仓及停牌后的顺延成交。
            calendar = data["calendar"][:4]
            eval_days = data["eval_days"][:1]
            levels, _ = bt.load_benchmarks(calendar, cache_dir=cache_dir, results_dir=res_dir)
            etf_nav = build_etf_nav(levels["H00922"], calendar)
            results = {}
            for strategy, nav in (("A", None), ("G", etf_nav)):
                selector = make_selector(strategy, None, data["universe"], resolve_ind,
                                         precomputed=data["precomputed"], etf_nav=nav)
                results[strategy] = simulate(calendar, data["bars_by_day"], data["ex_by_code"],
                                             data["out_dates"], eval_days, selector, etf_nav=nav)

        a, g = results["A"], results["G"]
        selected_a = [row["code"] for row in a["signals"] if row["selected"]]
        selected_g = [row["code"] for row in g["signals"] if row["selected"]]
        self.assertTrue(selected_a)
        self.assertEqual(selected_g, selected_a)
        stock_a = {code: a["portfolio"].shares(code) for code in a["portfolio"].lots}
        stock_g = {code: g["portfolio"].shares(code) for code in g["portfolio"].lots}
        self.assertTrue(stock_a)
        self.assertEqual(stock_g, stock_a)
        self.assertEqual(a["portfolio"].etf_shares, 0)
        self.assertGreater(g["portfolio"].etf_shares, 0)

    def test_precompute_matches_legacy_selector_and_e2e_zero_lookahead(self):
        with tempfile.TemporaryDirectory() as tmp:
            pit_dir, res_dir, out_dir, cache_dir, hist_dir = self._build_synthetic_env(Path(tmp))

            # 1. Verify precomputed selector matches legacy make_selector identically
            uni = json.loads((pit_dir / "universe.json").read_text())
            snaps = {c: json.loads((pit_dir / f"{c}.json").read_text()) for c in uni["2017-05-02"]}
            res_ind = bt.load_industry_resolver(pit_dir, hist_dir)
            ds = precompute_market(pit_dir, res_ind, progress=False)
            for strat in ("A", "B", "C", "D", "E_div50", "F_div_roe"):
                s_leg = make_selector(strat, snaps, uni, res_ind, pass_score=75)
                s_pre = make_selector(strat, None, uni, res_ind, pass_score=75, precomputed=ds["precomputed"])
                p1, p2 = Portfolio(1_000_000), Portfolio(1_000_000)
                self.assertEqual(s_leg("2017-05-02", p1, {}, 1_000_000), s_pre("2017-05-02", p2, {}, 1_000_000))

            # 2. Run backtest & sensitivity via CLI entrypoints
            rc1 = bt.main(["run", "--pit-root", str(pit_dir), "--results", str(res_dir),
                           "--out", str(out_dir), "--bench-cache", str(cache_dir),
                           "--hist-cache", str(hist_dir), "--quiet"])
            self.assertEqual(rc1, 0)
            rc2 = bt.main(["sensitivity", "--pit-root", str(pit_dir), "--results", str(res_dir),
                           "--out", str(out_dir), "--bench-cache", str(cache_dir),
                           "--hist-cache", str(hist_dir), "--quiet"])
            self.assertEqual(rc2, 0)

            for fn in ("signals.csv", "holdings.csv", "orders.csv", "dividends.csv",
                       "nav.csv", "metrics.json", "README.md", "sensitivity.csv"):
                self.assertTrue((out_dir / fn).exists(), fn)
                self.assertGreater((out_dir / fn).stat().st_size, 0, fn)

            # 3. README starts with verbatim pregate message and contains split Dev/OOS + sensitivity + V1_1 caveats
            _, expected_gate_msg = pregate_allows_backtest(res_dir)
            readme = (out_dir / "README.md").read_text()
            self.assertIn(expected_gate_msg, readme[:600])
            self.assertIn("开发期表现", readme)
            self.assertIn("样本外表现", readme)
            self.assertIn("开发期敏感度分析", readme)
            self.assertIn("人工事件复核没有被回测", readme)

            # 4. Zero look-ahead assertions on signals & orders
            with (out_dir / "signals.csv").open(encoding="utf-8-sig") as f:
                sigs = list(csv.DictReader(f))
            # sh.600101 pubDate == "2017-05-02" must NOT exclude it on 2017-05-02
            self.assertTrue(any(r["strategy"] == "A" and r["eval_day"] == "2017-05-02" and r["code"] == "sh.600101" for r in sigs))
            # After 2017-09-01 (when 2017-05-02 loss IS known), sh.600101 must NOT be selected in A
            self.assertFalse(any(r["strategy"] == "A" and r["eval_day"] == "2017-09-01" and r["code"] == "sh.600101" for r in sigs))

            with (out_dir / "orders.csv").open(encoding="utf-8-sig") as f:
                orders = list(csv.DictReader(f))
            for o in orders:
                if o["action"] in ("buy", "sell") and o["eval_day"]:
                    self.assertGreater(o["day"], o["eval_day"])
            # sh.600101 veto sell executes AFTER 2017-09-01 (on 2017-09-04)
            sells_101 = [o for o in orders if o["strategy"] == "A" and o["code"] == "sh.600101"
                         and o["action"] == "sell" and o["eval_day"] == "2017-09-01"]
            self.assertEqual(len(sells_101), 1)
            self.assertEqual(sells_101[0]["day"], "2017-09-04")
            self.assertEqual(sells_101[0]["reason"], "规则卖出")
            # sz.000202 executed on 2017-05-03 at T+1 open 25.5 * (1 + SLIPPAGE), NOT eval close 24.0
            buys_202 = [o for o in orders if o["strategy"] == "A" and o["code"] == "sz.000202"
                        and o["eval_day"] == "2017-05-02" and o["status"] == "成交"]
            self.assertEqual(len(buys_202), 1)
            self.assertEqual(buys_202[0]["day"], "2017-05-03")
            self.assertAlmostEqual(float(buys_202[0]["price"]), round(25.5 * (1 + SLIPPAGE), 4))
            # sh.600303 suspended on 2017-05-03, executes on 2017-05-04
            buys_303 = [o for o in orders if o["strategy"] == "A" and o["code"] == "sh.600303" and o["eval_day"] == "2017-05-02"]
            self.assertEqual([o["status"] for o in buys_303], ["停牌", "成交"])
            self.assertEqual([o["day"] for o in buys_303], ["2017-05-03", "2017-05-04"])

            # 5. Check sensitivity baseline equals Strategy A Dev metrics
            metrics = json.loads((out_dir / "metrics.json").read_text())
            with (out_dir / "sensitivity.csv").open(encoding="utf-8-sig") as f:
                sens = {r["scenario"]: r for r in csv.DictReader(f)}
            self.assertEqual(set(sens), {"baseline", "score_70", "score_80", "top_10", "top_40"})
            self.assertAlmostEqual(float(sens["baseline"]["cagr"]), metrics["strategies"]["A"]["dev"]["cagr"], places=6)
            # 6. Check Strategy G outputs & v0.4 README section
            self.assertIn("G", metrics["strategies"])
            self.assertIn("v0.4 核心对比", readme)
            self.assertIn("日均资产配置占比", readme)
            g_full = metrics["strategies"]["G"]["full"]
            self.assertGreater(g_full["avg_etf_weight"], 0.0)
            self.assertAlmostEqual(
                g_full["avg_stock_weight"] + g_full["avg_etf_weight"] + g_full["avg_cash_weight"],
                1.0, places=4,
            )


class StrategyGEtfTests(unittest.TestCase):
    def test_etf_fee_and_annual_drag(self):
        # 最低佣金 5 元，无印花税、无过户费
        self.assertAlmostEqual(etf_fee(1_000.0), 5.0)
        self.assertAlmostEqual(etf_fee(19_999.0), 5.0)
        self.assertAlmostEqual(etf_fee(100_000.0), 25.0)

        # 年化 0.6% 跟踪/管理费按实际日历天数折算
        d0 = date(2020, 1, 2)
        d1 = date(2021, 1, 2)  # 366 天（2020 闰年）
        d2 = date(2022, 1, 3)
        cal = [d0, d1, d2]
        levels = {d0.isoformat(): 5000.0, d1.isoformat(): 5000.0, d2.isoformat(): 6000.0}
        nav = build_etf_nav(levels, cal, annual_fee=ETF_ANNUAL_FEE)
        self.assertAlmostEqual(nav[d0.isoformat()], 1.0)
        self.assertAlmostEqual(nav[d1.isoformat()], (1.0 - 0.006) ** (366 / 365.25), places=8)
        expected_d2 = (6000.0 / 5000.0) * ((1.0 - 0.006) ** ((d2 - d0).days / 365.25))
        self.assertAlmostEqual(nav[d2.isoformat()], expected_d2, places=8)

    def test_etf_lot_rounding_min_commission_and_slippage(self):
        p = Portfolio(10_000.0)
        # 买 255 元 @ 1.0 -> 含 0.05% 滑点后 1.0005，按 100 份向下取整为 200 份，收最低佣金 5 元
        ok = p.buy_etf(D, 255.0, 1.0)
        self.assertTrue(ok)
        self.assertEqual(p.etf_shares, 200)
        amt = 200 * (1.0 * (1 + ETF_SLIPPAGE))
        self.assertAlmostEqual(p.log[-1]["cost"], 5.0)
        self.assertAlmostEqual(p.log[-1]["slippage"], round(200 * 1.0 * ETF_SLIPPAGE, 2))
        self.assertAlmostEqual(p.cash, 10_000.0 - amt - 5.0)

        # 资金不足覆盖 100 份 + 5 元最低佣金时不得成交且现金不为负
        p_tight = Portfolio(104.0)
        self.assertFalse(p_tight.buy_etf(D, 104.0, 1.0))
        self.assertEqual(p_tight.etf_shares, 0)
        self.assertAlmostEqual(p_tight.cash, 104.0)

        # 大额卖出：按万 2.5 佣金 + 0.05% 滑点，无印花税
        p_big = Portfolio(200_000.0)
        self.assertTrue(p_big.buy_etf(D, 150_000.0, 1.5))
        n_bought = p_big.etf_shares
        self.assertEqual(n_bought % LOT, 0)
        cash_before_sell = p_big.cash
        self.assertTrue(p_big.sell_etf(D, 1.5, target_shares=None))
        self.assertEqual(p_big.etf_shares, 0)
        sell_amt = n_bought * (1.5 * (1 - ETF_SLIPPAGE))
        expected_cost = max(sell_amt * 0.00025, 5.0)
        self.assertAlmostEqual(p_big.log[-1]["cost"], round(expected_cost, 2))
        self.assertAlmostEqual(p_big.cash - cash_before_sell, sell_amt - expected_cost, places=4)

    def test_etf_position_rebalance_expand_shrink_and_clear(self):
        days = trading_days(date(2024, 1, 2), 12)
        bars = {}
        for d in days:
            bars[d.isoformat()] = {
                "sh.600001": {"open": 10.0, "close": 10.0, "prev_close": 10.0, "tradestatus": "1"},
                "sh.600002": {"open": 10.0, "close": 10.0, "prev_close": 10.0, "tradestatus": "1"},
                "sh.600003": {"open": 10.0, "close": 10.0, "prev_close": 10.0, "tradestatus": "1"},
                "sh.600004": {"open": 10.0, "close": 10.0, "prev_close": 10.0, "tradestatus": "1"},
            }
        etf_nav = {d.isoformat(): 1.0 for d in days}
        evals = [days[0].isoformat(), days[3].isoformat(), days[6].isoformat(), days[9].isoformat()]

        def sel(ev_day, p, closes, nav):
            # eval 0: 买 2 只股票各 10%（共 20%） -> ETF 应补到约 79%，现金约 1%
            if ev_day == evals[0]:
                return [], [("sh.600001", 100_000, "买1"), ("sh.600002", 100_000, "买2")], []
            # eval 1: 加买 2 只股票各 20%（共 60%） -> 先卖 ETF 腾资金，ETF 降至约 39%，现金约 1%
            if ev_day == evals[1]:
                return [], [("sh.600003", 200_000, "买3"), ("sh.600004", 200_000, "买4")], []
            # eval 2: 卖出 3 只股票（剩 1 只约 10%） -> 释放现金全部买回 ETF 至约 89%，现金约 1%
            if ev_day == evals[2]:
                return [("sh.600002", None, "卖2"), ("sh.600003", None, "卖3"), ("sh.600004", None, "卖4")], [], []
            # eval 3: 股票买满 99.5% -> ETF 应清仓为 0
            if ev_day == evals[3]:
                return [], [("sh.600002", 450_000, "重仓2"), ("sh.600003", 450_000, "重仓3")], []
            return [], [], []

        res = simulate(days, bars, {}, {}, evals, sel, initial_cash=1_000_000.0, etf_nav=etf_nav)
        p = res["portfolio"]
        nav_by_day = {r["day"]: r for r in res["nav"]}

        # T+1 after eval 0 (days[1]): stocks ~20%, ETF ~79%, cash ~1%
        r1 = nav_by_day[days[1].isoformat()]
        self.assertAlmostEqual(r1["stock_value"] / r1["nav"], 0.20, places=2)
        self.assertAlmostEqual(r1["etf_value"] / r1["nav"], 0.79, places=2)
        self.assertAlmostEqual(r1["cash"] / r1["nav"], 0.01, places=2)

        # Non-rebalance day (days[2]): no ETF trades
        etf_logs_d2 = [x for x in p.log if x["code"] == ETF_CODE and x["day"] == days[2].isoformat()]
        self.assertEqual(etf_logs_d2, [])

        # T+1 after eval 1 (days[4]): stocks ~60%, ETF ~39%, cash ~1%, only 1 ETF trade on days[4]
        r4 = nav_by_day[days[4].isoformat()]
        self.assertAlmostEqual(r4["stock_value"] / r4["nav"], 0.60, places=2)
        self.assertAlmostEqual(r4["etf_value"] / r4["nav"], 0.39, places=2)
        self.assertAlmostEqual(r4["cash"] / r4["nav"], 0.01, places=2)
        etf_logs_d4 = [x for x in p.log if x["code"] == ETF_CODE and x["day"] == days[4].isoformat()]
        self.assertEqual(len(etf_logs_d4), 1)
        self.assertEqual(etf_logs_d4[0]["action"], "sell")

        # T+1 after eval 2 (days[7]): stocks ~10%, ETF ~89%, cash ~1%
        r7 = nav_by_day[days[7].isoformat()]
        self.assertAlmostEqual(r7["stock_value"] / r7["nav"], 0.10, places=2)
        self.assertAlmostEqual(r7["etf_value"] / r7["nav"], 0.89, places=2)
        self.assertAlmostEqual(r7["cash"] / r7["nav"], 0.01, places=2)

        # T+1 after eval 3 (days[10]): stocks ~99%+, ETF cleared to 0
        r10 = nav_by_day[days[10].isoformat()]
        self.assertEqual(p.etf_shares, 0)
        self.assertEqual(r10["etf_value"], 0.0)
        self.assertGreater(r10["stock_value"] / r10["nav"], 0.98)


if __name__ == "__main__":
    unittest.main()
