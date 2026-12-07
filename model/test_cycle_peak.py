import unittest
from rules import cycle_peak, metrics, score, ttm_cash_flow
from score import evaluate
from test_rules import base


class CyclePeak(unittest.TestCase):
    def sample(self, profits, ttm=20e8, fcf=5e8):
        d = base(ttm_np=ttm, ttm_fcf=fcf)
        for row, value in zip(d['years'], profits):
            row['np'] = value * 1e8
        return d

    def test_ratio_trigger_caps_fcf_and_reference(self):
        d = self.sample([10, 20, 20, 20, 40])
        m = metrics(d)
        self.assertTrue(m['cycle_peak'])
        self.assertEqual(len(m['cycle_peak_reasons']), 1)
        self.assertAlmostEqual(m['fcf_yield'], 5 / 300 * 100)
        self.assertAlmostEqual(m['sust_yield'], 5 / 300 * 100)
        self.assertIn('周期高点警示', evaluate(d)['人工警示'])
        d['ttm_np'] = 15e8
        self.assertAlmostEqual(metrics(d)['ep_norm'], 15 / 300 * 100)

    def test_ttm_trigger(self):
        m = metrics(self.sample([20] * 5, ttm=9e8))
        self.assertTrue(m['cycle_peak'])
        self.assertEqual(m['cycle_peak_reasons'], ['TTM 扣非净利润<5 年平均归母净利润×0.5'])

    def test_no_trigger_preserves_scores(self):
        d = base()
        before = score(metrics(d))
        d['ttm_fcf'] = -1e8
        m = metrics(d)
        self.assertFalse(m['cycle_peak'])
        self.assertEqual(m['cycle_peak_reasons'], [])
        self.assertEqual(score(m), before)
        self.assertAlmostEqual(m['fcf_yield'], 20 / 300 * 100)

    def test_negative_and_zero_minimum(self):
        for minimum in (-1, 0):
            m = metrics(self.sample([minimum, 20, 20, 20, 20]))
            self.assertTrue(m['cycle_peak'])
            self.assertIn('5 年最小归母净利润≤0', m['cycle_peak_reasons'])

    def test_missing_ttm_disables_even_ratio_trigger(self):
        m = metrics(self.sample([-1, 20, 20, 20, 40], ttm=None))
        self.assertFalse(m['cycle_peak'])
        self.assertEqual(m['cycle_peak_reasons'], ['TTM 缺失'])

    def test_strict_thresholds(self):
        ys = self.sample([10, 30, 20, 20, 20])['years']
        self.assertEqual(cycle_peak(ys, 10e8), (False, []))

    def test_unknown_ttm_fcf_falls_back_to_5y_avg(self):
        d = self.sample([10, 20, 20, 20, 40], fcf=None)
        m = metrics(d)
        self.assertTrue(m['cycle_peak'])
        self.assertEqual(m['fcf_used'], m['fcf_avg'])
        self.assertIsNotNone(m['fcf_yield'])
        self.assertEqual(m['cycle_peak_missing'], ['TTM FCF 缺失'])

    def test_ttm_alignment(self):
        def row(day, ocf, capex):
            return dict(REPORT_DATE=day, NETCASH_OPERATE=ocf, CONSTRUCT_LONG_ASSET=capex)
        d = dict(source=dict(main=[dict(REPORT_DATE='2026-09-30')], cash_flow=[
            row('2026-09-30', 90, 30), row('2025-12-31', 100, 30), row('2025-09-30', 80, 20)]))
        self.assertEqual(ttm_cash_flow(d), 70)
        del d['source']['cash_flow'][2]
        self.assertIsNone(ttm_cash_flow(d))
        d['source']['main'][0]['REPORT_DATE'] = '2025-12-31'
        self.assertEqual(ttm_cash_flow(d), 70)
        d['source']['cash_flow'][1]['CONSTRUCT_LONG_ASSET'] = None
        self.assertIsNone(ttm_cash_flow(d))
