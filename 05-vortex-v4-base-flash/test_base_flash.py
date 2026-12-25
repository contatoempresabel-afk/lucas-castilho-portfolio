#!/usr/bin/env python3
"""
Testes do Base Flash Shadow com servidor JSON-RPC mock local (sem internet).
Rodar: python3 -m unittest discover -s tests -v
"""
import copy
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from base_flash_shadow import (  # noqa: E402
    DEFAULT_CONFIG, BaseFlashShadow, amm_amount_out, flash_loan_fee,
    function_selector, keccak256, simulate_flash_route,
    find_optimal_flash_amount,
)
from report_base_flash import build_report  # noqa: E402

WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
POOL_A = "0x1111111111111111111111111111111111111111"
POOL_B = "0x2222222222222222222222222222222222222222"
ORACLE = "0x420000000000000000000000000000000000000F"

SEL_TOKEN0 = function_selector("token0()").hex()
SEL_TOKEN1 = function_selector("token1()").hex()
SEL_RESERVES = function_selector("getReserves()").hex()
SEL_L1FEE = function_selector("getL1Fee(bytes)").hex()


def word(value: int) -> str:
    return f"{value:064x}"


def address_word(address: str) -> str:
    return "0" * 24 + address[2:].lower()


class MockChain:
    """Base falsa: bloco avança a cada eth_blockNumber; spread fecha no 102."""

    def __init__(self, always_429=False, slow=False):
        self.block = 100
        self.lock = threading.Lock()
        self.always_429 = always_429
        self.slow = slow
        self.base_timestamp = int(time.time()) - 200

    def handle_one(self, request):
        method = request["method"]
        params = request.get("params", [])
        req_id = request.get("id", 1)
        if method == "eth_chainId":
            result = hex(8453)
        elif method == "eth_blockNumber":
            with self.lock:
                result = hex(self.block)
                self.block += 1
        elif method == "eth_getBlockByNumber":
            number = int(params[0], 16)
            result = {
                "number": hex(number),
                "timestamp": hex(self.base_timestamp + number * 2),
                "baseFeePerGas": hex(5_000_000),
            }
        elif method == "eth_gasPrice":
            result = hex(6_000_000)
        elif method == "eth_call":
            result = self.eth_call(params)
        else:
            return {"jsonrpc": "2.0", "id": req_id,
                    "error": {"code": -32601, "message": "method not found"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def eth_call(self, params):
        to = params[0]["to"].lower()
        data = params[0]["data"].removeprefix("0x")
        block = int(params[1], 16) if len(params) > 1 and \
            params[1] != "latest" else 100
        selector = data[:8]
        if selector == SEL_TOKEN0:
            return "0x" + address_word(WETH)
        if selector == SEL_TOKEN1:
            return "0x" + address_word(USDC)
        if selector == SEL_L1FEE:
            return "0x" + word(1_500_000_000)
        if selector == SEL_RESERVES:
            # token0=WETH (1000 ETH), token1=USDC.
            # Pool A: 1500 USDC/ETH. Pool B: 1560 até o bloco 101,
            # 1500 do bloco 102 em diante (janela fecha).
            if to == POOL_A:
                usdc_reserve = 1_500_000 * 10**6
            else:
                usdc_reserve = (1_560_000 if block <= 101
                                else 1_500_000) * 10**6
            return ("0x" + word(1000 * 10**18) + word(usdc_reserve)
                    + word(self.base_timestamp))
        return "0x" + word(0)


def make_handler(chain: MockChain):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            if chain.slow:
                time.sleep(0.4)
            if chain.always_429:
                payload = b'{"error":"rate limited"}'
                self.send_response(429)
                self.send_header("Retry-After", "0")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            request = json.loads(body.decode())
            if isinstance(request, list):
                response = [chain.handle_one(item) for item in request]
            else:
                response = chain.handle_one(request)
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            try:
                self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


class BaseFlashMockTest(unittest.TestCase):
    def start_server(self, chain):
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     make_handler(chain))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}"

    def make_config(self, rpc_urls, **overrides):
        config = copy.deepcopy(DEFAULT_CONFIG)
        config["rpc_urls"] = rpc_urls
        config["poll_ms"] = 10
        config["backoff_base_ms"] = 10
        config["backoff_max_ms"] = 100
        config["pairs"] = [{
            "name": "WETH/USDC", "base_token": "USDC",
            "quote_token": "WETH",
            "dexes": [
                {"name": "dex_a", "type": "v2", "address": POOL_A,
                 "fee_bps": 30},
                {"name": "dex_b", "type": "v2", "address": POOL_B,
                 "fee_bps": 5},
            ],
        }]
        config.update(overrides)
        return config

    def test_opportunity_lifespan_two_blocks_and_report(self):
        url = self.start_server(MockChain())
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shadow.db")
            runner = BaseFlashShadow(self.make_config([url]), db_path)
            blocks = runner.run(max_blocks=3, poll_ms=10, log=False)
            self.assertEqual(blocks, 3)

            db = sqlite3.connect(db_path)
            db.row_factory = sqlite3.Row
            opps = [dict(r) for r in db.execute(
                "SELECT * FROM opportunities")]
            self.assertEqual(len(opps), 1)
            opp = opps[0]
            self.assertEqual(opp["open_block"], 100)
            self.assertEqual(opp["close_block"], 102)
            self.assertEqual(opp["duration_blocks"], 2)
            self.assertEqual(opp["status"], "CLOSED")
            self.assertEqual(opp["close_reason"], "spread_closed")
            self.assertGreater(opp["open_net_micro_usd"], 0)
            samples = db.execute(
                "SELECT COUNT(*) FROM rpc_samples "
                "WHERE error_kind IS NULL").fetchone()[0]
            self.assertGreater(samples, 0)
            db.close()

            report = build_report(db_path)
            self.assertEqual(report["blocks_processed"], 3)
            self.assertEqual(report["opportunities_closed"], 1)
            self.assertEqual(
                report["duration_block_buckets"]["2_to_3_blocks"], 1)
            self.assertEqual(
                report["hypothetical_profit_by_tip"]["tip_0pct"]
                ["at_open_net_micro_usd"], opp["open_net_micro_usd"])
            self.assertEqual(
                report["hypothetical_profit_by_tip"]["tip_50pct"]
                ["at_open_net_micro_usd"],
                opp["open_net_micro_usd"] * 5_000 // 10_000)

    def test_rpc_fallback_on_429(self):
        bad_url = self.start_server(MockChain(always_429=True))
        good_url = self.start_server(MockChain())
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shadow.db")
            runner = BaseFlashShadow(
                self.make_config([bad_url, good_url]), db_path)
            blocks = runner.run(max_blocks=2, poll_ms=10, log=False)
            self.assertEqual(blocks, 2)
            db = sqlite3.connect(db_path)
            errors_429 = db.execute(
                "SELECT COUNT(*) FROM rpc_samples "
                "WHERE error_kind='http_429' AND rpc_url=?",
                (bad_url,)).fetchone()[0]
            self.assertGreaterEqual(errors_429, 1)
            db.close()

    def test_rpc_fallback_on_timeout(self):
        slow_url = self.start_server(MockChain(slow=True))
        good_url = self.start_server(MockChain())
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "shadow.db")
            config = self.make_config([slow_url, good_url],
                                      request_timeout_ms=50)
            runner = BaseFlashShadow(config, db_path)
            blocks = runner.run(max_blocks=2, poll_ms=10, log=False)
            self.assertEqual(blocks, 2)
            db = sqlite3.connect(db_path)
            timeouts = db.execute(
                "SELECT COUNT(*) FROM rpc_samples "
                "WHERE error_kind='timeout'").fetchone()[0]
            self.assertGreaterEqual(timeouts, 1)
            db.close()


class ExactMathTest(unittest.TestCase):
    def test_keccak_vectors(self):
        self.assertEqual(
            keccak256(b"").hex(),
            "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470")
        self.assertEqual(
            function_selector("transfer(address,uint256)").hex(),
            "a9059cbb")
        self.assertEqual(
            function_selector("getReserves()").hex(), "0902f1ac")

    def test_flash_cycle_exact_integers(self):
        pool_a = {"reserve_base": 1_500_000 * 10**6,
                  "reserve_quote": 1000 * 10**18, "fee_bps": 30}
        pool_b = {"reserve_base": 1_560_000 * 10**6,
                  "reserve_quote": 1000 * 10**18, "fee_bps": 5}
        amount = 10_000 * 10**6  # 10 mil USDC
        gas_cost_units = 3_300  # ~0,0033 USDC em unidades mínimas
        result = simulate_flash_route(amount, pool_a, pool_b,
                                      flash_fee_bps=5,
                                      gas_cost_base_units=gas_cost_units)
        # Recomputação independente com a fórmula V2.
        quote = amm_amount_out(amount, pool_a["reserve_base"],
                               pool_a["reserve_quote"], 30)
        final = amm_amount_out(quote, pool_b["reserve_quote"],
                               pool_b["reserve_base"], 5)
        fee = (amount * 5 + 9_999) // 10_000  # ceil de 5 bps
        self.assertEqual(result["quote_out"], quote)
        self.assertEqual(result["final_base"], final)
        self.assertEqual(result["flash_fee"], fee)
        self.assertEqual(result["net_profit"],
                         final - amount - fee - gas_cost_units)
        self.assertGreater(result["net_profit"], 0)
        for value in result.values():
            self.assertIsInstance(value, int)

    def test_flash_fee_ceil(self):
        self.assertEqual(flash_loan_fee(1_000_001, 5), 501)
        self.assertEqual(flash_loan_fee(10_000, 5), 5)

    def test_optimal_matches_brute_force(self):
        pool_a = {"reserve_base": 1_500_000, "reserve_quote": 1_000_000,
                  "fee_bps": 30}
        pool_b = {"reserve_base": 1_560_000, "reserve_quote": 1_000_000,
                  "fee_bps": 5}
        best = find_optimal_flash_amount(pool_a, pool_b, 5, 10,
                                         min_amount=100,
                                         max_amount=50_000)
        brute = max(
            simulate_flash_route(a, pool_a, pool_b, 5, 10)["net_profit"]
            for a in range(100, 50_001))
        self.assertEqual(best["net_profit"], brute)


if __name__ == "__main__":
    unittest.main()
