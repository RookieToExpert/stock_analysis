import copy
import csv
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

import paper_nav
import tencent


BASE = paper_nav.BASE
WED = "2026-12-09"
THU = "2026-12-10"
FRI = "2026-12-11"
NEXT_FRI = "2026-12-18"
ETF = "515080"
A = "600001"
B = "000001"


class PaperNavTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paper = Path(tmp.name)
        self.state = {
            "as_of": BASE, "cash": 100, "note": "保留", "etf_code": ETF, "etf_shares": 300,
            "holdings": [
                {"code": A, "shares": 100, "cost": 10.01, "buy_date": BASE},
                {"code": B, "shares": 50, "cost": 20.01, "buy_date": BASE, "custom": True},
            ],
        }
        self.holdings_path = self.paper / "holdings.json"
        self.nav_path = self.paper / "nav.csv"
        self.weekly_path = self.paper / "weekly.md"
        self.holdings_path.write_text(json.dumps(self.state), encoding="utf-8")
        self.raw = {
            A: [(BASE, 10, 10), (WED, 11, 11), (FRI, 12, 12), (NEXT_FRI, 13, 13)],
            B: [(BASE, 20, 20), (FRI, 19, 19), (NEXT_FRI, 17, 17)],
            ETF: [(BASE, 2, 2), (WED, 2.05, 2.05), (FRI, 2.1, 2.1), (NEXT_FRI, 2.2, 2.2)],
        }
        self.adjusted = copy.deepcopy(self.raw[ETF])
        self.levels = {d: Decimal(v) for d, v in
                       [(BASE, 1000), (WED, 1020), (FRI, 1050), (NEXT_FRI, 1100)]}
        self.levels300 = {d: Decimal(v) for d, v in
                          [(BASE, 2000), (WED, 1980), (THU, 2010), (FRI, 2040), (NEXT_FRI, 2080)]}
        self.dividends = {A: [], B: []}
        for imp, kwargs in [
            ("paper_nav.PAPER", {"new": self.paper}),
            ("paper_nav.exchange_cutoff", {"return_value": "2026-12-20"}),
            ("paper_nav.benchmark_levels",
             {"side_effect": self.benchmark}),
            ("paper_nav.tencent.daily", {"side_effect": self.daily}),
            ("paper_nav.score.dividend_rows", {"side_effect": self.dividends.__getitem__}),
        ]:
            patcher = patch(imp, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def daily(self, code, *, adjusted=False):
        return self.adjusted if adjusted else self.raw[code]

    def benchmark(self, code, days):
        levels = {"H00922": self.levels, "H00300": self.levels300}[code]
        if missing := days - levels.keys():
            raise ValueError(f"{code} 缺少 {', '.join(sorted(missing))}")
        return {day: levels[day] for day in days}

    def run_nav(self, date, expected=0, *, backfill300=False):
        out, err = io.StringIO(), io.StringIO()
        argv = ["--backfill-bench300"] if backfill300 else ["--date", date] if date else []
        with redirect_stdout(out), redirect_stderr(err):
            result = paper_nav.main(argv)
        self.assertEqual(result, expected, err.getvalue())
        return out.getvalue().strip(), err.getvalue()

    def rows(self):
        return list(csv.DictReader(io.StringIO(self.nav_path.read_text())))

    def events(self):
        return [json.loads(line) for line in (self.paper / "events.jsonl").read_text().splitlines()]

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.paper.iterdir()}

    def add_dividend(self, code, ex, plan):
        self.dividends[code].append({
            "EX_DIVIDEND_DATE": ex + " 00:00:00",
            "ASSIGN_PROGRESS": "实施方案",
            "IMPL_PLAN_PROFILE": plan,
        })

    def test_initialize_at_base_without_distributions(self):
        before = self.holdings_path.read_bytes()
        self.run_nav(BASE)
        row, = self.rows()
        self.assertEqual(row, {"date": BASE, "stock_value": "2000.00", "etf_value": "600.00",
                               "cash": "100.00", "total": "2700.00", "nav": "1.0000",
                               "h00922": "1000", "bench_nav": "1.0000", "excess": "0.000000",
                               "h00300": "2000", "bench300_nav": "1.0000", "excess300": "0.000000"})
        self.assertEqual(self.holdings_path.read_bytes(), before)
        paper_nav.score.dividend_rows.assert_not_called()

    def test_first_valuation_adds_base_and_matches_manual_calculation(self):
        self.run_nav(FRI)
        base, row = self.rows()
        self.assertEqual(base["date"], BASE)
        # 100 × 12 + 50 × 19 + 300 × 2.1 + 100 = 2880.
        self.assertEqual((row["stock_value"], row["etf_value"], row["cash"], row["total"]),
                         ("2150.00", "630.00", "100.00", "2880.00"))
        self.assertEqual((row["nav"], row["bench_nav"], row["excess"]),
                         ("1.0667", "1.0500", "0.015873"))
        self.assertEqual((row["h00300"], row["bench300_nav"], row["excess300"]),
                         ("2040", "1.0200", "0.045752"))
        self.assertIn("沪深300同期收益 +2.00%", self.weekly_path.read_text())
        self.assertIn("至少 2~3 年才有参考意义，不据此调参", self.weekly_path.read_text())

    def test_suspended_stock_uses_previous_close(self):
        self.run_nav(WED)
        self.assertEqual(self.rows()[-1]["stock_value"], "2100.00")

    def test_cash_dividend_uses_tax_and_filters_dates(self):
        self.add_dividend(A, BASE, "10派10元")
        self.add_dividend(A, FRI, "10派5元")
        self.add_dividend(A, NEXT_FRI, "10派10元")
        self.run_nav(FRI)
        event, = self.events()
        self.assertEqual((event["ex_date"], event["tax_rate"], event["net_cash"]),
                         (FRI, 0.20, 40))
        self.assertEqual(json.loads(self.holdings_path.read_bytes())["cash"], 140)
        self.assertIn("净现金 40.00 元", self.weekly_path.read_text())

    def test_bonus_shares_and_cash_use_pre_event_quantity(self):
        self.add_dividend(B, WED, "10送1转2派5元")
        self.add_dividend(B, FRI, "10派2元")
        self.run_nav(FRI)
        state = json.loads(self.holdings_path.read_bytes())
        self.assertEqual(state["holdings"][1]["shares"], 65)
        self.assertEqual(state["cash"], 130.40)
        self.assertEqual(state["note"], "保留")
        self.assertEqual(state["holdings"][1]["cost"], 20.01)
        self.assertTrue(state["holdings"][1]["custom"])
        self.assertEqual(self.rows()[-1]["stock_value"], "2435.00")

    def test_etf_dividend_inferred_from_adjustment_ratio_and_booked_once(self):
        self.adjusted[:2] = [(BASE, 1.902, 1.902), (WED, 1.950, 1.950)]
        self.run_nav(FRI)
        event, = self.events()
        self.assertEqual((event["code"], event["ex_date"], event["net_cash"]), (ETF, FRI, 30))
        self.run_nav(NEXT_FRI)
        self.assertEqual(self.events(), [event])
        self.assertEqual(self.rows()[-1]["cash"], "130.00")

    def test_etf_rounding_does_not_create_event(self):
        self.adjusted = [(BASE, 1.9, 1.9), (WED, 1.948, 1.948), (FRI, 1.995, 1.995)]
        self.run_nav(FRI)
        self.assertFalse((self.paper / "events.jsonl").exists())

    def test_stock_dividend_and_nav_dates_are_idempotent(self):
        self.add_dividend(A, FRI, "10转2派5元")
        self.add_dividend(A, FRI, "10转2派5元")
        self.run_nav(FRI)
        after_first = self.snapshot()
        self.run_nav(FRI)
        self.assertEqual(self.snapshot(), after_first)
        self.run_nav(NEXT_FRI)
        self.assertEqual([row["date"] for row in self.rows()], [BASE, FRI, NEXT_FRI])
        self.assertTrue(self.nav_path.read_bytes().startswith(after_first["nav.csv"]))
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.rows()[-1]["cash"], "140.00")
        self.assertEqual(json.loads(self.holdings_path.read_bytes())["holdings"][0]["shares"], 120)

    def test_missing_price_fails_as_cli_status_without_writing(self):
        self.run_nav(BASE)
        self.add_dividend(A, FRI, "10派5元")
        for missing in ([], [(FRI, float("nan"), 0)]):
            with self.subTest(missing=missing):
                self.raw[B] = missing
                before = self.snapshot()
                _, err = self.run_nav(FRI, expected=1)
                self.assertIn("更新失败", err)
                self.assertEqual(self.snapshot(), before)

    def test_missing_benchmark_does_not_write_partial_base(self):
        del self.levels[FRI]
        before = self.snapshot()
        self.run_nav(FRI, expected=1)
        self.assertEqual(self.snapshot(), before)

    def test_missing_bench300_does_not_write_partial_base(self):
        del self.levels300[FRI]
        before = self.snapshot()
        _, err = self.run_nav(FRI, expected=1)
        self.assertIn(f"H00300 缺少 {FRI}", err)
        self.assertEqual(self.snapshot(), before)

    def legacy_nav(self):
        self.nav_path.write_text(
            "date,stock_value,etf_value,cash,total,nav,h00922,bench_nav,excess\n"
            "2026-12-08,2000.00,600.00,100.00,2700.00,1.0000,1000,1.0000,0.000000\n"
            "2026-12-09,2100.00,615.00,100.00,2815.00,1.0426,1020,1.0200,0.022149\n"
            "2026-12-10,2100.00,615.00,100.00,2815.00,1.0426,1030,1.0300,0.012226\n"
            "2026-12-11,2150.00,630.00,100.00,2880.00,1.0667,1050,1.0500,0.015873\n"
        )

    def test_backfill_bench300_preserves_all_original_columns_and_is_idempotent(self):
        self.legacy_nav()
        original = self.nav_path.read_text().splitlines()
        self.assertEqual(self.run_nav(None, backfill300=True), (FRI, ""))
        paper_nav.benchmark_levels.assert_called_once_with("H00300", {BASE, WED, THU, FRI})
        paper_nav.tencent.daily.assert_not_called()
        updated = self.nav_path.read_text().splitlines()
        self.assertEqual([line.rsplit(",", 3)[0] for line in updated], original)
        self.assertTrue(updated[0].endswith(",h00300,bench300_nav,excess300"))
        self.assertEqual([row["h00300"] for row in self.rows()], ["2000", "1980", "2010", "2040"])
        self.assertTrue(updated[1].endswith(",2000,1.0000,0.000000"))
        self.assertTrue(updated[-1].endswith(",2040,1.0200,0.045752"))
        self.assertIn("沪深300同期收益 +2.00%", self.weekly_path.read_text())
        before = self.snapshot()
        paper_nav.benchmark_levels.reset_mock()
        self.run_nav(None, backfill300=True)
        paper_nav.benchmark_levels.assert_not_called()
        self.assertEqual(self.snapshot(), before)

    def test_missing_bench300_does_not_touch_existing_rows(self):
        self.legacy_nav()
        del self.levels300[THU]
        before = self.snapshot()
        for backfill300 in (True, False):
            with self.subTest(backfill300=backfill300):
                _, err = self.run_nav(None if backfill300 else NEXT_FRI, expected=1,
                                      backfill300=backfill300)
                self.assertIn(f"H00300 缺少 {THU}", err)
                self.assertEqual(self.snapshot(), before)

    def test_daily_update_migrates_legacy_rows_before_appending(self):
        self.legacy_nav()
        original = self.nav_path.read_text().splitlines()
        self.run_nav(NEXT_FRI)
        updated = self.nav_path.read_text().splitlines()
        self.assertEqual([line.rsplit(",", 3)[0] for line in updated[:-1]], original)
        self.assertEqual(self.rows()[-1]["bench300_nav"], "1.0400")

    def test_default_uses_latest_close_at_or_before_cutoff(self):
        paper_nav.exchange_cutoff.return_value = THU
        day, _ = self.run_nav(None)
        self.assertEqual(day, WED)
        self.assertEqual(self.rows()[-1]["date"], WED)

    def test_catch_up_backfills_two_missing_days_in_ascending_order(self):
        self.run_nav(BASE)
        self.add_dividend(A, WED, "10派5元")
        paper_nav.exchange_cutoff.return_value = FRI
        day, _ = self.run_nav(None)
        self.assertEqual(day, FRI)
        self.assertEqual([r["date"] for r in self.rows()], [BASE, WED, FRI])
        self.assertEqual(self.rows()[1]["cash"], "140.00")
        self.assertEqual(self.rows()[2]["cash"], "140.00")
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.events()[0]["booked_on"], WED)
        self.assertIn(f"估值日 {FRI}", self.weekly_path.read_text())

    def test_catch_up_stops_on_missing_benchmark_and_keeps_earlier_days(self):
        self.run_nav(BASE)
        del self.levels[FRI]
        paper_nav.exchange_cutoff.return_value = NEXT_FRI
        day, err = self.run_nav(None, expected=1)
        self.assertEqual(day, WED)
        self.assertIn("更新失败", err)
        self.assertEqual([r["date"] for r in self.rows()], [BASE, WED])
        self.assertIn(f"估值日 {WED}", self.weekly_path.read_text())

    def test_catch_up_is_idempotent_when_already_up_to_date(self):
        self.run_nav(BASE)
        paper_nav.exchange_cutoff.return_value = FRI
        day1, _ = self.run_nav(None)
        self.assertEqual(day1, FRI)
        before = self.snapshot()
        paper_nav.benchmark_levels.reset_mock()
        day2, err2 = self.run_nav(None)
        self.assertEqual(day2, FRI)
        self.assertEqual(err2, "")
        self.assertEqual(self.snapshot(), before)
        paper_nav.benchmark_levels.assert_not_called()

    def test_backfill_restores_pre_distribution_holdings_for_valuation(self):
        self.add_dividend(A, FRI, "10转2派5元")
        self.run_nav(FRI)
        before = self.snapshot()
        self.run_nav(WED)
        self.assertEqual([r["date"] for r in self.rows()], [BASE, FRI, WED])
        self.assertEqual(self.rows()[-1]["stock_value"], "2100.00")
        self.assertEqual(self.rows()[-1]["cash"], "100.00")
        self.assertEqual(self.holdings_path.read_bytes(), before["holdings.json"])
        self.assertEqual(self.weekly_path.read_bytes(), before["weekly.md"])

    def test_recovers_partial_append_without_duplicates(self):
        self.run_nav(BASE)
        self.add_dividend(A, FRI, "10派5元")
        base_nav = self.nav_path.read_bytes()

        def partial_write(journal, fd):
            planned = json.loads(journal.read_bytes())["nav.csv"]["text"].encode()
            with self.nav_path.open("ab") as f:
                f.write(planned[:12])
            raise OSError("模拟进程中途退出")

        with patch("paper_nav.finish_update", side_effect=partial_write):
            self.run_nav(FRI, expected=1)
        self.run_nav(FRI)
        self.assertEqual([r["date"] for r in self.rows()], [BASE, FRI])
        self.assertTrue(self.nav_path.read_bytes().startswith(base_nav))
        self.assertEqual(len(self.events()), 1)
        self.assertEqual(self.rows()[-1]["cash"], "140.00")
        self.assertFalse((self.paper / ".paper-nav.pending").exists())


class PaperNavSourceTests(unittest.TestCase):
    def test_h00922_uses_only_missing_dates_and_no_price_index_fallback(self):
        def index_row(d, code, close):
            return {"tradeDate": d, "indexCode": code, "close": close}

        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "H00922-test.json").write_text(json.dumps({"data": [
                index_row("20261208", "H00922", 12070.82), index_row("20261211", "000922", 90),
            ]}))
            source = {"success": True, "data": [index_row("20261211", "H00922", 12100)]}
            opener = Mock()
            opener.open.return_value = io.BytesIO(json.dumps(source).encode())
            with patch.object(paper_nav, "BENCH_CACHE", cache), patch.object(
                paper_nav.tencent, "build_opener", return_value=opener
            ):
                self.assertEqual(paper_nav.benchmark_levels("H00922", {BASE, FRI}),
                                 {BASE: Decimal("12070.82"), FRI: Decimal("12100")})
            url = opener.open.call_args.args[0].full_url
            self.assertTrue(url.endswith("indexCode=H00922&startDate=20261211&endDate=20261211"))

    def test_h00300_reads_its_own_cache_and_requires_total_return_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "H00300-test.json").write_text(json.dumps({"data": [
                {"indexCode": "H00300", "tradeDate": "20261208", "close": 6320.12},
            ]}))
            (cache / "H00922-test.json").write_text(json.dumps({"data": [
                {"indexCode": "H00300", "tradeDate": "20261211", "close": 9999},
            ]}))
            opener = Mock()
            opener.open.return_value = io.BytesIO(json.dumps({"success": True, "data": [
                {"indexCode": "000300", "tradeDate": "20261211", "close": 4000},
                {"indexCode": "H00300", "tradeDate": "20261211", "close": None},
            ]}).encode())
            with patch.object(paper_nav, "BENCH_CACHE", cache), patch.object(
                paper_nav.tencent, "build_opener", return_value=opener
            ):
                self.assertEqual(paper_nav.benchmark_levels("H00300", {BASE}), {BASE: Decimal("6320.12")})
                opener.open.assert_not_called()
                with self.assertRaisesRegex(ValueError, f"H00300 缺少 {FRI}"):
                    paper_nav.benchmark_levels("H00300", {BASE, FRI})
            self.assertTrue(opener.open.call_args.args[0].full_url.endswith(
                "indexCode=H00300&startDate=20261211&endDate=20261211"))

    def test_tencent_sh_etf_raw_and_adjusted_routes(self):
        for key, adjusted, close in [("day", False, 1.566), ("qfqday", True, 1.45)]:
            with self.subTest(key=key):
                payload = {"code": 0, "data": {"sh515080": {key: [[BASE, "1.50", close, "1.58"]]}}}
                with patch.object(tencent, "_read", return_value=json.dumps(payload).encode()) as read:
                    bars = tencent.daily(ETF, adjusted=adjusted)
                self.assertEqual(bars, [(BASE, close, 1.58)])
                self.assertTrue(read.call_args.args[0].endswith(
                    "sh515080,day,,,800," + ("qfq" if adjusted else "")))


if __name__ == "__main__":
    unittest.main()
