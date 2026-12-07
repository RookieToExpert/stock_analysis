import unittest

import pit_data as P


def prow(stat, pub, np=100.0, share=10.0, gp=0.4, roe=0.15, rev=500.0):
    return {"statDate": stat, "pubDate": pub, "netProfit": str(np), "totalShare": str(share), "gpMargin": str(gp),
            "roeAvg": str(roe), "MBRevenue": str(rev)}


def company(years=range(2012, 2017), divs=(), daily=None, out=""):
    profit, dupont, cash, bal = [], [], [], []
    for y in years:
        stat, pub = f"{y}-12-31", f"{y + 1}-03-30"
        profit.append(prow(stat, pub, np=100 + y - 2012))
        dupont.append({"statDate": stat, "pubDate": pub, "dupontPnitoni": "0.9"})
        cash.append({"statDate": stat, "pubDate": pub, "CFOToNP": "1.2"})
        bal.append({"statDate": stat, "pubDate": pub, "liabilityToAsset": "0.3"})
    return {"code": "sh.600001", "basic": [{"code_name": "测试", "ipoDate": "2000-01-01", "outDate": out}],
            "fin": {"profit": profit, "dupont": dupont, "cash": cash, "balance": bal},
            "dividend": list(divs), "daily": daily or [{"date": "2017-04-28", "close": "20", "isST": "0"}]}


def div(announce, ex, cash):
    return {"dividPlanAnnounceDate": announce, "dividOperateDate": ex, "dividCashPsBeforeTax": str(cash)}


class AsOf(unittest.TestCase):
    def test_only_published_reports(self):
        x = P.asof(company(), "2016-03-30")
        self.assertEqual([r["year"] for r in x["years"]], ["2014", "2013", "2012"])

    def test_fields_follow_spec(self):
        x = P.asof(company(), "2017-05-02")
        r = x["years"][0]
        self.assertAlmostEqual(r["np"], 104 * 0.9)
        self.assertAlmostEqual(r["ocf"], 104 * 1.2)
        self.assertAlmostEqual(r["gm"], 40)
        self.assertAlmostEqual(r["roe"], 15)
        self.assertAlmostEqual(x["debt_ratio"], 30)
        self.assertEqual(x["mv"], 200)
        self.assertFalse(x["st"])

    def test_duplicate_dividend_rows_counted_once(self):
        d = company(divs=[div("2016-04-10", "2016-06-01", 0.5)])
        once = P.asof(d, "2017-05-02")["years"]
        d["dividend"] = d["dividend"] + [dict(r) for r in d["dividend"]] * 3
        again = P.asof(d, "2017-05-02")["years"]
        self.assertEqual([r["paid"] for r in again], [r["paid"] for r in once])
        self.assertTrue(any(r["paid"] for r in once))

    def test_share_same_pubdate_takes_latest_stat(self):
        profit = {"2021-03-31": {"pubDate": "2022-04-28", "statDate": "2021-03-31", "totalShare": "54"},
                  "2022-03-31": {"pubDate": "2022-04-28", "statDate": "2022-03-31", "totalShare": "72"}}
        self.assertEqual(P.share_before(profit, "2022-05-10"), 72)

    def test_price_strictly_before_day(self):
        d = company(daily=[{"date": "2017-04-28", "close": "20", "isST": "0"}, {"date": "2017-05-02", "close": "99", "isST": "1"}])
        x = P.asof(d, "2017-05-02")
        self.assertEqual(x["price"], 20)
        self.assertFalse(x["st"])

    def test_ttm_from_quarter(self):
        d = company(years=range(2012, 2016))
        d["fin"]["profit"] += [prow("2015-03-31", "2015-04-28", np=30), prow("2016-03-31", "2016-04-28", np=50)]
        d["fin"]["dupont"] += [{"statDate": s, "pubDate": p, "dupontPnitoni": "1"} for s, p in (("2015-03-31", "2015-04-28"), ("2016-03-31", "2016-04-28"))]
        x = P.asof(d, "2016-05-03")
        self.assertEqual(x["latest"], "2016-03-31")
        self.assertAlmostEqual(x["ttm_np"], 50 + 103 * 0.9 - 30)
        self.assertAlmostEqual(x["np_yoy"], (50 / 30 - 1) * 100)

    def test_dividend_fiscal_year_and_share(self):
        d = company(divs=[div("2016-04-10", "2016-06-20", 1.0), div("2016-08-20", "2016-09-20", 0.5)])
        x = P.asof(d, "2016-10-01")
        by = {r["year"]: r for r in x["years"]}
        self.assertEqual((by["2015"]["paid"], by["2015"]["paid_status"]), (10.0, "实施"))
        # 2014 年报分红窗口（到 2015 年底）已过且没有除息：不分配
        self.assertEqual((by["2014"]["paid"], by["2014"]["paid_status"]), (0.0, "不分配"))

    def test_interim_only_latest_year_is_pending(self):
        d = company(divs=[div("2016-08-20", "2016-09-20", 0.5)])
        x = P.asof(d, "2017-05-02")
        self.assertEqual(x["years"][0]["paid_status"], "待实施")
        x = P.asof(d, "2018-01-02")
        self.assertEqual((x["years"][0]["paid"], x["years"][0]["paid_status"]), (5.0, "实施"))

    def test_dividend_not_counted_before_ex_date(self):
        d = company(divs=[div("2017-04-10", "2017-06-20", 1.0)])
        self.assertEqual(P.asof(d, "2017-05-02")["years"][0]["paid_status"], "待实施")

    def test_listed_window(self):
        d = company(out="2016-12-01")
        self.assertTrue(P.asof(d, "2016-05-03")["listed"])
        self.assertFalse(P.asof(d, "2017-05-02")["listed"])

    def test_missing_uses_shifted_dividend_window(self):
        d = company(years=range(2011, 2017), divs=[div(f"{y + 1}-04-10", f"{y + 1}-06-20", 1.0) for y in range(2011, 2016)])
        self.assertEqual(P.missing(P.asof(d, "2017-05-02")), [])
        d = company(years=range(2012, 2017), divs=[div(f"{y + 1}-04-10", f"{y + 1}-06-20", 1.0) for y in range(2012, 2016)])
        self.assertEqual(P.missing(P.asof(d, "2017-05-02")), ["分红连续财年4年"])

    def test_blank_values_are_unknown(self):
        d = company()
        d["fin"]["cash"][-1]["CFOToNP"] = ""
        d["fin"]["cash"][-1]["CFOToOR"] = ""
        self.assertIsNone(P.asof(d, "2017-05-02")["years"][0]["ocf"])

    def test_ocf_falls_back_to_cfo_to_or(self):
        d = company()
        d["fin"]["cash"][-1]["CFOToNP"] = ""
        d["fin"]["cash"][-1]["CFOToOR"] = "0.2"
        row = P.asof(d, "2017-05-02")["years"][0]
        self.assertAlmostEqual(row["ocf"], 0.2 * row["rev"])
        self.assertEqual(row["ocf_basis"], "CFOToOR")


class Classify(unittest.TestCase):
    def test_shifted_window_without_sixth_year_is_short_history(self):
        import pit_check
        d = company(years=range(2012, 2017), divs=[div(f"{y + 1}-04-10", f"{y + 1}-06-20", 1.0) for y in range(2012, 2016)])
        self.assertEqual(pit_check.classify(P.asof(d, "2017-05-02")), "历史不足")
        d = company(years=range(2011, 2017), divs=[div(f"{y + 1}-04-10", f"{y + 1}-06-20", 1.0) for y in range(2011, 2016)])
        self.assertEqual(pit_check.classify(P.asof(d, "2017-05-02")), "完整")


if __name__ == "__main__":
    unittest.main()
