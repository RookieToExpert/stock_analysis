import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'audit'))
from v11_vs_v032_overlap import compare, differences, directional_items, pit_vol, v11_evaluate
from historical_industry import lookup
from rules import score
from test_rules import base


class Overlap(unittest.TestCase):
    def x(self):
        d = base(mv=200e8)
        d.update(debt_ratio=20, st=False)
        for i, r in enumerate(d['years']):
            r['rev'] = 100e8 / (1.1 ** i)
        return d

    def test_v11_full_82_normalizes_to_100_and_omits_safety(self):
        r = v11_evaluate(self.x(), 20)
        self.assertEqual(r['原始分'], 82)
        self.assertEqual(r['总分'], 100)
        self.assertEqual(r['等级'], '合格')
        self.assertTrue(r['蓝筹条件'])
        for k in ('分红覆盖融资', '净现金', '商誉'):
            self.assertEqual(r['items'][k], 0)

    def test_ocf_not_fcf_and_no_cycle_guard(self):
        d = self.x()
        for r in d['years']:
            r.update(capex=24e8, invest=100e8)
        d['years'][0]['np'] = 100e8
        d['ttm_fcf'] = -100e8
        r = v11_evaluate(d, 20)
        self.assertAlmostEqual(r['metrics']['fcf_yield'], 12.5)
        self.assertEqual(r['items']['现金流收益率'], 12)

    def test_unknown_and_veto_are_not_scored_as_zero_data(self):
        d = self.x()
        d['years'][0]['ocf'] = None
        r = v11_evaluate(d, 20)
        self.assertEqual(r['等级'], '数据不足')
        self.assertIn('ocf缺1年', r['缺数据'])
        d['years'][0]['np'] = -1
        self.assertEqual(v11_evaluate(d, 20)['等级'], '出局')

    def test_contributions_sum_to_total_delta(self):
        a = v11_evaluate(self.x(), 20)
        b = dict(metrics={**a['metrics'], 'net_cash': True, 'gw_ratio': 0, 'invest_vs_paid': True})
        b['总分'] = score(b['metrics'])['总分']
        biggest, delta = differences(a, b)
        self.assertTrue(biggest)
        self.assertAlmostEqual(sum(delta.values()), a['总分']-b['总分'])

    def test_entry_driver_uses_direction_not_absolute_size(self):
        delta = {'现金流收益率': 6.6, '净现金': -7}
        self.assertEqual(directional_items(delta, True), '现金流收益率 +6.60')
        self.assertEqual(directional_items(delta, False), '净现金 -7.00')
        self.assertEqual(directional_items({'现金流收益率': 1}, False), '非打分门槛/数据差异')

    def test_intersection_and_jaccard(self):
        c = compare(['a', 'b'], ['b', 'c'])
        self.assertEqual(c['intersection'], 1)
        self.assertAlmostEqual(c['jaccard'], 1/3)
        self.assertEqual(c['a_only'], ['a'])
        self.assertEqual(c['b_only'], ['c'])
        self.assertIsNone(compare([], [])['jaccard'])

    def test_future_bars_and_adjustments_do_not_change_vol(self):
        d = dict(daily=[dict(date=f'{2024+i//12}-{i%12+1:02d}-20', close=str(10+i*i/100), high=str(11+i*i/100))
                            for i in range(24)], adjust=[])
        before = pit_vol(d, '2026-01-01')
        d['daily'].append(dict(date='2026-01-02', close='999', high='999'))
        d['adjust'].append(dict(dividOperateDate='2026-01-02', backAdjustFactor='0.1'))
        self.assertEqual(pit_vol(d, '2026-01-01'), before)
        self.assertIsNone(pit_vol({'daily': d['daily']}, '2026-01-01'))

    def test_industry_availability_and_no_current_fallback(self):
        self.assertIsNone(lookup('600519', '2026-04-03'))
        self.assertEqual(lookup('600519', '2026-09-01')['period'], '2025H2')
        self.assertTrue(lookup('600000', '2026-09-01')['financial'])
        self.assertIsNone(lookup('999999', '2026-09-01'))
