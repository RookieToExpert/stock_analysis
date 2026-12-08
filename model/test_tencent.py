import io
import json
import unittest
from unittest.mock import patch

import tencent


def quote_line(symbol, name, price, cap):
    fields = [""] * 46
    fields[0:4] = ["1", name, symbol[2:], str(price)]
    fields[44:46] = ["12.34", str(cap)]
    return f'v_{symbol}="{"~".join(fields)}";'


class TencentTests(unittest.TestCase):
    def test_batch_decodes_gbk_with_missing_and_suspended_stock(self):
        body = "\r\n".join([
            quote_line("sh600000", "浦发银行", 10.27, "3420.51"),
            'v_sz000002="";',
            quote_line("sz000001", "平安银行", 0, "1020.22"),
            quote_line("sh600900", "长江电力", 30.50, "7462.81"),
        ]).encode("gbk")
        with patch.object(tencent, "_read", return_value=body) as read:
            result = tencent.quotes(["600000", "000001", "000002"])
        read.assert_called_once_with(tencent.QUOTE_URL + "sh600000,sz000001,sz000002")
        self.assertEqual(result, {
            "600000": {"price": 10.27, "name": "浦发银行", "mv": 342_051_000_000},
            "000001": {"price": 0, "name": "平安银行", "mv": 102_022_000_000},
        })

    def test_chunks_at_sixty_symbols(self):
        codes = [f"{600000 + i:06}" for i in range(121)]
        with patch.object(tencent, "_read", return_value=b'v_pv_none_match="1";') as read:
            self.assertEqual(tencent.quotes(codes), {})
        self.assertEqual([len(c.args[0].removeprefix(tencent.QUOTE_URL).split(","))
                          for c in read.call_args_list], [60, 60, 1])

    def test_daily_reads_unadjusted_close_and_high_in_date_order(self):
        body = {"code": 0, "data": {"sh600000": {"day": [
            ["2026-12-08", "10.42", "10.27", "10.50", "10.18", "100"],
            ["2026-12-07", "10.38", "10.42", "10.48", "10.32", "80"],
        ]}}}
        with patch.object(tencent, "_read", return_value=json.dumps(body).encode()) as read:
            self.assertEqual(tencent.daily("600000"),
                             [("2026-12-07", 10.42, 10.48), ("2026-12-08", 10.27, 10.50)])
        read.assert_called_once_with(tencent.DAILY_URL + "sh600000,day,,,800,")

    def test_daily_does_not_use_adjusted_series(self):
        payload = {"code": 0, "data": {"sz002749": {"qfqday": []}}}
        with self.assertRaisesRegex(ValueError, "不复权日线"):
            tencent.parse_daily(payload, "002749")

    def test_daily_and_quote_share_interval(self):
        now = 100.0
        starts = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def response(req, timeout):
            starts.append(now)
            payload = (b'v_pv_none_match="1";' if req.full_url.startswith(tencent.QUOTE_URL)
                       else b'{"code":0,"data":{"sh600000":{"day":[]}}}')
            return io.BytesIO(payload)

        with patch.object(tencent, "_LAST_REQUEST", None), patch.object(tencent, "OPENER") as opener, \
             patch.object(tencent.time, "monotonic", side_effect=lambda: now), \
             patch.object(tencent.time, "sleep", side_effect=sleep):
            opener.open.side_effect = response
            self.assertEqual(tencent.quotes(["600000"]), {})
            self.assertEqual(tencent.daily("600000"), [])
        self.assertAlmostEqual(starts[1] - starts[0], 0.3)
