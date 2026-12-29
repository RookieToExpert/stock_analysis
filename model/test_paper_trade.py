import csv
from decimal import Decimal
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import paper_nav
import paper_trade


BASE = paper_nav.BASE
WED = "2026-12-09"
FRI = "2026-12-11"
NEXT_FRI = "2026-12-18"
LATER = "2026-12-25"
ETF = "515080"
A = "600001"
B = "000001"
C = "600002"
D = "600003"


def _load_build_data_module():
    path = Path(__file__).resolve().parents[1] / "site" / "build_data.py"
    spec = importlib.util.spec_from_file_location("site_build_data", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_result_csv(result_dir: Path, rows):
    result_dir.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "层级", "code", "name", "industry", "price", "mv",
        "总分", "质量", "估值", "回报", "安全", "动作",
        "share_growth_5y", "近期状态", "人工警示",
        "cycle_peak", "cycle_peak_reasons", "cycle_peak_missing",
    ]
    with (result_dir / "list.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            base = {k: "" for k in fieldnames}
            base.update(r)
            w.writerow(base)


class PaperTradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.paper = self.tmp / "paper"
        self.paper.mkdir()

        # 初始状态：A 有两批不同买入日期用于测试 FIFO，B 将被清仓，C 将被加仓，ETF 持有 10000 份
        self.init_trades = [
            paper_trade.calc_trade_record(
                trade_date=BASE, code=A, name="甲股", asset_type="stock",
                action="buy", shares=1000, price=10.0, source_result="2026-12-08-v0.3",
            ),
            paper_trade.calc_trade_record(
                trade_date=WED, code=A, name="甲股", asset_type="stock",
                action="buy", shares=1000, price=12.0, source_result="2026-12-09-add",
            ),
            paper_trade.calc_trade_record(
                trade_date=BASE, code=B, name="乙股", asset_type="stock",
                action="buy", shares=1000, price=20.0, source_result="2026-12-08-v0.3",
            ),
            paper_trade.calc_trade_record(
                trade_date=BASE, code=C, name="丙股", asset_type="stock",
                action="buy", shares=500, price=10.0, source_result="2026-12-08-v0.3",
            ),
            paper_trade.calc_trade_record(
                trade_date=BASE, code=ETF, name="中证红利ETF", asset_type="etf",
                action="buy", shares=10000, price=1.5, source_result="2026-12-08-v0.3",
            ),
        ]
        spent = sum((Decimal(str(t["net_amount"])) for t in self.init_trades), Decimal(0))
        init_cash = float(Decimal("100000.00") - spent)
        a_lot1 = self.init_trades[0]["net_amount"]
        a_lot2 = self.init_trades[1]["net_amount"]
        b_lot1 = self.init_trades[2]["net_amount"]
        c_lot1 = self.init_trades[3]["net_amount"]
        etf_lot1 = self.init_trades[4]["net_amount"]

        self.init_state = {
            "as_of": WED,
            "source_result": "2026-12-08-v0.3",
            "cash": init_cash,
            "etf_code": ETF,
            "etf_name": "中证红利ETF",
            "etf_shares": 10000,
            "etf_price": 1.5,
            "etf_cost": paper_trade._unit_cost(etf_lot1, 10000),
            "etf_cost_amount": etf_lot1,
            "etf_buy_date": BASE,
            "etf_lots": [{"buy_date": BASE, "shares": 10000, "cost_amount": etf_lot1}],
            "holdings": [
                {
                    "code": A, "name": "甲股", "shares": 2000,
                    "cost": paper_trade._unit_cost(a_lot1 + a_lot2, 2000),
                    "cost_amount": round(a_lot1 + a_lot2, 2),
                    "buy_date": BASE, "missed_main_count": 1,
                    "lots": [
                        {"buy_date": BASE, "shares": 1000, "cost_amount": a_lot1},
                        {"buy_date": WED, "shares": 1000, "cost_amount": a_lot2},
                    ],
                },
                {
                    "code": B, "name": "乙股", "shares": 1000,
                    "cost": paper_trade._unit_cost(b_lot1, 1000),
                    "cost_amount": b_lot1,
                    "buy_date": BASE, "missed_main_count": 1,
                    "lots": [{"buy_date": BASE, "shares": 1000, "cost_amount": b_lot1}],
                },
                {
                    "code": C, "name": "丙股", "shares": 500,
                    "cost": paper_trade._unit_cost(c_lot1, 500),
                    "cost_amount": c_lot1,
                    "buy_date": BASE, "missed_main_count": 0,
                    "lots": [{"buy_date": BASE, "shares": 500, "cost_amount": c_lot1}],
                },
            ],
        }
        (self.paper / "holdings.json").write_text(
            json.dumps(self.init_state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (self.paper / "trades.jsonl").write_text(
            "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in self.init_trades),
            encoding="utf-8",
        )

    def _run_cli(self, argv, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = paper_trade.main(argv)
        self.assertEqual(rc, expected, err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_full_rebalance_fifo_add_new_etf_missed_count_and_dry_run(self):
        result_dir = self.tmp / "2026-12-18-v0.4"
        _write_result_csv(result_dir, [
            {"层级": "主名单", "code": A, "name": "甲股", "industry": "I1", "price": "13.0", "mv": "30000000000", "总分": "88"},
            # C 触发近期状态 -> 不在默认 eligible_codes 中，missed_main_count 应 +1
            {"层级": "主名单", "code": C, "name": "丙股", "industry": "I2", "price": "11.0", "mv": "30000000000", "总分": "85", "近期状态": "较3年高点回撤35%"},
            {"层级": "主名单", "code": D, "name": "丁股", "industry": "I3", "price": "25.0", "mv": "30000000000", "总分": "86"},
        ])

        orders_path = self.tmp / "orders.json"
        orders_payload = {
            "date": NEXT_FRI,
            "source_result": "2026-12-18-v0.4",
            "result_dir": str(result_dir),
            "trades": [
                # 清仓旧股 B
                {"code": B, "name": "乙股", "action": "sell", "shares": 1000, "price": 21.0},
                # 部分减仓 A 1400 股 -> FIFO 耗尽第 1 批 1000 股 + 扣减第 2 批 400 股，保留 600 股
                {"code": A, "name": "甲股", "action": "sell", "shares": 1400, "price": 13.0},
                # 卖出部分 ETF
                {"code": ETF, "name": "中证红利ETF", "asset_type": "etf", "action": "sell", "shares": 4000, "price": 1.6},
                # 加仓老股 C
                {"code": C, "name": "丙股", "action": "buy", "shares": 500, "price": 11.0},
                # 买入新股 D
                {"code": D, "name": "丁股", "action": "buy", "shares": 1000, "price": 25.0},
                # 买回 ETF 1000 份
                {"code": ETF, "name": "中证红利ETF", "asset_type": "etf", "action": "buy", "shares": 1000, "price": 1.62},
            ],
        }
        orders_path.write_text(json.dumps(orders_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        # 1. --dry-run 不写盘
        before_holdings = (self.paper / "holdings.json").read_bytes()
        before_trades = (self.paper / "trades.jsonl").read_bytes()
        out_dry, _ = self._run_cli(["--orders", str(orders_path), "--paper-dir", str(self.paper), "--dry-run"])
        self.assertIn("[DRY-RUN]", out_dry)
        self.assertEqual((self.paper / "holdings.json").read_bytes(), before_holdings)
        self.assertEqual((self.paper / "trades.jsonl").read_bytes(), before_trades)

        # 2. 正式落账
        self._run_cli(["--orders", str(orders_path), "--paper-dir", str(self.paper)])
        state = json.loads((self.paper / "holdings.json").read_text(encoding="utf-8"))
        trades = paper_nav.read_trades(self.paper / "trades.jsonl")
        self.assertEqual(len(trades), 5 + 6)
        self.assertEqual(state["as_of"], NEXT_FRI)
        self.assertEqual(state["source_result"], "2026-12-18-v0.4")

        by_code = {h["code"]: h for h in state["holdings"]}
        self.assertNotIn(B, by_code)

        # A: 第 1 批耗尽，第 2 批剩 600/1000 成本按比例结转；在主名单 -> missed_main_count 归 0
        a_lot2_orig = Decimal(str(self.init_trades[1]["net_amount"]))
        expected_a_cost = float(paper_nav.money(a_lot2_orig * Decimal(600) / Decimal(1000)))
        self.assertEqual(by_code[A]["shares"], 600)
        self.assertEqual(by_code[A]["buy_date"], WED)
        self.assertEqual(by_code[A]["cost_amount"], expected_a_cost)
        self.assertEqual(by_code[A]["missed_main_count"], 0)
        self.assertEqual(len(by_code[A]["lots"]), 1)

        # C: 原 500 + 新买 500 = 1000，2 批次；触发近期状态不在 eligible_codes -> missed_main_count 0 -> 1
        self.assertEqual(by_code[C]["shares"], 1000)
        self.assertEqual(len(by_code[C]["lots"]), 2)
        self.assertEqual(by_code[C]["buy_date"], BASE)
        self.assertEqual(by_code[C]["missed_main_count"], 1)

        # D: 新股，单批次，missed_main_count == 0
        self.assertEqual(by_code[D]["shares"], 1000)
        self.assertEqual(len(by_code[D]["lots"]), 1)
        self.assertEqual(by_code[D]["buy_date"], NEXT_FRI)
        self.assertEqual(by_code[D]["missed_main_count"], 0)

        # ETF: 10000 - 4000 + 1000 = 7000，2 批次，etf_price 更新为最新成交价 1.62
        self.assertEqual(state["etf_shares"], 7000)
        self.assertEqual(state["etf_price"], 1.62)
        self.assertEqual(len(state["etf_lots"]), 2)

        # 资金恒等校验：初始 100000 - 全部买单 + 全部卖单 == 当前现金
        total_delta = sum(
            (Decimal(str(t["net_amount"])) if t["action"] == "sell" else -Decimal(str(t["net_amount"])))
            for t in trades
        )
        self.assertEqual(Decimal(str(state["cash"])), Decimal("100000.00") + total_delta)

    def test_rejects_negative_cash_oversell_and_out_of_order_date(self):
        before_holdings = (self.paper / "holdings.json").read_bytes()
        before_trades = (self.paper / "trades.jsonl").read_bytes()

        # 1. 负现金拦截
        neg_orders = self.tmp / "neg.json"
        neg_orders.write_text(json.dumps({
            "date": NEXT_FRI,
            "trades": [{"code": D, "name": "丁股", "action": "buy", "shares": 10000, "price": 50.0}],
        }), encoding="utf-8")
        _, err1 = self._run_cli(["--orders", str(neg_orders), "--paper-dir", str(self.paper)], expected=1)
        self.assertIn("现金为负", err1)

        # 2. 超持仓卖出拦截
        oversell_orders = self.tmp / "oversell.json"
        oversell_orders.write_text(json.dumps({
            "date": NEXT_FRI,
            "trades": [{"code": B, "name": "乙股", "action": "sell", "shares": 1500, "price": 20.0}],
        }), encoding="utf-8")
        _, err2 = self._run_cli(["--orders", str(oversell_orders), "--paper-dir", str(self.paper)], expected=1)
        self.assertIn("超过当前持仓", err2)

        # 3. 交易日早于已有最新交易日拦截
        early_orders = self.tmp / "early.json"
        early_orders.write_text(json.dumps({
            "date": BASE,
            "trades": [{"code": B, "name": "乙股", "action": "sell", "shares": 100, "price": 20.0}],
        }), encoding="utf-8")
        _, err3 = self._run_cli(["--orders", str(early_orders), "--paper-dir", str(self.paper)], expected=1)
        self.assertIn("早于已有最新交易日", err3)

        self.assertEqual((self.paper / "holdings.json").read_bytes(), before_holdings)
        self.assertEqual((self.paper / "trades.jsonl").read_bytes(), before_trades)

    def test_from_result_mode_and_etf_fee_cash_protection(self):
        # 构造只留极少现金的场景，触发 rebalance.py 买入 ETF 后再经滑点/佣金保护下调 100 份
        tight_paper = self.tmp / "tight_paper"
        tight_paper.mkdir()
        tight_state = {
            "as_of": BASE,
            "cash": 10000.0,
            "etf_code": ETF,
            "etf_name": "中证红利ETF",
            "etf_shares": 0,
            "etf_price": 1.5,
            "etf_cost": 0.0,
            "etf_cost_amount": 0.0,
            "etf_buy_date": "",
            "etf_lots": [],
            "holdings": [],
        }
        (tight_paper / "holdings.json").write_text(json.dumps(tight_state), encoding="utf-8")
        rdir = self.tmp / "2026-12-18-v0.4"
        _write_result_csv(rdir, [
            {"层级": "主名单", "code": D, "name": "丁股", "industry": "I1", "price": "10.0", "mv": "30000000000", "总分": "90"},
        ])
        exported = self.tmp / "exported_orders.json"
        self._run_cli([
            "--from-result", str(rdir),
            "--date", NEXT_FRI,
            "--paper-dir", str(tight_paper),
            "--etf-price", "1.5",
            "--export-orders", str(exported),
        ])
        self.assertTrue(exported.exists())
        updated = json.loads((tight_paper / "holdings.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(updated["cash"], 0.0)
        self.assertGreater(updated["etf_shares"], 0)
        self.assertEqual(updated["source_result"], "2026-12-18-v0.4")

    def test_cross_rebalance_backfill_valuation_and_cleared_stock_event_name(self):
        # 先在 FRI 记一笔乙股分红并落账净值，再在 NEXT_FRI 清仓乙股、买新股丁股，
        # 随后回填 WED（调仓前）并估值 LATER（调仓后，验证清仓股 B 不再被请求行情），
        # 最后验证 site/build_data.py 无 data/ 依赖仍保留已清仓分红股的中文名。
        etf_cache = self.tmp / "etf_cache"
        raw_bars = {
            A: [(BASE, 10, 10), (WED, 11, 11), (FRI, 12, 12), (NEXT_FRI, 13, 13), (LATER, 14, 14)],
            B: [(BASE, 20, 20), (WED, 20.5, 20.5), (FRI, 21, 21), (NEXT_FRI, 22, 22)],  # LATER 故意缺行情（已清仓）
            C: [(BASE, 10, 10), (WED, 10.5, 10.5), (FRI, 11, 11), (NEXT_FRI, 11.5, 11.5), (LATER, 12, 12)],
            D: [(BASE, 24, 24), (WED, 24, 24), (FRI, 24.5, 24.5), (NEXT_FRI, 25, 25), (LATER, 26, 26)],
            ETF: [(BASE, 1.5, 1.5), (WED, 1.52, 1.52), (FRI, 1.55, 1.55), (NEXT_FRI, 1.6, 1.6), (LATER, 1.65, 1.65)],
        }
        levels = {d: Decimal(v) for d, v in [(BASE, 1000), (WED, 1010), (FRI, 1020), (NEXT_FRI, 1030), (LATER, 1050)]}
        levels300 = {d: Decimal(v) for d, v in [(BASE, 2000), (WED, 2010), (FRI, 2020), (NEXT_FRI, 2030), (LATER, 2050)]}
        dividends = {
            A: [],
            B: [{"EX_DIVIDEND_DATE": FRI + " 00:00:00", "ASSIGN_PROGRESS": "实施方案", "IMPL_PLAN_PROFILE": "10派2.1元"}],
            C: [],
            D: [],
        }
        etf_divs = [(FRI, Decimal("0.02"))]
        requested_codes = []

        def fake_daily(code, *, adjusted=False):
            requested_codes.append((code, adjusted))
            return raw_bars[code]

        def fake_bench(code, days):
            src = levels if code == "H00922" else levels300
            return {d: src[d] for d in days}

        with patch("paper_nav.PAPER", self.paper), \
             patch("paper_nav.ETF_DIVIDEND_CACHE", etf_cache), \
             patch("paper_nav.exchange_cutoff", return_value=LATER), \
             patch("paper_nav.benchmark_levels", side_effect=fake_bench), \
             patch("paper_nav.tencent.daily", side_effect=fake_daily), \
             patch("paper_nav.score.dividend_rows", side_effect=dividends.__getitem__), \
             patch("paper_nav.official_etf_dividends", return_value=etf_divs):

            def run_nav(day):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    rc = paper_nav.main(["--date", day])
                self.assertEqual(rc, 0, err.getvalue())

            # 1. 在 FRI 估值（同时自动初始化 BASE 行并入账 B 与 ETF 分红）
            # 注意：此时 self.init_state 包含 WED 的 A 加仓，所以 BASE 由 reconstruct_state 精确还原
            run_nav(FRI)

            # 2. 在 NEXT_FRI 执行调仓：清仓 B、买入 D
            orders = [
                {"code": B, "name": "乙股", "action": "sell", "shares": 1000, "price": 22.0},
                {"code": D, "name": "丁股", "action": "buy", "shares": 500, "price": 25.0},
            ]
            paper_trade.execute_rebalance(self.paper, orders, trade_date=NEXT_FRI, source_result="2026-12-18-v0.4")

            # 3. 跨调仓日回填历史日期 WED（此时 holdings.json 已无 B、已有 D）
            holdings_before_backfill = (self.paper / "holdings.json").read_bytes()
            run_nav(WED)
            self.assertEqual((self.paper / "holdings.json").read_bytes(), holdings_before_backfill)

            # 验证 WED 估值使用的是 WED 收盘后的真实持仓（A 2000, B 1000, C 500, 无 D, ETF 10000，且不含 FRI 分红）
            with (self.paper / "nav.csv").open(encoding="utf-8") as f:
                nav_rows = {r["date"]: r for r in csv.DictReader(f)}
            # WED stock_value = 2000*11 + 1000*20.5 + 500*10.5 = 22000 + 20500 + 5250 = 47750.00
            self.assertEqual(nav_rows[WED]["stock_value"], "47750.00")
            self.assertEqual(nav_rows[WED]["etf_value"], "15200.00")
            self.assertEqual(nav_rows[WED]["cash"], f"{self.init_state['cash']:.2f}")

            # 4. 调仓后估值 LATER：验证不会请求已清仓股 B 的行情
            requested_codes.clear()
            run_nav(LATER)
            self.assertNotIn(B, [c for c, _ in requested_codes])

        # 5. 验证 site/build_data.py 在无 data/ 目录下仍为已清仓分红股 B 保留中文名，ETF 仍为 "红利 ETF"
        build_data = _load_build_data_module()
        payload = build_data.build_payload(
            self.paper / "holdings.json",
            self.paper / "nav.csv",
            self.paper / "events.jsonl",
        )
        self.assertNotIn(B, {h["code"] for h in payload["holdings"]})
        ev_by_code = {e["code"]: e for e in payload["events"]}
        self.assertEqual(ev_by_code[B]["name"], "乙股")
        self.assertEqual(ev_by_code[B]["cash_per_share"], 0.21)
        self.assertEqual(ev_by_code[ETF]["name"], "红利 ETF")


if __name__ == "__main__":
    unittest.main()
