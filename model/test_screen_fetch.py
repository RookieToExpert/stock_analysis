import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import call, patch

import score
import screen
import tencent
from test_tencent import quote_line


class UniverseFetchTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.out = Path(tmp) / "out"
        self.out.mkdir()
        self.pit = Path(tmp) / "pit"
        self.pit.mkdir()
        self.pages = self.out / "universe_tencent_pages.jsonl"
        self.cache = self.out / "universe_list.json"
        stack.enter_context(patch.object(screen, "OUT", self.out))
        stack.enter_context(patch.object(screen, "PIT", self.pit))
        stack.enter_context(patch.object(tencent, "QUOTE_BATCH_SIZE", 2))
        self.read = stack.enter_context(patch.object(tencent, "_read", side_effect=AssertionError("未预设腾讯响应")))
        self.datacenter = stack.enter_context(patch.object(score.OPENER, "open", side_effect=AssertionError("股票列表不应请求东财")))
        self.sleep = stack.enter_context(patch.object(screen.time, "sleep"))
        self.entries = {
            "sh.600001": ("公司甲", "C26化学原料及化学制品制造业", 20, 400),
            "sz.000002": ("*ST公司", "K70房地产业", 10, 220),
            "sh.600003": ("银行股", "J66货币金融服务", 8, 400),
            "sz.001004": ("券商股", "J67资本市场服务", 10, 400),
            "sh.601005": ("保险股", "J68保险业", 12, 400),
            "sz.002006": ("其他金融股", "J69其他金融业", 15, 400),
            "sh.688007": ("科创股", "C39计算机、通信和其他电子设备制造业", 17, 500),
            "sz.300008": ("创业板股", "I65软件和信息技术服务业", 11, 400),
            "bj.920001": ("北交所", "C34通用设备制造业", 21, 400),
            "sh.900001": ("沪B股", "C34通用设备制造业", 21, 400),
            "sz.200001": ("深B股", "C34通用设备制造业", 21, 400),
            "sh.603009": ("停牌股", "C36汽车制造业", 0, 400),
            "sz.301010": ("缺失报价", "C36汽车制造业", None, None),
        }
        (self.pit / "industry.json").write_text(json.dumps({
            key: {"code_name": name, "industry": industry} for key, (name, industry, _, _) in self.entries.items()
        }), encoding="utf-8")
        self.symbols = []
        for key in self.entries:
            (self.pit / f"{key}.json").write_text(json.dumps({"basic": [{"ipoDate": "2010-01-02"}]}))
            if key.startswith(("bj.", "sh.900", "sz.200")):
                continue
            self.symbols.append(key.replace(".", ""))
        self.batches = [self.symbols[i:i + 2] for i in range(0, len(self.symbols), 2)]
        self.read.side_effect = self.response

    def response(self, url):
        self.assertNotIn("push2", url)
        self.assertTrue(url.startswith(tencent.QUOTE_URL))
        lines = []
        for symbol in url.removeprefix(tencent.QUOTE_URL).split(","):
            name, _, price, mv = self.entries[f"{symbol[:2]}.{symbol[2:]}"]
            lines.append(quote_line(symbol, name, price, mv) if price is not None else f'v_{symbol}="";')
        return "\n".join(lines).encode("gbk")

    def assert_requested_batches(self, batches):
        self.assertEqual(self.read.call_args_list, [call(tencent.QUOTE_URL + ",".join(b)) for b in batches])
        self.datacenter.assert_not_called()

    def test_universe_and_prefilter(self):
        items, total = screen.universe()
        self.assertEqual(total, 10)
        self.assertEqual(items, json.loads(self.cache.read_text(encoding="utf-8")))
        self.assertEqual(items[0], {"f12": "600001", "f14": "公司甲", "f2": 20,
                                    "f20": 40_000_000_000, "f100": "C26化学原料及化学制品制造业",
                                    "f26": 20100102})
        self.assertEqual(items[2]["f100"], "J66货币金融服务")
        kept, dropped, cut = screen.prefilter(items)
        self.assertEqual([item["f12"] for item in kept], ["600001", "688007", "300008"])
        self.assertEqual(dropped, {"无有效报价": 2, "ST/退市": 1, "金融股": 4,
                                   "上市不满5年": 0, "市值最小30%": 0})
        self.assertEqual(cut, 40_000_000_000)
        self.assert_requested_batches(self.batches)

    def test_delisted_stock_with_stale_tencent_price_is_dropped(self):
        # 腾讯对退市股（如小天鹅A 000418）仍返回停牌前价格；以 pit basic.outDate 为准剔除
        (self.pit / "sh.600001.json").write_text(json.dumps(
            {"basic": [{"ipoDate": "2010-01-02", "outDate": "2019-06-21", "status": "0"}]}))
        items, _ = screen.universe()
        item = next(x for x in items if x["f12"] == "600001")
        self.assertIsNone(item["f2"])
        kept, dropped, _ = screen.prefilter(items)
        self.assertNotIn("600001", [x["f12"] for x in kept])
        self.assertEqual(dropped["无有效报价"], 3)

    def test_resumes_tencent_batches_after_error_and_partial_line(self):
        def fail_after_first(url):
            if url.endswith(",".join(self.batches[0])):
                return self.response(url)
            raise ConnectionError("断开")

        self.read.side_effect = fail_after_first
        with self.assertRaisesRegex(ConnectionError, "断开"):
            screen.universe()
        self.assert_requested_batches([self.batches[0]] + [self.batches[1]] * 5)
        self.assertEqual(self.sleep.call_args_list, [call(5), call(15), call(45), call(120)])
        self.assertFalse(self.cache.exists())
        with self.pages.open("ab") as f:
            f.write(b'[{"f12":')
        self.read.reset_mock()
        self.read.side_effect = self.response
        items, total = screen.universe()
        self.assertEqual(total, 10)
        self.assertEqual([item for batch in self.pages.read_bytes().splitlines() for item in json.loads(batch)], items)
        self.assert_requested_batches(self.batches[1:])

    def test_legacy_quote_cache_is_refreshed_and_tencent_batches_are_reused(self):
        old = self.out / "universe_pages.jsonl"
        old.write_text('{"page":1,"total":1,"diff":[{"f12":"600001","f14":"旧报价"}]}\n')
        self.cache.write_text('[{"f12":"600001","f14":"旧报价"}]')
        expected = screen.universe()
        self.assertEqual(expected[0][0]["f14"], "公司甲")
        self.assert_requested_batches(self.batches)
        self.read.reset_mock()
        self.assertEqual(screen.universe(), expected)
        self.read.assert_not_called()
        self.assertTrue(old.exists())

    def test_no_valid_quotes(self):
        self.assertEqual(screen.prefilter([{"f2": 0, "f20": 100_000_000_000}]),
                         ([], {"无有效报价": 1, "ST/退市": 0, "金融股": 0,
                               "上市不满5年": 0, "市值最小30%": 0}, None))

    def test_screen_stops_on_circuit_and_skips_already_scored_stock(self):
        items = [{"f12": c, "f14": "公司", "f2": 20, "f20": 40_000_000_000,
                  "f100": "C26化学原料及化学制品制造业", "f26": 20100102}
                 for c in ("600001", "600002")]
        raw = self.out / "raw.jsonl"
        raw.write_text('{"code":"600001"}\n{"code":')
        with patch.object(screen, "universe", return_value=(items, 2)), \
             patch.object(screen, "fetch", side_effect=score.DatacenterCircuitOpen("熔断")) as fetch, \
             patch("builtins.print"), patch.object(screen.sys, "argv", ["screen.py"]):
            with self.assertRaises(score.DatacenterCircuitOpen):
                screen.main()
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], "600002")
        self.assertEqual(raw.read_text(), '{"code":"600001"}\n')
        self.sleep.assert_not_called()


class StockProxyTests(unittest.TestCase):
    def test_proxy_handler_uses_only_stock_proxy(self):
        proxy = "http://127.0.0.1:7890"
        ambient = {
            "http_proxy": "http://127.0.0.1:8111",
            "https_proxy": "http://127.0.0.1:8222",
            "ALL_PROXY": "http://127.0.0.1:8333",
        }
        for env, expected in ((ambient, {}), ({**ambient, "STOCK_PROXY": proxy}, {"http": proxy, "https": proxy})):
            with self.subTest(expected=expected), patch.dict(os.environ, env, clear=True):
                with patch.object(score.urllib.request, "build_opener", wraps=score.urllib.request.build_opener) as build:
                    score.build_opener()
                handler, = build.call_args.args
                self.assertIsInstance(handler, score.urllib.request.ProxyHandler)
                self.assertEqual(handler.proxies, expected)
