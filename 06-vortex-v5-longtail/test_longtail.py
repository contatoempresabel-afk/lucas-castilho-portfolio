#!/usr/bin/env python3
"""
Testes do Long-Tail Scanner: curva de liquidez, teto de flash loan,
sinalização de tax token, gargalo de liquidez e exatidão inteira,
com mock JSON-RPC local para a avaliação de rotas.
Rodar: python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from base_flash_shadow import RpcPool, simulate_flash_route  # noqa: E402
from longtail_scanner import (  # noqa: E402
    base_units_to_usd_micro, gross_spread_bps, liquidity_bottleneck,
    max_profitable_amount, price_impact_bps, profit_curve,
    tax_token_suspect, usd_micro_to_base_units,
)

# Pool A: 1500 USDC/ETH; Pool B: 1560 USDC/ETH (spread bruto de 400 bps).
POOL_A = {"reserve_base": 1_500_000 * 10**6,
          "reserve_quote": 1000 * 10**18, "fee_bps": 30}
POOL_B = {"reserve_base": 1_560_000 * 10**6,
          "reserve_quote": 1000 * 10**18, "fee_bps": 5}
ETH_PRICE_MICRO = 1_560_000_000


class CurveAndCeilingTest(unittest.TestCase):
    def test_gross_spread_exact(self):
        self.assertEqual(gross_spread_bps(POOL_A, POOL_B), 400)
        self.assertLess(gross_spread_bps(POOL_B, POOL_A), 0)

    def test_profit_curve_shape_and_integers(self):
        curve = profit_curve(POOL_A, POOL_B, "USDC", ETH_PRICE_MICRO,
                             gas_cost_base_units=3_300)
        self.assertEqual([p["size_usd"] for p in curve],
                         [100, 500, 1_000, 5_000, 10_000, 50_000, 100_000])
        for point in curve:
            self.assertIsInstance(point["net_micro_usd"], int)
        # Pequeno lucra (spread 400 > taxas 40 bps); gigante morre no
        # impacto de preço.
        self.assertGreater(curve[0]["net_micro_usd"], 0)
        self.assertLess(curve[-1]["net_micro_usd"], 0)

    def test_max_profitable_ceiling(self):
        ceiling = max_profitable_amount(
            POOL_A, POOL_B, flash_fee_bps=5, gas_cost_base_units=3_300,
            min_amount=100 * 10**6, max_amount=500_000 * 10**6)
        self.assertGreater(ceiling, 0)
        at_ceiling = simulate_flash_route(
            ceiling, POOL_A, POOL_B, 5, 3_300)["net_profit"]
        above = simulate_flash_route(
            ceiling + 10**6, POOL_A, POOL_B, 5, 3_300)["net_profit"]
        self.assertGreater(at_ceiling, 0)
        self.assertLessEqual(above, 0)

    def test_max_profitable_zero_when_never_positive(self):
        # Sem spread: preço igual nas duas pools, taxas comem tudo.
        pool_b_same = dict(POOL_A, fee_bps=5)
        ceiling = max_profitable_amount(
            POOL_A, pool_b_same, 5, 3_300,
            min_amount=100 * 10**6, max_amount=100_000 * 10**6)
        self.assertEqual(ceiling, 0)


class BottleneckAndTaxTest(unittest.TestCase):
    def test_liquidity_bottleneck_shallow_pool(self):
        # Em x*y=k, 1% da reserva sempre impacta ~99 bps; o critério
        # útil é profundidade absoluta: 0,5% da reserva (trade de
        # ~50 bps de impacto) valendo menos de 5.000 USD = pool rasa.
        deep = {"reserve_base": 10_000_000 * 10**6,
                "reserve_quote": 10_000 * 10**18, "fee_bps": 30}
        shallow = {"reserve_base": 100_000 * 10**6,
                   "reserve_quote": 100 * 10**18, "fee_bps": 30}
        self.assertFalse(liquidity_bottleneck(
            deep, reserve_base_usd_micro=10_000_000 * 10**6))
        self.assertTrue(liquidity_bottleneck(
            shallow, reserve_base_usd_micro=100_000 * 10**6))

    def test_price_impact_small_trade(self):
        impact = price_impact_bps(
            POOL_A["reserve_base"] // 10_000, POOL_A["reserve_base"],
            POOL_A["reserve_quote"], 30)
        self.assertLessEqual(impact, 2)  # 0,01% da reserva ≈ 1 bp

    def test_tax_token_suspect_persistent_spread(self):
        self.assertTrue(tax_token_suspect([450, 420, 500, 380, 460]))
        self.assertFalse(tax_token_suspect([450, 20, 10, 5, 0]))
        self.assertFalse(tax_token_suspect([]))
        self.assertFalse(tax_token_suspect([100, 120, 90, 110]))


class ConversionTest(unittest.TestCase):
    def test_usd_conversions_exact(self):
        self.assertEqual(usd_micro_to_base_units(1_000_000, "USDC",
                                                 ETH_PRICE_MICRO),
                         1_000_000)
        wei = usd_micro_to_base_units(ETH_PRICE_MICRO, "WETH",
                                      ETH_PRICE_MICRO)
        self.assertEqual(wei, 10**18)
        self.assertEqual(base_units_to_usd_micro(10**18, "WETH",
                                                 ETH_PRICE_MICRO),
                         ETH_PRICE_MICRO)


class MockRpcTest(unittest.TestCase):
    def test_batch_call_against_mock(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                request = json.loads(self.rfile.read(length).decode())
                items = request if isinstance(request, list) else [request]
                response = []
                for item in items:
                    result = hex(8453) if item["method"] == "eth_chainId" \
                        else hex(12345)
                    response.append({"jsonrpc": "2.0", "id": item["id"],
                                     "result": result})
                payload = json.dumps(
                    response if isinstance(request, list)
                    else response[0]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}"
        rpc = RpcPool([url], 5_000, 10, 100)
        results, used_url, _rtt = rpc.batch_call([
            ("eth_chainId", []), ("eth_blockNumber", [])])
        self.assertEqual(used_url, url)
        self.assertEqual(results, [(True, hex(8453)), (True, hex(12345))])
        rpc.close()


if __name__ == "__main__":
    unittest.main()
