import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "audit"))
import backtest_readable as br


class TestBacktestReadable(unittest.TestCase):
    def setUp(self):
        self.industry_map = {
            "sh.600001": ("甲公司", "C36汽车制造业"),
            "sz.000002": ("乙公司", "G54道路运输业"),
            "sz.000022": ("", ""),
        }

    def test_fifo_multiple_buys_and_partial_sells(self):
        """同一只股票多次买入时按 FIFO 拆开配对，成本与卖出金额精确守恒。"""
        orders = [
            {
                "strategy": "A", "eval_day": "2020-05-06", "day": "2020-05-07",
                "code": "sh.600001", "action": "buy", "status": "成交",
                "shares": "1000", "price": "10.00", "cost": "5.00",
                "slippage": "10.00", "cash_change": "-10005.00", "reason": "规则买入", "fail_reason": "",
            },
            {
                "strategy": "A", "eval_day": "2020-09-01", "day": "2020-09-02",
                "code": "sh.600001", "action": "buy", "status": "成交",
                "shares": "1000", "price": "12.00", "cost": "6.00",
                "slippage": "12.00", "cash_change": "-12006.00", "reason": "规则买入", "fail_reason": "",
            },
            # 第一次卖出 1500 股：耗尽第 1 批 1000 股 + 第 2 批 500 股
            {
                "strategy": "A", "eval_day": "2021-05-06", "day": "2021-05-07",
                "code": "sh.600001", "action": "sell", "status": "调仓换出",
                "shares": "1500", "price": "15.00", "cost": "30.00",
                "slippage": "22.50", "cash_change": "22470.00", "reason": "调仓换出", "fail_reason": "",
            },
            # 第二次卖出剩余 500 股
            {
                "strategy": "A", "eval_day": "2021-09-01", "day": "2021-09-02",
                "code": "sh.600001", "action": "sell", "status": "规则卖出",
                "shares": "500", "price": "16.00", "cost": "10.00",
                "slippage": "8.00", "cash_change": "7990.00", "reason": "规则卖出", "fail_reason": "",
            },
        ]
        trades, _ = br.build_trades_for_strategy(orders, [], [], "2021-12-31", self.industry_map)
        self.assertEqual(len(trades), 3)

        # 第一笔：2020-05-07 买 1000 -> 2021-05-07 卖 1000
        t0 = trades[0]
        self.assertEqual(t0.buy_date, "2020-05-07")
        self.assertEqual(t0.sell_date, "2021-05-07")
        self.assertEqual(t0.shares, 1000)
        self.assertAlmostEqual(t0.buy_amount, 10005.00)
        self.assertAlmostEqual(t0.sell_amount, 22470.00 * (1000 / 1500))
        self.assertEqual(t0.hold_days, 365)
        self.assertEqual(t0.sell_reason, "调仓换出")

        # 第二笔：2020-09-02 买 500 -> 2021-05-07 卖 500
        t1 = trades[1]
        self.assertEqual(t1.buy_date, "2020-09-02")
        self.assertEqual(t1.sell_date, "2021-05-07")
        self.assertEqual(t1.shares, 500)
        self.assertAlmostEqual(t1.buy_amount, 6003.00)
        self.assertAlmostEqual(t1.sell_amount, 22470.00 * (500 / 1500))
        self.assertEqual(t1.sell_reason, "调仓换出")

        # 第三笔：2020-09-02 买 500 -> 2021-09-02 卖 500
        t2 = trades[2]
        self.assertEqual(t2.buy_date, "2020-09-02")
        self.assertEqual(t2.sell_date, "2021-09-02")
        self.assertEqual(t2.shares, 500)
        self.assertAlmostEqual(t2.buy_amount, 6003.00)
        self.assertAlmostEqual(t2.sell_amount, 7990.00)
        self.assertEqual(t2.hold_days, 365)
        self.assertEqual(t2.sell_reason, "规则卖出")

        # 总买入与总卖出守恒
        self.assertAlmostEqual(sum(t.buy_amount for t in trades), 22011.00)
        self.assertAlmostEqual(sum(t.sell_amount for t in trades), 30460.00)

    def test_dividend_attribution_multi_lot_and_partial_sell(self):
        """分红归属：多批次按持股期税档加权分摊；部分卖出按股数比例拆解已累计分红。"""
        orders = [
            # 批次1：2019-01-02 买 1000 股（至 2020-06-01 持股 > 365 天，免税 0%）
            {
                "strategy": "A", "eval_day": "2019-01-01", "day": "2019-01-02",
                "code": "sh.600001", "action": "buy", "status": "成交",
                "shares": "1000", "price": "10.00", "cost": "0",
                "slippage": "0", "cash_change": "-10000.00", "reason": "规则买入", "fail_reason": "",
            },
            # 批次2：2020-05-20 买 1000 股（至 2020-06-01 持股 <= 30 天，20% 红利税）
            {
                "strategy": "A", "eval_day": "2020-05-19", "day": "2020-05-20",
                "code": "sh.600001", "action": "buy", "status": "成交",
                "shares": "1000", "price": "10.00", "cost": "0",
                "slippage": "0", "cash_change": "-10000.00", "reason": "规则买入", "fail_reason": "",
            },
            # 部分卖出 400 股（从批次1中扣出 40%）
            {
                "strategy": "A", "eval_day": "2020-09-01", "day": "2020-09-02",
                "code": "sh.600001", "action": "sell", "status": "超上限降仓",
                "shares": "400", "price": "11.00", "cost": "0",
                "slippage": "0", "cash_change": "4400.00", "reason": "超上限降仓", "fail_reason": "",
            },
            # 全部清仓剩余 1600 股（批次1剩 600 + 批次2的 1000）
            {
                "strategy": "A", "eval_day": "2021-09-01", "day": "2021-09-02",
                "code": "sh.600001", "action": "sell", "status": "规则卖出",
                "shares": "1600", "price": "12.00", "cost": "0",
                "slippage": "0", "cash_change": "19200.00", "reason": "规则卖出", "fail_reason": "",
            },
        ]
        dividends = [
            # 2020-06-01 每股分红 1.0 元：批次1得 1000（免税），批次2得 800（税20%），合计 net=1800
            {
                "strategy": "A", "day": "2020-06-01", "code": "sh.600001",
                "shares": "2000", "cash_per_share": "1.0", "gross": "2000.0", "tax": "200.0", "net": "1800.0",
            },
            # 2021-06-01 每股分红 1.0 元：此时批次1剩 600 股(>1年免税)，批次2为 1000 股(>1年免税)，合计 net=1600
            {
                "strategy": "A", "day": "2021-06-01", "code": "sh.600001",
                "shares": "1600", "cash_per_share": "1.0", "gross": "1600.0", "tax": "0.0", "net": "1600.0",
            },
        ]
        trades, _ = br.build_trades_for_strategy(orders, dividends, [], "2021-12-31", self.industry_map)
        self.assertEqual(len(trades), 3)

        # 批次1先卖的400股：带走批次1第一次分红(1000)的40% = 400
        self.assertAlmostEqual(trades[0].div_net, 400.0)
        self.assertEqual(trades[0].sell_reason, "规则卖出（超上限降仓）")
        # 批次1后卖的600股：余下第一次分红 600 + 第二次分红 600 = 1200
        self.assertAlmostEqual(trades[1].div_net, 1200.0)
        # 批次2的1000股：第一次分红 800 + 第二次分红 1000 = 1800
        self.assertAlmostEqual(trades[2].div_net, 1800.0)
        # 分红总额严格守恒
        self.assertAlmostEqual(sum(t.div_net for t in trades), 3400.0)

    def test_still_held_valuation_and_reconciliation(self):
        """期末仍持有标的按末日收盘价估值、标注仍持有，并与 nav.csv 精确对账。"""
        orders = [
            {
                "strategy": "A", "eval_day": "2025-05-06", "day": "2025-05-07",
                "code": "sz.000002", "action": "buy", "status": "成交",
                "shares": "2000", "price": "10.00", "cost": "5.00",
                "slippage": "20.00", "cash_change": "-20005.00", "reason": "规则买入", "fail_reason": "",
            },
        ]
        dividends = [
            {
                "strategy": "A", "day": "2025-07-01", "code": "sz.000002",
                "shares": "2000", "cash_per_share": "0.5", "gross": "1000.0", "tax": "100.0", "net": "900.0",
            }
        ]
        holdings = [
            {
                "strategy": "A", "eval_day": "2026-11-05", "code": "sz.000002",
                "industry_group": "54", "shares": "2000", "close": "12.50",
                "value": "25000.00", "weight": "0.24",
            }
        ]
        # 初始 100000，买花 20005，分红收 900 -> 期末现金 80895，持仓市值 25000 -> 期末净值 105895
        nav_rows = [
            {"day": "2025-05-06", "A_nav": "100000.00", "A_cash": "100000.00", "A_holdings": "0"},
            {"day": "2026-11-05", "A_nav": "105895.00", "A_cash": "80895.00", "A_holdings": "1"},
        ]
        trades, _ = br.build_trades_for_strategy(orders, dividends, holdings, "2026-11-05", self.industry_map)
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertTrue(t.is_open)
        self.assertEqual(t.sell_date, "仍持有（按期末价估值）")
        self.assertEqual(t.sell_reason, "回测结束仍持有")
        self.assertAlmostEqual(t.sell_price, 12.50)
        self.assertAlmostEqual(t.sell_amount, 25000.00)
        self.assertEqual(t.hold_days, 547)
        self.assertAlmostEqual(t.div_net, 900.00)
        # 盈亏 = 25000 - 20005 + 900 = 5895
        self.assertAlmostEqual(t.pnl, 5895.00)
        self.assertAlmostEqual(t.return_pct, 5895.00 / 20005.00 * 100.0)

        recon = br.reconcile_strategy("A", trades, dividends, nav_rows)
        self.assertAlmostEqual(recon["nav_diff"], 0.0)
        self.assertAlmostEqual(recon["cash_diff"], 0.0)
        self.assertAlmostEqual(recon["hold_diff"], 0.0)
        self.assertFalse(recon["exceeds_0_1_pct"])

    def test_split_adjustment_and_delist_unknown_company_empty(self):
        """送转股按持股快照等比调整股数和买入均价；退市清算及缺失公司名/行业留空不写0。"""
        orders = [
            # 股票1：送转 10 送 2（1000 -> 1200）
            {
                "strategy": "E_div50", "eval_day": "2017-05-02", "day": "2017-05-03",
                "code": "sh.600001", "action": "buy", "status": "成交",
                "shares": "1000", "price": "24.00", "cost": "10.00",
                "slippage": "24.00", "cash_change": "-24010.00", "reason": "规则买入", "fail_reason": "",
            },
            {
                "strategy": "E_div50", "eval_day": "2018-05-02", "day": "2018-05-03",
                "code": "sh.600001", "action": "sell", "status": "调仓换出",
                "shares": "1200", "price": "25.00", "cost": "40.00",
                "slippage": "30.00", "cash_change": "29960.00", "reason": "调仓换出", "fail_reason": "",
            },
            # 股票2：未知公司名与行业 + 退市清算
            {
                "strategy": "E_div50", "eval_day": "2018-09-03", "day": "2018-09-04",
                "code": "sz.000022", "action": "buy", "status": "成交",
                "shares": "500", "price": "10.00", "cost": "5.00",
                "slippage": "5.00", "cash_change": "-5005.00", "reason": "规则买入", "fail_reason": "",
            },
            {
                "strategy": "E_div50", "eval_day": "", "day": "2018-12-26",
                "code": "sz.000022", "action": "delist", "status": "退市按最后价卖出",
                "shares": "500", "price": "8.00", "cost": "5.00",
                "slippage": "0.00", "cash_change": "3995.00", "reason": "", "fail_reason": "",
            },
        ]
        holdings = [
            {
                "strategy": "E_div50", "eval_day": "2017-09-01", "code": "sh.600001",
                "industry_group": "36", "shares": "1200", "close": "22.00",
                "value": "26400.00", "weight": "0.25",
            },
        ]
        trades, _ = br.build_trades_for_strategy(orders, [], holdings, "2019-12-31", self.industry_map)
        self.assertEqual(len(trades), 2)

        t_split = trades[0]
        self.assertEqual(t_split.shares, 1200)
        self.assertAlmostEqual(t_split.buy_price, 20.00)
        self.assertAlmostEqual(t_split.buy_amount, 24010.00)
        self.assertAlmostEqual(t_split.pnl, 5950.00)

        t_delist = trades[1]
        self.assertEqual(t_delist.company, "")
        self.assertEqual(t_delist.industry, "")
        self.assertEqual(t_delist.sell_reason, "退市清算")
        self.assertAlmostEqual(t_delist.pnl, -1010.00)
        row = t_delist.to_csv_row()
        self.assertEqual(row["公司"], "")
        self.assertEqual(row["行业"], "")

    def test_generate_all_end_to_end_tempdir(self):
        """端到端生成 CSV / readable/README.md / A_交易记录.md，检查 utf-8-sig 编码与对账。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ind_path = root / "industry.json"
            ind_path.write_text(
                json.dumps(
                    {
                        "sh.600001": {"code_name": "测试股份", "industry": "C36汽车制造业"},
                        "sz.000022": None,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            br.write_csv_rows(
                root / "orders.csv",
                [
                    {
                        "strategy": "A", "eval_day": "2025-05-06", "day": "2025-05-07",
                        "code": "sh.600001", "action": "buy", "status": "成交",
                        "shares": "1000", "price": "10.00", "cost": "5.00",
                        "slippage": "10.00", "cash_change": "-10005.00", "reason": "规则买入", "fail_reason": "",
                    },
                ],
                ["strategy", "eval_day", "day", "code", "action", "status", "shares", "price", "cost", "slippage", "cash_change", "reason", "fail_reason"],
            )
            br.write_csv_rows(
                root / "dividends.csv",
                [
                    {
                        "strategy": "A", "day": "2025-06-01", "code": "sh.600001",
                        "shares": "1000", "cash_per_share": "0.5", "gross": "500.0", "tax": "100.0", "net": "400.0",
                    },
                ],
                ["strategy", "day", "code", "shares", "cash_per_share", "gross", "tax", "net"],
            )
            br.write_csv_rows(
                root / "holdings.csv",
                [
                    {
                        "strategy": "A", "eval_day": "2025-09-01", "code": "sh.600001",
                        "industry_group": "36", "shares": "1000", "close": "11.00",
                        "value": "11000.00", "weight": "0.10",
                    },
                ],
                ["strategy", "eval_day", "code", "industry_group", "shares", "close", "value", "weight"],
            )
            br.write_csv_rows(
                root / "nav.csv",
                [
                    {"day": "2025-05-06", "A_nav": "100000.00", "A_cash": "100000.00", "A_holdings": "0"},
                    {"day": "2025-05-07", "A_nav": "99995.00", "A_cash": "89995.00", "A_holdings": "1"},
                    {"day": "2025-09-01", "A_nav": "101395.00", "A_cash": "90395.00", "A_holdings": "1"},
                ],
                ["day", "A_nav", "A_cash", "A_holdings"],
            )

            res = br.generate_all(root, ind_path, ["A"])
            self.assertAlmostEqual(res["reconciliations"]["A"]["nav_diff"], 0.0)

            trades_csv = root / "readable" / "trades_A.csv"
            self.assertTrue(trades_csv.read_bytes().startswith(b"\xef\xbb\xbf"))
            with trades_csv.open("r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["卖出日期"], "仍持有（按期末价估值）")
            self.assertEqual(rows[0]["卖出原因"], "回测结束仍持有")

            md_text = (root / "A_交易记录.md").read_text(encoding="utf-8")
            self.assertIn("测试股份", md_text)
            self.assertIn("当前持仓", md_text)
            readme_text = (root / "readable" / "README.md").read_text(encoding="utf-8")
            self.assertIn("当前名称", readme_text)
            self.assertIn("FIFO", readme_text)


if __name__ == "__main__":
    unittest.main()
