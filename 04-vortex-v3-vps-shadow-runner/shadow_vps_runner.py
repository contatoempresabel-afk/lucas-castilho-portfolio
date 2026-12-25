#!/usr/bin/env python3
"""
PROJECT VORTEX v3 — Live Shadow Runner (SOMENTE LEITURA).

Daemon de observação para VPS: mede RTT real de endpoints públicos,
rastreia a janela de vida (lifespan) de spreads líquidos entre venues e
grava tudo em SQLite (WAL). ZERO dinheiro real, ZERO chave privada:
não há neste arquivo nenhum código de assinatura, envio de transação ou
leitura de wallet/seed. Somente GET em endpoints públicos.

Venues padrão:
  * Binance Vision (data-api.binance.vision) — bookTicker spot
  * OKX pública — tickers spot, tickers swap e funding rate

Dinheiro/preços/taxas/PnL: inteiros exatos (micro-USD, bps, rate_e12).
JSON é parseado com Decimal (parse_float) para nunca criar float de preço.
A latência RTT medida inclui conexão+TLS de cada requisição (urllib sem
keep-alive): é um limite superior conservador do RTT de rede.

Uso:
  python3 shadow_vps_runner.py --config config.example.json \
      --db output/shadow.db --interval-ms 1000            # contínuo
  python3 shadow_vps_runner.py --max-cycles 5 --dry-run   # teste local
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import hashlib
import json
import os
import random
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal
from typing import Dict, List, Optional

MICRO = 1_000_000
BPS = 10_000
USER_AGENT = "vortex-v3-shadow/1.0 (read-only observation)"

DEFAULT_CONFIG = {
    "symbols": ["BTC", "ETH", "SOL"],
    "interval_ms": 1000,
    "request_timeout_ms": 5000,
    "notional_micro": 10_000 * MICRO,
    "min_net_bps": 0,
    "slippage_bps_per_leg": 2,
    "fees_bps": {
        "binance_vision_spot": 10,
        "okx_spot": 10,
        "okx_swap": 5,
    },
    "tip_scenarios_bps": [0, 5000, 7000, 8500],
    "funding_every_cycles": 60,
    "funding_open_threshold_rate_e12": 100_000_000,  # 1 bp/ciclo
    "observation_sample_every_cycles": 10,
    "stale_close_cycles": 5,
    "backoff_base_ms": 500,
    "backoff_max_ms": 60_000,
    "endpoints": {
        "binance_vision_spot": {
            "kind": "binance_book_ticker",
            "url": "https://data-api.binance.vision/api/v3/ticker/bookTicker"
                   "?symbols={binance_symbols_json}",
        },
        "okx_spot": {
            "kind": "okx_tickers",
            "url": "https://www.okx.com/api/v5/market/tickers?instType=SPOT",
            "inst_suffix": "-USDT",
        },
        "okx_swap": {
            "kind": "okx_tickers",
            "url": "https://www.okx.com/api/v5/market/tickers?instType=SWAP",
            "inst_suffix": "-USDT-SWAP",
        },
        "okx_funding": {
            "kind": "okx_funding",
            "url": "https://www.okx.com/api/v5/public/funding-rate"
                   "?instId={symbol}-USDT-SWAP",
            "per_symbol": True,
        },
    },
}


def price_to_micro(value) -> int:
    return int((Decimal(str(value)) * Decimal(MICRO)).to_integral_value())


def rate_to_e12(value) -> int:
    return int((Decimal(str(value)) * Decimal(10**12)).to_integral_value())


def wall_ms() -> int:
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp()
               * 1000)


# ---------------------------------------------------------------------------
# Matemática de oportunidade (inteiros exatos)
# ---------------------------------------------------------------------------
def cross_venue_net_micro(notional_micro: int, buy_ask_micro: int,
                          sell_bid_micro: int, buy_fee_bps: int,
                          sell_fee_bps: int,
                          slippage_bps_per_leg: int) -> int:
    """
    Líquido hipotético de comprar `notional` no ask de uma venue e vender
    no bid de outra, após fees das duas pernadas e slippage por pernada.
    """
    if buy_ask_micro <= 0 or sell_bid_micro <= 0 or notional_micro <= 0:
        raise ValueError("preços/notional devem ser positivos")
    qty_e8 = notional_micro * 10**8 // buy_ask_micro
    proceeds = qty_e8 * sell_bid_micro // 10**8
    buy_fee = notional_micro * buy_fee_bps // BPS
    sell_fee = proceeds * sell_fee_bps // BPS
    slippage = (notional_micro * slippage_bps_per_leg // BPS
                + proceeds * slippage_bps_per_leg // BPS)
    return proceeds - notional_micro - buy_fee - sell_fee - slippage


def net_bps_of_notional(net_micro: int, notional_micro: int) -> int:
    sign = -1 if net_micro < 0 else 1
    return sign * (abs(net_micro) * BPS // notional_micro)


# ---------------------------------------------------------------------------
# Cliente HTTP somente-leitura com medição de RTT
# ---------------------------------------------------------------------------
class FetchResult:
    def __init__(self, endpoint: str, ok: bool, rtt_us: Optional[int],
                 http_status: Optional[int], error_kind: Optional[str],
                 payload=None, retry_after_ms: Optional[int] = None,
                 symbol: Optional[str] = None):
        self.endpoint = endpoint
        self.ok = ok
        self.rtt_us = rtt_us
        self.http_status = http_status
        self.error_kind = error_kind
        self.payload = payload
        self.retry_after_ms = retry_after_ms
        self.symbol = symbol


def fetch_json(endpoint: str, url: str, timeout_ms: int,
               symbol: Optional[str] = None) -> FetchResult:
    """GET público com RTT medido em microssegundos (perf_counter_ns)."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT}, method="GET")
    start_ns = time.perf_counter_ns()
    try:
        with urllib.request.urlopen(request,
                                    timeout=timeout_ms / 1000) as response:
            body = response.read()
            rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
            payload = json.loads(body.decode("utf-8"),
                                 parse_float=Decimal)
            return FetchResult(endpoint, True, rtt_us, response.status,
                               None, payload, symbol=symbol)
    except urllib.error.HTTPError as exc:
        rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
        retry_after_ms = None
        header = exc.headers.get("Retry-After") if exc.headers else None
        if header and header.isdigit():
            retry_after_ms = int(header) * 1000
        kind = "http_429" if exc.code == 429 else f"http_{exc.code}"
        return FetchResult(endpoint, False, rtt_us, exc.code, kind,
                           retry_after_ms=retry_after_ms, symbol=symbol)
    except (TimeoutError, socket.timeout):
        rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
        return FetchResult(endpoint, False, rtt_us, None, "timeout",
                           symbol=symbol)
    except urllib.error.URLError as exc:
        rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
        reason = exc.reason
        kind = "timeout" if isinstance(
            reason, (TimeoutError, socket.timeout)) else "network_error"
        return FetchResult(endpoint, False, rtt_us, None, kind,
                           symbol=symbol)
    except Exception:
        rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
        return FetchResult(endpoint, False, rtt_us, None, "parse_error",
                           symbol=symbol)


# ---------------------------------------------------------------------------
# Parsers por venue -> {symbol: {"bid_micro": int, "ask_micro": int}}
# ---------------------------------------------------------------------------
def parse_binance_book_ticker(payload, symbols: List[str]) -> Dict[str, dict]:
    wanted = {f"{s}USDT": s for s in symbols}
    out = {}
    for row in payload:
        symbol = wanted.get(row.get("symbol"))
        if symbol:
            out[symbol] = {
                "bid_micro": price_to_micro(row["bidPrice"]),
                "ask_micro": price_to_micro(row["askPrice"]),
            }
    return out


def parse_okx_tickers(payload, symbols: List[str],
                      inst_suffix: str) -> Dict[str, dict]:
    wanted = {f"{s}{inst_suffix}": s for s in symbols}
    out = {}
    for row in payload.get("data", []):
        symbol = wanted.get(row.get("instId"))
        if symbol and row.get("bidPx") and row.get("askPx"):
            out[symbol] = {
                "bid_micro": price_to_micro(row["bidPx"]),
                "ask_micro": price_to_micro(row["askPx"]),
            }
    return out


def parse_okx_funding(payload) -> Optional[int]:
    data = payload.get("data", [])
    if not data:
        return None
    return rate_to_e12(data[0]["fundingRate"])


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_wall_ms INTEGER NOT NULL,
    ended_wall_ms INTEGER, shutdown_reason TEXT,
    hostname TEXT NOT NULL, config_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cycles (
    run_id TEXT NOT NULL, cycle_seq INTEGER NOT NULL,
    started_wall_ms INTEGER NOT NULL, duration_us INTEGER NOT NULL,
    endpoints_ok INTEGER NOT NULL, endpoints_failed INTEGER NOT NULL,
    PRIMARY KEY (run_id, cycle_seq)
);
CREATE TABLE IF NOT EXISTS latency_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, cycle_seq INTEGER NOT NULL,
    endpoint TEXT NOT NULL, symbol TEXT,
    ts_wall_ms INTEGER NOT NULL, rtt_us INTEGER,
    http_status INTEGER, error_kind TEXT
);
CREATE INDEX IF NOT EXISTS idx_latency_endpoint
    ON latency_samples(endpoint);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, cycle_seq INTEGER NOT NULL,
    ts_wall_ms INTEGER NOT NULL, opp_key TEXT NOT NULL,
    kind TEXT NOT NULL, symbol TEXT NOT NULL,
    net_micro INTEGER NOT NULL, net_bps INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS opportunities (
    opp_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
    opp_key TEXT NOT NULL, kind TEXT NOT NULL, symbol TEXT NOT NULL,
    direction TEXT NOT NULL, status TEXT NOT NULL,
    opened_wall_ms INTEGER NOT NULL, opened_mono_ns INTEGER NOT NULL,
    closed_wall_ms INTEGER, closed_mono_ns INTEGER,
    duration_ms INTEGER, close_reason TEXT,
    open_net_micro INTEGER NOT NULL, peak_net_micro INTEGER NOT NULL,
    last_net_micro INTEGER NOT NULL, samples INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS funding_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, cycle_seq INTEGER NOT NULL,
    ts_wall_ms INTEGER NOT NULL, symbol TEXT NOT NULL,
    rate_e12 INTEGER NOT NULL
);
"""


def open_db(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    db = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
class ShadowRunner:
    def __init__(self, config: dict, db_path: str, dry_run: bool = False):
        self.config = config
        self.dry_run = dry_run
        self.db = open_db(":memory:" if dry_run else db_path)
        self.run_id = uuid.uuid4().hex[:16]
        self.stop_event = threading.Event()
        self.cycle_seq = 0
        self.open_opportunities: Dict[str, dict] = {}
        self.backoff_until_mono: Dict[str, float] = {}
        self.consecutive_failures: Dict[str, int] = {}
        self.rng = random.Random(42)

    # -- ciclo de vida ------------------------------------------------------
    def start_run(self) -> None:
        # Recuperação: oportunidades OPEN de um processo anterior são
        # fechadas como restart_recovery (nunca ficam penduradas).
        now_wall = wall_ms()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "UPDATE opportunities SET status='CLOSED', "
                "closed_wall_ms=?, duration_ms=? - opened_wall_ms, "
                "close_reason='restart_recovery' WHERE status='OPEN'",
                (now_wall, now_wall))
            self.db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (self.run_id, now_wall, None, None, socket.gethostname(),
                 json.dumps(self.config, sort_keys=True)))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def finish_run(self, reason: str) -> None:
        # Fecha o que estiver aberto com o relógio monotônico atual.
        now_wall = wall_ms()
        now_mono = time.perf_counter_ns()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for opp in self.open_opportunities.values():
                duration_ms = (now_mono - opp["opened_mono_ns"]) // 1_000_000
                self.db.execute(
                    "UPDATE opportunities SET status='CLOSED', "
                    "closed_wall_ms=?, closed_mono_ns=?, duration_ms=?, "
                    "close_reason=? WHERE opp_id=?",
                    (now_wall, now_mono, duration_ms, reason,
                     opp["opp_id"]))
            self.db.execute(
                "UPDATE runs SET ended_wall_ms=?, shutdown_reason=? "
                "WHERE run_id=?", (now_wall, reason, self.run_id))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.open_opportunities.clear()

    def request_stop(self, *_args) -> None:
        self.stop_event.set()

    # -- endpoints ----------------------------------------------------------
    def _endpoint_urls(self) -> List[tuple]:
        """[(endpoint_name, url, symbol_or_None, kind, inst_suffix)]"""
        symbols = self.config["symbols"]
        binance_symbols = urllib.parse.quote(
            json.dumps([f"{s}USDT" for s in symbols],
                       separators=(",", ":")))
        jobs = []
        for name, spec in self.config["endpoints"].items():
            if spec.get("per_symbol"):
                if name == "okx_funding":
                    every = self.config.get("funding_every_cycles", 60)
                    if not every or (self.cycle_seq % every != 0):
                        continue
                for symbol in symbols:
                    url = spec["url"].format(
                        symbol=symbol,
                        binance_symbols_json=binance_symbols)
                    jobs.append((name, url, symbol, spec["kind"],
                                 spec.get("inst_suffix", "")))
            else:
                url = spec["url"].format(
                    binance_symbols_json=binance_symbols)
                jobs.append((name, url, None, spec["kind"],
                             spec.get("inst_suffix", "")))
        return jobs

    def _fetch_all(self) -> List[tuple]:
        """Busca endpoints em paralelo, respeitando backoff por endpoint."""
        now_mono = time.monotonic()
        jobs = []
        skipped = []
        for job in self._endpoint_urls():
            name = job[0]
            if now_mono < self.backoff_until_mono.get(name, 0.0):
                skipped.append(job)
            else:
                jobs.append(job)
        results: List[tuple] = []
        timeout_ms = self.config["request_timeout_ms"]
        if jobs:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=min(8, len(jobs))) as pool:
                futures = {
                    pool.submit(fetch_json, name, url, timeout_ms, symbol):
                        (name, kind, suffix, symbol)
                    for name, url, symbol, kind, suffix in jobs
                }
                for future in concurrent.futures.as_completed(futures):
                    name, kind, suffix, symbol = futures[future]
                    results.append((future.result(), kind, suffix))
        for name, _url, symbol, kind, suffix in skipped:
            results.append((
                FetchResult(name, False, None, None, "backoff_skip",
                            symbol=symbol), kind, suffix))
        # Atualiza backoff exponencial por endpoint (429 usa Retry-After).
        for result, _kind, _suffix in results:
            if result.error_kind == "backoff_skip":
                continue
            if result.ok:
                self.consecutive_failures[result.endpoint] = 0
                self.backoff_until_mono.pop(result.endpoint, None)
            else:
                failures = self.consecutive_failures.get(
                    result.endpoint, 0) + 1
                self.consecutive_failures[result.endpoint] = failures
                base = self.config["backoff_base_ms"]
                cap = self.config["backoff_max_ms"]
                delay_ms = min(cap, base * (2 ** (failures - 1)))
                if result.retry_after_ms:
                    delay_ms = max(delay_ms, min(cap,
                                                 result.retry_after_ms))
                jitter_ms = self.rng.randint(0, delay_ms // 4 + 1)
                self.backoff_until_mono[result.endpoint] = (
                    time.monotonic() + (delay_ms + jitter_ms) / 1000)
        return results

    # -- avaliação de oportunidades -----------------------------------------
    def _evaluate(self, books: Dict[str, Dict[str, dict]],
                  funding_rates: Dict[str, int]) -> Dict[str, dict]:
        """
        Retorna {opp_key: {kind, symbol, direction, net_micro, net_bps,
        evaluable}} para todas as chaves conhecidas neste ciclo.
        """
        config = self.config
        notional = config["notional_micro"]
        slippage = config["slippage_bps_per_leg"]
        fees = config["fees_bps"]
        evaluations: Dict[str, dict] = {}

        def add(key, kind, symbol, direction, net_micro):
            evaluations[key] = {
                "kind": kind, "symbol": symbol, "direction": direction,
                "net_micro": net_micro,
                "net_bps": net_bps_of_notional(net_micro, notional),
                "evaluable": True,
            }

        binance = books.get("binance_vision_spot", {})
        okx_spot = books.get("okx_spot", {})
        okx_swap = books.get("okx_swap", {})
        for symbol in config["symbols"]:
            # Cross-venue spot: Binance <-> OKX, nas duas direções.
            if symbol in binance and symbol in okx_spot:
                add(f"cross_spot:{symbol}:buy_binance_sell_okx",
                    "cross_venue_spot", symbol,
                    "buy_binance_sell_okx",
                    cross_venue_net_micro(
                        notional, binance[symbol]["ask_micro"],
                        okx_spot[symbol]["bid_micro"],
                        fees["binance_vision_spot"], fees["okx_spot"],
                        slippage))
                add(f"cross_spot:{symbol}:buy_okx_sell_binance",
                    "cross_venue_spot", symbol,
                    "buy_okx_sell_binance",
                    cross_venue_net_micro(
                        notional, okx_spot[symbol]["ask_micro"],
                        binance[symbol]["bid_micro"],
                        fees["okx_spot"], fees["binance_vision_spot"],
                        slippage))
            # Basis spot vs perp (cash & carry instantâneo, sem funding).
            if symbol in okx_spot and symbol in okx_swap:
                add(f"basis:{symbol}:buy_spot_sell_perp",
                    "spot_vs_perp_basis", symbol,
                    "buy_spot_sell_perp",
                    cross_venue_net_micro(
                        notional, okx_spot[symbol]["ask_micro"],
                        okx_swap[symbol]["bid_micro"],
                        fees["okx_spot"], fees["okx_swap"], slippage))
            # Funding alto: janela enquanto rate > threshold. O "líquido"
            # aqui é o funding de UM ciclo sobre o notional (hipotético).
            if symbol in funding_rates:
                rate = funding_rates[symbol]
                net = notional * rate // 10**12
                threshold = config["funding_open_threshold_rate_e12"]
                evaluations[f"funding:{symbol}"] = {
                    "kind": "funding_rate", "symbol": symbol,
                    "direction": "long_spot_short_perp",
                    "net_micro": net if rate > threshold else -1,
                    "net_bps": net_bps_of_notional(net, notional),
                    "evaluable": True,
                }
        return evaluations

    def _track_opportunities(self, evaluations: Dict[str, dict],
                             now_wall: int, now_mono: int) -> None:
        min_net_bps = self.config["min_net_bps"]
        stale_limit = self.config["stale_close_cycles"]

        for key, ev in evaluations.items():
            profitable = ev["net_micro"] > 0 and ev["net_bps"] >= min_net_bps
            open_opp = self.open_opportunities.get(key)
            if profitable and open_opp is None:
                opp_id = hashlib.sha256(
                    f"{self.run_id}:{key}:{now_mono}".encode()
                ).hexdigest()[:32]
                opp = {
                    "opp_id": opp_id, "opp_key": key, "kind": ev["kind"],
                    "symbol": ev["symbol"], "direction": ev["direction"],
                    "opened_wall_ms": now_wall, "opened_mono_ns": now_mono,
                    "open_net_micro": ev["net_micro"],
                    "peak_net_micro": ev["net_micro"],
                    "last_net_micro": ev["net_micro"], "samples": 1,
                    "stale_cycles": 0,
                }
                self.open_opportunities[key] = opp
                self.db.execute(
                    "INSERT OR IGNORE INTO opportunities VALUES "
                    "(?,?,?,?,?,?,'OPEN',?,?,NULL,NULL,NULL,NULL,?,?,?,?)",
                    (opp_id, self.run_id, key, ev["kind"], ev["symbol"],
                     ev["direction"], now_wall, now_mono,
                     ev["net_micro"], ev["net_micro"], ev["net_micro"], 1))
            elif profitable and open_opp is not None:
                open_opp["peak_net_micro"] = max(
                    open_opp["peak_net_micro"], ev["net_micro"])
                open_opp["last_net_micro"] = ev["net_micro"]
                open_opp["samples"] += 1
                open_opp["stale_cycles"] = 0
                self.db.execute(
                    "UPDATE opportunities SET peak_net_micro=?, "
                    "last_net_micro=?, samples=? WHERE opp_id=?",
                    (open_opp["peak_net_micro"], ev["net_micro"],
                     open_opp["samples"], open_opp["opp_id"]))
            elif not profitable and open_opp is not None:
                self._close_opportunity(key, now_wall, now_mono,
                                        "spread_closed")

        # Chaves abertas sem avaliação neste ciclo (venue fora do ar):
        # conta staleness e fecha após o limite, sem inventar duração.
        for key in list(self.open_opportunities):
            if key not in evaluations:
                opp = self.open_opportunities[key]
                opp["stale_cycles"] += 1
                if opp["stale_cycles"] > stale_limit:
                    self._close_opportunity(key, now_wall, now_mono,
                                            "data_stale")

    def _close_opportunity(self, key: str, now_wall: int, now_mono: int,
                           reason: str) -> None:
        opp = self.open_opportunities.pop(key)
        duration_ms = (now_mono - opp["opened_mono_ns"]) // 1_000_000
        self.db.execute(
            "UPDATE opportunities SET status='CLOSED', closed_wall_ms=?, "
            "closed_mono_ns=?, duration_ms=?, close_reason=? "
            "WHERE opp_id=?",
            (now_wall, now_mono, duration_ms, reason, opp["opp_id"]))

    # -- ciclo ---------------------------------------------------------------
    def run_cycle(self) -> dict:
        cycle_start_mono = time.perf_counter_ns()
        started_wall = wall_ms()
        results = self._fetch_all()

        books: Dict[str, Dict[str, dict]] = {}
        funding_rates: Dict[str, int] = {}
        endpoints_ok = 0
        endpoints_failed = 0
        for result, kind, suffix in results:
            if result.ok:
                endpoints_ok += 1
                try:
                    if kind == "binance_book_ticker":
                        books[result.endpoint] = \
                            parse_binance_book_ticker(
                                result.payload, self.config["symbols"])
                    elif kind == "okx_tickers":
                        books[result.endpoint] = parse_okx_tickers(
                            result.payload, self.config["symbols"], suffix)
                    elif kind == "okx_funding" and result.symbol:
                        rate = parse_okx_funding(result.payload)
                        if rate is not None:
                            funding_rates[result.symbol] = rate
                except Exception:
                    endpoints_ok -= 1
                    endpoints_failed += 1
                    result.ok = False
                    result.error_kind = "parse_error"
            else:
                endpoints_failed += 1

        evaluations = self._evaluate(books, funding_rates)
        now_wall = wall_ms()
        now_mono = time.perf_counter_ns()
        duration_us = (now_mono - cycle_start_mono) // 1_000

        self.db.execute("BEGIN IMMEDIATE")
        try:
            for result, _kind, _suffix in results:
                self.db.execute(
                    "INSERT INTO latency_samples "
                    "(run_id, cycle_seq, endpoint, symbol, ts_wall_ms, "
                    "rtt_us, http_status, error_kind) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (self.run_id, self.cycle_seq, result.endpoint,
                     result.symbol, now_wall, result.rtt_us,
                     result.http_status, result.error_kind))
            for symbol, rate in funding_rates.items():
                self.db.execute(
                    "INSERT INTO funding_snapshots "
                    "(run_id, cycle_seq, ts_wall_ms, symbol, rate_e12) "
                    "VALUES (?,?,?,?,?)",
                    (self.run_id, self.cycle_seq, now_wall, symbol, rate))
            sample_every = self.config.get(
                "observation_sample_every_cycles", 10)
            if sample_every and self.cycle_seq % sample_every == 0:
                for key, ev in evaluations.items():
                    self.db.execute(
                        "INSERT INTO observations "
                        "(run_id, cycle_seq, ts_wall_ms, opp_key, kind, "
                        "symbol, net_micro, net_bps) VALUES (?,?,?,?,?,?,?,?)",
                        (self.run_id, self.cycle_seq, now_wall, key,
                         ev["kind"], ev["symbol"], ev["net_micro"],
                         ev["net_bps"]))
            self._track_opportunities(evaluations, now_wall, now_mono)
            self.db.execute(
                "INSERT OR IGNORE INTO cycles VALUES (?,?,?,?,?,?)",
                (self.run_id, self.cycle_seq, started_wall, duration_us,
                 endpoints_ok, endpoints_failed))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

        summary = {
            "cycle": self.cycle_seq,
            "endpoints_ok": endpoints_ok,
            "endpoints_failed": endpoints_failed,
            "open_opportunities": len(self.open_opportunities),
            "best_net_bps": max((ev["net_bps"]
                                 for ev in evaluations.values()
                                 if ev["kind"] != "funding_rate"),
                                default=None),
            "duration_ms": duration_us // 1000,
        }
        self.cycle_seq += 1
        return summary

    def run(self, max_cycles: int = 0, interval_ms: Optional[int] = None,
            log: bool = True) -> int:
        interval = (interval_ms if interval_ms is not None
                    else self.config["interval_ms"])
        self.start_run()
        reason = "max_cycles_reached" if max_cycles else "signal"
        try:
            while not self.stop_event.is_set():
                cycle_started = time.monotonic()
                summary = self.run_cycle()
                if log:
                    print(json.dumps(summary, sort_keys=True), flush=True)
                if max_cycles and self.cycle_seq >= max_cycles:
                    break
                elapsed_ms = (time.monotonic() - cycle_started) * 1000
                wait_ms = max(0.0, interval - elapsed_ms)
                self.stop_event.wait(wait_ms / 1000)
            if self.stop_event.is_set():
                reason = "signal"
        finally:
            self.finish_run(reason)
        return self.cycle_seq


def load_config(path: Optional[str]) -> dict:
    config = json.loads(json.dumps(DEFAULT_CONFIG))
    if path:
        with open(path, encoding="utf-8") as handle:
            user = json.load(handle)
        for key, value in user.items():
            if key.startswith("_"):
                continue
            if isinstance(value, dict) and isinstance(config.get(key), dict):
                config[key].update(
                    {k: v for k, v in value.items()
                     if not k.startswith("_")})
            else:
                config[key] = value
    return config


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=None,
                        help="JSON de configuração (ver config.example.json)")
    parser.add_argument("--db", default="output/shadow.db")
    parser.add_argument("--interval-ms", type=int, default=None)
    parser.add_argument("--max-cycles", type=int, default=0,
                        help="0 = contínuo (daemon)")
    parser.add_argument("--dry-run", action="store_true",
                        help="banco em memória, nada é persistido")
    args = parser.parse_args(argv)

    config = load_config(args.config)
    runner = ShadowRunner(config, args.db, dry_run=args.dry_run)
    signal.signal(signal.SIGINT, runner.request_stop)
    signal.signal(signal.SIGTERM, runner.request_stop)
    cycles = runner.run(max_cycles=args.max_cycles,
                        interval_ms=args.interval_ms)
    print(f"encerrado limpo após {cycles} ciclos "
          f"(run_id={runner.run_id}, dry_run={args.dry_run})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
