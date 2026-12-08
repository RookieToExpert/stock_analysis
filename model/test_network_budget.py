import io
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from unittest.mock import patch
from urllib.error import URLError

import score


class DatacenterRequests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.now = 100.0
        self.sleeps = []
        for field, value in {
            "_REQUEST_COUNT": 0, "_LAST_REQUEST": None, "_CONSECUTIVE_FAILURES": 0,
            "_CIRCUIT_TRIPS": 0, "_RESUME_AT": 0,
        }.items():
            stack.enter_context(patch.object(score, field, value))
        stack.enter_context(patch.dict(os.environ, {"SCORE_REQUEST_BUDGET": "0"}))
        stack.enter_context(patch.object(score.time, "monotonic", side_effect=lambda: self.now))
        stack.enter_context(patch.object(score.time, "sleep", side_effect=self.sleep))
        self.jitter = stack.enter_context(patch.object(score.random, "uniform", return_value=0.25))
        self.opener = stack.enter_context(patch.object(score, "OPENER"))
        self.opener.open.side_effect = lambda *_a, **_kw: io.BytesIO(b'{"ok": true}')
        self.url = score.F10

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def test_global_interval_without_budget(self):
        starts = []

        def response(*args, **kwargs):
            starts.append(self.now)
            return io.BytesIO(b"{}")

        self.opener.open.side_effect = response
        score.get(self.url)
        score.get(self.url)
        self.assertGreaterEqual(starts[1] - starts[0], 1.0)
        self.assertEqual(starts[1] - starts[0], 1.25)
        self.jitter.assert_called_once_with(0, 0.5)

    def test_threads_share_lock_through_response_read(self):
        reading, second_running, second_opened = (threading.Event() for _ in range(3))

        def read_first():
            reading.set()
            self.assertTrue(second_running.wait(1))
            self.assertFalse(second_opened.wait(0.05))
            return b"{}"

        first = io.BytesIO()
        first.read = read_first

        def response(*args, **kwargs):
            if reading.is_set():
                second_opened.set()
                return io.BytesIO(b"{}")
            return first

        def get_second():
            second_running.set()
            return score.get(self.url)

        self.opener.open.side_effect = response
        with ThreadPoolExecutor(2) as executor:
            first_call = executor.submit(score.get, self.url)
            self.assertTrue(reading.wait(1))
            second_call = executor.submit(get_second)
            self.assertEqual(first_call.result(timeout=2), {})
            self.assertEqual(second_call.result(timeout=2), {})
        self.assertEqual(self.sleeps, [1.25])

    def test_budget_counts_retries_and_stops_before_open(self):
        self.opener.open.side_effect = URLError("断开")
        with patch.dict(os.environ, {"SCORE_REQUEST_BUDGET": "2"}):
            with self.assertRaises(score.RequestBudgetExceeded):
                score.get(self.url)
            with self.assertRaises(score.RequestBudgetExceeded):
                score.get(self.url)
        self.assertEqual(self.opener.open.call_count, 2)
        self.assertEqual(score._REQUEST_COUNT, 2)

    def test_circuit_waits_5_10_20_minutes_and_stops_at_four(self):
        self.opener.open.side_effect = URLError("断开")
        with patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaisesRegex(score.DatacenterCircuitOpen, "4 次"):
                score.get(self.url, waits=(0,) * 5)
        self.assertEqual(self.sleeps, [1.25, 1.25, 300, 600, 1200])
        self.assertEqual(self.opener.open.call_count, 6)
        with self.assertRaises(score.DatacenterCircuitOpen):
            score.get(self.url)
        self.assertEqual(self.opener.open.call_count, 6)

    def test_success_resets_failure_streak_but_keeps_trip_count(self):
        self.opener.open.side_effect = [
            TimeoutError(), TimeoutError(), io.BytesIO(b"{}"),
            TimeoutError(), TimeoutError(), TimeoutError(), io.BytesIO(b"{}"),
            TimeoutError(), io.BytesIO(b"{}"),
        ]
        with patch("sys.stderr", new_callable=io.StringIO):
            for _ in range(3):
                self.assertEqual(score.get(self.url), {})
        self.assertEqual(score._CONSECUTIVE_FAILURES, 0)
        self.assertEqual(score._CIRCUIT_TRIPS, 1)
        self.assertEqual([delay for delay in self.sleeps if delay >= 300], [300])

    def test_json_error_does_not_trip_network_breaker(self):
        self.opener.open.side_effect = [
            TimeoutError(), TimeoutError(), io.BytesIO(b"bad json"), io.BytesIO(b"{}"),
        ]
        with self.assertRaises(ValueError):
            score.get(self.url)
        self.assertEqual(score.get(self.url), {})
        self.assertEqual(score._CIRCUIT_TRIPS, 0)
