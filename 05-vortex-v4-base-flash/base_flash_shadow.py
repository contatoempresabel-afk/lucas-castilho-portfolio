#!/usr/bin/env python3
"""
PROJECT VORTEX v4 — Base Network Flash Loan Arbitrage (LIVE SHADOW).

Observação e simulação on-chain SOMENTE LEITURA na rede Base (chain 8453):
  * JSON-RPC de leitura apenas: eth_chainId, eth_blockNumber,
    eth_getBlockByNumber, eth_call, eth_gasPrice.
  * NENHUM código de assinatura, envio de transação ou leitura de wallet.
  * Lê pools reais (Aerodrome V2-style getReserves, Uniswap V3 slot0),
    simula a rota atômica Flash Loan -> Swap DEX A -> Swap DEX B ->
    devolução (principal + fee), descontando fee do flash loan, gas L2
    e taxa de dados L1, tudo em inteiros exatos (wei/unidades mínimas).
  * Rastreia por quantos blocos cada oportunidade líquida permanece aberta.

Sem bibliotecas externas: Keccak-256 e ABI mínimos implementados aqui
(hashlib.sha3_256 é SHA-3 do NIST, NÃO é o Keccak do Ethereum).
Transporte: http.client com keep-alive quando não há proxy no ambiente;
urllib quando há proxy (respeita https_proxy). RTT inclui o que o
transporte fizer; com keep-alive quente, aproxima o RTT de rede.

Uso:
  python3 base_flash_shadow.py --config config.example.json \
      --db output/base_shadow.db --poll-ms 250            # contínuo
  python3 base_flash_shadow.py --max-blocks 10 --dry-run  # teste local
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import http.client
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
from typing import Dict, List, Optional, Tuple

BPS = 10_000
WEI_PER_ETH = 10**18

# ---------------------------------------------------------------------------
# Keccak-256 (puro, para seletores de função Ethereum)
# ---------------------------------------------------------------------------
_KECCAK_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A,
    0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
    0x8000000080008081, 0x8000000000008009, 0x000000000000008A,
    0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
    0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
    0x000000000000800A, 0x800000008000000A, 0x8000000080008081,
    0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]
_KECCAK_RHO = [
    [0, 36, 3, 41, 18],
    [1, 44, 10, 45, 2],
    [62, 6, 43, 15, 61],
    [28, 55, 25, 21, 56],
    [27, 20, 39, 8, 14],
]
_MASK64 = (1 << 64) - 1


def _rol64(value: int, shift: int) -> int:
    shift %= 64
    return ((value << shift) | (value >> (64 - shift))) & _MASK64 \
        if shift else value & _MASK64


def _keccak_f1600(state: List[int]) -> None:
    for round_constant in _KECCAK_RC:
        columns = [state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15]
                   ^ state[x + 20] for x in range(5)]
        delta = [columns[(x - 1) % 5] ^ _rol64(columns[(x + 1) % 5], 1)
                 for x in range(5)]
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] ^= delta[x]
        moved = [0] * 25
        for x in range(5):
            for y in range(5):
                moved[y + 5 * ((2 * x + 3 * y) % 5)] = _rol64(
                    state[x + 5 * y], _KECCAK_RHO[x][y])
        for x in range(5):
            for y in range(5):
                state[x + 5 * y] = moved[x + 5 * y] ^ (
                    (~moved[(x + 1) % 5 + 5 * y] & _MASK64)
                    & moved[(x + 2) % 5 + 5 * y])
        state[0] ^= round_constant


def keccak256(data: bytes) -> bytes:
    rate = 136  # 1088 bits para saída de 256 bits
    state = [0] * 25
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % rate != rate - 1:
        padded.append(0x00)
    padded.append(0x80)
    for offset in range(0, len(padded), rate):
        block = padded[offset:offset + rate]
        for i in range(rate // 8):
            state[i] ^= int.from_bytes(block[i * 8:(i + 1) * 8], "little")
        _keccak_f1600(state)
    output = bytearray()
    while len(output) < 32:
        for i in range(rate // 8):
            output += state[i].to_bytes(8, "little")
        if len(output) < 32:
            _keccak_f1600(state)
    return bytes(output[:32])


def function_selector(signature: str) -> bytes:
    return keccak256(signature.encode())[:4]


# ---------------------------------------------------------------------------
# ABI mínimo (address, uint256, bool, bytes dinâmico) — inteiros exatos
# ---------------------------------------------------------------------------
def abi_encode_address(address: str) -> bytes:
    raw = bytes.fromhex(address.lower().removeprefix("0x"))
    if len(raw) != 20:
        raise ValueError(f"endereço inválido: {address}")
    return b"\x00" * 12 + raw


def abi_encode_uint(value: int) -> bytes:
    if value < 0 or value >= 1 << 256:
        raise ValueError("uint256 fora do intervalo")
    return value.to_bytes(32, "big")


def abi_encode_bool(value: bool) -> bytes:
    return abi_encode_uint(1 if value else 0)


def abi_encode_bytes(data: bytes) -> bytes:
    padding = (32 - len(data) % 32) % 32
    return abi_encode_uint(len(data)) + data + b"\x00" * padding


def eth_call_data(signature: str, *encoded_args: bytes) -> str:
    return "0x" + (function_selector(signature)
                   + b"".join(encoded_args)).hex()


def decode_uint_word(data: bytes, index: int = 0) -> int:
    return int.from_bytes(data[index * 32:(index + 1) * 32], "big")


def decode_address_word(data: bytes, index: int = 0) -> str:
    return "0x" + data[index * 32 + 12:(index + 1) * 32].hex()


def decode_string(data: bytes) -> str:
    if len(data) < 64:
        return ""
    offset = decode_uint_word(data, 0)
    length = int.from_bytes(data[offset:offset + 32], "big")
    return data[offset + 32:offset + 32 + length].decode(
        "utf-8", errors="replace")


def hex_to_int(value: str) -> int:
    return int(value, 16)


# ---------------------------------------------------------------------------
# Matemática AMM + flash loan (zero float)
# ---------------------------------------------------------------------------
def amm_amount_out(amount_in: int, reserve_in: int, reserve_out: int,
                   fee_bps: int) -> int:
    """Constant product exato (fórmula Uniswap V2, floor)."""
    if amount_in <= 0 or reserve_in <= 0 or reserve_out <= 0:
        raise ValueError("amount/reservas devem ser positivos")
    amount_in_with_fee = amount_in * (BPS - fee_bps)
    numerator = amount_in_with_fee * reserve_out
    denominator = reserve_in * BPS + amount_in_with_fee
    out = numerator // denominator
    if out <= 0 or out >= reserve_out:
        raise ValueError("saída inválida ou drenaria a pool")
    return out


def flash_loan_fee(principal: int, fee_bps: int) -> int:
    """Fee do flash loan com ceil (a Aave arredonda a favor do protocolo)."""
    return (principal * fee_bps + BPS - 1) // BPS


def simulate_flash_route(amount: int, pool_a: dict, pool_b: dict,
                         flash_fee_bps: int, gas_cost_base_units: int) -> dict:
    """
    Rota: empresta `amount` do ativo base -> swap base->quote na DEX A ->
    swap quote->base na DEX B -> devolve principal + fee.
    pool = {reserve_base, reserve_quote, fee_bps} em unidades mínimas.
    gas_cost_base_units = custo total de gas (L2+L1) já convertido para o
    ativo base. Tudo inteiro.
    """
    quote_out = amm_amount_out(amount, pool_a["reserve_base"],
                               pool_a["reserve_quote"], pool_a["fee_bps"])
    final_base = amm_amount_out(quote_out, pool_b["reserve_quote"],
                                pool_b["reserve_base"], pool_b["fee_bps"])
    fee = flash_loan_fee(amount, flash_fee_bps)
    gross = final_base - amount - fee
    net = gross - gas_cost_base_units
    return {
        "amount": amount, "quote_out": quote_out, "final_base": final_base,
        "flash_fee": fee, "gross_profit": gross,
        "gas_cost_base_units": gas_cost_base_units, "net_profit": net,
    }


def find_optimal_flash_amount(pool_a: dict, pool_b: dict,
                              flash_fee_bps: int,
                              gas_cost_base_units: int,
                              min_amount: int, max_amount: int) -> dict:
    """
    Busca ternária inteira do lucro líquido (função côncava na entrada).
    Intervalos pequenos: força bruta exata.
    """
    if max_amount < min_amount:
        raise ValueError("intervalo vazio")

    def net(amount: int) -> int:
        try:
            return simulate_flash_route(
                amount, pool_a, pool_b, flash_fee_bps,
                gas_cost_base_units)["net_profit"]
        except ValueError:
            return -10**30

    lo, hi = min_amount, max_amount
    if hi - lo <= 20_000:
        best = max(range(lo, hi + 1), key=net)
    else:
        while hi - lo > 3:
            third = (hi - lo) // 3
            m1, m2 = lo + third, hi - third
            if net(m1) < net(m2):
                lo = m1 + 1
            else:
                hi = m2 - 1
        best = max(list(range(lo, hi + 1)) + [min_amount, max_amount],
                   key=net)
        for amount in range(max(min_amount, best - 64),
                            min(max_amount, best + 64) + 1):
            if net(amount) > net(best):
                best = amount
    return simulate_flash_route(best, pool_a, pool_b, flash_fee_bps,
                                gas_cost_base_units)


def v3_virtual_reserves(liquidity: int, sqrt_price_x96: int) -> Tuple[int, int]:
    """
    Reservas virtuais (token0, token1) de uma pool V3 no tick atual:
    x = L / sqrtP, y = L * sqrtP, com sqrtP = sqrtPriceX96 / 2^96.
    Aproximação válida dentro do range do tick; documentada como tal.
    """
    if liquidity <= 0 or sqrt_price_x96 <= 0:
        raise ValueError("liquidez/preço V3 inválidos")
    reserve0 = liquidity * (1 << 96) // sqrt_price_x96
    reserve1 = liquidity * sqrt_price_x96 // (1 << 96)
    return reserve0, reserve1


# ---------------------------------------------------------------------------
# Cliente JSON-RPC somente-leitura com rotação e backoff
# ---------------------------------------------------------------------------
ALLOWED_METHODS = {
    "eth_chainId", "eth_blockNumber", "eth_getBlockByNumber",
    "eth_call", "eth_gasPrice", "eth_getLogs",
}


class RpcError(Exception):
    def __init__(self, kind: str, message: str = "",
                 http_status: Optional[int] = None,
                 retry_after_ms: Optional[int] = None):
        super().__init__(message or kind)
        self.kind = kind
        self.http_status = http_status
        self.retry_after_ms = retry_after_ms


class RpcTransport:
    """
    POST JSON-RPC. Com keep-alive via http.client quando não há proxy no
    ambiente; via urllib quando há (https_proxy), pois o proxy desta
    sessão exige CONNECT. Somente métodos de leitura são permitidos.
    """

    def __init__(self, timeout_ms: int):
        self.timeout_s = timeout_ms / 1000
        self.use_proxy = bool(os.environ.get("https_proxy")
                              or os.environ.get("HTTPS_PROXY"))
        self.connections: Dict[tuple, http.client.HTTPConnection] = {}
        self.request_id = 0

    def _post_urllib(self, url: str, body: bytes) -> Tuple[int, bytes, dict]:
        request = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": "application/json",
                     "User-Agent": "vortex-v4-shadow/1.0"})
        try:
            with urllib.request.urlopen(request,
                                        timeout=self.timeout_s) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), dict(exc.headers or {})

    def _post_keepalive(self, url: str, body: bytes) -> Tuple[int, bytes, dict]:
        parsed = urllib.parse.urlparse(url)
        key = (parsed.scheme, parsed.hostname, parsed.port)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        for attempt in range(2):
            connection = self.connections.get(key)
            if connection is None:
                if parsed.scheme == "https":
                    connection = http.client.HTTPSConnection(
                        parsed.hostname, parsed.port, timeout=self.timeout_s)
                else:
                    connection = http.client.HTTPConnection(
                        parsed.hostname, parsed.port, timeout=self.timeout_s)
                self.connections[key] = connection
            try:
                connection.request(
                    "POST", path, body=body,
                    headers={"Content-Type": "application/json",
                             "User-Agent": "vortex-v4-shadow/1.0"})
                response = connection.getresponse()
                data = response.read()
                return response.status, data, dict(response.getheaders())
            except (http.client.HTTPException, ConnectionError, OSError):
                # Conexão morta: descarta e tenta uma vez com conexão nova.
                try:
                    connection.close()
                except Exception:
                    pass
                self.connections.pop(key, None)
                if attempt == 1:
                    raise
        raise RpcError("network_error", "keep-alive falhou")

    def post_payload(self, url: str, payload_obj) -> Tuple[object, int]:
        """POST de um payload JSON-RPC (único ou batch). (json, rtt_us)"""
        body = json.dumps(payload_obj).encode()
        start_ns = time.perf_counter_ns()
        status = data = headers = None
        # Um retry imediato em erro de rede transitório (conexão derrubada
        # no meio da resposta é comum atrás de proxy e em RPC público).
        for attempt in range(2):
            try:
                if self.use_proxy and url.startswith("https://"):
                    status, data, headers = self._post_urllib(url, body)
                else:
                    status, data, headers = self._post_keepalive(url, body)
                break
            except (TimeoutError, socket.timeout):
                raise RpcError("timeout", "timeout no POST JSON-RPC")
            except urllib.error.URLError as exc:
                if isinstance(exc.reason,
                              (TimeoutError, socket.timeout)):
                    raise RpcError("timeout", str(exc.reason))
                if attempt == 1:
                    raise RpcError("network_error", str(exc.reason))
                time.sleep(0.1)
            except (ConnectionError, OSError,
                    http.client.HTTPException) as exc:
                if attempt == 1:
                    raise RpcError("network_error", str(exc))
                time.sleep(0.1)
        rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
        if status == 429:
            retry = headers.get("Retry-After") or headers.get("retry-after")
            raise RpcError(
                "http_429", "rate limit", http_status=429,
                retry_after_ms=int(retry) * 1000
                if retry and str(retry).isdigit() else None)
        if status >= 400:
            raise RpcError(f"http_{status}", f"HTTP {status}",
                           http_status=status)
        try:
            return json.loads(data.decode("utf-8")), rtt_us
        except Exception:
            raise RpcError("parse_error", "resposta não é JSON")

    def call(self, url: str, method: str, params: list) -> Tuple[object, int]:
        """Retorna (result, rtt_us). Levanta RpcError em qualquer falha."""
        if method not in ALLOWED_METHODS:
            raise RpcError("method_not_allowed",
                           f"método proibido no shadow: {method}")
        self.request_id += 1
        payload, rtt_us = self.post_payload(url, {
            "jsonrpc": "2.0", "id": self.request_id,
            "method": method, "params": params,
        })
        if isinstance(payload, dict) and payload.get("error"):
            message = str(payload["error"].get("message", "rpc error"))
            kind = "rpc_revert" if "revert" in message.lower() \
                else "rpc_error"
            raise RpcError(kind, message)
        return payload.get("result"), rtt_us

    def close(self) -> None:
        for connection in self.connections.values():
            try:
                connection.close()
            except Exception:
                pass
        self.connections.clear()


class RpcPool:
    """Rotação de RPCs com backoff exponencial + jitter por endpoint."""

    def __init__(self, urls: List[str], timeout_ms: int,
                 backoff_base_ms: int, backoff_max_ms: int):
        if not urls:
            raise ValueError("nenhum RPC configurado")
        self.urls = urls
        self.transport = RpcTransport(timeout_ms)
        self.backoff_base_ms = backoff_base_ms
        self.backoff_max_ms = backoff_max_ms
        self.current = 0
        self.backoff_until: Dict[str, float] = {}
        self.failures: Dict[str, int] = {}
        self.batch_unsupported: set = set()
        self.samples: List[dict] = []  # drenado pelo runner a cada bloco
        self.rng = random.Random(42)

    def _record(self, url: str, method: str, rtt_us: Optional[int],
                error_kind: Optional[str]) -> None:
        self.samples.append({
            "rpc_url": url, "method": method, "rtt_us": rtt_us,
            "error_kind": error_kind,
            "ts_wall_ms": int(datetime.datetime.now(
                datetime.timezone.utc).timestamp() * 1000),
        })

    def call(self, method: str, params: list) -> Tuple[object, str, int]:
        """
        Tenta os RPCs em rotação. Revert de eth_call é determinístico e
        não rotaciona. Retorna (result, rpc_url, rtt_us).
        """
        last_error: Optional[RpcError] = None
        tried = 0
        start_index = self.current
        for offset in range(len(self.urls)):
            index = (start_index + offset) % len(self.urls)
            url = self.urls[index]
            if time.monotonic() < self.backoff_until.get(url, 0.0):
                continue
            tried += 1
            start_ns = time.perf_counter_ns()
            try:
                result, rtt_us = self.transport.call(url, method, params)
                self._record(url, method, rtt_us, None)
                self.failures[url] = 0
                self.current = index
                return result, url, rtt_us
            except RpcError as exc:
                rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
                self._record(url, method, rtt_us, exc.kind)
                last_error = exc
                if exc.kind in ("rpc_revert", "method_not_allowed"):
                    raise
                self._note_failure(url, index, exc)
        if tried == 0:
            raise RpcError("all_rpcs_backoff",
                           "todos os RPCs em backoff")
        assert last_error is not None
        raise last_error

    def eth_call(self, to: str, data: str,
                 block: str = "latest") -> Tuple[bytes, str, int]:
        result, url, rtt_us = self.call(
            "eth_call", [{"to": to, "data": data}, block])
        raw = bytes.fromhex(str(result).removeprefix("0x"))
        return raw, url, rtt_us

    def _note_failure(self, url: str, index: int, exc: RpcError) -> None:
        failures = self.failures.get(url, 0) + 1
        self.failures[url] = failures
        # 429 merece backoff longo; erro de rede transitório, teto curto
        # para não perder muitos blocos de 2s.
        cap = self.backoff_max_ms if exc.kind == "http_429" \
            else min(self.backoff_max_ms, 5_000)
        delay_ms = min(cap,
                       self.backoff_base_ms * (2 ** (failures - 1)))
        if exc.retry_after_ms:
            delay_ms = max(delay_ms, min(self.backoff_max_ms,
                                         exc.retry_after_ms))
        jitter = self.rng.randint(0, delay_ms // 4 + 1)
        self.backoff_until[url] = time.monotonic() + (
            delay_ms + jitter) / 1000
        self.current = (index + 1) % len(self.urls)

    def _sequential_items(self, url: str,
                          items: List[Tuple[str, list]]) -> list:
        """Fallback para RPC sem suporte a batch: chamadas individuais."""
        results = []
        for method, params in items:
            try:
                result, rtt_us = self.transport.call(url, method, params)
                self._record(url, method, rtt_us, None)
                results.append((True, result))
            except RpcError as exc:
                self._record(url, method, None, exc.kind)
                if exc.kind in ("network_error", "timeout", "http_429"):
                    raise
                results.append((False, exc.kind))
        return results

    def batch_call(self, items: List[Tuple[str, list]]) -> Tuple[list, str, int]:
        """
        Batch JSON-RPC: todas as leituras de um bloco num único POST.
        Retorna ([(ok, result_or_error_kind), ...], rpc_url, rtt_us)
        alinhado com `items`. Rotaciona de RPC em falha de transporte.
        """
        for method, _params in items:
            if method not in ALLOWED_METHODS:
                raise RpcError("method_not_allowed",
                               f"método proibido no shadow: {method}")
        last_error: Optional[RpcError] = None
        tried = 0
        start_index = self.current
        for offset in range(len(self.urls)):
            index = (start_index + offset) % len(self.urls)
            url = self.urls[index]
            if time.monotonic() < self.backoff_until.get(url, 0.0):
                continue
            tried += 1
            if url in self.batch_unsupported:
                start_ns = time.perf_counter_ns()
                try:
                    results = self._sequential_items(url, items)
                except RpcError as exc:
                    last_error = exc
                    self._note_failure(url, index, exc)
                    continue
                rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
                self.failures[url] = 0
                self.current = index
                return results, url, rtt_us
            payload = []
            for i, (method, params) in enumerate(items):
                self.transport.request_id += 1
                payload.append({
                    "jsonrpc": "2.0", "id": self.transport.request_id,
                    "method": method, "params": params,
                })
            start_ns = time.perf_counter_ns()
            try:
                response, rtt_us = self.transport.post_payload(url, payload)
            except RpcError as exc:
                rtt_us = (time.perf_counter_ns() - start_ns) // 1_000
                self._record(url, f"batch:{len(items)}", rtt_us, exc.kind)
                if exc.kind == "http_400":
                    # Provável falta de suporte a batch neste RPC:
                    # marca e tenta sequencial no mesmo endpoint.
                    self.batch_unsupported.add(url)
                    try:
                        results = self._sequential_items(url, items)
                        self.failures[url] = 0
                        self.current = index
                        return results, url, rtt_us
                    except RpcError as seq_exc:
                        last_error = seq_exc
                        self._note_failure(url, index, seq_exc)
                        continue
                last_error = exc
                self._note_failure(url, index, exc)
                continue
            if not isinstance(response, list):
                # RPC sem suporte a batch: trata como erro e rotaciona.
                exc = RpcError("batch_not_supported",
                               "resposta de batch não é lista")
                self._record(url, f"batch:{len(items)}", rtt_us, exc.kind)
                last_error = exc
                self._note_failure(url, index, exc)
                continue
            self._record(url, f"batch:{len(items)}", rtt_us, None)
            self.failures[url] = 0
            self.current = index
            by_id = {item.get("id"): item for item in response
                     if isinstance(item, dict)}
            results = []
            for request in payload:
                item = by_id.get(request["id"], {})
                if item.get("error"):
                    message = str(item["error"].get("message", "rpc error"))
                    kind = "rpc_revert" if "revert" in message.lower() \
                        else "rpc_error"
                    results.append((False, kind))
                else:
                    results.append((True, item.get("result")))
            return results, url, rtt_us
        if tried == 0:
            raise RpcError("all_rpcs_backoff",
                           "todos os RPCs em backoff")
        assert last_error is not None
        raise last_error

    def close(self) -> None:
        self.transport.close()


# ---------------------------------------------------------------------------
# Configuração padrão — endereços CONFIRMADOS on-chain nesta sessão via
# eth_call (symbol/decimals/token0/token1/fee/getPool), Base chain 8453.
# ---------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "chain_id": 8453,
    "rpc_urls": [
        "https://base-rpc.publicnode.com",
        "https://base.drpc.org",
        "https://mainnet.base.org",
    ],
    "poll_ms": 250,
    "request_timeout_ms": 8000,
    "backoff_base_ms": 500,
    "backoff_max_ms": 60_000,
    "flash_loan_fee_bps": 5,          # Aave V3 Base, confirmado on-chain
    "aave_pool": "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5",
    "gas_units_estimate": 350_000,    # flash loan + 2 swaps + overhead
    "priority_fee_gwei": 0,           # somado ao gasPrice L2 se > 0
    "l1_fee_oracle": "0x420000000000000000000000000000000000000F",
    "assumed_tx_bytes": 300,          # p/ estimar L1 data fee via getL1Fee
    "min_flash_amount_usdc_units": 1_000_000_000,     # 1.000 USDC
    "max_flash_amount_usdc_units": 500_000_000_000,   # 500.000 USDC
    "max_reserve_fraction_bps": 2_000,                # até 20% da reserva
    "observation_sample_every_blocks": 1,
    "tokens": {
        "WETH": {"address": "0x4200000000000000000000000000000000000006",
                 "decimals": 18},
        "USDC": {"address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
                 "decimals": 6},
    },
    "pairs": [
        {
            "name": "WETH/USDC",
            "base_token": "USDC",     # ativo do flash loan
            "quote_token": "WETH",
            "dexes": [
                {"name": "aerodrome_volatile", "type": "v2",
                 "address": "0xcdac0d6c6c59727a65f871236188350531885c43",
                 "fee_bps": 30},
                {"name": "uniswap_v3_005", "type": "v3",
                 "address": "0xd0b53d9277642d899df5c87a3966a349a798f224",
                 "fee_bps": 5},
                {"name": "uniswap_v3_001", "type": "v3",
                 "address": "0xb4cb800910b228ed3d0834cf79d697127bbb00e5",
                 "fee_bps": 1},
            ],
        },
    ],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_wall_ms INTEGER NOT NULL,
    ended_wall_ms INTEGER, shutdown_reason TEXT,
    hostname TEXT NOT NULL, config_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    run_id TEXT NOT NULL, block_number INTEGER NOT NULL,
    block_timestamp_s INTEGER NOT NULL, recv_wall_ms INTEGER NOT NULL,
    propagation_delay_ms INTEGER NOT NULL,
    base_fee_wei INTEGER, gas_price_wei INTEGER NOT NULL,
    l1_data_fee_wei INTEGER NOT NULL, rpc_url TEXT NOT NULL,
    PRIMARY KEY (run_id, block_number)
);
CREATE TABLE IF NOT EXISTS rpc_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, block_number INTEGER,
    rpc_url TEXT NOT NULL, method TEXT NOT NULL,
    ts_wall_ms INTEGER NOT NULL, rtt_us INTEGER, error_kind TEXT
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, block_number INTEGER NOT NULL,
    route_key TEXT NOT NULL, pair TEXT NOT NULL, direction TEXT NOT NULL,
    optimal_amount_units INTEGER NOT NULL,
    net_profit_units INTEGER NOT NULL, net_profit_micro_usd INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS opportunities (
    opp_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
    route_key TEXT NOT NULL, pair TEXT NOT NULL, direction TEXT NOT NULL,
    status TEXT NOT NULL,
    open_block INTEGER NOT NULL, close_block INTEGER,
    duration_blocks INTEGER, open_wall_ms INTEGER NOT NULL,
    close_wall_ms INTEGER, duration_ms INTEGER, close_reason TEXT,
    open_net_micro_usd INTEGER NOT NULL,
    peak_net_micro_usd INTEGER NOT NULL,
    last_net_micro_usd INTEGER NOT NULL,
    optimal_amount_units INTEGER NOT NULL, samples INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL, from_block INTEGER NOT NULL,
    to_block INTEGER NOT NULL, missed_blocks INTEGER NOT NULL
);
"""


def wall_ms() -> int:
    return int(datetime.datetime.now(datetime.timezone.utc).timestamp()
               * 1000)


def open_db(db_path: str) -> sqlite3.Connection:
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    db = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=30000")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    return db


class BaseFlashShadow:
    def __init__(self, config: dict, db_path: str, dry_run: bool = False):
        self.config = config
        self.dry_run = dry_run
        self.db = open_db(":memory:" if dry_run else db_path)
        self.rpc = RpcPool(config["rpc_urls"], config["request_timeout_ms"],
                           config["backoff_base_ms"],
                           config["backoff_max_ms"])
        self.run_id = uuid.uuid4().hex[:16]
        self.stop_event = threading.Event()
        self.last_block: Optional[int] = None
        self.blocks_processed = 0
        self.open_opportunities: Dict[str, dict] = {}
        self.pool_token_order: Dict[str, Tuple[str, str]] = {}

    # -- leitura de pools ----------------------------------------------------
    def fetch_block_state(self, block_number: int) -> dict:
        """
        Todas as leituras do bloco num único batch JSON-RPC:
        bloco, gasPrice, L1 fee e reservas/slot0 de todas as pools.
        """
        block_hex = hex(block_number)
        config = self.config
        dummy = bytes((i * 37 + 11) % 256
                      for i in range(config["assumed_tx_bytes"]))
        items = [
            ("eth_getBlockByNumber", [block_hex, False]),
            ("eth_gasPrice", []),
            ("eth_call", [{"to": config["l1_fee_oracle"],
                           "data": eth_call_data(
                               "getL1Fee(bytes)", abi_encode_uint(32),
                               abi_encode_bytes(dummy))}, block_hex]),
        ]
        pool_item_index = {}
        for pair in config["pairs"]:
            for dex in pair["dexes"]:
                address = dex["address"]
                indices = {}
                for label, signature in (
                        ("token0", "token0()"), ("token1", "token1()")):
                    indices[label] = len(items)
                    items.append(("eth_call", [
                        {"to": address, "data": eth_call_data(signature)},
                        block_hex]))
                if dex["type"] == "v2":
                    indices["reserves"] = len(items)
                    items.append(("eth_call", [
                        {"to": address,
                         "data": eth_call_data("getReserves()")},
                        block_hex]))
                elif dex["type"] == "v3":
                    indices["slot0"] = len(items)
                    items.append(("eth_call", [
                        {"to": address, "data": eth_call_data("slot0()")},
                        block_hex]))
                    indices["liquidity"] = len(items)
                    items.append(("eth_call", [
                        {"to": address,
                         "data": eth_call_data("liquidity()")},
                        block_hex]))
                pool_item_index[(pair["name"], dex["name"])] = indices

        results, rpc_url, _rtt = self.rpc.batch_call(items)
        recv_wall = wall_ms()

        def result_bytes(index):
            ok, value = results[index]
            if not ok:
                return None
            return bytes.fromhex(str(value).removeprefix("0x"))

        block_ok, block = results[0]
        if not block_ok or block is None:
            raise RpcError("block_not_found", f"bloco {block_number}")
        gas_ok, gas_price_raw = results[1]
        gas_price_wei = hex_to_int(gas_price_raw) if gas_ok else 0
        l1_raw = result_bytes(2)
        l1_data_fee_wei = decode_uint_word(l1_raw, 0) if l1_raw else 0

        pools_by_pair = {}
        for pair in config["pairs"]:
            pools = {}
            base_address = config["tokens"][pair["base_token"]][
                "address"].lower()
            for dex in pair["dexes"]:
                indices = pool_item_index[(pair["name"], dex["name"])]
                try:
                    token0 = decode_address_word(
                        result_bytes(indices["token0"]))
                    token1 = decode_address_word(
                        result_bytes(indices["token1"]))
                    if dex["type"] == "v2":
                        raw = result_bytes(indices["reserves"])
                        reserve0 = decode_uint_word(raw, 0)
                        reserve1 = decode_uint_word(raw, 1)
                    else:
                        slot0_raw = result_bytes(indices["slot0"])
                        sqrt_price_x96 = decode_uint_word(slot0_raw, 0)
                        liquidity = decode_uint_word(
                            result_bytes(indices["liquidity"]), 0)
                        reserve0, reserve1 = v3_virtual_reserves(
                            liquidity, sqrt_price_x96)
                    if token0.lower() == base_address:
                        reserve_base, reserve_quote = reserve0, reserve1
                    elif token1.lower() == base_address:
                        reserve_base, reserve_quote = reserve1, reserve0
                    else:
                        pools[dex["name"]] = None
                        continue
                    pools[dex["name"]] = {
                        "reserve_base": reserve_base,
                        "reserve_quote": reserve_quote,
                        "fee_bps": dex["fee_bps"], "name": dex["name"],
                    }
                except Exception:
                    pools[dex["name"]] = None
            pools_by_pair[pair["name"]] = pools

        return {
            "block": block, "recv_wall_ms": recv_wall,
            "gas_price_wei": gas_price_wei,
            "l1_data_fee_wei": l1_data_fee_wei,
            "pools_by_pair": pools_by_pair, "rpc_url": rpc_url,
        }

    def evaluate_block(self, pools_by_pair: dict, gas_price_wei: int,
                       l1_data_fee_wei: int) -> Dict[str, dict]:
        config = self.config
        priority_wei = config["priority_fee_gwei"] * 10**9
        gas_cost_wei = (config["gas_units_estimate"]
                        * (gas_price_wei + priority_wei)
                        + l1_data_fee_wei)
        evaluations: Dict[str, dict] = {}
        for pair in config["pairs"]:
            pools = pools_by_pair.get(pair["name"], {})
            price_base_per_quote = None
            for pool in pools.values():
                if pool and pool["reserve_quote"] > 0:
                    quote_decimals = config["tokens"][pair["quote_token"]][
                        "decimals"]
                    price_base_per_quote = (
                        pool["reserve_base"] * 10**quote_decimals
                        // pool["reserve_quote"])
                    break
            if price_base_per_quote is None:
                continue
            gas_cost_base_units = (
                gas_cost_wei * price_base_per_quote // WEI_PER_ETH)
            base_decimals = config["tokens"][pair["base_token"]]["decimals"]
            dex_names = [d["name"] for d in pair["dexes"]
                         if pools.get(d["name"])]
            for name_a in dex_names:
                for name_b in dex_names:
                    if name_a == name_b:
                        continue
                    pool_a, pool_b = pools[name_a], pools[name_b]
                    max_amount = min(
                        config["max_flash_amount_usdc_units"],
                        pool_a["reserve_base"]
                        * config["max_reserve_fraction_bps"] // BPS,
                        pool_b["reserve_base"]
                        * config["max_reserve_fraction_bps"] // BPS)
                    min_amount = config["min_flash_amount_usdc_units"]
                    if max_amount < min_amount:
                        continue
                    try:
                        best = find_optimal_flash_amount(
                            pool_a, pool_b, config["flash_loan_fee_bps"],
                            gas_cost_base_units, min_amount, max_amount)
                    except ValueError:
                        continue
                    direction = f"buy_{name_a}_sell_{name_b}"
                    key = f"{pair['name']}:{direction}"
                    evaluations[key] = {
                        "pair": pair["name"], "direction": direction,
                        "optimal_amount_units": best["amount"],
                        "net_profit_units": best["net_profit"],
                        "net_profit_micro_usd": best["net_profit"]
                        * 10**6 // 10**base_decimals,
                        "gross_profit_units": best["gross_profit"],
                        "flash_fee_units": best["flash_fee"],
                        "gas_cost_base_units": gas_cost_base_units,
                    }
        return evaluations

    def _track(self, evaluations: Dict[str, dict], block_number: int,
               now_wall: int) -> None:
        for key, ev in evaluations.items():
            profitable = ev["net_profit_units"] > 0
            open_opp = self.open_opportunities.get(key)
            if profitable and open_opp is None:
                opp_id = hashlib.sha256(
                    f"{self.run_id}:{key}:{block_number}".encode()
                ).hexdigest()[:32]
                opp = {
                    "opp_id": opp_id, "route_key": key,
                    "pair": ev["pair"], "direction": ev["direction"],
                    "open_block": block_number, "open_wall_ms": now_wall,
                    "open_net_micro_usd": ev["net_profit_micro_usd"],
                    "peak_net_micro_usd": ev["net_profit_micro_usd"],
                    "last_net_micro_usd": ev["net_profit_micro_usd"],
                    "optimal_amount_units": ev["optimal_amount_units"],
                    "samples": 1,
                }
                self.open_opportunities[key] = opp
                self.db.execute(
                    "INSERT OR IGNORE INTO opportunities VALUES "
                    "(?,?,?,?,?,'OPEN',?,NULL,NULL,?,NULL,NULL,NULL,"
                    "?,?,?,?,?)",
                    (opp_id, self.run_id, key, ev["pair"], ev["direction"],
                     block_number, now_wall, ev["net_profit_micro_usd"],
                     ev["net_profit_micro_usd"], ev["net_profit_micro_usd"],
                     ev["optimal_amount_units"], 1))
            elif profitable and open_opp is not None:
                open_opp["peak_net_micro_usd"] = max(
                    open_opp["peak_net_micro_usd"],
                    ev["net_profit_micro_usd"])
                open_opp["last_net_micro_usd"] = ev["net_profit_micro_usd"]
                open_opp["samples"] += 1
                self.db.execute(
                    "UPDATE opportunities SET peak_net_micro_usd=?, "
                    "last_net_micro_usd=?, samples=? WHERE opp_id=?",
                    (open_opp["peak_net_micro_usd"],
                     ev["net_profit_micro_usd"], open_opp["samples"],
                     open_opp["opp_id"]))
            elif not profitable and open_opp is not None:
                self._close(key, block_number, now_wall, "spread_closed")

    def _close(self, key: str, block_number: int, now_wall: int,
               reason: str) -> None:
        opp = self.open_opportunities.pop(key)
        self.db.execute(
            "UPDATE opportunities SET status='CLOSED', close_block=?, "
            "duration_blocks=?, close_wall_ms=?, duration_ms=?, "
            "close_reason=? WHERE opp_id=?",
            (block_number, block_number - opp["open_block"], now_wall,
             now_wall - opp["open_wall_ms"], reason, opp["opp_id"]))

    # -- processamento de bloco --------------------------------------------------
    def process_block(self, block_number: int) -> dict:
        state = self.fetch_block_state(block_number)
        block = state["block"]
        rpc_url = state["rpc_url"]
        recv_wall = state["recv_wall_ms"]
        block_timestamp_s = hex_to_int(block["timestamp"])
        base_fee_wei = hex_to_int(block["baseFeePerGas"]) \
            if block.get("baseFeePerGas") else None
        gas_price_wei = state["gas_price_wei"]
        l1_data_fee_wei = state["l1_data_fee_wei"]
        evaluations = self.evaluate_block(state["pools_by_pair"],
                                          gas_price_wei, l1_data_fee_wei)
        propagation_delay_ms = recv_wall - block_timestamp_s * 1000

        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "INSERT OR IGNORE INTO blocks VALUES (?,?,?,?,?,?,?,?,?)",
                (self.run_id, block_number, block_timestamp_s, recv_wall,
                 propagation_delay_ms, base_fee_wei, gas_price_wei,
                 l1_data_fee_wei, rpc_url))
            for sample in self.rpc.samples:
                self.db.execute(
                    "INSERT INTO rpc_samples "
                    "(run_id, block_number, rpc_url, method, ts_wall_ms, "
                    "rtt_us, error_kind) VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, block_number, sample["rpc_url"],
                     sample["method"], sample["ts_wall_ms"],
                     sample["rtt_us"], sample["error_kind"]))
            self.rpc.samples.clear()
            sample_every = self.config.get(
                "observation_sample_every_blocks", 1)
            if sample_every and block_number % sample_every == 0:
                for key, ev in evaluations.items():
                    self.db.execute(
                        "INSERT INTO observations "
                        "(run_id, block_number, route_key, pair, direction, "
                        "optimal_amount_units, net_profit_units, "
                        "net_profit_micro_usd) VALUES (?,?,?,?,?,?,?,?)",
                        (self.run_id, block_number, key, ev["pair"],
                         ev["direction"], ev["optimal_amount_units"],
                         ev["net_profit_units"],
                         ev["net_profit_micro_usd"]))
            self._track(evaluations, block_number, recv_wall)
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.blocks_processed += 1
        return {
            "block": block_number,
            "propagation_delay_ms": propagation_delay_ms,
            "gas_price_wei": gas_price_wei,
            "l1_data_fee_wei": l1_data_fee_wei,
            "routes_evaluated": len(evaluations),
            "best_net_micro_usd": max(
                (ev["net_profit_micro_usd"] for ev in evaluations.values()),
                default=None),
            "open_opportunities": len(self.open_opportunities),
            "rpc": rpc_url,
        }

    # -- ciclo de vida ------------------------------------------------------------
    def start_run(self) -> None:
        chain_raw, _, _ = self.rpc.call("eth_chainId", [])
        chain_id = hex_to_int(chain_raw)
        if chain_id != self.config["chain_id"]:
            raise RpcError(
                "wrong_chain",
                f"chain_id {chain_id} != esperado "
                f"{self.config['chain_id']}")
        now_wall = wall_ms()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self.db.execute(
                "UPDATE opportunities SET status='CLOSED', "
                "close_reason='restart_recovery', close_wall_ms=? "
                "WHERE status='OPEN'", (now_wall,))
            self.db.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?)",
                (self.run_id, now_wall, None, None, socket.gethostname(),
                 json.dumps(self.config, sort_keys=True)))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def finish_run(self, reason: str) -> None:
        now_wall = wall_ms()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for key in list(self.open_opportunities):
                opp = self.open_opportunities[key]
                self.db.execute(
                    "UPDATE opportunities SET status='CLOSED', "
                    "close_block=?, duration_blocks=?, close_wall_ms=?, "
                    "duration_ms=?, close_reason=? WHERE opp_id=?",
                    (self.last_block,
                     (self.last_block or opp["open_block"])
                     - opp["open_block"],
                     now_wall, now_wall - opp["open_wall_ms"], reason,
                     opp["opp_id"]))
            self.open_opportunities.clear()
            self.db.execute(
                "UPDATE runs SET ended_wall_ms=?, shutdown_reason=? "
                "WHERE run_id=?", (now_wall, reason, self.run_id))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.rpc.close()

    def request_stop(self, *_args) -> None:
        self.stop_event.set()

    def run(self, max_blocks: int = 0, poll_ms: Optional[int] = None,
            log: bool = True) -> int:
        poll = poll_ms if poll_ms is not None else self.config["poll_ms"]
        self.start_run()
        reason = "max_blocks_reached" if max_blocks else "signal"
        try:
            while not self.stop_event.is_set():
                try:
                    latest_raw, _, _ = self.rpc.call("eth_blockNumber", [])
                    latest = hex_to_int(latest_raw)
                except RpcError as exc:
                    if log:
                        print(json.dumps(
                            {"error": exc.kind, "detail": str(exc)},
                            sort_keys=True), flush=True)
                    self._drain_samples_without_block()
                    self.stop_event.wait(poll / 1000)
                    continue
                if self.last_block is None:
                    self.last_block = latest - 1
                if latest > self.last_block:
                    first = self.last_block + 1
                    # Processa blocos em sequência; se o atraso for grande,
                    # registra o gap e processa só os últimos 5.
                    if latest - first + 1 > 5:
                        gap_to = latest - 5
                        self.db.execute("BEGIN IMMEDIATE")
                        try:
                            self.db.execute(
                                "INSERT INTO gaps VALUES (NULL,?,?,?,?)",
                                (self.run_id, first, gap_to,
                                 gap_to - first + 1))
                            self.db.execute("COMMIT")
                        except BaseException:
                            self.db.execute("ROLLBACK")
                            raise
                        first = gap_to + 1
                    for block_number in range(first, latest + 1):
                        if self.stop_event.is_set():
                            break
                        try:
                            summary = self.process_block(block_number)
                            if log:
                                print(json.dumps(summary, sort_keys=True),
                                      flush=True)
                        except RpcError as exc:
                            if log:
                                print(json.dumps(
                                    {"block": block_number,
                                     "error": exc.kind,
                                     "detail": str(exc)},
                                    sort_keys=True), flush=True)
                            self._drain_samples_without_block()
                        self.last_block = block_number
                        if max_blocks and \
                                self.blocks_processed >= max_blocks:
                            break
                    if max_blocks and self.blocks_processed >= max_blocks:
                        break
                self.stop_event.wait(poll / 1000)
            if self.stop_event.is_set():
                reason = "signal"
        finally:
            self.finish_run(reason)
        return self.blocks_processed

    def _drain_samples_without_block(self) -> None:
        if not self.rpc.samples:
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for sample in self.rpc.samples:
                self.db.execute(
                    "INSERT INTO rpc_samples "
                    "(run_id, block_number, rpc_url, method, ts_wall_ms, "
                    "rtt_us, error_kind) VALUES (?,?,?,?,?,?,?)",
                    (self.run_id, None, sample["rpc_url"],
                     sample["method"], sample["ts_wall_ms"],
                     sample["rtt_us"], sample["error_kind"]))
            self.rpc.samples.clear()
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise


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
    parser.add_argument("--config", default=None)
    parser.add_argument("--db", default="output/base_shadow.db")
    parser.add_argument("--max-blocks", type=int, default=0,
                        help="0 = contínuo (daemon)")
    parser.add_argument("--poll-ms", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true",
                        help="banco em memória, nada é persistido")
    args = parser.parse_args(argv)
    config = load_config(args.config)
    runner = BaseFlashShadow(config, args.db, dry_run=args.dry_run)
    signal.signal(signal.SIGINT, runner.request_stop)
    signal.signal(signal.SIGTERM, runner.request_stop)
    blocks = runner.run(max_blocks=args.max_blocks, poll_ms=args.poll_ms)
    print(f"encerrado limpo após {blocks} blocos "
          f"(run_id={runner.run_id}, dry_run={args.dry_run})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
