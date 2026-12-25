#!/usr/bin/env python3
"""
Testes do Shadow Runner com servidor HTTP mock local (sem internet).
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

from report_vps import build_report  # noqa: E402
from shadow_vps_runner import (  # noqa: E402
    DEFAULT_CONFIG, MICRO, ShadowRunner, cross_venue_net_micro,
    net_bps_of_notional,
)


def binance_payload(bid="99.90", ask="100.00"):
    return [{"symbol": "BTCUSDT", "bidPrice": bid, "bidQty": "1.0",
             "askPrice": ask, "askQty": "1.0"}]


def okx_payload(inst_id, bid, ask):
    return {"code": "0", "data": [
        {"instId": inst_id, "bidPx": bid, "askPx": ask}]}


class MockState:
    """Controla as respostas do mock por caminho e contagem de pedidos."""

    def __init__(self):
        self.counts = {}
        self.lock = threading.Lock()
        # okx_spot: bid alto (oportunidade aberta) nos 2 primeiros pedidos,
        # depois bid normal (janela fecha).
        self.okx_spot_bids = ["101.00", "101.00", "100.00", "100.00"]
        self.binance_status_sequence = []  # ex.: [500, 429] depois 200
        self.slow_paths = set()

    def next_count(self, path):
        with self.lock:
            self.counts[path] = self.counts.get(path, 0) + 1
            return self.counts[path]


def make_handler(state: MockState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send_json(self, status, payload, headers=None):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # cliente desistiu (teste de timeout)

        def do_GET(self):
            path = self.path.split("?")[0]
            count = state.next_count(path)
            if path in state.slow_paths:
                time.sleep(0.4)
            if path == "/binance":
                if count <= len(state.binance_status_sequence):
                    status = state.binance_status_sequence[count - 1]
                    headers = {"Retry-After": "0"} if status == 429 else {}
                    self._send_json(status, {"error": "mock"}, headers)
                    return
                self._send_json(200, binance_payload())
            elif path == "/okx_spot":
                idx = min(count - 1, len(state.okx_spot_bids) - 1)
                bid = state.okx_spot_bids[idx]
                ask = "101.10" if bid == "101.00" else "100.10"
                self._send_json(200, okx_payload("BTC-USDT", bid, ask))
            elif path == "/okx_swap":
                self._send_json(
                    200, okx_payload("BTC-USDT-SWAP", "100.05", "100.15"))
            else:
                self._send_json(404, {"error": "not found"})

    return Handler


class ShadowRunnerMockTest(unittest.TestCase):
    def setUp(self):
        self.state = MockState()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          make_handler(self.state))
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "shadow.db")

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def make_config(self, **overrides):
        config = copy.deepcopy(DEFAULT_CONFIG)
        base = f"http://127.0.0.1:{self.port}"
        config["symbols"] = ["BTC"]
        config["funding_every_cycles"] = 0
        config["observation_sample_every_cycles"] = 1
        config["backoff_base_ms"] = 10
        config["backoff_max_ms"] = 50
        config["endpoints"] = {
            "binance_vision_spot": {
                "kind": "binance_book_ticker", "url": f"{base}/binance"},
            "okx_spot": {
                "kind": "okx_tickers", "url": f"{base}/okx_spot",
                "inst_suffix": "-USDT"},
            "okx_swap": {
                "kind": "okx_tickers", "url": f"{base}/okx_swap",
                "inst_suffix": "-USDT-SWAP"},
        }
        config.update(overrides)
        return config

    def query(self, sql, args=()):
        db = sqlite3.connect(self.db_path)
        db.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in db.execute(sql, args)]
        finally:
            db.close()

    def test_opportunity_open_close_lifespan_and_latency(self):
        runner = ShadowRunner(self.make_config(), self.db_path)
        cycles = runner.run(max_cycles=3, interval_ms=30, log=False)
        self.assertEqual(cycles, 3)

        samples = self.query("SELECT * FROM latency_samples")
        self.assertEqual(len(samples), 9)  # 3 endpoints x 3 ciclos
        self.assertTrue(all(s["rtt_us"] is not None and s["rtt_us"] > 0
                            for s in samples))
        self.assertTrue(all(s["error_kind"] is None for s in samples))

        opps = self.query(
            "SELECT * FROM opportunities WHERE kind='cross_venue_spot'")
        self.assertEqual(len(opps), 1)
        opp = opps[0]
        self.assertEqual(opp["status"], "CLOSED")
        self.assertEqual(opp["close_reason"], "spread_closed")
        self.assertEqual(opp["samples"], 2)  # aberta nos ciclos 1 e 2
        self.assertIsNotNone(opp["duration_ms"])
        self.assertGreaterEqual(opp["duration_ms"], 0)
        self.assertLess(opp["duration_ms"], 5_000)
        # Líquido exato: notional 10.000, ask 100, bid 101, fees 10/10bps,
        # slippage 2bps/pernada -> 75,88 USD.
        self.assertEqual(opp["open_net_micro"], 75_880_000)
        self.assertEqual(opp["peak_net_micro"], 75_880_000)

        runs = self.query("SELECT * FROM runs")
        self.assertEqual(runs[0]["shutdown_reason"], "max_cycles_reached")
        self.assertIsNotNone(runs[0]["ended_wall_ms"])

    def test_recovery_after_http_500_and_429(self):
        self.state.binance_status_sequence = [500, 429]
        self.state.okx_spot_bids = ["100.00"] * 10  # sem oportunidade
        runner = ShadowRunner(self.make_config(), self.db_path)
        cycles = runner.run(max_cycles=4, interval_ms=60, log=False)
        self.assertEqual(cycles, 4)  # runner não caiu

        errors = self.query(
            "SELECT error_kind, COUNT(*) AS n FROM latency_samples "
            "WHERE error_kind IS NOT NULL GROUP BY error_kind")
        kinds = {e["error_kind"]: e["n"] for e in errors}
        self.assertEqual(kinds.get("http_500"), 1)
        self.assertEqual(kinds.get("http_429"), 1)
        ok_binance = self.query(
            "SELECT COUNT(*) AS n FROM latency_samples "
            "WHERE endpoint='binance_vision_spot' AND error_kind IS NULL")
        self.assertGreaterEqual(ok_binance[0]["n"], 1)  # recuperou

    def test_timeout_does_not_kill_runner(self):
        self.state.slow_paths = {"/binance"}
        self.state.okx_spot_bids = ["100.00"] * 10
        config = self.make_config(request_timeout_ms=50)
        runner = ShadowRunner(config, self.db_path)
        cycles = runner.run(max_cycles=3, interval_ms=120, log=False)
        self.assertEqual(cycles, 3)
        timeouts = self.query(
            "SELECT COUNT(*) AS n FROM latency_samples "
            "WHERE error_kind='timeout'")
        self.assertGreaterEqual(timeouts[0]["n"], 1)

    def test_report_reconciles_without_float(self):
        runner = ShadowRunner(self.make_config(), self.db_path)
        runner.run(max_cycles=3, interval_ms=30, log=False)
        report = build_report(self.db_path)
        self.assertEqual(report["cycles_completed"], 3)
        self.assertEqual(report["opportunities_closed"], 1)
        self.assertEqual(sum(report["duration_buckets"].values()), 1)
        # Tip 0%: hipotético = líquido de abertura exato.
        self.assertEqual(
            report["hypothetical_profit_by_tip"]["tip_0pct"]
            ["at_open_net_micro"], 75_880_000)
        # Tip 50%: metade exata.
        self.assertEqual(
            report["hypothetical_profit_by_tip"]["tip_50pct"]
            ["at_open_net_micro"], 75_880_000 // 2)
        for lat in report["latency_by_endpoint"].values():
            self.assertIsInstance(lat["p50_us"], int)
            self.assertGreater(lat["p50_us"], 0)
        self.assertIn("verdict", report)


class EdgeMathTest(unittest.TestCase):
    def test_cross_venue_net_exact(self):
        net = cross_venue_net_micro(
            notional_micro=10_000 * MICRO,
            buy_ask_micro=100 * MICRO,
            sell_bid_micro=101 * MICRO,
            buy_fee_bps=10, sell_fee_bps=10, slippage_bps_per_leg=2)
        self.assertEqual(net, 75_880_000)
        self.assertEqual(net_bps_of_notional(net, 10_000 * MICRO), 75)

    def test_no_spread_no_profit_after_fees(self):
        net = cross_venue_net_micro(
            notional_micro=10_000 * MICRO,
            buy_ask_micro=100 * MICRO,
            sell_bid_micro=100 * MICRO,
            buy_fee_bps=10, sell_fee_bps=10, slippage_bps_per_leg=2)
        self.assertLess(net, 0)


if __name__ == "__main__":
    unittest.main()
