#!/usr/bin/env python3
"""Testes do Vortex v2. Rodar: python3 -m unittest discover -s tests -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fetch_real_data import price_to_micro, rate_to_e12  # noqa: E402
from funding_backtest import (  # noqa: E402
    MICRO, FundingConfig, breakeven_days_hundredths, fee_micro,
    funding_payment_micro, liquidation_price_micro, qty_e8_for_notional,
    round_trip_friction_bps, run_backtest_symbol, stress_test_shock,
    value_micro,
)
from latency_auction_audit import (  # noqa: E402
    breakeven_gross_units, percentile_us, simulate_cell,
)
from vortex_core import UNIT  # noqa: E402


class TestDataConversion(unittest.TestCase):
    def test_price_and_rate_conversion_exact(self):
        self.assertEqual(price_to_micro("49341.94000000"), 49_341_940_000)
        self.assertEqual(price_to_micro("0.000001"), 1)
        # 1 bp = 0,0001 -> 100_000_000 em rate_e12
        self.assertEqual(rate_to_e12("0.0001"), 100_000_000)
        self.assertEqual(rate_to_e12("-0.00025"), -250_000_000)
        self.assertIsInstance(rate_to_e12("0.0000210254008487"), int)


class TestFundingMath(unittest.TestCase):
    def test_funding_payment_sign_and_magnitude(self):
        # 2 BTC a 50.000 USD = 100.000 USD de notional; funding de 1 bp
        # paga 10 USD ao short.
        qty = qty_e8_for_notional(100_000 * MICRO, 50_000 * MICRO)
        self.assertEqual(qty, 2 * 10**8)
        self.assertEqual(value_micro(qty, 50_000 * MICRO), 100_000 * MICRO)
        self.assertEqual(
            funding_payment_micro(qty, 50_000 * MICRO, 100_000_000),
            10 * MICRO)
        self.assertEqual(
            funding_payment_micro(qty, 50_000 * MICRO, -100_000_000),
            -10 * MICRO)

    def test_round_trip_friction(self):
        config = FundingConfig()
        # spot 10+10, perp 5+5, spread 3*4 = 42 bps
        self.assertEqual(round_trip_friction_bps(config), 42)
        maker = FundingConfig(perp_fee_bps=2)
        self.assertEqual(round_trip_friction_bps(maker), 36)
        self.assertEqual(fee_micro(100_000 * MICRO, 42), 420 * MICRO)

    def test_breakeven_days(self):
        # Funding médio de 1 bp/ciclo = 3 bps/dia; fricção 42 bps -> 14 dias.
        self.assertEqual(
            breakeven_days_hundredths(42, 100_000_000), 1_400)
        # Funding médio de 0,39 bp/ciclo (BTC real) -> ~35,9 dias.
        days = breakeven_days_hundredths(42, 39_010_719)
        self.assertTrue(3_500 < days < 3_700)
        self.assertIsNone(breakeven_days_hundredths(42, 0))
        self.assertIsNone(breakeven_days_hundredths(42, -5))


class TestLiquidation(unittest.TestCase):
    def test_liquidation_price_by_leverage(self):
        entry = 50_000 * MICRO
        # 1x: +99,5%; 2x: +49,5%; 5x: +19,5% (manutenção 0,5%)
        self.assertEqual(liquidation_price_micro(entry, 1, 50),
                         entry * 19_950 // 10_000)
        self.assertEqual(liquidation_price_micro(entry, 2, 50),
                         entry * 14_950 // 10_000)
        self.assertEqual(liquidation_price_micro(entry, 5, 50),
                         entry * 11_950 // 10_000)

    def test_stress_plus35_liquidates_only_5x(self):
        config = FundingConfig()
        results = {lev: stress_test_shock(config, lev)
                   for lev in (1, 2, 5)}
        self.assertFalse(results[1]["liquidated"])
        self.assertFalse(results[2]["liquidated"])
        self.assertTrue(results[5]["liquidated"])
        # Delta-neutral no papel: ganho do spot espelha a perda do short.
        for result in results.values():
            self.assertEqual(
                result["spot_pnl_at_shock_micro"]
                + result["short_pnl_at_shock_micro"], 0)

    def test_liquidation_trigger_in_backtest(self):
        # Série sintética mínima: funding alto entra, preço salta +30%.
        base_ts = 1_700_000_000_000
        hour = 3_600_000
        spot, swap, funding = [], [], []
        prices = [100, 100, 100, 100, 130, 130]
        for i, price in enumerate(prices):
            candle = {"ts_ms": base_ts + i * hour,
                      "open_micro": price * MICRO,
                      "high_micro": price * MICRO,
                      "low_micro": price * MICRO,
                      "close_micro": price * MICRO}
            spot.append(dict(candle))
            swap.append(dict(candle))
        for i in range(4):
            funding.append({"ts_ms": base_ts + i * hour,
                            "rate_e12": 100_000_000})  # 1 bp/ciclo
        series = {"spot_klines_1h": spot, "swap_candles_1h": swap,
                  "funding_history": funding}
        config = FundingConfig()
        result_5x = run_backtest_symbol("TEST", series, 5, config)
        result_1x = run_backtest_symbol("TEST", series, 1, config)
        self.assertEqual(result_5x["liquidations"], 1)
        self.assertEqual(result_1x["liquidations"], 0)


class TestLatencyMatrix(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        samples = [i * 1_000 for i in range(1, 101)]  # 1..100 us em ns
        self.assertEqual(percentile_us(samples, 50), 50)
        self.assertEqual(percentile_us(samples, 95), 95)
        self.assertEqual(percentile_us(samples, 99), 99)

    def test_breakeven_gross(self):
        # Win rate 100%: basta bruto > gas (50 USDC).
        self.assertEqual(breakeven_gross_units(9_500, 10_000), 50 * UNIT)
        # Win rate 0%: nenhum bruto salva.
        self.assertEqual(breakeven_gross_units(1_000, 0), -1)
        # 150ms/85%: bruto mínimo ~218,6 USDC com win rate ~49,71%.
        value = breakeven_gross_units(8_500, 4_971)
        self.assertTrue(218 * UNIT < value < 219 * UNIT)

    def test_matrix_cell_deterministic_and_signs(self):
        gross = [213 * UNIT] * 131  # bruto constante = média do v1
        fast = simulate_cell(gross, 9_500, 5, 6_572, 2_000, seed=42)
        slow = simulate_cell(gross, 9_500, 150, 6_572, 2_000, seed=42)
        slow_again = simulate_cell(gross, 9_500, 150, 6_572, 2_000,
                                   seed=42)
        self.assertEqual(slow, slow_again)  # determinístico
        self.assertEqual(fast["win_rate_bps"], 10_000)
        self.assertTrue(fast["profitable"])
        # A 150 ms metade das janelas (150 ms) já fechou: win ~50%.
        self.assertTrue(4_500 < slow["win_rate_bps"] < 5_500)
        # Tip de 95% a 150 ms: prejuízo por gas de tentativas atrasadas.
        self.assertFalse(slow["profitable"])
        # Tip de 10% a 150 ms continua lucrativo.
        slow_low_tip = simulate_cell(gross, 1_000, 150, 6_572, 2_000,
                                     seed=42)
        self.assertTrue(slow_low_tip["profitable"])


if __name__ == "__main__":
    unittest.main()
