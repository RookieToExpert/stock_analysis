import copy
import csv
from decimal import Decimal
import gzip
from http.client import RemoteDisconnected
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

import paper_nav
import tencent


BASE = paper_nav.BASE
_REAL_OFFICIAL_ETF_DIVIDENDS = paper_nav.official_etf_dividends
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
        etf_cache_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(etf_cache_tmp.cleanup)
        self.etf_cache = Path(etf_cache_tmp.name)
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
        self.etf_dividends = []
        for imp, kwargs in [
            ("paper_nav.PAPER", {"new": self.paper}),
            ("paper_nav.ETF_DIVIDEND_CACHE", {"new": self.etf_cache}),
            ("paper_nav.exchange_cutoff", {"return_value": "2026-12-20"}),
            ("paper_nav.benchmark_levels",
             {"side_effect": self.benchmark}),
            ("paper_nav.tencent.daily", {"side_effect": self.daily}),
            ("paper_nav.score.dividend_rows", {"side_effect": self.dividends.__getitem__}),
            ("paper_nav.official_etf_dividends", {"side_effect": self.official_etf}),
        ]:
            patcher = patch(imp, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def daily(self, code, *, adjusted=False):
        return self.adjusted if adjusted else self.raw[code]

    def official_etf(self, code, *, covered_day=None, **kwargs):
        return list(self.etf_dividends)

    def benchmark(self, code, days):
        levels = {"H00922": self.levels, "H00300": self.levels300}[code]
        if missing := days - levels.keys():
            raise ValueError(f"{code} 缺少 {', '.join(sorted(missing))}")
        return {day: levels[day] for day in days}

    def run_nav(self, date, expected=0, *, backfill300=False, refresh_pending=False):
        out, err = io.StringIO(), io.StringIO()
        if backfill300:
            argv = ["--backfill-bench300"]
        elif refresh_pending:
            argv = ["--refresh-pending"]
        elif date:
            argv = ["--date", date]
        else:
            argv = []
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

    def test_etf_official_dividend_booked_once_and_matches_inferred_helper(self):
        self.adjusted[:2] = [(BASE, 1.902, 1.902), (WED, 1.950, 1.950)]
        raw_map = {d: c for d, c, _ in self.raw[ETF]}
        adj_map = {d: c for d, c, _ in self.adjusted}
        self.assertEqual(list(paper_nav.etf_distributions(raw_map, adj_map, FRI)),
                         [(FRI, Decimal("0.100"))])
        self.etf_dividends = [(BASE, Decimal("0.05")), (FRI, Decimal("0.1")), (NEXT_FRI, Decimal("0.02"))]
        _, err = self.run_nav(FRI)
        self.assertEqual(err, "")
        event, = self.events()
        self.assertEqual((event["code"], event["ex_date"], event["net_cash"]), (ETF, FRI, 30))
        self.assertIn("ETF 现金分红按天天基金公布的分红记录入账，除息日当天计入现金。",
                      self.weekly_path.read_text())
        self.etf_dividends = [(BASE, Decimal("0.05")), (FRI, Decimal("0.1"))]
        self.run_nav(NEXT_FRI)
        self.assertEqual(self.events(), [event])
        self.assertEqual(self.rows()[-1]["cash"], "130.00")

    def test_etf_official_dividend_keeps_exact_precision_and_warns_if_tencent_misses(self):
        self.etf_dividends = [(FRI, Decimal("0.0125"))]
        _, err = self.run_nav(FRI)
        event, = self.events()
        self.assertEqual(event["cash_per_share"], 0.0125)
        self.assertEqual(event["net_cash"], 3.75)
        self.assertEqual(self.rows()[-1]["cash"], "103.75")
        self.assertIn(FRI, err)
        self.assertIn("倒推=无", err)
        self.assertIn("官方=0.0125", err)
        self.assertIn("2.05", err)
        self.assertIn("2.1", err)
        _, err2 = self.run_nav(NEXT_FRI)
        self.assertEqual(err2, "")
        self.assertEqual(self.events(), [event])

    def test_etf_rounding_does_not_create_event(self):
        self.adjusted = [(BASE, 1.9, 1.9), (WED, 1.948, 1.948), (FRI, 1.995, 1.995)]
        _, err = self.run_nav(FRI)
        self.assertFalse((self.paper / "events.jsonl").exists())
        self.assertEqual(err, "")

    def test_etf_tencent_false_dividend_warns_without_booking_or_changing_nav(self):
        dec21, dec22 = "2026-12-21", "2026-12-22"
        paper_nav.exchange_cutoff.return_value = dec22
        self.raw[A].extend([(dec21, 13, 13), (dec22, 13, 13)])
        self.raw[B].extend([(dec21, 17, 17), (dec22, 17, 17)])
        self.raw[ETF].extend([(dec21, 1.550, 1.550), (dec22, 1.558, 1.558)])
        self.adjusted = copy.deepcopy(self.raw[ETF])
        self.levels[dec21] = Decimal("1100")
        self.levels[dec22] = Decimal("1110")
        self.levels300[dec21] = Decimal("2080")
        self.levels300[dec22] = Decimal("2090")
        self.run_nav(dec21)
        self.adjusted[-2] = (dec21, 1.548, 1.548)
        _, err = self.run_nav(dec22)
        self.assertFalse((self.paper / "events.jsonl").exists())
        row = self.rows()[-1]
        # 100 * 13 + 50 * 17 + 300 * 1.558 + 100 = 2717.40, nav = 2717.40 / 2700 = 1.0064
        self.assertEqual((row["cash"], row["total"], row["nav"]), ("100.00", "2717.40", "1.0064"))
        warning_lines = [line for line in err.splitlines() if line.strip()]
        self.assertEqual(len(warning_lines), 1)
        self.assertIn(dec22, warning_lines[0])
        self.assertIn("倒推=0.002", warning_lines[0])
        self.assertIn("官方=无", warning_lines[0])
        for token in ("1.55", "1.548", "1.558"):
            self.assertIn(token, warning_lines[0])

    def test_etf_official_page_error_leaves_all_four_ledger_files_unchanged(self):
        self.add_dividend(A, WED, "10派5元")
        self.run_nav(WED)
        before = self.snapshot()
        self.assertEqual(set(before), {"holdings.json", "nav.csv", "events.jsonl", "weekly.md"})
        paper_nav.official_etf_dividends.side_effect = ValueError("官方分红页面结构异常")
        _, err = self.run_nav(FRI, expected=1)
        self.assertIn("官方分红页面结构异常", err)
        self.assertEqual(self.snapshot(), before)

    def test_etf_comparison_fetch_error_warns_without_blocking_update(self):
        self.etf_dividends = [(FRI, Decimal("0.02"))]

        def fail_adjusted(code, *, adjusted=False):
            if adjusted:
                raise OSError("连接超时")
            return self.raw[code]

        paper_nav.tencent.daily.side_effect = fail_adjusted
        _, err = self.run_nav(FRI)
        self.assertIn("警告", err)
        event, = self.events()
        self.assertEqual((event["code"], event["ex_date"], event["net_cash"]), (ETF, FRI, 6.0))
        self.assertEqual(self.rows()[-1]["cash"], "106.00")

    def test_etf_comparison_missing_adjusted_date_warns_without_blocking_update(self):
        self.etf_dividends = [(FRI, Decimal("0.02"))]
        self.adjusted = self.raw[ETF][:2]
        _, err = self.run_nav(FRI)
        self.assertIn("警告", err)
        event, = self.events()
        self.assertEqual((event["code"], event["ex_date"], event["net_cash"]), (ETF, FRI, 6.0))
        self.assertEqual(self.rows()[-1]["cash"], "106.00")

    def test_catch_up_fetches_official_etf_page_once_and_does_not_leak(self):
        self.run_nav(BASE)
        paper_nav.official_etf_dividends.reset_mock()
        paper_nav.exchange_cutoff.return_value = FRI
        day, _ = self.run_nav(None)
        self.assertEqual(day, FRI)
        paper_nav.official_etf_dividends.assert_called_once_with(ETF, covered_day=FRI)
        self.etf_dividends = [(NEXT_FRI, Decimal("0.02"))]
        paper_nav.exchange_cutoff.return_value = NEXT_FRI
        day2, _ = self.run_nav(None)
        self.assertEqual(day2, NEXT_FRI)
        self.assertEqual(paper_nav.official_etf_dividends.call_count, 2)
        self.assertEqual(paper_nav.official_etf_dividends.call_args, call(ETF, covered_day=NEXT_FRI))
        event, = self.events()
        self.assertEqual((event["ex_date"], event["net_cash"]), (NEXT_FRI, 6.0))

    def test_warmup_cache_before_missing_benchmark_then_reuse_across_runs(self):
        self.add_dividend(A, WED, "10派5元")
        self.run_nav(WED)
        before = self.snapshot()
        self.assertEqual(set(before), {"holdings.json", "nav.csv", "events.jsonl", "weekly.md"})
        saved_level = self.levels.pop(FRI)
        html = (
            "<table><tr><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>"
            f"<tr><td>{FRI}</td><td>每10份派现金0.2000元</td><td>2026-12-15</td></tr></table>"
        ).encode("utf-8")
        opener = Mock()
        opener.open.return_value = io.BytesIO(html)

        with patch.object(paper_nav, "official_etf_dividends", side_effect=_REAL_OFFICIAL_ETF_DIVIDENDS), \
             patch.object(paper_nav.tencent, "build_opener", return_value=opener):
            # 09:00 UTC 首轮：基准尚未发布 -> 失败且不触碰四份账本，但已预热 ETF 分红缓存
            _, err = self.run_nav(FRI, expected=1)
            self.assertIn(f"H00922 缺少 {FRI}", err)
            self.assertEqual(self.snapshot(), before)
            cache_file = self.etf_cache / f"{ETF}.json"
            self.assertTrue(cache_file.exists())
            opener.open.assert_called_once()

            # 13:00 UTC 主力任务：基准就绪，跨进程直接命中本地缓存不再请求网络
            self.levels[FRI] = saved_level
            day, _ = self.run_nav(FRI)
            self.assertEqual(day, FRI)
            opener.open.assert_called_once()
            self.assertEqual(set(self.snapshot()), {"holdings.json", "nav.csv", "events.jsonl", "weekly.md"})
            self.assertEqual(self.events()[-1]["code"], ETF)
            self.assertEqual(self.events()[-1]["ex_date"], FRI)
            self.assertEqual(self.events()[-1]["net_cash"], 6.0)

    def test_etf_network_exhausted_or_parse_error_preserves_cache_and_four_ledgers(self):
        self.add_dividend(A, WED, "10派5元")
        self.run_nav(WED)
        before_ledgers = self.snapshot()
        self.assertEqual(set(before_ledgers), {"holdings.json", "nav.csv", "events.jsonl", "weekly.md"})

        cache_file = self.etf_cache / f"{ETF}.json"
        old_cache = json.dumps({
            "code": ETF,
            "covered_from": BASE,
            "covered_through": WED,
            "dividends": [{"ex_date": WED, "cash_per_share": "0.01"}],
        }, ensure_ascii=False, indent=2) + "\n"
        cache_file.write_text(old_cache, encoding="utf-8")

        cases = [
            ("network_exhausted", [OSError("timeout"), OSError("timeout"), OSError("timeout")]),
            ("broken_html", [io.BytesIO(b"<html><body>broken</body></html>")]),
            ("broken_gzip", [io.BytesIO(b"\x1f\x8b\x08\x00corrupted")]),
        ]
        for label, side_effect in cases:
            with self.subTest(label=label):
                opener = Mock()
                opener.open.side_effect = side_effect
                with patch.object(paper_nav, "official_etf_dividends", side_effect=_REAL_OFFICIAL_ETF_DIVIDENDS), \
                     patch.object(paper_nav.tencent, "build_opener", return_value=opener), \
                     patch.object(paper_nav.time_mod, "sleep") as sleep_mock:
                    _, err = self.run_nav(FRI, expected=1)
                self.assertIn("模拟盘净值更新失败", err)
                self.assertEqual(self.snapshot(), before_ledgers)
                self.assertEqual(cache_file.read_text(encoding="utf-8"), old_cache)
                if label == "network_exhausted":
                    self.assertEqual(sleep_mock.call_args_list, [call(1), call(2)])
                else:
                    sleep_mock.assert_not_called()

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

    def test_multi_lot_dividend_tax_brackets_bonus_and_clean_decimal(self):
        ex_day = "2028-06-15"
        paper_nav.exchange_cutoff.return_value = ex_day
        # 3 eligible lots covering 0% (>365d), 10% (31..365d), 20% (<=30d), plus 1 ineligible lot bought on ex_day
        multi_state = {
            "as_of": "2028-06-15",
            "cash": 1000.0,
            "etf_code": ETF,
            "etf_name": "中证红利ETF",
            "etf_shares": 300,
            "etf_price": 2.0,
            "etf_cost": 2.0,
            "etf_cost_amount": 600.0,
            "etf_buy_date": BASE,
            "etf_lots": [{"buy_date": BASE, "shares": 300, "cost_amount": 600.0}],
            "holdings": [
                {
                    "code": A,
                    "name": "测试甲股",
                    "shares": 4000,
                    "cost": 10.0,
                    "cost_amount": 40000.0,
                    "buy_date": "2027-01-05",
                    "missed_main_count": 0,
                    "lots": [
                        {"buy_date": "2027-01-05", "shares": 1000, "cost_amount": 10000.0},  # >365d -> 0%
                        {"buy_date": "2028-01-10", "shares": 1000, "cost_amount": 10000.0},  # 157d -> 10%
                        {"buy_date": "2028-06-01", "shares": 1000, "cost_amount": 10000.0},  # 14d -> 20%
                        {"buy_date": ex_day, "shares": 1000, "cost_amount": 10000.0},        # bought on ex_day -> excluded
                    ],
                },
            ],
        }
        self.holdings_path.write_text(json.dumps(multi_state, ensure_ascii=False), encoding="utf-8")
        self.raw[A].append((ex_day, 12, 12))
        self.raw[ETF].append((ex_day, 2.2, 2.2))
        self.adjusted.append((ex_day, 2.2, 2.2))
        self.levels[ex_day] = Decimal("1150")
        self.levels300[ex_day] = Decimal("2150")
        # 10送1转1派2.1元 -> per_share=0.21 (no binary float tail), bonus=0.2
        self.add_dividend(A, ex_day, "10送1转1派2.1元")

        self.run_nav(ex_day)
        raw_events_text = (self.paper / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("0.21000000000000002", raw_events_text)
        events = self.events()
        self.assertEqual(len(events), 1)
        ev = events[0]
        # lot1: 1000*0.21*(1-0)=210.00, lot2: 1000*0.21*0.9=189.00, lot3: 1000*0.21*0.8=168.00 -> sum=567.00
        # weighted tax_rate: (0 + 0.1 + 0.2) / 3 = 0.1
        # bonus: 200 + 200 + 200 = 600 (lot4 excluded)
        self.assertEqual(ev["code"], A)
        self.assertEqual(ev["name"], "测试甲股")
        self.assertEqual(ev["ex_date"], ex_day)
        self.assertEqual(ev["cash_per_share"], 0.21)
        self.assertEqual(ev["tax_rate"], 0.1)
        self.assertEqual(ev["net_cash"], 567.0)
        self.assertEqual(ev["extra_shares"], 600)

        updated = json.loads(self.holdings_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["cash"], 1567.0)
        h = updated["holdings"][0]
        self.assertEqual(h["shares"], 4600)
        self.assertEqual(h["cost_amount"], 40000.0)
        self.assertEqual([lot["shares"] for lot in h["lots"]], [1200, 1200, 1200, 1000])

    def test_production_paper_ledger_identity(self):
        repo_paper = Path(__file__).resolve().parents[1] / "portfolio" / "paper"
        trades = [
            json.loads(line)
            for line in (repo_paper / "trades.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(trades), 19)
        self.assertTrue(all(t["date"] == "2026-12-08" and t["action"] == "buy" for t in trades))
        stock_net = sum((Decimal(str(t["net_amount"])) for t in trades if t["asset_type"] == "stock"), Decimal(0))
        etf_net = sum((Decimal(str(t["net_amount"])) for t in trades if t["asset_type"] == "etf"), Decimal(0))
        self.assertEqual(stock_net, Decimal("885225.42"))
        self.assertEqual(etf_net, Decimal("105470.85"))
        self.assertEqual(stock_net + etf_net, Decimal("990696.27"))
        self.assertEqual(stock_net + etf_net + Decimal("9303.73"), Decimal("1000000.00"))

        holdings = json.loads((repo_paper / "holdings.json").read_text(encoding="utf-8"))
        self.assertEqual(len(holdings["holdings"]), 18)
        stock_cost_amt = sum((Decimal(str(h["cost_amount"])) for h in holdings["holdings"]), Decimal(0))
        self.assertEqual(stock_cost_amt + Decimal(str(holdings["etf_cost_amount"])), Decimal("990696.27"))
        self.assertEqual(holdings["etf_cost"], 1.5672)
        self.assertEqual(holdings["etf_price"], 1.566)
        self.assertEqual(holdings["cash"], 11825.73)

        events_text = (repo_paper / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("0.21000000000000002", events_text)
        events = [json.loads(line) for line in events_text.splitlines() if line.strip()]
        self.assertEqual([(e["code"], e["name"], e["cash_per_share"], e["net_cash"]) for e in events], [
            ("515080", "中证红利ETF", 0.02, 1346.0),
            ("600256", "广汇能源", 0.21, 1176.0),
        ])

    def test_pending_dividends_single_and_multi_lot_etf_filtering_and_idempotency(self):
        # 含中文名称、单批持仓、多批次 lots 差别化持有期税率、零股标的及红利 ETF
        c_code = "600002"
        z_code = "600003"
        self.state["holdings"] = [
            {"code": A, "name": "甲股票", "shares": 100, "cost": 10.01, "buy_date": BASE},
            {
                "code": B,
                "name": "乙股票",
                "shares": 300,
                "cost": 20.01,
                "buy_date": "2025-11-01",
                "lots": [
                    {"shares": 100, "buy_date": "2025-11-01"},  # > 1年 -> 0%
                    {"shares": 100, "buy_date": "2026-10-01"},  # 1月~1年 -> 10%
                    {"shares": 100, "buy_date": "2026-12-10"},  # <= 1月 -> 20%
                ],
            },
            {"code": c_code, "name": "丙股票", "shares": 200, "cost": 15.0, "buy_date": BASE},
            {"code": z_code, "name": "清仓股", "shares": 0, "cost": 10.0, "buy_date": BASE},
        ]
        self.holdings_path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        self.raw[c_code] = list(self.raw[A])
        self.raw[z_code] = list(self.raw[A])
        self.dividends[c_code] = []
        self.dividends[z_code] = []

        # 先初始化到 FRI，再在 cutoff=FRI 下生成未来预告
        self.run_nav(FRI)
        paper_nav.exchange_cutoff.return_value = FRI

        # A: 2026-12-22 10派2.1元送1转2 (验证二进制浮点 0.21 精度修正 & 送转计算)
        self.add_dividend(A, "2026-12-22", "10送1转2派2.1元")
        # A: 董事会预案无 EX_DIVIDEND_DATE -> 自动排除
        self.dividends[A].append({
            "EX_DIVIDEND_DATE": None,
            "ASSIGN_PROGRESS": "董事会预案",
            "IMPL_PLAN_PROFILE": "10派5元",
        })
        # B: 2026-12-18 10派10元 (每批100股: 0%/10%/20% -> 净现金 100 + 90 + 80 = 270.00, 综合税率 0.1)
        self.add_dividend(B, NEXT_FRI, "10派10元")
        # C: 2026-12-18 已入账 events.jsonl -> 自动剔除
        self.add_dividend(c_code, NEXT_FRI, "10派3元")
        (self.paper / "events.jsonl").write_text(
            json.dumps({
                "code": c_code, "ex_date": NEXT_FRI, "booked_on": FRI,
                "cash_per_share": 0.3, "tax_rate": 0.2, "net_cash": 48.0, "extra_shares": 0,
            }) + "\n",
            encoding="utf-8",
        )
        # 零份额标的 -> 自动剔除
        self.add_dividend(z_code, "2026-12-19", "10派5元")
        # ETF: 2026-12-18 免税分红
        self.etf_dividends = [(NEXT_FRI, Decimal("0.015"))]

        day, err = self.run_nav(None)
        self.assertEqual(day, FRI)
        self.assertEqual(err, "")

        pending_path = self.paper / "pending_dividends.json"
        self.assertTrue(pending_path.exists())
        records = json.loads(pending_path.read_text(encoding="utf-8"))
        # 按 (ex_date, code) 升序: (2026-12-18, 000001), (2026-12-18, 515080), (2026-12-22, 600001)
        self.assertEqual(records, [
            {
                "code": B,
                "name": "乙股票",
                "ex_date": NEXT_FRI,
                "cash_per_share": 1.0,
                "tax_rate": 0.1,
                "net_cash": 270.0,
                "extra_shares": 0,
            },
            {
                "code": ETF,
                "name": "红利 ETF",
                "ex_date": NEXT_FRI,
                "cash_per_share": 0.015,
                "tax_rate": 0.0,
                "net_cash": 4.5,
                "extra_shares": 0,
            },
            {
                "code": A,
                "name": "甲股票",
                "ex_date": "2026-12-22",
                "cash_per_share": 0.21,
                "tax_rate": 0.2,
                "net_cash": 16.8,
                "extra_shares": 30,
            },
        ])

        # 内容不变时不重复改写文件
        with patch.object(paper_nav, "atomic_write", wraps=paper_nav.atomic_write) as aw:
            out2, err2 = self.run_nav(None, refresh_pending=True)
        self.assertEqual((out2, err2), ("", ""))
        aw.assert_not_called()

        # 全部入账后回写 []\n
        with (self.paper / "events.jsonl").open("a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps({**rec, "booked_on": rec["ex_date"]}, ensure_ascii=False) + "\n")
        out3, err3 = self.run_nav(None, refresh_pending=True)
        self.assertEqual((out3, err3), ("", ""))
        self.assertEqual(pending_path.read_text(encoding="utf-8"), "[]\n")

    def test_pending_dividends_fault_isolation_preserves_existing_and_does_not_block_nav(self):
        self.state["holdings"][0]["name"] = "甲股票"
        self.state["holdings"][1]["name"] = "乙股票"
        self.holdings_path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        self.run_nav(BASE)
        paper_nav.exchange_cutoff.return_value = WED

        # 先写入既有有效未入账预告（A 在 2026-12-22 除息）
        pending_path = self.paper / "pending_dividends.json"
        existing_a = {
            "code": A,
            "name": "甲股票",
            "ex_date": "2026-12-22",
            "cash_per_share": 0.5,
            "tax_rate": 0.2,
            "net_cash": 40.0,
            "extra_shares": 0,
        }
        pending_path.write_text(paper_nav.dump([existing_a]), encoding="utf-8")

        # B 在未来有无法解析的实施方案文本 + 正常方案；A 刷新预告时抛网络超时
        self.dividends[B] = [
            {
                "EX_DIVIDEND_DATE": "2026-12-23 00:00:00",
                "ASSIGN_PROGRESS": "实施方案",
                "IMPL_PLAN_PROFILE": "特殊非标分红描述",
            },
            {
                "EX_DIVIDEND_DATE": "2026-12-24 00:00:00",
                "ASSIGN_PROGRESS": "实施方案",
                "IMPL_PLAN_PROFILE": "10派4元",
            },
        ]

        # 追赶 WED 时先让 update 正常跑完（此时 A 无分红），进入 refresh_pending_dividends 后模拟 A 接口超时
        a_calls = {"n": 0}
        def flaky_dividends(code):
            if code == A:
                a_calls["n"] += 1
                if a_calls["n"] == 1:
                    return []
                raise TimeoutError("东财接口超时")
            return self.dividends[code]

        # 追赶 WED: update 阶段会填充 dividend_cache，这里验证 --refresh-pending 和 catch_up 均安全隔离
        paper_nav.score.dividend_rows.side_effect = flaky_dividends
        day, err = self.run_nav(None)
        self.assertEqual(day, WED)
        self.assertEqual([r["date"] for r in self.rows()], [BASE, WED])
        self.assertIn("无法解析", err)

        # 独立刷新时 A 接口超时：stdout 为空、stderr 告警、保留既有 A 有效预告，nav.csv 不受影响
        nav_before = self.nav_path.read_bytes()
        pending_path.write_text(paper_nav.dump([existing_a]), encoding="utf-8")
        out_r, err_r = self.run_nav(None, refresh_pending=True)
        self.assertEqual(out_r, "")
        self.assertIn("东财接口超时", err_r)
        self.assertIn("无法解析", err_r)
        self.assertEqual(self.nav_path.read_bytes(), nav_before)
        records = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertEqual([r["code"] for r in records], [A, B])
        self.assertEqual(records[0], existing_a)
        self.assertEqual(records[1]["ex_date"], "2026-12-24")
        self.assertEqual(records[1]["net_cash"], 16.0)

    def test_refresh_pending_cli_does_not_modify_nav_and_handles_zero_etf(self):
        self.state["etf_shares"] = 0
        self.state["holdings"][0]["name"] = "甲股票"
        self.holdings_path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        self.run_nav(WED)
        nav_before = self.nav_path.read_bytes()
        paper_nav.exchange_cutoff.return_value = WED
        self.add_dividend(A, NEXT_FRI, "10派2元")
        self.etf_dividends = [(NEXT_FRI, Decimal("0.05"))]

        out, err = self.run_nav(None, refresh_pending=True)
        self.assertEqual((out, err), ("", ""))
        self.assertEqual(self.nav_path.read_bytes(), nav_before)
        records = json.loads((self.paper / "pending_dividends.json").read_text(encoding="utf-8"))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["code"], A)
        self.assertEqual(records[0]["name"], "甲股票")
        self.assertEqual(records[0]["net_cash"], 16.0)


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

    def test_parse_etf_dividends_inline_html_per_10_and_per_unit(self):
        html = """
        <html><body>
        <table><thead><tr><th>导航</th><th>链接</th></tr></thead>
               <tbody><tr><td>首页</td><td>帮助</td></tr></tbody></table>
        <table class="w782 comm cfxq">
          <thead><tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr></thead>
          <tbody>
            <tr><td>2026年</td><td>2026-12-18</td><td>2026-12-21</td><td>每10份派现金0.2000元</td><td>2026-12-24</td></tr>
            <tr><td>2026年</td><td>2026-09-15</td><td>2026-09-16</td><td>每份派现金0.0125元</td><td>2026-09-21</td></tr>
            <tr><td>2026年</td><td>2026-06-17</td><td>2026-06-18</td><td>每1份派现金0.03元</td><td>2026-06-24</td></tr>
          </tbody>
        </table>
        <table><thead><tr><th>年份</th><th>拆分折算日</th></tr></thead>
               <tbody><tr><td colspan="2">暂无拆分信息!</td></tr></tbody></table>
        </body></html>
        """
        self.assertEqual(
            paper_nav.parse_etf_dividends(html),
            [
                ("2026-06-18", Decimal("0.03")),
                ("2026-09-16", Decimal("0.0125")),
                ("2026-12-21", Decimal("0.02")),
            ],
        )

    def test_parse_etf_dividends_empty_notice_returns_empty_list(self):
        html = """
        <table>
          <thead><tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr></thead>
          <tbody><tr><td colspan="5">暂无分红信息!</td></tr></tbody>
        </table>
        """
        self.assertEqual(paper_nav.parse_etf_dividends(html), [])

    def test_parse_etf_dividends_rejects_broken_table_date_or_amount(self):
        cases = [
            ("missing_table", "<html><body><table><tr><th>其他</th></tr></table></body></html>"),
            ("empty_tbody", "<table><thead><tr><th>除息日</th><th>每份分红</th></tr></thead><tbody></tbody></table>"),
            ("bad_date", "<table><tr><th>除息日</th><th>每份分红</th></tr><tr><td>2026-02-30</td><td>每份派现金0.02元</td></tr></table>"),
            ("bad_amount", "<table><tr><th>除息日</th><th>每10份分红</th></tr><tr><td>2026-12-21</td><td>每10份送1份</td></tr></table>"),
        ]
        for label, html in cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    paper_nav.parse_etf_dividends(html)

    def test_official_etf_dividends_handles_gzip_and_headers(self):
        html = (
            "<table><tr><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>"
            "<tr><td>2026-12-21</td><td>每10份派现金0.2000元</td><td>2026-12-24</td></tr></table>"
        ).encode("utf-8")
        compressed = gzip.compress(html)

        class FakeResponse(io.BytesIO):
            def __init__(self, body, headers):
                super().__init__(body)
                self.headers = headers

        for headers in ({"Content-Encoding": "gzip"}, {}):
            with self.subTest(headers=headers), tempfile.TemporaryDirectory() as tmp:
                opener = Mock()
                opener.open.return_value = FakeResponse(compressed, headers)
                with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", Path(tmp)), \
                     patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                     patch.object(paper_nav.tencent, "build_opener", return_value=opener):
                    rows = paper_nav.official_etf_dividends(ETF)
                self.assertEqual(rows, [("2026-12-21", Decimal("0.02"))])
                request = opener.open.call_args.args[0]
                self.assertEqual(request.full_url, "https://fundf10.eastmoney.com/fhsp_515080.html")
                self.assertEqual(request.get_header("User-agent"), "Mozilla/5.0")
                self.assertEqual(opener.open.call_args.kwargs["timeout"], 8)

    def test_official_etf_dividends_retries_transient_errors_and_writes_cache(self):
        html = (
            "<table><tr><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>"
            "<tr><td>2026-12-21</td><td>每10份派现金0.1250元</td><td>2026-12-24</td></tr></table>"
        ).encode("utf-8")
        http_503 = HTTPError(
            "https://fundf10.eastmoney.com/fhsp_515080.html", 503, "Service Unavailable", {}, None
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            opener = Mock()
            opener.open.side_effect = [
                RemoteDisconnected("peer closed"),
                http_503,
                io.BytesIO(html),
            ]
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener), \
                 patch.object(paper_nav.time_mod, "sleep") as sleep_mock:
                rows = paper_nav.official_etf_dividends(ETF, covered_day="2026-12-24")
            self.assertEqual(rows, [("2026-12-21", Decimal("0.0125"))])
            self.assertEqual(opener.open.call_count, 3)
            self.assertEqual(sleep_mock.call_args_list, [call(1), call(2)])
            cached = json.loads((cache_dir / f"{ETF}.json").read_text(encoding="utf-8"))
            self.assertEqual(cached["code"], ETF)
            self.assertEqual(cached["covered_from"], BASE)
            self.assertEqual(cached["covered_through"], "2026-12-24")
            self.assertEqual(cached["dividends"], [{"ex_date": "2026-12-21", "cash_per_share": "0.0125"}])

            # 覆盖期内再次查询直接命中本地缓存
            opener2 = Mock()
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener2):
                cached_rows = paper_nav.official_etf_dividends(ETF, covered_day="2026-12-22")
            self.assertEqual(cached_rows, [("2026-12-21", Decimal("0.0125"))])
            opener2.open.assert_not_called()

    def test_official_etf_dividends_refuses_stale_cache_and_does_not_overwrite_on_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cache_file = cache_dir / f"{ETF}.json"
            stale_payload = json.dumps({
                "code": ETF,
                "covered_from": BASE,
                "covered_through": "2026-12-21",
                "dividends": [{"ex_date": "2026-12-21", "cash_per_share": "0.02"}],
            }, ensure_ascii=False, indent=2) + "\n"
            cache_file.write_text(stale_payload, encoding="utf-8")

            # 1. 覆盖日期不足且网络耗尽 -> 拒绝过期兜底，抛异常且保留旧缓存
            opener_fail = Mock()
            opener_fail.open.side_effect = OSError("network down")
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener_fail), \
                 patch.object(paper_nav.time_mod, "sleep") as sleep_mock:
                with self.assertRaises(OSError):
                    paper_nav.official_etf_dividends(ETF, covered_day="2026-12-24")
            self.assertEqual(opener_fail.open.call_count, 3)
            self.assertEqual(sleep_mock.call_args_list, [call(1), call(2)])
            self.assertEqual(cache_file.read_text(encoding="utf-8"), stale_payload)

            # 2. HTTP 404 不做无效重试且不覆盖旧缓存
            http_404 = HTTPError(
                "https://fundf10.eastmoney.com/fhsp_515080.html", 404, "Not Found", {}, None
            )
            opener_404 = Mock()
            opener_404.open.side_effect = http_404
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener_404), \
                 patch.object(paper_nav.time_mod, "sleep") as sleep_mock:
                with self.assertRaises(HTTPError):
                    paper_nav.official_etf_dividends(ETF, covered_day="2026-12-24")
            opener_404.open.assert_called_once()
            sleep_mock.assert_not_called()
            self.assertEqual(cache_file.read_text(encoding="utf-8"), stale_payload)

            # 3. HTML 解析失败不重试且不覆盖旧缓存
            opener_bad = Mock()
            opener_bad.open.return_value = io.BytesIO(b"<html><body>no table</body></html>")
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener_bad), \
                 patch.object(paper_nav.time_mod, "sleep") as sleep_mock:
                with self.assertRaises(ValueError):
                    paper_nav.official_etf_dividends(ETF, covered_day="2026-12-24")
            opener_bad.open.assert_called_once()
            sleep_mock.assert_not_called()
            self.assertEqual(cache_file.read_text(encoding="utf-8"), stale_payload)

            # 4. 在线重拉成功 -> 返回新数据并更新缓存覆盖期
            fresh_html = (
                "<table><tr><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>"
                "<tr><td>2026-12-21</td><td>每10份派现金0.2000元</td><td>2026-12-24</td></tr>"
                "<tr><td>2026-12-24</td><td>每10份派现金0.1000元</td><td>2026-12-28</td></tr></table>"
            ).encode("utf-8")
            opener_ok = Mock()
            opener_ok.open.return_value = io.BytesIO(fresh_html)
            with patch.object(paper_nav, "ETF_DIVIDEND_CACHE", cache_dir), \
                 patch.object(paper_nav, "exchange_cutoff", return_value="2026-12-24"), \
                 patch.object(paper_nav.tencent, "build_opener", return_value=opener_ok):
                fresh = paper_nav.official_etf_dividends(ETF, covered_day="2026-12-24")
            self.assertEqual(fresh, [("2026-12-21", Decimal("0.02")), ("2026-12-24", Decimal("0.01"))])
            updated_cache = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(updated_cache["covered_through"], "2026-12-24")
            self.assertEqual(len(updated_cache["dividends"]), 2)


if __name__ == "__main__":
    unittest.main()
