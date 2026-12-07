import os, unittest
from unittest.mock import patch
import score as scoring


class RequestBudget(unittest.TestCase):
    def test_global_interval_and_retry_inclusive_cap(self):
        with patch.dict(os.environ, {'SCORE_REQUEST_BUDGET': '200'}), patch.object(scoring, '_REQUEST_COUNT', 199), patch.object(scoring, '_LAST_REQUEST', 100), \
             patch.object(scoring.time, 'monotonic', return_value=100.1), patch.object(scoring.time, 'sleep') as sleep:
            scoring.request_slot()
            self.assertAlmostEqual(sleep.call_args.args[0], .4)
            self.assertEqual(scoring._REQUEST_COUNT, 200)
            with self.assertRaises(scoring.RequestBudgetExceeded):
                scoring.request_slot()
            self.assertEqual(scoring._REQUEST_COUNT, 200)


class NoBudgetByDefault(unittest.TestCase):
    def test_unlimited_without_env(self):
        with patch.dict(os.environ, {}, clear=False), patch.object(scoring, '_REQUEST_COUNT', 10**6), patch.object(scoring.time, 'sleep') as sleep:
            os.environ.pop('SCORE_REQUEST_BUDGET', None)
            scoring.request_slot()
            sleep.assert_not_called()
