import json
import unittest
from pathlib import Path
from score import BS_FIELDS, SchemaError, balance_metrics, check_schema, evaluate, share_growth_5y
from rules import metrics, missing_fields, score
from test_rules import base


class Balance(unittest.TestCase):
    def statement(self, **extra):
        r = dict.fromkeys(BS_FIELDS)
        r.update(SHORT_LOAN=1, LONG_LOAN=2, BOND_PAYABLE=3, NONCURRENT_LIAB_1YEAR=4)
        return {**r, **extra}

    def test_null_lease(self):
        self.assertEqual(balance_metrics(self.statement(LEASE_LIAB=None))['debt'], 10)

    def test_positive_lease(self):
        self.assertEqual(balance_metrics(self.statement(LEASE_LIAB=6))['debt'], 16)

    def test_perpetual_and_no_double_count(self):
        b = self.statement(LEASE_LIAB=6, PERPETUAL_BOND=7, OTHER_EQUITY_TOOL=100, PERPETUAL_BOND_PAYBALE=3)
        self.assertEqual(balance_metrics(b)['debt'], 23)

    def test_missing_statement_and_schema(self):
        self.assertIsNone(balance_metrics({})['debt'])
        b = self.statement()
        del b['LEASE_LIAB']
        with self.assertRaises(SchemaError):
            balance_metrics(b)

    def test_five_years_needs_exact_endpoints(self):
        rows = [dict(REPORT_DATE='2025-12-31', SHARE_CAPITAL=120),
                dict(REPORT_DATE='2021-12-31', SHARE_CAPITAL=110)]
        self.assertIsNone(share_growth_5y(rows))
        rows.append(dict(REPORT_DATE='2020-12-31', SHARE_CAPITAL=100))
        self.assertAlmostEqual(share_growth_5y(rows), 20)
        rows[-1]['SHARE_CAPITAL'] = None
        self.assertIsNone(share_growth_5y(rows))

    def test_invest_null_remains_zero_semantics(self):
        d = base()
        before = metrics(d)
        for r in d['years']:
            r['invest'] = None
        self.assertEqual(missing_fields(d), [])
        self.assertEqual(metrics(d)['invest_vs_paid'], before['invest_vs_paid'])
        self.assertEqual(score(metrics(d)), score(before))
        d['share_growth_5y'] = 1000
        self.assertEqual(score(metrics(d)), score(before))
        self.assertEqual(evaluate(d)['share_growth_5y'], 1000)

    def test_live_schema_evidence(self):
        path = Path(__file__).resolve().parents[1] / 'results/b5-fields-2026-12-07/schema_samples.json'
        for sample in json.loads(path.read_text())['samples']:
            check_schema(sample['rows'], BS_FIELDS, '资产负债表')
            self.assertIsNotNone(share_growth_5y(sample['rows']))
            self.assertIsNotNone(balance_metrics(sample['rows'][0])['debt'])
