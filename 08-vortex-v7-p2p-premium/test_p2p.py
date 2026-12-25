import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from p2p_premium_scanner import (  # noqa: E402
    MICRO, QTY_SCALE, evaluate_cycle, net_after_provisions, parse_scaled,
    sweep_buy)


class TestP2P(unittest.TestCase):
    def test_parse_scaled(self):
        self.assertEqual(parse_scaled("5.714", 6), 5_714_000)
        self.assertEqual(parse_scaled("1500.00", 6), 1500 * MICRO)
        self.assertEqual(parse_scaled("0.9712", 4), 9712)

    def test_sweep_buy_exact(self):
        asks = [(5_700_000, 1000 * QTY_SCALE)]
        qty, spent = sweep_buy(asks, 5_700 * MICRO, 0)
        self.assertEqual(qty, 1000 * QTY_SCALE)
        self.assertEqual(spent, 5_700 * MICRO)

    def test_sweep_buy_fee(self):
        asks = [(5_700_000, 1000 * QTY_SCALE)]
        qty, _spent = sweep_buy(asks, 5_700 * MICRO, 100)
        self.assertEqual(qty, 990 * QTY_SCALE)

    def test_evaluate_taker_positive(self):
        spot = {"okx": [(5_700_000, 10_000 * QTY_SCALE)]}
        buy_ads = {"bybit": [{"price_micro": 5_800_000,
                              "min_micro": 100 * MICRO,
                              "max_micro": 100_000 * MICRO,
                              "qty_1e8": 0}]}
        obs = evaluate_cycle(spot, buy_ads, {})
        taker = [o for o in obs if o["model"] == "taker_p2p"
                 and o["budget_micro"] == 5_000 * MICRO]
        self.assertEqual(len(taker), 1)
        # 5.80/5.70 - 1 = 175 bps bruto, menos 10 bps de taxa spot
        self.assertGreater(taker[0]["gross_bps"], 150)
        self.assertLess(taker[0]["gross_bps"], 180)

    def test_ad_limits_filter(self):
        spot = {"okx": [(5_700_000, 10_000 * QTY_SCALE)]}
        buy_ads = {"bybit": [{"price_micro": 5_800_000,
                              "min_micro": 50_000 * MICRO,
                              "max_micro": 60_000 * MICRO,
                              "qty_1e8": 0}]}
        obs = evaluate_cycle(spot, buy_ads, {})
        self.assertEqual(
            [o for o in obs if o["model"] == "taker_p2p"], [])

    def test_net_provisions_and_tax(self):
        # lucro bruto R$ 50 sobre R$ 5.000, provisão 25 bps = R$ 12,50
        net = net_after_provisions(50 * MICRO, 5_000 * MICRO, 25)
        self.assertEqual(net, 37_500_000)
        net_tax = net_after_provisions(50 * MICRO, 5_000 * MICRO, 25, True)
        self.assertEqual(net_tax, 31_875_000)


if __name__ == "__main__":
    unittest.main()
