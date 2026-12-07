import csv
import json
import tempfile
import unittest
from pathlib import Path

import rebalance as rb


def _write_list_csv(path: Path, rows):
    fields = [
        "层级", "code", "name", "industry", "price", "mv",
        "总分", "质量", "估值", "回报", "安全", "动作",
        "share_growth_5y", "近期状态", "人工警示",
        "cycle_peak", "cycle_peak_reasons", "cycle_peak_missing",
    ]
    with (path / "list.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            row = {k: "" for k in fields}
            row.update(r)
            w.writerow(row)


def _write_raw_jsonl(path: Path, rows):
    with (path / "raw.jsonl").open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _stock_row(code, name, industry, price, mv=500e8, total=85, recent="", warn="",
               cycle_peak=False, cp_reasons="", tier="主名单"):
    return {
        "层级": tier, "code": code, "name": name, "industry": industry,
        "price": price, "mv": mv, "总分": total, "质量": 25, "估值": 25, "回报": 20, "安全": 15,
        "动作": "事件复核" if recent else ("人工补查" if warn else "人工排雷"),
        "近期状态": recent, "人工警示": warn,
        "cycle_peak": str(cycle_peak), "cycle_peak_reasons": cp_reasons, "cycle_peak_missing": "",
    }


class RebalanceTests(unittest.TestCase):
    def test_empty_holdings_initial_build_and_lot_rounding(self):
        """空持仓首次建仓 + 整手（100股/100份）取整 + 高价股资金不足一手跳过。"""
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "2026-12-01-v0.3.3"
            rdir.mkdir()
            rows = [
                _stock_row("600001", "稳健甲", "电力", 17.30, total=92),
                _stock_row("600002", "稳健乙", "医药", 33.70, total=90, cycle_peak=True, cp_reasons="5年归母净利润最大值/最小值>3"),
                _stock_row("600003", "高价丙", "白酒", 1500.00, total=89),  # 1手 15万 > 5% 预算（5万），应跳过
                _stock_row("600004", "回撤丁", "家电", 20.00, total=95, recent="较3年高点回撤40%"),  # 触发近期状态，默认不自动买
            ]
            _write_list_csv(rdir, rows)

            main_rows, all_by_code, meta = rb.load_result_dir(rdir)
            holdings = {"cash": 0.0, "etf_shares": 0, "etf_price": 1.50, "holdings": []}
            plan = rb.build_rebalance_plan(main_rows, all_by_code, holdings, capital=1_000_000.0)

            # 只买 600001 和 600002；600003 资金不足一手跳过；600004 近期状态排除
            self.assertEqual([b["code"] for b in plan["buys"]], ["600001", "600002"])
            self.assertEqual([s["code"] for s in plan["skipped_too_expensive"]], ["600003"])
            self.assertEqual([x["code"] for x in plan["excluded_recent_main"]], ["600004"])

            # 整手取整检查：50,000 / 17.30 = 2890.17 -> 2800 股；50,000 / 33.70 = 1483.67 -> 1400 股
            buy_map = {b["code"]: b for b in plan["buys"]}
            self.assertEqual(buy_map["600001"]["shares"], 2800)
            self.assertEqual(buy_map["600002"]["shares"], 1400)
            for b in plan["buys"]:
                self.assertEqual(b["shares"] % 100, 0)

            # ETF 按 100 份向下取整，覆盖剩余资金并留约 1% 现金
            self.assertEqual(plan["etf"]["action"], "买入")
            self.assertEqual(plan["etf"]["trade_shares"] % 100, 0)
            self.assertAlmostEqual(plan["post"]["cash_weight"], 0.01, delta=0.005)
            self.assertAlmostEqual(
                plan["post"]["stock_weight"] + plan["post"]["etf_weight"] + plan["post"]["cash_weight"],
                1.0, places=6,
            )

            # 报告渲染检查（包含周期高点警示、近期事件复核、停牌等人工确认清单）
            md = rb.render_markdown(plan, meta, "2026-12-07")
            self.assertIn("稳健甲", md)
            self.assertIn("高价丙", md)
            self.assertIn("执行前人工确认清单", md)
            self.assertIn("周期高点警示复核", md)
            self.assertIn("稳健乙", md)
            self.assertIn("停牌与涨跌停确认", md)

    def test_five_main_list_stocks_etf_fills_remainder(self):
        """主名单只有 5 只时：股票约占 25%，ETF 补足至约 74%，保留 1% 现金。"""
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "2026-12-07-v0.4"
            rdir.mkdir()
            rows = [
                _stock_row(f"60010{i}", f"蓝筹{i}", f"行业{i}", 10.0, total=90 - i)
                for i in range(1, 6)
            ]
            _write_list_csv(rdir, rows)
            main_rows, all_by_code, _ = rb.load_result_dir(rdir)
            holdings = {"cash": 1_000_000.0, "etf_shares": 0, "etf_price": 1.25, "holdings": []}
            plan = rb.build_rebalance_plan(main_rows, all_by_code, holdings)

            self.assertEqual(len(plan["buys"]), 5)
            for b in plan["buys"]:
                self.assertEqual(b["shares"], 5000)  # 50,000 / 10 = 5,000 股
            self.assertAlmostEqual(plan["post"]["stock_weight"], 0.25, places=4)
            # 目标 ETF = 1,000,000 * (1 - 0.25 - 0.01) = 740,000 -> 740,000 / 1.25 = 592,000 份
            self.assertEqual(plan["etf"]["action"], "买入")
            self.assertEqual(plan["etf"]["trade_shares"], 592_000)
            self.assertAlmostEqual(plan["post"]["etf_weight"], 0.74, places=4)
            self.assertAlmostEqual(plan["post"]["cash_weight"], 0.01, places=4)

    def test_partial_holdings_rebalance_sell_trim_keep_and_etf_sell(self):
        """部分持仓调仓：卖出命中否决/连续2期跌出主名单，超10%减仓，首次跌出保留警示，并卖 ETF 买新股。"""
        with tempfile.TemporaryDirectory() as tmp:
            rdir = Path(tmp) / "2026-12-07-v0.4"
            rdir.mkdir()
            # 主名单有 600001(已持正常)、600002(已持超10%上限)、以及 6 只新候选（含行业上限测试）
            list_rows = [
                _stock_row("600001", "正常持有", "电力", 20.0, total=88),
                _stock_row("600002", "大涨超限", "消费", 30.0, total=87),
                _stock_row("600010", "新股A", "电力", 10.0, total=90),
                _stock_row("600011", "新股B", "医药", 25.0, total=89),
                _stock_row("600012", "新股C", "交通", 15.0, total=86),
            ]
            _write_list_csv(rdir, list_rows)
            raw_rows = [
                {"code": "600001", "name": "正常持有", "industry": "电力", "price": 20.0, "mv": 500e8, "总分": 88,
                 "等级": "合格", "排雷": [], "近期状态": [], "人工警示": [], "metrics": {"roe_med": 16.5, "ep": 9.2, "sust_yield": 4.5, "payout": 55.0}},
                {"code": "600002", "name": "大涨超限", "industry": "消费", "price": 30.0, "mv": 600e8, "总分": 87,
                 "等级": "合格", "排雷": [], "近期状态": [], "人工警示": [], "metrics": {}},
                {"code": "600003", "name": "暴雷出局", "industry": "制造", "price": 10.0, "mv": 300e8, "总分": 40,
                 "等级": "出局", "排雷": ["近3年或TTM亏损"], "近期状态": [], "人工警示": [], "metrics": {}},
                {"code": "600004", "name": "连跌出局", "industry": "化工", "price": 10.0, "mv": 300e8, "总分": 68,
                 "等级": "观察", "排雷": [], "近期状态": [], "人工警示": [], "metrics": {}},
                {"code": "600005", "name": "首跌观察", "industry": "材料", "price": 10.0, "mv": 300e8, "总分": 70,
                 "等级": "观察", "排雷": [], "近期状态": [], "人工警示": ["存贷双高"], "metrics": {}},
            ]
            _write_raw_jsonl(rdir, raw_rows)

            holdings_file = Path(tmp) / "holdings.json"
            holdings_file.write_text(json.dumps({
                "cash": 10_000.0,
                "etf_shares": 660_000,  # 660,000 * 1.0 = 660,000 元
                "etf_price": 1.0,
                "holdings": [
                    {"code": "600001", "name": "正常持有", "shares": 2500, "cost": 18.0, "buy_date": "2025-05-06"},  # 50,000 (5%)
                    {"code": "600002", "name": "大涨超限", "shares": 5000, "cost": 20.0, "buy_date": "2025-05-06"},  # 150,000 (15% > 10%)
                    {"code": "600003", "name": "暴雷出局", "shares": 4000, "cost": 12.0, "buy_date": "2025-05-06"},  # 40,000 -> 否决清仓
                    {"code": "600004", "name": "连跌出局", "shares": 4000, "cost": 11.0, "buy_date": "2025-05-06", "missed_main_count": 1},  # 40,000 -> 连续2次跌出清仓
                    {"code": "600005", "name": "首跌观察", "shares": 5000, "cost": 10.0, "buy_date": "2025-05-06", "missed_main_count": 0},  # 50,000 -> 首次跌出保留+提醒
                ],
            }), encoding="utf-8")
            # 总资金 = 50k + 150k + 40k + 40k + 50k + 660k + 10k = 1,000,000

            out_md = Path(tmp) / "rebalance-2026-12-07.md"
            rc = rb.main([str(rdir), "--holdings", str(holdings_file), "--date", "2026-12-07", "--out", str(out_md)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_md.exists())

            main_rows, all_by_code, _ = rb.load_result_dir(rdir)
            plan = rb.build_rebalance_plan(main_rows, all_by_code, rb.load_holdings(holdings_file))

            sell_map = {s["code"]: s for s in plan["sells"]}
            self.assertEqual(set(sell_map), {"600003", "600004", "600002"})
            self.assertEqual(sell_map["600003"]["sell_shares"], 4000)
            self.assertIn("否决项", sell_map["600003"]["reason"])
            self.assertEqual(sell_map["600004"]["sell_shares"], 4000)
            self.assertIn("连续2个评价日", sell_map["600004"]["reason"])
            # 600002 超 10%（150k vs 100k）：减仓 int(50000 / 30 // 100) * 100 = 1600 股
            self.assertTrue(sell_map["600002"]["is_trim"])
            self.assertEqual(sell_map["600002"]["sell_shares"], 1600)

            keep_map = {k["code"]: k for k in plan["keeps"]}
            self.assertEqual(set(keep_map), {"600001", "600002", "600005"})
            self.assertEqual(keep_map["600002"]["shares"], 3400)
            self.assertIn("首次跌出主名单", keep_map["600005"]["note"])

            # 买入 3 只新股
            self.assertEqual([b["code"] for b in plan["buys"]], ["600010", "600011", "600012"])
            # 调仓后股票：600001(50k) + 600002(102k) + 600005(50k) + 3只新股(~149.5k) ≈ 351.5k -> 目标 ETF ≈ 638.5k < 现有 660k -> 卖出 ETF
            self.assertEqual(plan["etf"]["action"], "卖出")
            self.assertEqual(plan["etf"]["trade_shares"] % 100, 0)
            self.assertGreater(plan["etf"]["trade_shares"], 0)
            self.assertAlmostEqual(plan["post"]["cash_weight"], 0.01, delta=0.005)

            md_text = out_md.read_text(encoding="utf-8")
            self.assertIn("暴雷出局", md_text)
            self.assertIn("连跌出局", md_text)
            self.assertIn("首跌观察", md_text)
            self.assertIn("存贷双高", md_text)

    def test_works_on_real_frozen_v032_results_offline(self):
        """验证可离线读取仓库内真实 results/2026-11-05-v0.3.2 与 portfolio/holdings.example.json。"""
        v032_dir = rb.ROOT / "results/2026-11-05-v0.3.2"
        example_holdings = rb.ROOT / "portfolio/holdings.example.json"
        if not (v032_dir.exists() and example_holdings.exists()):
            self.skipTest("缺少本地样例文件")
        with tempfile.TemporaryDirectory() as tmp:
            out_md = Path(tmp) / "rebalance-test.md"
            rc = rb.main([str(v032_dir), "--holdings", str(example_holdings), "--date", "2026-12-07", "--out", str(out_md)])
            self.assertEqual(rc, 0)
            text = out_md.read_text(encoding="utf-8")
            self.assertIn("# v0.4 实盘调仓建议清单（2026-12-07）", text)
            self.assertIn("一、本次要买哪些股票", text)
            self.assertIn("四、红利 ETF 调仓操作", text)
            self.assertIn("六、执行前人工确认清单", text)


if __name__ == "__main__":
    unittest.main()
