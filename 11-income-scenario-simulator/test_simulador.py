import unittest
from decimal import Decimal

from simulador import D, SCENARIOS, debt_payoff, required_capital, selic_net_annual, simulate


class TestSimulador(unittest.TestCase):
    def test_debt_never_when_payment_below_interest(self):
        self.assertTrue(debt_payoff(D(8000), D("0.12"), D(200))["never"])

    def test_debt_payoff_positive(self):
        result = debt_payoff(D(8000), D("0.12"), D(2000))
        self.assertFalse(result["never"])
        self.assertGreater(result["months"], 0)

    def test_required_capital(self):
        self.assertEqual(required_capital(D(6000), D("0.12")), Decimal("600000.00"))

    def test_selic_net_regressive(self):
        self.assertLess(selic_net_annual(6), selic_net_annual(36))

    def test_all_scenarios_simulate_180_months(self):
        for scenario in SCENARIOS:
            result = simulate(scenario, months=180)
            self.assertIn("180", result["snapshots"])
            self.assertIn("stress_loss_at_12m_income_portfolio_minus25pct_plus_experiment_zero", result)

    def test_no_real_order_code(self):
        source = open("simulador.py", encoding="utf-8").read().lower()
        for forbidden in ["requests.", "urllib", "socket", "api_key", "private_key", "send_order", "place_order"]:
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
