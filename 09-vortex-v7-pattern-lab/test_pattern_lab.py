import os
import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pattern_lab as pl


def mk_dates(n, start=date(2022, 12, 25)):
    return [start + timedelta(days=i) for i in range(n)]


class TestMath(unittest.TestCase):
    def test_returns_bps_exact(self):
        closes = [Decimal("100"), Decimal("101"), Decimal("99.99")]
        self.assertEqual(pl.daily_returns_bps(closes), [100, -100])

    def test_evaluate_costs_and_reconciliation(self):
        dates = mk_dates(5)
        rets = [100, -50, 200, 10]
        pos = [True, True, False, True, False]
        r = pl.evaluate(pos, rets, dates, dates[0], dates[-1])
        # bruto: 100-50+10=60; mudancas: entra, sai, entra = 3*15=45
        self.assertEqual(r["gross_bps"], 60)
        self.assertEqual(r["costs_bps"], 45)
        self.assertEqual(r["net_bps"], r["gross_bps"] - r["costs_bps"])
        self.assertEqual(r["trades"], 2)

    def test_always_flat_is_zero(self):
        dates = mk_dates(10)
        r = pl.evaluate([False] * 10, [500] * 9, dates, dates[0], dates[-1])
        self.assertEqual((r["gross_bps"], r["costs_bps"], r["net_bps"]), (0, 0, 0))


class TestNoLookahead(unittest.TestCase):
    def test_momentum_ignores_future(self):
        closes = [Decimal(100 + i) for i in range(50)]
        pos1 = pl.pos_momentum(closes, 30)
        closes2 = closes[:40] + [Decimal(1)] * 10  # futuro destruido
        pos2 = pl.pos_momentum(closes2, 30)
        self.assertEqual(pos1[:40], pos2[:40])

    def test_breakout_ignores_future(self):
        closes = [Decimal(100)] * 40 + [Decimal(200)] + [Decimal(100)] * 9
        pos1 = pl.pos_breakout(closes, 30, 10)
        closes2 = closes[:41] + [Decimal(99999)] * 9
        pos2 = pl.pos_breakout(closes2, 30, 10)
        self.assertEqual(pos1[:41], pos2[:41])
        self.assertTrue(pos1[40])  # rompimento no dia 40 -> long a partir dele

    def test_reversal_trigger_next_day(self):
        rets = [0, -600, 100, 100, 100, 100]  # queda realizada no fechamento t=2
        pos = pl.pos_reversal(rets, 500, 3)
        self.assertFalse(pos[1])
        self.assertTrue(pos[2] and pos[3] and pos[4])
        self.assertFalse(pos[5])


class TestSplit(unittest.TestCase):
    def test_discovery_ignores_vault_days(self):
        dates = mk_dates(20, date(2022, 12, 20))  # cruza 2023-01-01
        rets = [100] * 19
        pos = [True] * 20
        disc = pl.evaluate(pos, rets, dates, dates[0], pl.DISCOVERY_END)
        vault = pl.evaluate(pos, rets, dates, pl.VAULT_START, dates[-1])
        disc_days = sum(1 for d in dates[:-1] if d <= pl.DISCOVERY_END)
        vault_days = sum(1 for d in dates[:-1] if d >= pl.VAULT_START)
        self.assertEqual(disc["long_days"], disc_days)
        self.assertEqual(vault["long_days"], vault_days)
        self.assertEqual(disc_days + vault_days, 19)


class TestNoiseControl(unittest.TestCase):
    def test_deterministic_and_calibrated(self):
        a = pl.noise_control(500, seed=42)
        b = pl.noise_control(500, seed=42)
        self.assertEqual(a, b)
        self.assertEqual(a["rules_tested"], 500)


if __name__ == "__main__":
    unittest.main()
