import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import call, patch
from urllib.parse import parse_qs, urlsplit

import score
import screen


class UniverseFetchTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        self.out = Path(tmp)
        self.pages = self.out / "universe_pages.jsonl"
        self.cache = self.out / "universe_list.json"
        stack.enter_context(patch.object(screen, "OUT", self.out))
        self.get = stack.enter_context(patch.object(screen, "get"))
        self.sleep = stack.enter_context(patch.object(screen.time, "sleep"))
        self.jitter = stack.enter_context(patch.object(screen.random, "uniform", return_value=0.25))
        self.records = [
            {"page": 1, "total": 3, "diff": [{"f12": "600001", "f14": "旧名称"}]},
            {"page": 2, "total": 3, "diff": [{"f12": "600002"}]},
            {"page": 3, "total": 3, "diff": [{"f12": "600001", "f14": "新名称"}]},
        ]

    def assert_requested_pages(self, expected):
        requests = self.get.call_args_list
        self.assertEqual(
            [int(parse_qs(urlsplit(c.args[0]).query)["pn"][0]) for c in requests],
            expected,
        )
        self.assertTrue(all(c.kwargs == {"waits": ()} for c in requests))

    def assert_complete(self, result):
        expected = [self.records[2]["diff"][0], self.records[1]["diff"][0]]
        self.assertEqual(result, (expected, 3))
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8")), expected)
        self.assertEqual(
            [json.loads(line) for line in self.pages.read_bytes().splitlines()],
            self.records,
        )

    def test_fetches_three_pages_and_writes_cache(self):
        self.assertFalse(self.pages.exists())
        self.get.side_effect = [{"data": record} for record in self.records]
        self.assert_complete(screen.universe())
        self.assert_requested_pages([1, 2, 3])
        self.assertEqual(self.sleep.call_args_list, [call(1.75), call(1.75)])
        self.assertEqual(self.jitter.call_args_list, [call(0, 0.5), call(0, 0.5)])

    def test_resumes_after_two_saved_pages(self):
        self.pages.write_text(
            "".join(json.dumps(record) + "\n" for record in self.records[:2]), encoding="utf-8",
        )
        self.get.return_value = {"data": self.records[2]}
        self.assert_complete(screen.universe())
        self.assert_requested_pages([3])
        self.sleep.assert_not_called()

    def test_retries_only_failed_page(self):
        self.get.side_effect = [
            {"data": self.records[0]}, ConnectionError(), TimeoutError(),
            {"data": self.records[1]}, {"data": self.records[2]},
        ]
        self.assert_complete(screen.universe(page_sleep=2.0))
        self.assert_requested_pages([1, 2, 2, 2, 3])
        self.assertEqual(self.sleep.call_args_list, [call(2.25), call(5), call(15), call(2.25)])

    def test_exhausted_retries_preserve_progress_without_writing_cache(self):
        self.get.side_effect = [{"data": self.records[0]}] + [ConnectionError("断开")] * 5
        with patch("builtins.print") as report, self.assertRaisesRegex(ConnectionError, "断开"):
            screen.universe()
        self.assert_requested_pages([1, 2, 2, 2, 2, 2])
        self.assertEqual(self.sleep.call_args_list, [call(1.75), call(5), call(15), call(45), call(120)])
        self.assertFalse(self.cache.exists())
        self.assertEqual(json.loads(self.pages.read_bytes()), self.records[0])
        report.assert_called_once()
        self.assertIn("第 1 页", report.call_args.args[0])
        self.assertIn("续跑", report.call_args.args[0])
        self.assertIn("STOCK_PROXY", report.call_args.args[0])

    def test_resumes_after_incomplete_checkpoint_line(self):
        self.pages.write_bytes(
            (json.dumps(self.records[0]) + "\n").encode("utf-8") + b'{"page":2,"total":',
        )
        self.get.side_effect = [{"data": record} for record in self.records[1:]]
        self.assert_complete(screen.universe())
        self.assert_requested_pages([2, 3])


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
