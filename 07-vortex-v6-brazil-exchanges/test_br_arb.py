#!/usr/bin/env python3
"""Testes do Vortex v6: inteiros exatos, sweep, mínimo, taxas, janelas, mock HTTP."""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import br_arb_scanner as v6


class TestInteiros(unittest.TestCase):
    def test_split_1000_entre_8(self):
        fatias = v6.split_bankroll(100_000, 8)
        self.assertEqual(fatias, [12_500] * 8)
        self.assertEqual(sum(fatias), 100_000)

    def test_split_com_resto(self):
        fatias = v6.split_bankroll(100_000, 3)
        self.assertEqual(sum(fatias), 100_000)
        self.assertEqual(fatias, [33_334, 33_333, 33_333])
        fatias7 = v6.split_bankroll(100_000, 7)
        self.assertEqual(sum(fatias7), 100_000)
        self.assertTrue(all(isinstance(x, int) for x in fatias7))

    def test_parse_scaled_sem_float(self):
        self.assertEqual(v6.parse_scaled("281984.00000000", 12), 281984 * 10**12)
        self.assertEqual(v6.parse_scaled("0.00003000", 12), 30_000_000)
        self.assertEqual(v6.parse_scaled("4.189e-05", 12), 41_890_000)
        self.assertEqual(v6.parse_scaled("5.6882", 6), 5_688_200)
        self.assertEqual(v6.bps_of_rate_str("0.005"), 50)
        self.assertEqual(v6.bps_of_rate_str("0.001"), 10)

    def test_fmt_brl(self):
        self.assertEqual(v6.fmt_brl(1000 * v6.MICRO), "R$ 1.000,00")
        self.assertEqual(v6.fmt_brl(-123_456_789), "-R$ 123,46")
        self.assertEqual(v6.fmt_brl(62_500_000), "R$ 62,50")


class TestSweep(unittest.TestCase):
    def test_sweep_buy_multiplos_niveis(self):
        # asks: 10 BRL x 1 un, 20 BRL x 10 un. Orçamento R$ 30 -> 1 + 1 = 2 un.
        _, asks = v6.normalize_book([], [("20", "10"), ("10", "1")])
        qty, spent, levels = v6.sweep_buy(asks, 30 * v6.MICRO)
        self.assertEqual(qty, 2 * 10**12)
        self.assertEqual(spent, 30 * v6.MICRO)
        self.assertEqual(levels, 2)

    def test_sweep_sell_multiplos_niveis(self):
        bids, _ = v6.normalize_book([("9", "5"), ("11", "1")], [])
        proceeds, sold, levels = v6.sweep_sell(bids, 3 * 10**12)
        # 1x11 + 2x9 = 29 BRL
        self.assertEqual(proceeds, 29 * v6.MICRO)
        self.assertEqual(sold, 3 * 10**12)
        self.assertEqual(levels, 2)

    def test_livro_raso(self):
        buy = v6.normalize_book([], [("10", "0.5")])     # só R$ 5 de profundidade
        sell = v6.normalize_book([("11", "100")], [])
        ev = v6.evaluate(buy, sell, 62_500_000, 10, 10)
        self.assertEqual(ev["status"], "INSUFFICIENT_DEPTH_BUY")


class TestEvaluate(unittest.TestCase):
    def test_lucro_liquido_com_taxas(self):
        # Compra a 100, vende a 102, perna R$ 100, taxas 10+10 bps.
        buy = v6.normalize_book([], [("100", "10")])
        sell = v6.normalize_book([("102", "10")], [])
        ev = v6.evaluate(buy, sell, 100 * v6.MICRO, 10, 10)
        self.assertEqual(ev["status"], "OK")
        self.assertEqual(ev["gross_micro"], 2 * v6.MICRO)          # +R$ 2,00 bruto
        # qty 1 -> 0,999 após taxa compra; receita 101,898 -> 101,796102 após taxa venda
        self.assertEqual(ev["net_micro"], 1_796_102)
        self.assertEqual(ev["spread_bps"], 200)
        self.assertEqual(ev["fee_bps_sum"], 20)
        self.assertEqual(ev["fee_micro"], ev["gross_micro"] - ev["net_micro"])

    def test_taxa_nacional_mata_spread(self):
        # Spread bruto 50 bps, taxas 70+50=120 bps -> líquido negativo.
        buy = v6.normalize_book([], [("100", "10")])
        sell = v6.normalize_book([("100.50", "10")], [])
        ev = v6.evaluate(buy, sell, 62_500_000, 70, 50)
        self.assertEqual(ev["status"], "OK")
        self.assertGreater(ev["gross_micro"], 0)
        self.assertLess(ev["net_micro"], 0)

    def test_below_min_order_notional(self):
        buy = v6.normalize_book([], [("100", "10")])
        sell = v6.normalize_book([("102", "10")], [])
        ev = v6.evaluate(buy, sell, 5 * v6.MICRO, 10, 10,
                         buy_min_notional_micro=10 * v6.MICRO)
        self.assertEqual(ev["status"], "BELOW_MIN_ORDER")

    def test_below_min_order_quantidade(self):
        # OKX BTC minSz 0.0001: perna pequena demais compra menos que o mínimo.
        buy = v6.normalize_book([], [("300000", "10")])
        sell = v6.normalize_book([("303000", "10")], [])
        ev = v6.evaluate(buy, sell, 10 * v6.MICRO, 40, 40,
                         buy_min_qty_scaled=v6.parse_scaled("0.0001", 12))
        self.assertEqual(ev["status"], "BELOW_MIN_ORDER")

    def test_sem_float_nos_resultados(self):
        buy = v6.normalize_book([], [("5.6866", "1000")])
        sell = v6.normalize_book([("5.71", "1000")], [])
        ev = v6.evaluate(buy, sell, 62_500_000, 50, 10)
        for key, value in ev.items():
            self.assertNotIsInstance(value, float, key)


class TestJanelas(unittest.TestCase):
    def test_abre_e_fecha(self):
        tracker = v6.WindowTracker()
        key = ("BTC", "foxbit", "binance")
        self.assertEqual(tracker.update(key, 1000, 500)[0][0], "OPEN")
        self.assertEqual(tracker.update(key, 3500, 900), [])
        events = tracker.update(key, 6000, -10)
        self.assertEqual(events[0][0], "CLOSED")
        self.assertEqual(len(tracker.closed), 1)
        w = tracker.closed[0]
        self.assertEqual(w["duration_ms"], 5000)
        self.assertEqual(w["peak_net_micro"], 900)
        self.assertEqual(w["cycles"], 2)

    def test_close_all(self):
        tracker = v6.WindowTracker()
        tracker.update(("ETH", "okx", "mexc"), 0, 100)
        closed = tracker.close_all(2500)
        self.assertEqual(closed[0]["duration_ms"], 2500)


class _MockHandler(BaseHTTPRequestHandler):
    # Livro mock estilo Binance/MEXC; preços como strings, como nas APIs reais.
    payload = {"bids": [["281900.00", "0.50000000"]],
               "asks": [["282000.00", "0.50000000"]]}

    def do_GET(self):
        if "depth" in self.path:
            body = json.dumps(self.payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


class TestMockHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _MockHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_fetch_e_parse_sem_float(self):
        status, data, rtt_ms, err = v6.fetch_json(
            f"http://127.0.0.1:{self.port}/api/v3/depth?symbol=BTCBRL")
        self.assertEqual(status, "200")
        self.assertEqual(err, "")
        self.assertIsInstance(data["asks"][0][0], str)  # parse_float=str
        bids, asks = v6.parse_book("binance", data)
        self.assertEqual(asks[0][0], 282000 * 10**12)
        self.assertEqual(bids[0][0], 281900 * 10**12)

    def test_404_registrado(self):
        status, data, rtt_ms, err = v6.fetch_json(f"http://127.0.0.1:{self.port}/nada")
        self.assertEqual(status, "404")
        self.assertIsNone(data)

    def test_janela_com_livros_mock(self):
        # Dois livros mock: compra barato num, vende caro no outro; depois fecha.
        cheap = v6.parse_book("binance", {"bids": [["99", "10"]], "asks": [["100", "10"]]})
        dear = v6.parse_book("mexc", {"bids": [["103", "10"]], "asks": [["104", "10"]]})
        tracker = v6.WindowTracker()
        key = ("BTC", "binance", "mexc")
        ev = v6.evaluate(cheap, dear, 62_500_000, 10, 5)
        self.assertGreater(ev["net_micro"], 0)
        tracker.update(key, 0, ev["net_micro"])
        tracker.update(key, 2500, ev["net_micro"])
        flat = v6.parse_book("mexc", {"bids": [["100", "10"]], "asks": [["101", "10"]]})
        ev2 = v6.evaluate(cheap, flat, 62_500_000, 10, 5)
        tracker.update(key, 5000, ev2["net_micro"])
        self.assertEqual(tracker.closed[0]["duration_ms"], 5000)


class TestParseVenues(unittest.TestCase):
    def test_parse_brasilbitcoin(self):
        data = {"buy": [{"preco": "280617.39", "quantidade": "0.00178179"}],
                "sell": [{"preco": "281428.59", "quantidade": "0.01"}]}
        bids, asks = v6.parse_book("brasilbitcoin", data)
        self.assertEqual(bids[0][0], v6.parse_scaled("280617.39", 12))
        self.assertEqual(asks[0][0], v6.parse_scaled("281428.59", 12))

    def test_parse_okx_bitget(self):
        okx = {"data": [{"bids": [["281000", "0.2", "0", "1"]],
                         "asks": [["281100", "0.2", "0", "1"]]}]}
        bids, asks = v6.parse_book("okx", okx)
        self.assertEqual(asks[0][0], 281100 * 10**12)
        bitget = {"data": {"bids": [["281000", "0.2"]], "asks": [["281100", "0.2"]]}}
        bids, asks = v6.parse_book("bitget", bitget)
        self.assertEqual(bids[0][0], 281000 * 10**12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
