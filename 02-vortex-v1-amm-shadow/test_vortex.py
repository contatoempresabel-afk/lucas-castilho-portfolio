#!/usr/bin/env python3
"""Suíte unittest do PROJECT VORTEX. Rodar: python3 -m unittest discover -s tests -v"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from vortex_core import (  # noqa: E402
    UNIT, InsufficientLiquidity, InvalidSwap, Pool, Reverted, VortexConfig,
    VortexEngine, amount_out_min_from_quote, default_pools, detect_sandwich,
    enumerate_routes, execute_route_atomic, execute_swap_protected,
    find_optimal_amount, generate_events, get_amount_in, get_amount_out,
    profit_breakdown, replay_events, route_fingerprint, scan_opportunities,
    simulate_route,
)


def skewed_pools():
    """Duas pools USDC/TOKEN_X com preços diferentes (arb 2-hop óbvia)."""
    return {
        "A": Pool("A", "DEX_A", "USDC", "TOKEN_X",
                  1_000_000, 1_000_000, 30),          # preço 1,00
        "B": Pool("B", "DEX_B", "USDC", "TOKEN_X",
                  1_200_000, 1_000_000, 30),          # preço 1,20
    }


class TestAMMExact(unittest.TestCase):
    def test_get_amount_out_matches_uniswap_v2_formula(self):
        amount_in, reserve_in, reserve_out, fee = 10_000, 1_000_000, 2_000_000, 30
        expected = (amount_in * (10_000 - fee) * reserve_out) // \
            (reserve_in * 10_000 + amount_in * (10_000 - fee))
        self.assertEqual(
            get_amount_out(amount_in, reserve_in, reserve_out, fee), expected)
        self.assertIsInstance(expected, int)

    def test_get_amount_in_is_minimal_ceil(self):
        reserve_in, reserve_out, fee = 1_000_000, 2_000_000, 30
        wanted_out = 5_000
        amount_in = get_amount_in(wanted_out, reserve_in, reserve_out, fee)
        self.assertGreaterEqual(
            get_amount_out(amount_in, reserve_in, reserve_out, fee),
            wanted_out)
        # Um a menos não basta (minimalidade do ceil).
        self.assertLess(
            get_amount_out(amount_in - 1, reserve_in, reserve_out, fee),
            wanted_out)

    def test_k_invariant_after_many_swaps(self):
        pool = Pool("P", "DEX_A", "USDC", "WETH",
                    3_000_000 * UNIT, 1_000 * UNIT, 30)
        for i in range(200):
            k_before = pool.k
            if i % 2 == 0:
                pool.apply_swap("USDC", 1_000 * UNIT)
            else:
                pool.apply_swap("WETH", UNIT // 2)
            self.assertGreaterEqual(pool.k, k_before)
            self.assertGreater(pool.reserve0, 0)
            self.assertGreater(pool.reserve1, 0)

    def test_zero_and_empty_pool_rejected(self):
        with self.assertRaises(InvalidSwap):
            get_amount_out(0, 1_000, 1_000, 30)
        with self.assertRaises(InsufficientLiquidity):
            get_amount_out(100, 0, 1_000, 30)
        with self.assertRaises(InsufficientLiquidity):
            get_amount_in(1_000, 1_000, 1_000, 30)  # drenaria a pool
        with self.assertRaises(InvalidSwap):
            get_amount_out(100.0, 1_000, 1_000, 30)  # float proibido

    def test_fee_reduces_output(self):
        no_fee = get_amount_out(10_000, 1_000_000, 1_000_000, 0)
        with_fee = get_amount_out(10_000, 1_000_000, 1_000_000, 30)
        self.assertLess(with_fee, no_fee)


class TestOptimalAmount(unittest.TestCase):
    def test_optimal_matches_brute_force_small_interval(self):
        pools = skewed_pools()
        route = (("A", "USDC", "TOKEN_X"), ("B", "TOKEN_X", "USDC"))
        gas, priority_bps, max_in = 100, 1_000, 50_000
        best = find_optimal_amount(pools, route, max_in, gas, priority_bps,
                                   min_amount_in=100)
        brute_best_net = max(
            profit_breakdown(pools, route, a, gas, priority_bps)["net_profit"]
            for a in range(100, max_in + 1))
        self.assertEqual(best["net_profit"], brute_best_net)
        self.assertGreater(best["net_profit"], 0)

    def test_optimal_large_interval_beats_fixed_sizes(self):
        pools = default_pools()
        # Desbalanceia uma DEX para criar oportunidade real.
        pools["DEX_A:USDC/TOKEN_X"].apply_swap(
            "USDC", 90_000 * UNIT)
        candidates = scan_opportunities(pools, VortexConfig(),
                                        10_000_000 * UNIT)
        self.assertTrue(candidates)
        best = candidates[0]
        self.assertGreater(best["net_profit"], 0)
        for fixed in (1_000 * UNIT, 10_000 * UNIT, 100_000 * UNIT,
                      500_000 * UNIT):
            fixed_net = profit_breakdown(
                pools, best["route"], fixed, VortexConfig().gas_cost,
                VortexConfig().priority_fee_bps)["net_profit"]
            self.assertGreaterEqual(best["net_profit"], fixed_net)

    def test_trap_rejected_after_fees_and_gas(self):
        pools = {
            "A": Pool("A", "DEX_A", "USDC", "TOKEN_X",
                      3_000_000 * UNIT, 1_500_000 * UNIT, 30),
            "B": Pool("B", "DEX_B", "USDC", "TOKEN_X",
                      3_000_000 * UNIT, 1_500_000 * UNIT, 30),
        }
        # Spread aparente minúsculo: 0,1% de desbalanceamento.
        pools["A"].apply_swap("USDC", 3_000 * UNIT)
        candidates = scan_opportunities(pools, VortexConfig(),
                                        10_000_000 * UNIT)
        for candidate in candidates:
            self.assertLessEqual(candidate["net_profit"], 0,
                                 "armadilha não deveria lucrar após gas")

    def test_three_hop_route_detected(self):
        pools = default_pools()
        routes = enumerate_routes(pools, "USDC", max_hops=3)
        self.assertTrue(any(len(r) == 3 for r in routes))
        self.assertTrue(any(len(r) == 2 for r in routes))
        # Quebra o preço WETH/TOKEN_X para forçar rota triangular.
        pools["DEX_A:WETH/TOKEN_X"].apply_swap("WETH", 30 * UNIT)
        candidates = scan_opportunities(pools, VortexConfig(),
                                        10_000_000 * UNIT)
        profitable = [c for c in candidates if c["net_profit"] > 0]
        self.assertTrue(profitable)


class TestAtomicityAndProtection(unittest.TestCase):
    def test_state_change_reverts_without_touching_reserves(self):
        pools = skewed_pools()
        route = (("A", "USDC", "TOKEN_X"), ("B", "TOKEN_X", "USDC"))
        fingerprint = route_fingerprint(pools, route)
        # Estado muda antes da inclusão.
        pools["A"].apply_swap("USDC", 5_000)
        snapshot = {pid: (p.reserve0, p.reserve1)
                    for pid, p in pools.items()}
        with self.assertRaises(Reverted):
            execute_route_atomic(pools, route, 10_000,
                                 expected_fingerprint=fingerprint)
        self.assertEqual(snapshot,
                         {pid: (p.reserve0, p.reserve1)
                          for pid, p in pools.items()})

    def test_slippage_revert_is_atomic(self):
        pools = skewed_pools()
        route = (("A", "USDC", "TOKEN_X"), ("B", "TOKEN_X", "USDC"))
        snapshot = {pid: (p.reserve0, p.reserve1)
                    for pid, p in pools.items()}
        with self.assertRaises(Reverted):
            execute_route_atomic(pools, route, 10_000,
                                 amount_out_min=10**12)
        self.assertEqual(snapshot,
                         {pid: (p.reserve0, p.reserve1)
                          for pid, p in pools.items()})

    def test_successful_atomic_execution(self):
        pools = skewed_pools()
        route = (("A", "USDC", "TOKEN_X"), ("B", "TOKEN_X", "USDC"))
        amount_out = execute_route_atomic(pools, route, 10_000,
                                          amount_out_min=10_001)
        self.assertGreater(amount_out, 10_000)

    def test_own_order_slippage_protection(self):
        pool = Pool("P", "DEX_A", "USDC", "TOKEN_X",
                    1_000_000, 1_000_000, 30)
        quoted = pool.quote("USDC", 10_000)
        self.assertEqual(amount_out_min_from_quote(quoted, 50),
                         quoted * 9_950 // 10_000)
        # Front-run move o preço; a ordem protegida deve reverter intacta.
        pool.apply_swap("USDC", 50_000)
        snapshot = (pool.reserve0, pool.reserve1)
        with self.assertRaises(Reverted):
            execute_swap_protected(pool, "USDC", 10_000, quoted, 50)
        self.assertEqual(snapshot, (pool.reserve0, pool.reserve1))


def sandwich_txs(prefix, pool_id="DEX_A:USDC/TOKEN_X"):
    return [
        {"tx_id": f"{prefix}-front", "actor": "attacker_sim",
         "pool_id": pool_id, "token_in": "USDC",
         "amount_in": 60_000 * UNIT, "amount_out_min": 0,
         "kind": "sandwich_front"},
        {"tx_id": f"{prefix}-victim", "actor": "victim_sim",
         "pool_id": pool_id, "token_in": "USDC",
         "amount_in": 30_000 * UNIT, "amount_out_min": 0,
         "kind": "sandwich_victim"},
        {"tx_id": f"{prefix}-back", "actor": "attacker_sim",
         "pool_id": pool_id, "token_in": "TOKEN_X",
         "amount_in": 29_000 * UNIT, "amount_out_min": 0,
         "kind": "sandwich_back"},
    ]


class TestSandwichDetection(unittest.TestCase):
    def test_detects_five_patterns_with_exact_victim_loss(self):
        detected = 0
        for i in range(5):
            pools = default_pools()
            txs = sandwich_txs(f"s{i}")
            patterns, _final, results = detect_sandwich(pools, txs)
            self.assertEqual(len(patterns), 1)
            pattern = patterns[0]
            # Prejuízo exato: contrafactual (sem front-run) - saída real.
            pool = pools["DEX_A:USDC/TOKEN_X"]
            counterfactual = get_amount_out(
                30_000 * UNIT, pool.reserve0, pool.reserve1, pool.fee_bps)
            self.assertEqual(pattern["counterfactual_out"], counterfactual)
            self.assertEqual(pattern["actual_out"], results[1]["amount_out"])
            self.assertEqual(pattern["victim_loss"],
                             counterfactual - results[1]["amount_out"])
            self.assertGreater(pattern["victim_loss"], 0)
            self.assertGreater(pattern["victim_loss_bps"], 0)
            detected += 1
        self.assertEqual(detected, 5)

    def test_no_false_positive_on_normal_flow(self):
        pools = default_pools()
        txs = [
            {"tx_id": "a", "actor": "user-1",
             "pool_id": "DEX_A:USDC/TOKEN_X", "token_in": "USDC",
             "amount_in": 1_000 * UNIT, "amount_out_min": 0, "kind": "normal"},
            {"tx_id": "b", "actor": "user-2",
             "pool_id": "DEX_A:USDC/TOKEN_X", "token_in": "USDC",
             "amount_in": 1_000 * UNIT, "amount_out_min": 0, "kind": "normal"},
            {"tx_id": "c", "actor": "user-3",
             "pool_id": "DEX_A:USDC/TOKEN_X", "token_in": "TOKEN_X",
             "amount_in": 500 * UNIT, "amount_out_min": 0, "kind": "normal"},
        ]
        patterns, _final, _results = detect_sandwich(pools, txs)
        self.assertEqual(patterns, [])


class TestLedgerAndReplay(unittest.TestCase):
    def test_idempotence_reprocessing_block(self):
        events = generate_events(blocks=30, seed=7)
        blocks = [e for e in events if e["type"] == "block"]
        engine = VortexEngine(db_path=":memory:")
        try:
            for block in blocks:
                engine.process_block(block)
            balance_after = engine.balance
            report_after = engine.report()
            # Reprocessa todos os blocos: nada pode duplicar.
            for block in blocks:
                result = engine.process_block(block)
                self.assertTrue(result["duplicate"])
            self.assertEqual(engine.balance, balance_after)
            self.assertEqual(engine.report()["report_hash"],
                             report_after["report_hash"])
            self.assertEqual(engine.report()["opportunities_total"],
                             report_after["opportunities_total"])
        finally:
            engine.close()

    def test_replay_determinism_zero_difference(self):
        events = generate_events(blocks=120, seed=42)
        first = replay_events(events, db_path=":memory:")
        second = replay_events(events, db_path=":memory:")
        self.assertEqual(first["final_balance"], second["final_balance"])
        self.assertEqual(first["final_balance"]
                         - second["final_balance"], 0)
        self.assertEqual(first["report_hash"], second["report_hash"])
        self.assertEqual(first["final_pools"], second["final_pools"])

    def test_replay_persists_to_sqlite_file(self):
        events = generate_events(blocks=60, seed=3)
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.db")
            report = replay_events(events, db_path=db_path)
            self.assertTrue(os.path.exists(db_path))
            self.assertEqual(report["blocks_processed"], 60)
            # Reabrir o ledger mantém saldo e pools.
            engine = VortexEngine(db_path=db_path)
            try:
                self.assertEqual(engine.balance, report["final_balance"])
            finally:
                engine.close()

    def test_profit_reconciliation(self):
        events = generate_events(blocks=120, seed=42)
        report = replay_events(events, db_path=":memory:")
        # líquido = bruto executado - gas total - priority fees
        self.assertEqual(
            report["net_profit_total"],
            report["gross_profit_executed"]
            - report["gas_cost_total"]
            - report["priority_fees_total"])
        self.assertEqual(
            report["final_balance"] - report["starting_balance"],
            report["net_profit_total"])

    def test_generator_is_deterministic_and_has_sandwich(self):
        first = generate_events(blocks=500, seed=42)
        second = generate_events(blocks=500, seed=42)
        self.assertEqual(first, second)
        sandwich_victims = [
            tx for event in first if event["type"] == "block"
            for tx in event["txs"] if tx["kind"] == "sandwich_victim"]
        self.assertGreaterEqual(len(sandwich_victims), 5)
        races = [e for e in first if e["type"] == "block" and e["race"]]
        self.assertGreaterEqual(len(races), 5)

    def test_simulate_route_does_not_mutate(self):
        pools = skewed_pools()
        route = (("A", "USDC", "TOKEN_X"), ("B", "TOKEN_X", "USDC"))
        snapshot = {pid: (p.reserve0, p.reserve1)
                    for pid, p in pools.items()}
        simulate_route(pools, route, 10_000)
        self.assertEqual(snapshot,
                         {pid: (p.reserve0, p.reserve1)
                          for pid, p in pools.items()})


if __name__ == "__main__":
    unittest.main()
