#!/usr/bin/env python3
"""
PROJECT VORTEX v5 — Long-Tail Scanner, Liquidez & Auditoria de Gargalos.

Varredura real on-chain SOMENTE LEITURA:
  * Descobre pares de cauda longa na Base dinamicamente: enumera pools da
    Aerodrome pela factory (allPools), confirma tokens via symbol/decimals
    e encontra pools contrapartes na Uniswap V3 via factory.getPool.
    Nenhum endereço é inventado: candidato sem contrato/símbolo é descartado
    e registrado.
  * Testa RPCs de redes menores (Optimism, Arbitrum, Polygon, Gnosis,
    Sonic) e registra exatamente quais responderam.
  * Para cada rota direcional: curva lucro vs tamanho do flash loan,
    teto máximo lucrativo, gargalo de liquidez e heurística de tax token.
  * Coleta blocos reais, salva em SQLite e gera relatório JSON + Markdown
    com auditoria de gargalos (spread/taxas, liquidez, rede, CPU, competição).

Zero float para dinheiro/reservas/taxas/lucro. Reusa o núcleo exato do v4
(base_flash_shadow.py no mesmo diretório): Keccak, ABI, RpcPool, AMM.

Uso:
  python3 longtail_scanner.py --blocks 25 --poll-ms 500 \
      --db output/longtail_shadow.db \
      --report-json output/longtail_report.json \
      --report-md RELATORIO_GARGALOS_V5.md
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import signal
import sqlite3
import sys
import threading
import time
import uuid
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from base_flash_shadow import (  # noqa: E402
    BPS, RpcError, RpcPool, abi_encode_address, abi_encode_bool,
    abi_encode_uint, amm_amount_out, decode_address_word, decode_string,
    decode_uint_word, eth_call_data, find_optimal_flash_amount,
    flash_loan_fee, hex_to_int, simulate_flash_route, v3_virtual_reserves,
    wall_ms,
)

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
WETH = "0x4200000000000000000000000000000000000006"
USDC = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
AERODROME_FACTORY = "0x420dd381b31aef6683db6b902084cb0ffece40da"
UNISWAP_V3_FACTORY = "0x33128a8fc17869897dce68ed026d694621f6fdfd"
GAS_PRICE_ORACLE = "0x420000000000000000000000000000000000000f"
FLASH_FEE_BPS = 5            # Aave V3 Base, confirmado on-chain no v4
GAS_UNITS_ESTIMATE = 350_000
CURVE_SIZES_USD = [100, 500, 1_000, 5_000, 10_000, 50_000, 100_000]

BASE_RPCS = [
    "https://base-rpc.publicnode.com",
    "https://base.drpc.org",
    "https://mainnet.base.org",
]

# Candidatos a confirmar on-chain (symbol/decimals). Quem não confirmar é
# descartado e registrado — endereço de memória não é tratado como fato.
CANDIDATE_TOKENS = {
    "WETH": WETH,
    "USDC": USDC,
    "DAI": "0x50c5725949a4b0c1d4077fd098f0335c1abc13e2",
    "USDbC": "0xd9aaec86b65d86f6a7b5b1b0c8e5347ac9152055",
    "EURC": "0x60a3e35cc302bfa36e92be4537e7313a5e25a9b5",
    "AERO": "0x940181a94a35a4569e4529a3cdfb74e38fd6e31a",
    "DEGEN": "0x4ed4e862860bed51a9570b96d89af5e1bf3541d",
    "BRETT": "0x532f27101965dd16442e59d40670faf5ebb142e4",
    "VIRTUAL": "0x0b3e328455c4059eeb9e3f84b5543f74e24e7e1b",
    "cbETH": "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",
    "cbBTC": "0xcbb7c0000ab88b473b1f5a2e8df4f65e47e3814f",
    "USDT": "0xfde4c96c8593536e31f229ea8f37b2a66f824d5a",
    "wstETH": "0xc1cba3fcea34438c701c3cb57b8aeb62c4f16f5e",
    "MORPHO": "0x33333aea62d31c3831002b0f335e5de34ab00033",
    "TOSHI": "0xacfe6019ed1a7dc6f7b508c462d74537cf8cf13d",
    "AIXBT": "0x4f9fd6be4a90f2620860d680c0d4d5fb53d1a825",
    "ZORA": "0x1111111111166b7fe7bd91427724b487980afc69",
}

SMALLER_NETWORKS = {
    "optimism": ("https://mainnet.optimism.io", 10),
    "arbitrum": ("https://arb1.arbitrum.io/rpc", 42161),
    "polygon": ("https://polygon-rpc.com", 137),
    "gnosis": ("https://rpc.gnosischain.com", 100),
    "sonic": ("https://rpc.soniclabs.com", 146),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_wall_ms INTEGER NOT NULL,
    ended_wall_ms INTEGER, hostname TEXT, discovery_json TEXT
);
CREATE TABLE IF NOT EXISTS blocks (
    run_id TEXT NOT NULL, block_number INTEGER NOT NULL,
    recv_wall_ms INTEGER NOT NULL, cpu_scan_us INTEGER NOT NULL,
    routes_evaluated INTEGER NOT NULL, best_net_micro_usd INTEGER,
    PRIMARY KEY (run_id, block_number)
);
CREATE TABLE IF NOT EXISTS rpc_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    block_number INTEGER, rpc_url TEXT NOT NULL, method TEXT NOT NULL,
    ts_wall_ms INTEGER NOT NULL, rtt_us INTEGER, error_kind TEXT
);
CREATE TABLE IF NOT EXISTS pairs (
    pair_key TEXT PRIMARY KEY, base_symbol TEXT, quote_symbol TEXT,
    base_address TEXT, quote_address TEXT, pools_json TEXT,
    flags TEXT, best_net_micro_usd INTEGER, optimal_amount_usd_micro INTEGER,
    max_profitable_usd_micro INTEGER, gross_spread_bps INTEGER,
    total_fee_bps INTEGER
);
CREATE TABLE IF NOT EXISTS route_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    block_number INTEGER NOT NULL, route_key TEXT NOT NULL,
    net_micro_usd INTEGER NOT NULL, gross_spread_bps INTEGER,
    optimal_amount_units INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS curves (
    route_key TEXT NOT NULL, size_usd INTEGER NOT NULL,
    net_micro_usd INTEGER NOT NULL, PRIMARY KEY (route_key, size_usd)
);
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
    from_block INTEGER NOT NULL, to_block INTEGER NOT NULL,
    missed_blocks INTEGER NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Funções puras: curva, teto, gargalo de liquidez, tax token (testáveis)
# ---------------------------------------------------------------------------
def price_impact_bps(amount_in: int, reserve_in: int,
                     reserve_out: int, fee_bps: int) -> int:
    """Impacto de preço exato em bps vs preço spot, sem a fee da pool."""
    if amount_in <= 0:
        return 0
    out = amm_amount_out(amount_in, reserve_in, reserve_out, 0)
    # out / (amount * reserve_out/reserve_in) em bps
    ratio_bps = out * reserve_in * BPS // (amount_in * reserve_out)
    return BPS - ratio_bps


def liquidity_bottleneck(pool: dict,
                         reserve_base_usd_micro: Optional[int] = None,
                         min_depth_usd_micro: int = 5_000_000_000) -> bool:
    """
    Pool rasa demais: o maior trade com impacto <= 50 bps é pequeno em
    USD. Em x*y=k, impacto de 50 bps ocorre em ~0,5% da reserva; se
    0,5% da reserva base vale menos que o piso (padrão 5.000 USD), a
    pool não aguenta tamanho útil de flash loan.
    Sem o valor em USD, usa o critério bruto de impacto a 1%.
    """
    if reserve_base_usd_micro is not None:
        return reserve_base_usd_micro // 200 < min_depth_usd_micro
    amount = pool["reserve_base"] // 100
    if amount <= 0:
        return True
    try:
        return price_impact_bps(amount, pool["reserve_base"],
                                pool["reserve_quote"],
                                pool["fee_bps"]) > 50
    except ValueError:
        return True


def gross_spread_bps(pool_a: dict, pool_b: dict) -> int:
    """
    Spread bruto direcional A->B em bps: preço do quote em B vs em A.
    preço = reserve_base/reserve_quote (unidades mínimas, mesma razão).
    """
    # (base_b/quote_b) / (base_a/quote_a) - 1, em bps, inteiro
    numerator = pool_b["reserve_base"] * pool_a["reserve_quote"] * BPS
    denominator = pool_b["reserve_quote"] * pool_a["reserve_base"]
    return numerator // denominator - BPS


def max_profitable_amount(pool_a: dict, pool_b: dict, flash_fee_bps: int,
                          gas_cost_base_units: int, min_amount: int,
                          max_amount: int) -> int:
    """
    Maior empréstimo com lucro líquido > 0, por busca binária na cauda
    decrescente da curva. 0 se nenhum tamanho é lucrativo.
    """
    def net(amount: int) -> int:
        try:
            return simulate_flash_route(
                amount, pool_a, pool_b, flash_fee_bps,
                gas_cost_base_units)["net_profit"]
        except ValueError:
            return -10**30

    best = find_optimal_flash_amount(pool_a, pool_b, flash_fee_bps,
                                     gas_cost_base_units, min_amount,
                                     max_amount)
    if best["net_profit"] <= 0:
        return 0
    lo, hi = best["amount"], max_amount
    if net(hi) > 0:
        return hi
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if net(mid) > 0:
            lo = mid
        else:
            hi = mid
    return lo


def tax_token_suspect(gross_spread_bps_samples: List[int],
                      threshold_bps: int = 300,
                      min_fraction_bps: int = 8_000) -> bool:
    """Spread > 300 bps persistente em >=80% das amostras: armadilha."""
    if not gross_spread_bps_samples:
        return False
    hits = sum(1 for s in gross_spread_bps_samples if s > threshold_bps)
    return hits * BPS // len(gross_spread_bps_samples) >= min_fraction_bps


def usd_micro_to_base_units(usd_micro: int, base_symbol: str,
                            eth_price_micro_usd: int) -> int:
    if base_symbol == "USDC":
        return usd_micro  # 1 unidade mínima = 1 micro-USD
    if base_symbol == "WETH":
        return usd_micro * 10**18 // eth_price_micro_usd
    raise ValueError(f"base sem conversão USD: {base_symbol}")


def base_units_to_usd_micro(units: int, base_symbol: str,
                            eth_price_micro_usd: int) -> int:
    if base_symbol == "USDC":
        return units
    if base_symbol == "WETH":
        return units * eth_price_micro_usd // 10**18
    raise ValueError(f"base sem conversão USD: {base_symbol}")


def profit_curve(pool_a: dict, pool_b: dict, base_symbol: str,
                 eth_price_micro_usd: int, gas_cost_base_units: int,
                 sizes_usd: List[int] = CURVE_SIZES_USD) -> List[dict]:
    curve = []
    for size_usd in sizes_usd:
        amount = usd_micro_to_base_units(size_usd * 1_000_000, base_symbol,
                                         eth_price_micro_usd)
        try:
            result = simulate_flash_route(amount, pool_a, pool_b,
                                          FLASH_FEE_BPS,
                                          gas_cost_base_units)
            net_micro = base_units_to_usd_micro(
                result["net_profit"], base_symbol, eth_price_micro_usd)
        except ValueError:
            net_micro = None
        curve.append({"size_usd": size_usd, "net_micro_usd": net_micro})
    return curve


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------
class LongtailScanner:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.db = sqlite3.connect(db_path, isolation_level=None, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=30000")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.rpc = RpcPool(BASE_RPCS, 15_000, 300, 10_000)
        self.run_id = uuid.uuid4().hex[:16]
        self.stop_event = threading.Event()
        self.tokens: Dict[str, dict] = {}       # address -> {symbol,decimals}
        self.discarded: List[dict] = []
        self.pairs: List[dict] = []
        self.eth_price_micro_usd = 0
        self.network_probes: Dict[str, dict] = {}
        self.blocks_processed = 0
        self.last_block: Optional[int] = None
        self.cpu_scan_us_samples: List[int] = []
        self.open_since: Dict[str, int] = {}
        self.opportunity_durations: List[dict] = []
        self.spread_samples: Dict[str, List[int]] = {}
        self.pool_token_order: Dict[str, Tuple[str, str]] = {}

    # -- batch helper com chunks ---------------------------------------------
    def batch_chunked(self, items: List[Tuple[str, list]],
                      chunk: int = 50) -> list:
        chunk = min(chunk, 10)  # batches grandes quebram atrás de proxy
        results = []
        for start in range(0, len(items), chunk):
            part_items = items[start:start + chunk]
            last_error = None
            for attempt in range(2):
                try:
                    part, _url, _rtt = self.rpc.batch_call(part_items)
                    results.extend(part)
                    last_error = None
                    break
                except RpcError as exc:
                    last_error = exc
                    time.sleep(1.0 * (attempt + 1))
            if last_error is not None:
                # Não aborta a varredura: itens do chunk viram erro
                # registrado e o restante continua.
                print(json.dumps({
                    "batch_chunk_failed": len(part_items),
                    "error": last_error.kind,
                }), flush=True)
                results.extend([(False, last_error.kind)]
                               * len(part_items))
        return results

    @staticmethod
    def result_bytes(result) -> Optional[bytes]:
        ok, value = result
        if not ok or not value or value == "0x":
            return None
        return bytes.fromhex(str(value).removeprefix("0x"))

    # -- redes menores ---------------------------------------------------------
    def probe_smaller_networks(self) -> None:
        for name, (url, expected_chain) in SMALLER_NETWORKS.items():
            rpc = RpcPool([url], 12_000, 300, 3_000)
            try:
                chain_raw, _u, rtt = rpc.call("eth_chainId", [])
                block_raw, _u2, _r = rpc.call("eth_blockNumber", [])
                self.network_probes[name] = {
                    "rpc": url, "status": "responded",
                    "chain_id": hex_to_int(chain_raw),
                    "expected_chain_id": expected_chain,
                    "block": hex_to_int(block_raw),
                    "rtt_ms": rtt // 1000,
                    "dex_scan": "discarded: nenhuma factory de DEX "
                                "confirmável com segurança nesta sessão",
                }
            except Exception as exc:  # registra erro exato e segue
                self.network_probes[name] = {
                    "rpc": url, "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            finally:
                rpc.close()

    # -- descoberta --------------------------------------------------------------
    def confirm_candidate_tokens(self) -> None:
        items = []
        names = list(CANDIDATE_TOKENS)
        for name in names:
            address = CANDIDATE_TOKENS[name]
            items.append(("eth_call", [{"to": address, "data":
                                        eth_call_data("symbol()")},
                                       "latest"]))
            items.append(("eth_call", [{"to": address, "data":
                                        eth_call_data("decimals()")},
                                       "latest"]))
        results = self.batch_chunked(items)
        for i, name in enumerate(names):
            address = CANDIDATE_TOKENS[name]
            symbol_raw = self.result_bytes(results[2 * i])
            decimals_raw = self.result_bytes(results[2 * i + 1])
            symbol = decode_string(symbol_raw) if symbol_raw else ""
            decimals = decode_uint_word(decimals_raw) \
                if decimals_raw else None
            if symbol and decimals is not None and 0 < decimals <= 36:
                self.tokens[address] = {"symbol": symbol,
                                        "decimals": decimals}
            else:
                self.discarded.append({
                    "kind": "token_candidate", "name": name,
                    "address": address,
                    "reason": f"symbol/decimals não confirmados "
                              f"(symbol={symbol!r}, decimals={decimals})",
                })

    def enumerate_aerodrome_pools(self, sample_first: int = 150,
                                  stride: int = 2000) -> List[dict]:
        raw = None
        for attempt in range(5):
            try:
                raw, _u, _r = self.rpc.eth_call(
                    AERODROME_FACTORY, eth_call_data("allPoolsLength()"))
                break
            except RpcError:
                time.sleep(1.0 * (attempt + 1))
        if not raw:
            raise RpcError("network_error",
                           "allPoolsLength falhou após retries")
        total = decode_uint_word(raw)
        indices = list(range(min(sample_first, total)))
        indices += list(range(0, total, stride))
        indices = sorted(set(indices))
        items = [("eth_call", [{"to": AERODROME_FACTORY, "data":
                                eth_call_data("allPools(uint256)",
                                              abi_encode_uint(i))},
                               "latest"]) for i in indices]
        results = self.batch_chunked(items)
        pool_addresses = []
        for result in results:
            raw = self.result_bytes(result)
            if raw:
                address = decode_address_word(raw)
                if address != ZERO_ADDRESS:
                    pool_addresses.append(address)

        meta_items = []
        for address in pool_addresses:
            for signature in ("token0()", "token1()", "stable()",
                              "getReserves()"):
                meta_items.append(("eth_call", [
                    {"to": address, "data": eth_call_data(signature)},
                    "latest"]))
        meta = self.batch_chunked(meta_items, chunk=200)
        pools = []
        for i, address in enumerate(pool_addresses):
            token0_raw = self.result_bytes(meta[4 * i])
            token1_raw = self.result_bytes(meta[4 * i + 1])
            stable_raw = self.result_bytes(meta[4 * i + 2])
            reserves_raw = self.result_bytes(meta[4 * i + 3])
            if not all([token0_raw, token1_raw, reserves_raw]):
                continue
            pools.append({
                "address": address, "dex": "aerodrome",
                "type": "v2",
                "stable": bool(decode_uint_word(stable_raw))
                if stable_raw else False,
                "token0": decode_address_word(token0_raw),
                "token1": decode_address_word(token1_raw),
                "reserve0": decode_uint_word(reserves_raw, 0),
                "reserve1": decode_uint_word(reserves_raw, 1),
            })
        self.aerodrome_total_pools = total
        self.aerodrome_sampled = len(pool_addresses)
        return pools

    def confirm_token(self, address: str) -> Optional[dict]:
        if address in self.tokens:
            return self.tokens[address]
        items = [
            ("eth_call", [{"to": address, "data":
                           eth_call_data("symbol()")}, "latest"]),
            ("eth_call", [{"to": address, "data":
                           eth_call_data("decimals()")}, "latest"]),
        ]
        results = self.batch_chunked(items)
        symbol_raw = self.result_bytes(results[0])
        decimals_raw = self.result_bytes(results[1])
        symbol = decode_string(symbol_raw) if symbol_raw else ""
        decimals = decode_uint_word(decimals_raw) if decimals_raw else None
        if symbol and decimals is not None and 0 < decimals <= 36:
            self.tokens[address] = {"symbol": symbol, "decimals": decimals}
            return self.tokens[address]
        return None

    def discover_pairs(self) -> None:
        self.confirm_candidate_tokens()
        aero_pools = self.enumerate_aerodrome_pools()

        # Preço do ETH pelo pool de controle Aerodrome WETH/USDC,
        # buscado direto na factory (não depende da amostra enumerada).
        raw, _u, _r = self.rpc.eth_call(
            AERODROME_FACTORY, eth_call_data(
                "getPool(address,address,bool)",
                abi_encode_address(WETH), abi_encode_address(USDC),
                abi_encode_bool(False)))
        control_pool = decode_address_word(raw)
        items = [
            ("eth_call", [{"to": control_pool, "data":
                           eth_call_data("token0()")}, "latest"]),
            ("eth_call", [{"to": control_pool, "data":
                           eth_call_data("getReserves()")}, "latest"]),
        ]
        results = self.batch_chunked(items)
        token0 = decode_address_word(self.result_bytes(results[0]))
        reserves = self.result_bytes(results[1])
        reserve0 = decode_uint_word(reserves, 0)
        reserve1 = decode_uint_word(reserves, 1)
        if token0 == WETH:
            self.eth_price_micro_usd = reserve1 * 10**18 // reserve0
        else:
            self.eth_price_micro_usd = reserve0 * 10**18 // reserve1

        # Pares candidatos: token confirmado vs WETH/USDC + pares descobertos
        # na enumeração com um lado WETH/USDC.
        pair_keys = set()
        for address in list(self.tokens):
            if address not in (WETH, USDC):
                pair_keys.add((USDC, address))
                pair_keys.add((WETH, address))
        pair_keys.add((USDC, WETH))
        for pool in aero_pools:
            for base in (USDC, WETH):
                if base in (pool["token0"], pool["token1"]):
                    quote = pool["token1"] if pool["token0"] == base \
                        else pool["token0"]
                    if quote not in (WETH, USDC):
                        pair_keys.add((base, quote))

        # Descoberta de pools contrapartes via factories.
        discovery_items = []
        discovery_index = []
        for base, quote in sorted(pair_keys):
            for stable in (False, True):
                discovery_index.append((base, quote, "aerodrome", stable))
                discovery_items.append(("eth_call", [
                    {"to": AERODROME_FACTORY, "data": eth_call_data(
                        "getPool(address,address,bool)",
                        abi_encode_address(base), abi_encode_address(quote),
                        abi_encode_bool(stable))}, "latest"]))
            for fee in (100, 500, 3000, 10000):
                discovery_index.append((base, quote, "uniswap_v3", fee))
                discovery_items.append(("eth_call", [
                    {"to": UNISWAP_V3_FACTORY, "data": eth_call_data(
                        "getPool(address,address,uint24)",
                        abi_encode_address(base), abi_encode_address(quote),
                        abi_encode_uint(fee))}, "latest"]))
        results = self.batch_chunked(discovery_items, chunk=200)

        pools_by_pair: Dict[Tuple[str, str], List[dict]] = {}
        seen_pool_addresses = set()
        for (base, quote, dex, param), result in zip(discovery_index,
                                                     results):
            raw = self.result_bytes(result)
            if not raw:
                continue
            address = decode_address_word(raw)
            if address == ZERO_ADDRESS or address in seen_pool_addresses:
                continue
            seen_pool_addresses.add(address)
            if dex == "aerodrome":
                pool = {"address": address, "dex": dex, "type": "v2",
                        "stable": bool(param),
                        "fee_bps": 5 if param else 30}
            else:
                pool = {"address": address, "dex": dex, "type": "v3",
                        "stable": False, "fee_bps": param // 100}
            pools_by_pair.setdefault((base, quote), []).append(pool)

        # Confirma tokens dos pares e filtra.
        for (base, quote), pools in sorted(pools_by_pair.items()):
            base_info = self.confirm_token(base)
            quote_info = self.confirm_token(quote)
            if not base_info or not quote_info:
                self.discarded.append({
                    "kind": "pair", "pair": f"{base}/{quote}",
                    "reason": "token sem symbol/decimals confirmados",
                })
                continue
            volatile = [p for p in pools if not p["stable"]]
            stable = [p for p in pools if p["stable"]]
            if len(volatile) < 2:
                self.discarded.append({
                    "kind": "pair",
                    "pair": f"{quote_info['symbol']}/{base_info['symbol']}",
                    "reason": f"só {len(volatile)} pool(s) volátil(eis) "
                              f"e {len(stable)} stable (curva stable "
                              f"não modelada)",
                })
                continue
            self.pairs.append({
                "base_address": base, "quote_address": quote,
                "base_symbol": base_info["symbol"],
                "quote_symbol": quote_info["symbol"],
                "base_decimals": base_info["decimals"],
                "quote_decimals": quote_info["decimals"],
                "pools": volatile,
                "stable_pools_excluded": len(stable),
            })
        # Teto operacional: mantém os 20 pares com mais pools (controle
        # WETH/USDC sempre incluído) para a coleta caber no RPC/proxy.
        control = [p for p in self.pairs
                   if p["quote_symbol"] == "WETH"
                   and p["base_symbol"] == "USDC"]
        rest = sorted(
            [p for p in self.pairs if p not in control],
            key=lambda p: len(p["pools"]), reverse=True)
        kept = control + rest[:19]
        for pair in self.pairs:
            if pair not in kept:
                self.discarded.append({
                    "kind": "pair",
                    "pair": f"{pair['quote_symbol']}/"
                            f"{pair['base_symbol']}",
                    "reason": "fora do teto operacional de 20 pares "
                              "da coleta",
                })
        self.pairs = kept

    # -- leitura de estado por bloco -------------------------------------------
    def fetch_pools_state(self, block_number: int) -> Tuple[dict, int, int]:
        block_hex = hex(block_number)
        dummy = bytes((i * 37 + 11) % 256 for i in range(300))
        items = [
            ("eth_getBlockByNumber", [block_hex, False]),
            ("eth_gasPrice", []),
            ("eth_call", [{"to": GAS_PRICE_ORACLE, "data": eth_call_data(
                "getL1Fee(bytes)", abi_encode_uint(32),
                _encode_bytes(dummy))}, block_hex]),
        ]
        pool_index = {}
        for pair in self.pairs:
            for pool in pair["pools"]:
                indices = {}
                if pool["address"] not in self.pool_token_order:
                    for label, signature in (("token0", "token0()"),
                                             ("token1", "token1()")):
                        indices[label] = len(items)
                        items.append(("eth_call", [
                            {"to": pool["address"],
                             "data": eth_call_data(signature)}, block_hex]))
                if pool["type"] == "v2":
                    indices["reserves"] = len(items)
                    items.append(("eth_call", [
                        {"to": pool["address"],
                         "data": eth_call_data("getReserves()")},
                        block_hex]))
                else:
                    indices["slot0"] = len(items)
                    items.append(("eth_call", [
                        {"to": pool["address"],
                         "data": eth_call_data("slot0()")}, block_hex]))
                    indices["liquidity"] = len(items)
                    items.append(("eth_call", [
                        {"to": pool["address"],
                         "data": eth_call_data("liquidity()")}, block_hex]))
                pool_index[pool["address"]] = (pair, pool, indices)

        results = self.batch_chunked(items, chunk=200)
        block_ok, block = results[0]
        if not block_ok or block is None:
            raise RpcError("block_not_found", f"bloco {block_number}")
        gas_ok, gas_raw = results[1]
        gas_price_wei = hex_to_int(gas_raw) if gas_ok else 0
        l1_raw = self.result_bytes(results[2])
        l1_fee_wei = decode_uint_word(l1_raw) if l1_raw else 0

        states: Dict[str, dict] = {}
        for address, (pair, pool, indices) in pool_index.items():
            try:
                if address in self.pool_token_order:
                    token0, token1 = self.pool_token_order[address]
                else:
                    token0 = decode_address_word(
                        self.result_bytes(results[indices["token0"]]))
                    token1 = decode_address_word(
                        self.result_bytes(results[indices["token1"]]))
                    self.pool_token_order[address] = (token0, token1)
                if pool["type"] == "v2":
                    raw = self.result_bytes(results[indices["reserves"]])
                    reserve0 = decode_uint_word(raw, 0)
                    reserve1 = decode_uint_word(raw, 1)
                else:
                    slot0 = self.result_bytes(results[indices["slot0"]])
                    sqrt_price = decode_uint_word(slot0, 0)
                    liquidity = decode_uint_word(
                        self.result_bytes(results[indices["liquidity"]]))
                    reserve0, reserve1 = v3_virtual_reserves(
                        liquidity, sqrt_price)
                if token0 == pair["base_address"]:
                    reserve_base, reserve_quote = reserve0, reserve1
                elif token1 == pair["base_address"]:
                    reserve_base, reserve_quote = reserve1, reserve0
                else:
                    continue
                if reserve_base <= 0 or reserve_quote <= 0:
                    continue
                states[address] = {
                    "reserve_base": reserve_base,
                    "reserve_quote": reserve_quote,
                    "fee_bps": pool["fee_bps"],
                    "name": f"{pool['dex']}_{pool['fee_bps']}bps",
                    "dex": pool["dex"], "address": address,
                }
            except Exception:
                continue
        return states, gas_price_wei, l1_fee_wei

    def evaluate_routes(self, states: dict, gas_price_wei: int,
                        l1_fee_wei: int) -> List[dict]:
        gas_cost_wei = GAS_UNITS_ESTIMATE * gas_price_wei + l1_fee_wei
        routes = []
        for pair in self.pairs:
            pools = [states[p["address"]] for p in pair["pools"]
                     if p["address"] in states]
            if len(pools) < 2:
                continue
            # Atualiza preço do ETH pelo par de controle.
            if pair["base_symbol"] == "USDC" \
                    and pair["quote_symbol"] == "WETH" and pools:
                pool = pools[0]
                self.eth_price_micro_usd = (
                    pool["reserve_base"] * 10**18 // pool["reserve_quote"])
            gas_cost_base = usd_micro_to_base_units(
                gas_cost_wei * self.eth_price_micro_usd // 10**18,
                pair["base_symbol"], self.eth_price_micro_usd)
            for pool_a in pools:
                for pool_b in pools:
                    if pool_a["address"] == pool_b["address"]:
                        continue
                    max_amount = min(pool_a["reserve_base"],
                                     pool_b["reserve_base"]) * 30 // 100
                    min_amount = usd_micro_to_base_units(
                        10_000_000, pair["base_symbol"],
                        self.eth_price_micro_usd)  # 10 USD
                    if max_amount < min_amount:
                        continue
                    try:
                        best = find_optimal_flash_amount(
                            pool_a, pool_b, FLASH_FEE_BPS, gas_cost_base,
                            min_amount, max_amount)
                    except ValueError:
                        continue
                    route_key = (
                        f"{pair['quote_symbol']}/{pair['base_symbol']}:"
                        f"{pool_a['name']}->{pool_b['name']}")
                    routes.append({
                        "route_key": route_key,
                        "pair": pair,
                        "pool_a": pool_a, "pool_b": pool_b,
                        "gas_cost_base_units": gas_cost_base,
                        "optimal_amount_units": best["amount"],
                        "optimal_amount_usd_micro": base_units_to_usd_micro(
                            best["amount"], pair["base_symbol"],
                            self.eth_price_micro_usd),
                        "net_units": best["net_profit"],
                        "net_micro_usd": base_units_to_usd_micro(
                            best["net_profit"], pair["base_symbol"],
                            self.eth_price_micro_usd),
                        "gross_spread_bps": gross_spread_bps(pool_a, pool_b),
                        "total_fee_bps": pool_a["fee_bps"]
                        + pool_b["fee_bps"] + FLASH_FEE_BPS,
                        "max_amount_units": max_amount,
                        "min_amount_units": min_amount,
                    })
        return routes

    # -- coleta ------------------------------------------------------------------
    def process_block(self, block_number: int) -> dict:
        states, gas_price_wei, l1_fee_wei = self.fetch_pools_state(
            block_number)
        cpu_start = time.perf_counter_ns()
        routes = self.evaluate_routes(states, gas_price_wei, l1_fee_wei)
        cpu_us = (time.perf_counter_ns() - cpu_start) // 1_000
        self.cpu_scan_us_samples.append(cpu_us)
        best_net = max((r["net_micro_usd"] for r in routes), default=None)

        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "INSERT OR IGNORE INTO blocks VALUES (?,?,?,?,?,?)",
                (self.run_id, block_number, wall_ms(), cpu_us,
                 len(routes), best_net))
            for sample in self.rpc.samples:
                self.db.execute(
                    "INSERT INTO rpc_samples (run_id, block_number, "
                    "rpc_url, method, ts_wall_ms, rtt_us, error_kind) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, block_number, sample["rpc_url"],
                     sample["method"], sample["ts_wall_ms"],
                     sample["rtt_us"], sample["error_kind"]))
            self.rpc.samples.clear()
            for route in routes:
                self.db.execute(
                    "INSERT INTO route_observations (run_id, block_number, "
                    "route_key, net_micro_usd, gross_spread_bps, "
                    "optimal_amount_units) VALUES (?,?,?,?,?,?)",
                    (self.run_id, block_number, route["route_key"],
                     route["net_micro_usd"], route["gross_spread_bps"],
                     route["optimal_amount_units"]))
                self.spread_samples.setdefault(
                    route["route_key"], []).append(
                    route["gross_spread_bps"])
                if route["net_micro_usd"] > 0:
                    self.open_since.setdefault(route["route_key"],
                                               block_number)
                elif route["route_key"] in self.open_since:
                    opened = self.open_since.pop(route["route_key"])
                    self.opportunity_durations.append({
                        "route_key": route["route_key"],
                        "open_block": opened,
                        "close_block": block_number,
                        "duration_blocks": block_number - opened,
                    })
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.blocks_processed += 1
        self.last_routes = routes
        return {
            "block": block_number, "routes": len(routes),
            "best_net_micro_usd": best_net, "cpu_scan_us": cpu_us,
            "positive_routes": sum(1 for r in routes
                                   if r["net_micro_usd"] > 0),
        }

    def collect(self, max_blocks: int, poll_ms: int) -> int:
        chain_raw, _u, _r = self.rpc.call("eth_chainId", [])
        if hex_to_int(chain_raw) != 8453:
            raise RpcError("wrong_chain", "esperado chain 8453")
        self.db.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?)",
            (self.run_id, wall_ms(), None, "longtail-scanner",
             json.dumps({"pairs": len(self.pairs)})))
        while not self.stop_event.is_set() \
                and self.blocks_processed < max_blocks:
            try:
                latest_raw, _u, _r = self.rpc.call("eth_blockNumber", [])
                latest = hex_to_int(latest_raw)
            except RpcError as exc:
                print(json.dumps({"error": exc.kind, "detail": str(exc)}),
                      flush=True)
                self._drain_samples()
                self.stop_event.wait(poll_ms / 1000)
                continue
            if self.last_block is None:
                self.last_block = latest - 1
            if latest > self.last_block:
                # Só o bloco mais recente: backlog velho não serve para
                # medir janela; o que ficou para trás vira gap registrado.
                if latest - self.last_block > 1:
                    self.db.execute(
                        "INSERT INTO gaps VALUES (NULL,?,?,?,?)",
                        (self.run_id, self.last_block + 1, latest - 1,
                         latest - self.last_block - 1))
                for block_number in [latest]:
                    if self.blocks_processed >= max_blocks:
                        break
                    try:
                        summary = self.process_block(block_number)
                        print(json.dumps(summary, sort_keys=True),
                              flush=True)
                    except RpcError as exc:
                        print(json.dumps({"block": block_number,
                                          "error": exc.kind,
                                          "detail": str(exc)}),
                              flush=True)
                        self._drain_samples()
                    self.last_block = block_number
            self.stop_event.wait(poll_ms / 1000)
        self.db.execute(
            "UPDATE runs SET ended_wall_ms=? WHERE run_id=?",
            (wall_ms(), self.run_id))
        return self.blocks_processed

    def _drain_samples(self) -> None:
        if not self.rpc.samples:
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for sample in self.rpc.samples:
                self.db.execute(
                    "INSERT INTO rpc_samples (run_id, block_number, "
                    "rpc_url, method, ts_wall_ms, rtt_us, error_kind) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, None, sample["rpc_url"],
                     sample["method"], sample["ts_wall_ms"],
                     sample["rtt_us"], sample["error_kind"]))
            self.rpc.samples.clear()
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def request_stop(self, *_args) -> None:
        self.stop_event.set()


def _encode_bytes(data: bytes) -> bytes:
    from base_flash_shadow import abi_encode_bytes
    return abi_encode_bytes(data)


def percentile_int(values: List[int], pct: int) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, (pct * len(ordered) + 99) // 100)
    return ordered[rank - 1]


# ---------------------------------------------------------------------------
# Relatório de gargalos
# ---------------------------------------------------------------------------
def build_report(scanner: LongtailScanner) -> dict:
    routes = getattr(scanner, "last_routes", [])
    # Enriquece rotas finais com curva, teto e flags.
    enriched = []
    for route in routes:
        pair = route["pair"]
        curve = profit_curve(route["pool_a"], route["pool_b"],
                             pair["base_symbol"],
                             scanner.eth_price_micro_usd,
                             route["gas_cost_base_units"])
        max_profitable = max_profitable_amount(
            route["pool_a"], route["pool_b"], FLASH_FEE_BPS,
            route["gas_cost_base_units"], route["min_amount_units"],
            route["max_amount_units"])
        flags = []
        reserve_a_usd = base_units_to_usd_micro(
            route["pool_a"]["reserve_base"], pair["base_symbol"],
            scanner.eth_price_micro_usd)
        reserve_b_usd = base_units_to_usd_micro(
            route["pool_b"]["reserve_base"], pair["base_symbol"],
            scanner.eth_price_micro_usd)
        if liquidity_bottleneck(route["pool_a"], reserve_a_usd) or \
                liquidity_bottleneck(route["pool_b"], reserve_b_usd):
            flags.append("LIQUIDITY_BOTTLENECK")
        if tax_token_suspect(scanner.spread_samples.get(
                route["route_key"], [])):
            flags.append("POSSIBLE_TAX_TOKEN_OR_LOCKED_POOL")
        enriched.append({
            "route_key": route["route_key"],
            "pair": f"{pair['quote_symbol']}/{pair['base_symbol']}",
            "base_symbol": pair["base_symbol"],
            "pool_a": route["pool_a"]["name"],
            "pool_b": route["pool_b"]["name"],
            "pool_a_address": route["pool_a"]["address"],
            "pool_b_address": route["pool_b"]["address"],
            "gross_spread_bps": route["gross_spread_bps"],
            "total_fee_bps": route["total_fee_bps"],
            "best_net_micro_usd": route["net_micro_usd"],
            "optimal_amount_usd_micro":
                route["optimal_amount_usd_micro"],
            "max_profitable_usd_micro": base_units_to_usd_micro(
                max_profitable, pair["base_symbol"],
                scanner.eth_price_micro_usd),
            "reserve_base_a_usd_micro": reserve_a_usd,
            "reserve_base_b_usd_micro": reserve_b_usd,
            "curve": curve,
            "flags": flags,
        })
        # Persiste curva e resumo do par.
        for point in curve:
            if point["net_micro_usd"] is not None:
                scanner.db.execute(
                    "INSERT OR REPLACE INTO curves VALUES (?,?,?)",
                    (route["route_key"], point["size_usd"],
                     point["net_micro_usd"]))

    # Melhor rota por par para a tabela.
    best_by_pair: Dict[str, dict] = {}
    for route in enriched:
        current = best_by_pair.get(route["pair"])
        if current is None or route["best_net_micro_usd"] > \
                current["best_net_micro_usd"]:
            best_by_pair[route["pair"]] = route
    for pair_name, route in best_by_pair.items():
        scanner.db.execute(
            "INSERT OR REPLACE INTO pairs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (pair_name, route["base_symbol"],
             pair_name.split("/")[0], "", "",
             json.dumps([route["pool_a_address"],
                         route["pool_b_address"]]),
             ",".join(route["flags"]), route["best_net_micro_usd"],
             route["optimal_amount_usd_micro"],
             route["max_profitable_usd_micro"],
             route["gross_spread_bps"], route["total_fee_bps"]))

    # Gargalos
    db = scanner.db
    blocks = db.execute(
        "SELECT COUNT(*) AS n, MIN(block_number) AS first_b, "
        "MAX(block_number) AS last_b FROM blocks WHERE run_id=?",
        (scanner.run_id,)).fetchone()
    gaps = db.execute(
        "SELECT COALESCE(SUM(missed_blocks),0), COUNT(*) FROM gaps "
        "WHERE run_id=?", (scanner.run_id,)).fetchone()
    errors = {row[0]: row[1] for row in db.execute(
        "SELECT error_kind, COUNT(*) FROM rpc_samples WHERE run_id=? "
        "AND error_kind IS NOT NULL GROUP BY error_kind",
        (scanner.run_id,))}
    latency = {}
    for (url,) in db.execute(
            "SELECT DISTINCT rpc_url FROM rpc_samples WHERE run_id=?",
            (scanner.run_id,)):
        samples = db.execute(
            "SELECT rtt_us, error_kind FROM rpc_samples "
            "WHERE run_id=? AND rpc_url=?",
            (scanner.run_id, url)).fetchall()
        rtts = [s[0] for s in samples if s[0] is not None
                and s[1] is None]
        failures = sum(1 for s in samples if s[1] is not None)
        latency[url] = {
            "samples": len(samples), "failures": failures,
            "error_rate_bps": failures * BPS // len(samples)
            if samples else 0,
            "p50_us": percentile_int(rtts, 50),
            "p95_us": percentile_int(rtts, 95),
            "p99_us": percentile_int(rtts, 99),
        }

    # Spread vs taxas: rotas cujo spread bruto nunca superou o custo total
    # em nenhuma observação da coleta.
    never_above = 0
    total_routes = 0
    for route in enriched:
        total_routes += 1
        samples = scanner.spread_samples.get(route["route_key"], [])
        if samples and max(samples) <= route["total_fee_bps"]:
            never_above += 1

    positive = [r for r in enriched if r["best_net_micro_usd"] > 0]
    top10 = sorted(enriched, key=lambda r: r["best_net_micro_usd"],
                   reverse=True)[:10]
    cpu = scanner.cpu_scan_us_samples

    if positive:
        verdict = (
            f"{len(positive)} rota(s) líquida(s) positiva(s) no último "
            f"bloco amostrado; viabilidade depende de duração e execução "
            f"(ver durações e flags).")
    else:
        verdict = (
            "nenhum nicho líquido positivo encontrado na amostra: o muro "
            "é a soma fee_pool_A + fee_pool_B + 5 bps do flash loan + "
            "impacto de preço, que supera o spread bruto também na cauda "
            "longa amostrada.")

    return {
        "run_id": scanner.run_id,
        "generated_wall_ms": wall_ms(),
        "eth_price_micro_usd": scanner.eth_price_micro_usd,
        "network_probes": scanner.network_probes,
        "discovery": {
            "aerodrome_total_pools": getattr(
                scanner, "aerodrome_total_pools", None),
            "aerodrome_pools_sampled": getattr(
                scanner, "aerodrome_sampled", None),
            "tokens_confirmed": {
                info["symbol"]: {"address": address,
                                 "decimals": info["decimals"]}
                for address, info in sorted(scanner.tokens.items())},
            "pairs_with_2plus_volatile_pools": len(scanner.pairs),
            "discarded": scanner.discarded,
        },
        "collection": {
            "blocks_processed": blocks[0],
            "first_block": blocks[1], "last_block": blocks[2],
            "missed_blocks_in_gaps": gaps[0], "gap_events": gaps[1],
            "errors_by_kind": errors,
            "latency_by_rpc": latency,
            "cpu_scan_us_percentiles": {
                "p50": percentile_int(cpu, 50),
                "p95": percentile_int(cpu, 95),
                "p99": percentile_int(cpu, 99),
                "max": max(cpu) if cpu else None,
            },
        },
        "bottlenecks": {
            "spread_vs_fees": {
                "routes_total": total_routes,
                "routes_never_above_total_fees": never_above,
                "pct_never_above_bps": never_above * BPS // total_routes
                if total_routes else 0,
            },
            "liquidity": {
                "routes_flagged_bottleneck": sum(
                    1 for r in enriched
                    if "LIQUIDITY_BOTTLENECK" in r["flags"]),
                "routes_flagged_tax_suspect": sum(
                    1 for r in enriched
                    if "POSSIBLE_TAX_TOKEN_OR_LOCKED_POOL" in r["flags"]),
            },
            "competition": {
                "positive_routes_last_block": len(positive),
                "opportunity_durations": scanner.opportunity_durations,
                "still_open": scanner.open_since,
            },
        },
        "pairs_table": sorted(best_by_pair.values(),
                              key=lambda r: r["best_net_micro_usd"],
                              reverse=True),
        "top10_routes": top10,
        "all_routes_last_block": sorted(
            enriched, key=lambda r: r["best_net_micro_usd"],
            reverse=True),
        "verdict": verdict,
    }


def usd_str(micro: Optional[int]) -> str:
    if micro is None:
        return "n/a"
    sign = "-" if micro < 0 else ""
    micro = abs(micro)
    return f"{sign}{micro // 1_000_000}.{micro % 1_000_000:06d}"


def render_markdown(report: dict) -> str:
    lines = []
    lines.append("# PROJECT VORTEX v5 — Relatório de Gargalos "
                 "(Long-Tail Scanner)\n")
    generated = datetime.datetime.now(
        datetime.timezone.utc).isoformat()
    lines.append(f"Gerado em {generated} | run `{report['run_id']}` | "
                 f"ETH aprox. {usd_str(report['eth_price_micro_usd'])} "
                 f"USD\n")
    lines.append("## Veredito\n")
    lines.append(report["verdict"] + "\n")

    lines.append("## Redes testadas\n")
    lines.append("| Rede | RPC | Status | Detalhe |")
    lines.append("|---|---|---|---|")
    lines.append("| base | publicnode/drpc/mainnet.base.org | "
                 "responded | chain 8453, varredura completa |")
    for name, probe in report["network_probes"].items():
        detail = probe.get("dex_scan") or probe.get("error", "")
        if probe["status"] == "responded":
            detail = (f"chain {probe['chain_id']}, bloco "
                      f"{probe['block']}, RTT {probe['rtt_ms']} ms; "
                      + detail)
        lines.append(f"| {name} | {probe['rpc']} | {probe['status']} "
                     f"| {detail} |")
    lines.append("")

    disc = report["discovery"]
    lines.append("## Descoberta\n")
    lines.append(f"- Pools Aerodrome existentes: "
                 f"{disc['aerodrome_total_pools']}; amostradas: "
                 f"{disc['aerodrome_pools_sampled']}")
    lines.append(f"- Tokens confirmados on-chain: "
                 f"{', '.join(sorted(disc['tokens_confirmed']))}")
    lines.append(f"- Pares com ≥2 pools voláteis: "
                 f"{disc['pairs_with_2plus_volatile_pools']}")
    lines.append(f"- Descartados registrados: {len(disc['discarded'])}")
    for item in disc["discarded"]:
        label = item.get("name") or item.get("pair")
        lines.append(f"  - {item['kind']} `{label}`: {item['reason']}")
    lines.append("")

    coll = report["collection"]
    lines.append("## Coleta ao vivo\n")
    lines.append(f"- Blocos processados: {coll['blocks_processed']} "
                 f"({coll['first_block']}..{coll['last_block']}); "
                 f"perdidos em gaps: {coll['missed_blocks_in_gaps']} "
                 f"em {coll['gap_events']} eventos")
    lines.append(f"- Erros RPC: {coll['errors_by_kind']}")
    for url, lat in coll["latency_by_rpc"].items():
        def ms(us):
            if us is None:
                return "n/a"
            return f"{us // 1000}.{us % 1000:03d}"
        lines.append(f"  - {url}: RTT p50/p95/p99 = {ms(lat['p50_us'])}/"
                     f"{ms(lat['p95_us'])}/{ms(lat['p99_us'])} ms, "
                     f"erro {lat['error_rate_bps']} bps "
                     f"({lat['failures']}/{lat['samples']})")
    cpu = coll["cpu_scan_us_percentiles"]
    lines.append(f"- CPU de varredura por bloco (µs) p50/p95/p99/máx: "
                 f"{cpu['p50']}/{cpu['p95']}/{cpu['p99']}/{cpu['max']}")
    lines.append("")

    lines.append("## Tabela de pares (melhor rota de cada par, "
                 "último bloco)\n")
    lines.append("| Par | Rota | Spread bruto (bps) | Custo taxas (bps) "
                 "| Melhor líquido (USD) | Ótimo (USD) | "
                 "Máx. lucrativo (USD) | Flags |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---|")
    for route in report["pairs_table"]:
        lines.append(
            f"| {route['pair']} | {route['pool_a']}->{route['pool_b']} "
            f"| {route['gross_spread_bps']} | {route['total_fee_bps']} "
            f"| {usd_str(route['best_net_micro_usd'])} "
            f"| {usd_str(route['optimal_amount_usd_micro'])} "
            f"| {usd_str(route['max_profitable_usd_micro'])} "
            f"| {','.join(route['flags']) or '-'} |")
    lines.append("")

    lines.append("## Top 10 rotas mais próximas de lucro\n")
    lines.append("| # | Rota | Spread (bps) | Taxas (bps) | "
                 "Líquido (USD) | Ótimo (USD) | Máx. lucrativo (USD) |")
    lines.append("|---:|---|---:|---:|---:|---:|---:|")
    for i, route in enumerate(report["top10_routes"], 1):
        lines.append(
            f"| {i} | {route['route_key']} "
            f"| {route['gross_spread_bps']} | {route['total_fee_bps']} "
            f"| {usd_str(route['best_net_micro_usd'])} "
            f"| {usd_str(route['optimal_amount_usd_micro'])} "
            f"| {usd_str(route['max_profitable_usd_micro'])} |")
    lines.append("")

    lines.append("## Curvas de lucro vs tamanho (Top 5 rotas)\n")
    for route in report["top10_routes"][:5]:
        curve = ", ".join(
            f"{p['size_usd']} USD: {usd_str(p['net_micro_usd'])}"
            for p in route["curve"])
        lines.append(f"- `{route['route_key']}`: {curve}")
    lines.append("")

    bottle = report["bottlenecks"]
    lines.append("## Diagnóstico de gargalos\n")
    spread = bottle["spread_vs_fees"]
    lines.append(
        f"- **Spread vs taxas:** {spread['routes_never_above_total_fees']}"
        f"/{spread['routes_total']} rotas "
        f"({spread['pct_never_above_bps'] / 100:.1f}%) nunca tiveram "
        f"spread bruto acima de fee_A + fee_B + 5 bps em nenhuma "
        f"observação da coleta.")
    liq = bottle["liquidity"]
    lines.append(
        f"- **Liquidez:** {liq['routes_flagged_bottleneck']} rotas com "
        f"LIQUIDITY_BOTTLENECK (trade de 50 bps de impacto < 5.000 USD); "
        f"{liq['routes_flagged_tax_suspect']} rotas sinalizadas como "
        f"POSSIBLE_TAX_TOKEN_OR_LOCKED_POOL (spread > 300 bps "
        f"persistente).")
    lines.append(
        f"- **Rede/RPC:** erros {coll['errors_by_kind']}, "
        f"{coll['missed_blocks_in_gaps']} blocos perdidos em gaps neste "
        f"ambiente com proxy; RTTs na seção de coleta.")
    lines.append(
        f"- **CPU:** varredura completa por bloco p50 "
        f"{cpu['p50']} µs, p99 {cpu['p99']} µs — CPU não é o gargalo.")
    comp = bottle["competition"]
    lines.append(
        f"- **Competição/execução:** rotas positivas no último bloco: "
        f"{comp['positive_routes_last_block']}; durações de oportunidade "
        f"fechadas: {comp['opportunity_durations']}; ainda abertas: "
        f"{comp['still_open']}.")
    lines.append("")
    lines.append("## Limitações\n")
    lines.append("- Amostra de pools Aerodrome: primeiros 150 índices + "
                 "stride de 2000 sobre o total; não é enumeração "
                 "exaustiva das dezenas de milhares de pools.")
    lines.append("- Pools stable excluídas da simulação (curva "
                 "x³y+y³x não modelada) e registradas como descarte.")
    lines.append("- Pools V3 por reservas virtuais do tick atual.")
    lines.append("- Ambiente com proxy: RTT/gaps são limite superior "
                 "conservador, não medição de VPS.")
    lines.append("- Shadow somente leitura: nenhum lucro realizado.")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=25)
    parser.add_argument("--poll-ms", type=int, default=500)
    parser.add_argument("--db", default="output/longtail_shadow.db")
    parser.add_argument("--report-json",
                        default="output/longtail_report.json")
    parser.add_argument("--report-md",
                        default="RELATORIO_GARGALOS_V5.md")
    parser.add_argument("--discover-only", action="store_true")
    args = parser.parse_args(argv)

    scanner = LongtailScanner(args.db)
    signal.signal(signal.SIGINT, scanner.request_stop)
    signal.signal(signal.SIGTERM, scanner.request_stop)

    print("sondando redes menores...", flush=True)
    scanner.probe_smaller_networks()
    for name, probe in scanner.network_probes.items():
        print(json.dumps({"network": name, **probe}, sort_keys=True),
              flush=True)

    cache_path = "output/discovery_cache.json"
    if os.path.exists(cache_path):
        print("carregando descoberta do cache...", flush=True)
        with open(cache_path, encoding="utf-8") as handle:
            cache = json.load(handle)
        scanner.tokens = cache["tokens"]
        scanner.pairs = cache["pairs"]
        scanner.discarded = cache["discarded"]
        scanner.eth_price_micro_usd = cache["eth_price_micro_usd"]
        scanner.aerodrome_total_pools = cache["aerodrome_total_pools"]
        scanner.aerodrome_sampled = cache["aerodrome_sampled"]
    else:
        print("descobrindo pares na Base...", flush=True)
        scanner.discover_pairs()
        os.makedirs("output", exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as handle:
            json.dump({
                "tokens": scanner.tokens, "pairs": scanner.pairs,
                "discarded": scanner.discarded,
                "eth_price_micro_usd": scanner.eth_price_micro_usd,
                "aerodrome_total_pools": scanner.aerodrome_total_pools,
                "aerodrome_sampled": scanner.aerodrome_sampled,
            }, handle)
    print(json.dumps({
        "tokens_confirmed": sorted(
            info["symbol"] for info in scanner.tokens.values()),
        "pairs": [f"{p['quote_symbol']}/{p['base_symbol']}"
                  f"({len(p['pools'])} pools)"
                  for p in scanner.pairs],
        "discarded": len(scanner.discarded),
        "eth_price_micro_usd": scanner.eth_price_micro_usd,
    }, sort_keys=True), flush=True)

    if not args.discover_only:
        blocks = scanner.collect(args.blocks, args.poll_ms)
        print(f"coleta encerrada: {blocks} blocos", flush=True)

    report = build_report(scanner)
    os.makedirs(os.path.dirname(args.report_json) or ".", exist_ok=True)
    with open(args.report_json, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    with open(args.report_md, "w", encoding="utf-8") as handle:
        handle.write(render_markdown(report))
    print(json.dumps({
        "blocks_processed": report["collection"]["blocks_processed"],
        "pairs": report["discovery"]["pairs_with_2plus_volatile_pools"],
        "routes_last_block": len(report["all_routes_last_block"]),
        "best_net_micro_usd": report["top10_routes"][0]
        ["best_net_micro_usd"] if report["top10_routes"] else None,
        "verdict": report["verdict"],
    }, sort_keys=True), flush=True)
    scanner.rpc.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
