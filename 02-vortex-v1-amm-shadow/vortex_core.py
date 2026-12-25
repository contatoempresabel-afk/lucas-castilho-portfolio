#!/usr/bin/env python3
"""
PROJECT VORTEX v1.0 — Searcher de arbitragem e auditoria on-chain (shadow/replay).

Núcleo operacional local, somente biblioteca padrão do Python + SQLite.

Propriedades garantidas pelo desenho:
  * ZERO float para tokens, reservas, taxas, gas e lucro: toda a matemática
    monetária usa inteiros exatos (unidades mínimas do token).
  * AMM Constant Product (x * y = k) com a fórmula exata da Uniswap V2.
  * Arbitragem atômica 2-hop e 3-hop com busca do tamanho ótimo de entrada.
  * Detecção DEFENSIVA de padrões sandwich (auditoria de mempool) e cálculo
    exato do prejuízo da vítima. Nenhum ataque é gerado contra usuários reais:
    os padrões sandwich existem apenas nos blocos sintéticos do gerador, para
    testar o detector.
  * Modo shadow: nenhuma transação real é assinada ou enviada; nenhum dinheiro
    real é gasto; nenhuma chave privada é usada.
  * Ledger SQLite com BEGIN IMMEDIATE e idempotência por hash de bloco.
  * Replay determinístico a partir de JSONL: duas execuções independentes
    chegam exatamente ao mesmo saldo final e ao mesmo hash de relatório.

Uso:
  python3 vortex_core.py demo     --output-dir output --blocks 500 --seed 42
  python3 vortex_core.py generate --output output/events.jsonl
  python3 vortex_core.py replay   --input output/events.jsonl \
                                  --db output/vortex_ledger.db \
                                  --report output/shadow_report.json
  python3 vortex_core.py quote --amount-in 1000000 --reserve-in 3000000000000 \
                               --reserve-out 1000000000 --fee-bps 30
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import random
import sqlite3
import sys
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

BPS_DENOMINATOR = 10_000
UNIT = 1_000_000  # 1 token inteiro = 1_000_000 unidades mínimas (modelo local)


# ---------------------------------------------------------------------------
# Erros
# ---------------------------------------------------------------------------
class VortexError(Exception):
    """Erro base do Vortex."""


class InvalidSwap(VortexError):
    """Swap inválido (valor zero, token desconhecido, parâmetros ruins)."""


class InsufficientLiquidity(VortexError):
    """Pool sem liquidez suficiente para o swap pedido."""


class Reverted(VortexError):
    """Execução atômica revertida integralmente (sem alterar reservas)."""


def _require_int(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidSwap(f"{name} deve ser inteiro exato, recebido: {value!r}")
    return value


# ---------------------------------------------------------------------------
# FASE 1 — Motor AMM exato (zero float)
# ---------------------------------------------------------------------------
def get_amount_out(amount_in: int, reserve_in: int, reserve_out: int,
                   fee_bps: int) -> int:
    """
    Saída exata de um swap Constant Product, fórmula da Uniswap V2,
    arredondamento para baixo (floor). Tudo em inteiros.

        amount_in_with_fee = amount_in * (10000 - fee_bps)
        amount_out = amount_in_with_fee * reserve_out
                     // (reserve_in * 10000 + amount_in_with_fee)
    """
    _require_int("amount_in", amount_in)
    _require_int("reserve_in", reserve_in)
    _require_int("reserve_out", reserve_out)
    _require_int("fee_bps", fee_bps)
    if amount_in <= 0:
        raise InvalidSwap("amount_in deve ser > 0 (swap de valor zero proibido)")
    if reserve_in <= 0 or reserve_out <= 0:
        raise InsufficientLiquidity("pool sem liquidez (reserva zero)")
    if not (0 <= fee_bps < BPS_DENOMINATOR):
        raise InvalidSwap("fee_bps fora do intervalo [0, 10000)")
    amount_in_with_fee = amount_in * (BPS_DENOMINATOR - fee_bps)
    numerator = amount_in_with_fee * reserve_out
    denominator = reserve_in * BPS_DENOMINATOR + amount_in_with_fee
    amount_out = numerator // denominator  # floor, como na Uniswap V2
    if amount_out <= 0:
        raise InsufficientLiquidity("amount_out calculado é zero (poeira)")
    if amount_out >= reserve_out:
        raise InsufficientLiquidity("amount_out drenaria a pool")
    return amount_out


def get_amount_in(amount_out: int, reserve_in: int, reserve_out: int,
                  fee_bps: int) -> int:
    """
    Entrada exata necessária para receber `amount_out`, arredondamento para
    cima (ceil), como na Uniswap V2 (divisão inteira + 1).
    """
    _require_int("amount_out", amount_out)
    _require_int("reserve_in", reserve_in)
    _require_int("reserve_out", reserve_out)
    _require_int("fee_bps", fee_bps)
    if amount_out <= 0:
        raise InvalidSwap("amount_out deve ser > 0")
    if reserve_in <= 0 or reserve_out <= 0:
        raise InsufficientLiquidity("pool sem liquidez (reserva zero)")
    if amount_out >= reserve_out:
        raise InsufficientLiquidity("amount_out >= reserve_out (impossível)")
    if not (0 <= fee_bps < BPS_DENOMINATOR):
        raise InvalidSwap("fee_bps fora do intervalo [0, 10000)")
    numerator = reserve_in * amount_out * BPS_DENOMINATOR
    denominator = (reserve_out - amount_out) * (BPS_DENOMINATOR - fee_bps)
    return numerator // denominator + 1  # ceil


@dataclass
class Pool:
    pool_id: str
    dex: str
    token0: str
    token1: str
    reserve0: int
    reserve1: int
    fee_bps: int = 30

    def __post_init__(self) -> None:
        for name in ("reserve0", "reserve1", "fee_bps"):
            _require_int(name, getattr(self, name))
        if self.reserve0 <= 0 or self.reserve1 <= 0:
            raise InsufficientLiquidity(f"pool {self.pool_id} sem liquidez")
        if self.token0 == self.token1:
            raise InvalidSwap("pool com token0 == token1")

    @property
    def k(self) -> int:
        return self.reserve0 * self.reserve1

    def clone(self) -> "Pool":
        return copy.deepcopy(self)

    def other_token(self, token_in: str) -> str:
        if token_in == self.token0:
            return self.token1
        if token_in == self.token1:
            return self.token0
        raise InvalidSwap(f"token {token_in} não existe na pool {self.pool_id}")

    def reserves_for(self, token_in: str) -> Tuple[int, int]:
        """(reserve_in, reserve_out) para um swap que entra com token_in."""
        if token_in == self.token0:
            return self.reserve0, self.reserve1
        if token_in == self.token1:
            return self.reserve1, self.reserve0
        raise InvalidSwap(f"token {token_in} não existe na pool {self.pool_id}")

    def quote(self, token_in: str, amount_in: int) -> int:
        reserve_in, reserve_out = self.reserves_for(token_in)
        return get_amount_out(amount_in, reserve_in, reserve_out, self.fee_bps)

    def apply_swap(self, token_in: str, amount_in: int,
                   amount_out_min: int = 0) -> int:
        """
        Aplica o swap mutando as reservas. Verifica o invariante
        k_depois >= k_antes. Se amount_out < amount_out_min, reverte sem
        tocar nas reservas.
        """
        _require_int("amount_out_min", amount_out_min)
        amount_out = self.quote(token_in, amount_in)
        if amount_out < amount_out_min:
            raise Reverted(
                f"slippage: amount_out={amount_out} < min={amount_out_min}")
        k_before = self.k
        if token_in == self.token0:
            self.reserve0 += amount_in
            self.reserve1 -= amount_out
        else:
            self.reserve1 += amount_in
            self.reserve0 -= amount_out
        if self.reserve0 <= 0 or self.reserve1 <= 0:
            raise InsufficientLiquidity("reserva zerada após swap")
        if self.k < k_before:
            raise VortexError("INVARIANTE VIOLADO: k_depois < k_antes")
        return amount_out

    def to_dict(self) -> dict:
        return {
            "pool_id": self.pool_id, "dex": self.dex,
            "token0": self.token0, "token1": self.token1,
            "reserve0": self.reserve0, "reserve1": self.reserve1,
            "fee_bps": self.fee_bps,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Pool":
        return cls(
            pool_id=data["pool_id"], dex=data["dex"],
            token0=data["token0"], token1=data["token1"],
            reserve0=int(data["reserve0"]), reserve1=int(data["reserve1"]),
            fee_bps=int(data["fee_bps"]),
        )


# Uma rota é uma tupla de hops: (pool_id, token_in, token_out)
Hop = Tuple[str, str, str]
Route = Tuple[Hop, ...]


def simulate_route(pools: Dict[str, Pool], route: Route,
                   amount_in: int) -> Tuple[int, List[int]]:
    """
    Simula a rota sem mutar nenhuma pool (reservas virtuais locais).
    Retorna (amount_out_final, [amount de cada hop]).
    """
    _require_int("amount_in", amount_in)
    if amount_in <= 0:
        raise InvalidSwap("amount_in deve ser > 0")
    virtual: Dict[str, List[int]] = {}
    amounts: List[int] = []
    current = amount_in
    for pool_id, token_in, token_out in route:
        pool = pools[pool_id]
        if pool_id not in virtual:
            virtual[pool_id] = [pool.reserve0, pool.reserve1]
        if pool.other_token(token_in) != token_out:
            raise InvalidSwap(f"hop inválido na pool {pool_id}")
        reserves = virtual[pool_id]
        if token_in == pool.token0:
            reserve_in, reserve_out = reserves[0], reserves[1]
        else:
            reserve_in, reserve_out = reserves[1], reserves[0]
        out = get_amount_out(current, reserve_in, reserve_out, pool.fee_bps)
        if token_in == pool.token0:
            reserves[0] += current
            reserves[1] -= out
        else:
            reserves[1] += current
            reserves[0] -= out
        amounts.append(out)
        current = out
    return current, amounts


def route_fingerprint(pools: Dict[str, Pool], route: Route) -> str:
    """Hash do estado (reservas) das pools da rota, para detectar mudança."""
    state = []
    for pool_id, _tin, _tout in route:
        pool = pools[pool_id]
        state.append([pool_id, pool.reserve0, pool.reserve1])
    canonical = json.dumps(state, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def execute_route_atomic(pools: Dict[str, Pool], route: Route, amount_in: int,
                         amount_out_min: int = 0,
                         expected_fingerprint: Optional[str] = None) -> int:
    """
    Executa a rota atomicamente sobre cópias; só confirma nas pools reais se
    TODOS os hops e o amount_out_min passarem. Qualquer falha reverte
    integralmente: nenhuma reserva é alterada.

    Se `expected_fingerprint` for dado e o estado atual das pools da rota
    tiver mudado desde a detecção, reverte (proteção contra mudança de
    estado antes da inclusão no bloco).
    """
    if expected_fingerprint is not None:
        current = route_fingerprint(pools, route)
        if current != expected_fingerprint:
            raise Reverted("estado da pool mudou antes da inclusão (fingerprint)")
    working = {pid: pool.clone() for pid, pool in pools.items()}
    current_amount = amount_in
    for pool_id, token_in, _token_out in route:
        current_amount = working[pool_id].apply_swap(token_in, current_amount)
    if current_amount < amount_out_min:
        raise Reverted(
            f"amount_out={current_amount} < amount_out_min={amount_out_min}")
    # Commit: copia as reservas das cópias de volta para as pools reais.
    for pool_id, pool in working.items():
        pools[pool_id].reserve0 = pool.reserve0
        pools[pool_id].reserve1 = pool.reserve1
    return current_amount


# ---------------------------------------------------------------------------
# FASE 2 — Detecção de arbitragem 2-hop e 3-hop + tamanho ótimo
# ---------------------------------------------------------------------------
@dataclass
class VortexConfig:
    base_token: str = "USDC"
    gas_cost: int = 50 * UNIT                 # 50 USDC por execução
    failed_gas_cost: int = 25 * UNIT          # custo de tentativa revertida
    priority_fee_bps: int = 1_000             # 10% do lucro bruto ao builder
    max_trade: int = 500_000 * UNIT           # teto por operação (500k USDC)
    starting_balance: int = 10_000_000 * UNIT  # capital shadow (10M USDC)
    max_slippage_bps: int = 50                # 0,50% nas próprias ordens


def profit_breakdown(pools: Dict[str, Pool], route: Route, amount_in: int,
                     gas_cost: int, priority_fee_bps: int) -> dict:
    """
    Lucro exato de uma rota para um amount_in dado, já descontando taxas das
    pools (embutidas no AMM), gas e gorjeta ao builder. Tudo inteiro.
    """
    amount_out, hop_amounts = simulate_route(pools, route, amount_in)
    # gross = lucro bruto (antes de gas e gorjeta); as taxas das pools já
    # estão embutidas no amount_out. net = gross - gas - priority_fee.
    gross = amount_out - amount_in
    profit_after_gas = gross - gas_cost
    priority_fee = (profit_after_gas * priority_fee_bps // BPS_DENOMINATOR) \
        if profit_after_gas > 0 else 0
    net = gross - gas_cost - priority_fee
    return {
        "amount_in": amount_in,
        "amount_out": amount_out,
        "hop_amounts": hop_amounts,
        "gross_profit": gross,
        "gas_cost": gas_cost,
        "priority_fee": priority_fee,
        "net_profit": net,
    }


def find_optimal_amount(pools: Dict[str, Pool], route: Route,
                        max_amount_in: int, gas_cost: int,
                        priority_fee_bps: int,
                        min_amount_in: int = 1) -> dict:
    """
    Encontra o amount_in que maximiza o lucro líquido.

    A função de lucro de uma rota AMM é côncava/unimodal (a saída é côncava
    na entrada), portanto:
      * intervalos pequenos (<= 60_000) são resolvidos por força bruta exata;
      * intervalos grandes usam busca ternária inteira + varredura local do
        trecho final, com cache de avaliações.
    Retorna o melhor breakdown encontrado (net_profit pode ser <= 0; quem
    chama decide rejeitar).
    """
    if max_amount_in < min_amount_in:
        raise InvalidSwap("intervalo de busca vazio")
    cache: Dict[int, int] = {}

    def net_profit(amount: int) -> int:
        if amount not in cache:
            try:
                amount_out, _ = simulate_route(pools, route, amount)
                gross = amount_out - amount
                after_gas = gross - gas_cost
                priority = (after_gas * priority_fee_bps // BPS_DENOMINATOR) \
                    if after_gas > 0 else 0
                cache[amount] = gross - gas_cost - priority
            except (InsufficientLiquidity, InvalidSwap):
                cache[amount] = -gas_cost - amount
        return cache[amount]

    def breakdown_or_fallback(amount: int) -> dict:
        try:
            return profit_breakdown(pools, route, amount,
                                    gas_cost, priority_fee_bps)
        except (InsufficientLiquidity, InvalidSwap):
            return {"amount_in": amount, "amount_out": 0, "hop_amounts": [],
                    "gross_profit": -amount, "gas_cost": gas_cost,
                    "priority_fee": 0, "net_profit": -gas_cost - amount}

    lo, hi = min_amount_in, max_amount_in
    if hi - lo <= 60_000:
        best_amount = max(range(lo, hi + 1), key=net_profit)
        return breakdown_or_fallback(best_amount)

    # Busca ternária inteira sobre função unimodal.
    while hi - lo > 3:
        third = (hi - lo) // 3
        m1 = lo + third
        m2 = hi - third
        if net_profit(m1) < net_profit(m2):
            lo = m1 + 1
        else:
            hi = m2 - 1
    candidates = list(range(lo, hi + 1)) + [min_amount_in, max_amount_in]
    best_amount = max(candidates, key=net_profit)

    # Refinamento local ao redor do ótimo (absorve platôs de arredondamento).
    window = 32
    for amount in range(max(min_amount_in, best_amount - window),
                        min(max_amount_in, best_amount + window) + 1):
        if net_profit(amount) > net_profit(best_amount):
            best_amount = amount
    return breakdown_or_fallback(best_amount)


def route_spot_product(pools: Dict[str, Pool], route: Route) -> Fraction:
    """
    Produto exato das taxas marginais (spot, já com fee) ao longo da rota.
    Se <= 1, nenhum amount_in pode lucrar antes do gas: poda segura.
    """
    product = Fraction(1, 1)
    for pool_id, token_in, _token_out in route:
        pool = pools[pool_id]
        reserve_in, reserve_out = pool.reserves_for(token_in)
        product *= Fraction(
            reserve_out * (BPS_DENOMINATOR - pool.fee_bps),
            reserve_in * BPS_DENOMINATOR,
        )
    return product


def enumerate_routes(pools: Dict[str, Pool], base_token: str,
                     max_hops: int = 3) -> List[Route]:
    """Enumera ciclos de 2 e 3 hops que começam e terminam no token base."""
    routes: List[Route] = []

    def dfs(current_token: str, hops: List[Hop], used_pools: set,
            visited_tokens: set) -> None:
        if len(hops) >= 2 and current_token == base_token:
            routes.append(tuple(hops))
            return
        if len(hops) >= max_hops:
            return
        for pool in pools.values():
            if pool.pool_id in used_pools:
                continue
            if current_token not in (pool.token0, pool.token1):
                continue
            next_token = pool.other_token(current_token)
            if next_token != base_token and next_token in visited_tokens:
                continue
            if next_token == base_token and len(hops) < 1:
                continue
            dfs(next_token,
                hops + [(pool.pool_id, current_token, next_token)],
                used_pools | {pool.pool_id},
                visited_tokens | {next_token})

    dfs(base_token, [], set(), {base_token})
    # Apenas ciclos fechados de 2 ou 3 hops.
    return [r for r in routes if 2 <= len(r) <= max_hops
            and r[-1][2] == base_token]


def route_label(route: Route) -> str:
    tokens = [route[0][1]] + [hop[2] for hop in route]
    pools = [hop[0] for hop in route]
    return " -> ".join(tokens) + " via " + ",".join(pools)


def scan_opportunities(pools: Dict[str, Pool], config: VortexConfig,
                       balance: int) -> List[dict]:
    """
    Varre todas as rotas 2/3-hop, poda as sem edge spot, otimiza o tamanho
    das demais e devolve as candidatas ordenadas por lucro líquido estimado
    (desc). Candidatas com net <= 0 são devolvidas marcadas para o ledger
    registrar o descarte (armadilhas de spread).
    """
    candidates: List[dict] = []
    for route in enumerate_routes(pools, config.base_token, max_hops=3):
        if route_spot_product(pools, route) <= 1:
            continue  # sem edge nem antes do gas
        first_pool = pools[route[0][0]]
        reserve_in, _ = first_pool.reserves_for(route[0][1])
        max_amount = min(config.max_trade, balance, reserve_in // 2)
        if max_amount < 1:
            continue
        best = find_optimal_amount(
            pools, route, max_amount, config.gas_cost,
            config.priority_fee_bps)
        candidates.append({
            "route": route,
            "route_label": route_label(route),
            "hops": len(route),
            **best,
            "fingerprint": route_fingerprint(pools, route),
        })
    candidates.sort(key=lambda c: c["net_profit"], reverse=True)
    return candidates


# ---------------------------------------------------------------------------
# FASE 3 — Detecção defensiva de sandwich + proteção das próprias ordens
# ---------------------------------------------------------------------------
def amount_out_min_from_quote(quoted_out: int, max_slippage_bps: int) -> int:
    """amount_out_min rigoroso a partir da cotação e do slippage máximo."""
    _require_int("quoted_out", quoted_out)
    _require_int("max_slippage_bps", max_slippage_bps)
    if quoted_out <= 0:
        raise InvalidSwap("quoted_out deve ser > 0")
    if not (0 <= max_slippage_bps < BPS_DENOMINATOR):
        raise InvalidSwap("max_slippage_bps fora de [0, 10000)")
    return quoted_out * (BPS_DENOMINATOR - max_slippage_bps) // BPS_DENOMINATOR


def execute_swap_protected(pool: Pool, token_in: str, amount_in: int,
                           quoted_out: int, max_slippage_bps: int) -> int:
    """
    Executa um swap próprio com proteção de slippage: se a saída real ficar
    abaixo de amount_out_min, reverte integralmente (pool intacta).
    """
    minimum = amount_out_min_from_quote(quoted_out, max_slippage_bps)
    working = pool.clone()
    amount_out = working.apply_swap(token_in, amount_in,
                                    amount_out_min=minimum)
    pool.reserve0 = working.reserve0
    pool.reserve1 = working.reserve1
    return amount_out


def detect_sandwich(pools: Dict[str, Pool],
                    txs: Sequence[dict]) -> Tuple[List[dict],
                                                  Dict[str, Pool],
                                                  List[dict]]:
    """
    Auditoria defensiva de uma sequência ordenada de transações.

    Detecta o padrão: front-run (ator A, mesma pool e direção da vítima),
    vítima (ator V != A), back-run (ator A, direção oposta). Calcula o
    prejuízo exato da vítima comparando a saída real com a saída contrafactual
    (vítima executando sobre o estado imediatamente anterior ao front-run).

    Não gera nem envia ataques: apenas audita/simula sobre cópias.
    Retorna (padrões, pools_finais, resultados_por_tx).
    """
    working = {pid: pool.clone() for pid, pool in pools.items()}
    results: List[dict] = []
    # Estado da pool imediatamente antes de cada tx (para o contrafactual).
    pre_state: List[Tuple[int, int]] = []

    for tx in txs:
        pool = working[tx["pool_id"]]
        pre_state.append((pool.reserve0, pool.reserve1))
        try:
            amount_out = pool.apply_swap(
                tx["token_in"], int(tx["amount_in"]),
                amount_out_min=int(tx.get("amount_out_min", 0)))
            results.append({**tx, "status": "executed",
                            "amount_out": amount_out})
        except Reverted:
            results.append({**tx, "status": "reverted", "amount_out": 0})

    patterns: List[dict] = []
    seen = set()
    for j, victim in enumerate(txs):
        if results[j]["status"] != "executed":
            continue
        victim_pool = pools[victim["pool_id"]]
        victim_out_token = victim_pool.other_token(victim["token_in"])
        # Front-run: tx anterior mais recente, mesma pool/direção, outro ator.
        front_idx = None
        for i in range(j - 1, -1, -1):
            cand = txs[i]
            if (cand["pool_id"] == victim["pool_id"]
                    and cand["token_in"] == victim["token_in"]
                    and cand["actor"] != victim["actor"]
                    and results[i]["status"] == "executed"):
                front_idx = i
                break
        if front_idx is None:
            continue
        attacker = txs[front_idx]["actor"]
        # Back-run: primeira tx posterior do mesmo ator, direção oposta.
        back_idx = None
        for k in range(j + 1, len(txs)):
            cand = txs[k]
            if (cand["pool_id"] == victim["pool_id"]
                    and cand["actor"] == attacker
                    and cand["token_in"] == victim_out_token
                    and results[k]["status"] == "executed"):
                back_idx = k
                break
        if back_idx is None:
            continue
        key = (front_idx, j, back_idx)
        if key in seen:
            continue
        seen.add(key)
        # Contrafactual: vítima sobre o estado anterior ao front-run.
        reserve0, reserve1 = pre_state[front_idx]
        if victim["token_in"] == victim_pool.token0:
            cf_reserve_in, cf_reserve_out = reserve0, reserve1
        else:
            cf_reserve_in, cf_reserve_out = reserve1, reserve0
        counterfactual_out = get_amount_out(
            int(victim["amount_in"]), cf_reserve_in, cf_reserve_out,
            victim_pool.fee_bps)
        actual_out = results[j]["amount_out"]
        loss = counterfactual_out - actual_out
        if loss <= 0:
            continue  # padrão formal sem prejuízo não é reportado
        loss_bps = loss * BPS_DENOMINATOR // counterfactual_out
        patterns.append({
            "pool_id": victim["pool_id"],
            "attacker": attacker,
            "victim": victim["actor"],
            "front_tx_id": txs[front_idx]["tx_id"],
            "victim_tx_id": victim["tx_id"],
            "back_tx_id": txs[back_idx]["tx_id"],
            "victim_amount_in": int(victim["amount_in"]),
            "victim_token_in": victim["token_in"],
            "victim_token_out": victim_out_token,
            "counterfactual_out": counterfactual_out,
            "actual_out": actual_out,
            "victim_loss": loss,
            "victim_loss_bps": loss_bps,
        })
    return patterns, working, results


# ---------------------------------------------------------------------------
# Universo padrão de pools (múltiplas DEXs, preços iniciais consistentes)
# ---------------------------------------------------------------------------
def default_pools() -> Dict[str, Pool]:
    """
    Preços de referência: WETH = 3.000 USDC, TOKEN_X = 2 USDC,
    WBTC = 60.000 USDC. Liquidez variando por DEX; DEX_C cobra 5 bps.
    """
    def usdc(amount: int) -> int:
        return amount * UNIT

    pools = [
        Pool("DEX_A:USDC/WETH", "DEX_A", "USDC", "WETH",
             usdc(3_000_000), 1_000 * UNIT, 30),
        Pool("DEX_B:USDC/WETH", "DEX_B", "USDC", "WETH",
             usdc(1_500_000), 500 * UNIT, 30),
        Pool("DEX_C:USDC/WETH", "DEX_C", "USDC", "WETH",
             usdc(900_000), 300 * UNIT, 5),
        Pool("DEX_A:USDC/TOKEN_X", "DEX_A", "USDC", "TOKEN_X",
             usdc(3_000_000), 1_500_000 * UNIT, 30),
        Pool("DEX_B:USDC/TOKEN_X", "DEX_B", "USDC", "TOKEN_X",
             usdc(2_000_000), 1_000_000 * UNIT, 30),
        Pool("DEX_A:WETH/TOKEN_X", "DEX_A", "WETH", "TOKEN_X",
             1_000 * UNIT, 1_500_000 * UNIT, 30),
        Pool("DEX_B:WETH/TOKEN_X", "DEX_B", "WETH", "TOKEN_X",
             400 * UNIT, 600_000 * UNIT, 30),
        Pool("DEX_A:USDC/WBTC", "DEX_A", "USDC", "WBTC",
             usdc(3_000_000), 50 * UNIT, 30),
        Pool("DEX_B:USDC/WBTC", "DEX_B", "USDC", "WBTC",
             usdc(1_800_000), 30 * UNIT, 30),
    ]
    return {pool.pool_id: pool for pool in pools}


# ---------------------------------------------------------------------------
# Gerador determinístico de blocos sintéticos (seed fixa)
# ---------------------------------------------------------------------------
def _block_hash(block: dict) -> str:
    canonical = json.dumps(
        {k: v for k, v in block.items() if k != "block_hash"},
        separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def generate_events(blocks: int = 500, seed: int = 42) -> List[dict]:
    """
    Gera [gênese, bloco_1, ..., bloco_N] de forma determinística.

    Conteúdo por bloco:
      * 1-4 swaps normais de usuários (0,05%-0,30% da reserva de entrada);
      * a cada 10 blocos, um desbalanceamento brusco (1,5%-3,0%) numa pool,
        criando oportunidade real de arbitragem 2-hop/3-hop;
      * a cada 25 blocos (fora dos múltiplos de 10), uma armadilha: spread
        aparente pequeno (0,10%-0,20%) que vira prejuízo após taxas e gas;
      * 5 padrões sandwich inseridos em blocos igualmente espaçados, apenas
        para testar o detector defensivo;
      * a cada 70 blocos, `race=True`: um concorrente altera o estado antes
        da inclusão, forçando a reversão atômica da tentativa shadow.
    """
    rng = random.Random(seed)
    gen_pools = default_pools()
    events: List[dict] = [{
        "type": "genesis",
        "pools": [pool.to_dict() for pool in gen_pools.values()],
    }]
    sandwich_blocks = {int((i + 1) * blocks / 6) for i in range(5)} \
        if blocks >= 30 else set()
    pool_ids = sorted(gen_pools.keys())
    tx_counter = 0

    def make_tx(actor: str, pool_id: str, token_in: str, amount_in: int,
                kind: str) -> dict:
        nonlocal tx_counter
        tx_counter += 1
        return {
            "tx_id": f"tx-{tx_counter:06d}", "actor": actor,
            "pool_id": pool_id, "token_in": token_in,
            "amount_in": int(amount_in), "amount_out_min": 0, "kind": kind,
        }

    def apply_to_generator(tx: dict) -> int:
        pool = gen_pools[tx["pool_id"]]
        try:
            return pool.apply_swap(tx["token_in"], tx["amount_in"])
        except VortexError:
            return 0

    for block_no in range(1, blocks + 1):
        txs: List[dict] = []

        if block_no in sandwich_blocks:
            pool_id = "DEX_A:USDC/TOKEN_X"
            pool = gen_pools[pool_id]
            front_amount = pool.reserve0 * 200 // BPS_DENOMINATOR   # 2%
            victim_amount = pool.reserve0 * 100 // BPS_DENOMINATOR  # 1%
            front = make_tx("attacker_sim", pool_id, "USDC",
                            front_amount, "sandwich_front")
            front_out = apply_to_generator(front)
            victim = make_tx("victim_sim", pool_id, "USDC",
                             victim_amount, "sandwich_victim")
            apply_to_generator(victim)
            back = make_tx("attacker_sim", pool_id, "TOKEN_X",
                           max(front_out, 1), "sandwich_back")
            apply_to_generator(back)
            txs.extend([front, victim, back])

        for _ in range(rng.randint(1, 4)):
            pool_id = rng.choice(pool_ids)
            pool = gen_pools[pool_id]
            token_in = rng.choice([pool.token0, pool.token1])
            reserve_in, _ = pool.reserves_for(token_in)
            amount = max(reserve_in * rng.randint(5, 30) // BPS_DENOMINATOR, 1)
            tx = make_tx(f"user-{rng.randint(1, 40)}", pool_id, token_in,
                         amount, "normal")
            apply_to_generator(tx)
            txs.append(tx)

        if block_no % 10 == 0:
            pool_id = rng.choice(pool_ids)
            pool = gen_pools[pool_id]
            token_in = rng.choice([pool.token0, pool.token1])
            reserve_in, _ = pool.reserves_for(token_in)
            amount = reserve_in * rng.randint(150, 300) // BPS_DENOMINATOR
            tx = make_tx("whale", pool_id, token_in, amount, "imbalance")
            apply_to_generator(tx)
            txs.append(tx)
        elif block_no % 25 == 0:
            pool_id = rng.choice(pool_ids)
            pool = gen_pools[pool_id]
            token_in = rng.choice([pool.token0, pool.token1])
            reserve_in, _ = pool.reserves_for(token_in)
            amount = reserve_in * rng.randint(10, 20) // BPS_DENOMINATOR
            tx = make_tx("trap", pool_id, token_in, amount, "trap")
            apply_to_generator(tx)
            txs.append(tx)

        block = {
            "type": "block",
            "block_id": block_no,
            "txs": txs,
            "race": (block_no % 70 == 0),
        }
        block["block_hash"] = _block_hash(block)
        events.append(block)
    return events


def write_jsonl(events: Iterable[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for event in events:
            handle.write(json.dumps(event, sort_keys=True) + "\n")


def read_jsonl(path: str) -> List[dict]:
    events = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


# ---------------------------------------------------------------------------
# FASE 4 — Ledger SQLite, modo shadow e replay determinístico
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pools_current (
    pool_id TEXT PRIMARY KEY, dex TEXT NOT NULL,
    token0 TEXT NOT NULL, token1 TEXT NOT NULL,
    reserve0 INTEGER NOT NULL, reserve1 INTEGER NOT NULL,
    fee_bps INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
    block_id INTEGER PRIMARY KEY,
    block_hash TEXT NOT NULL UNIQUE,
    race INTEGER NOT NULL,
    tx_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS pool_snapshots (
    block_id INTEGER NOT NULL, pool_id TEXT NOT NULL, phase TEXT NOT NULL,
    reserve0 INTEGER NOT NULL, reserve1 INTEGER NOT NULL,
    PRIMARY KEY (block_id, pool_id, phase)
);
CREATE TABLE IF NOT EXISTS opportunities (
    opp_id TEXT PRIMARY KEY,
    block_id INTEGER NOT NULL,
    route_label TEXT NOT NULL, hops INTEGER NOT NULL,
    amount_in INTEGER NOT NULL, amount_out INTEGER NOT NULL,
    gross_profit INTEGER NOT NULL,
    gas_cost INTEGER NOT NULL, priority_fee INTEGER NOT NULL,
    estimated_net INTEGER NOT NULL, realized_net INTEGER NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sandwich_patterns (
    pattern_id TEXT PRIMARY KEY,
    block_id INTEGER NOT NULL, pool_id TEXT NOT NULL,
    attacker TEXT NOT NULL, victim TEXT NOT NULL,
    victim_tx_id TEXT NOT NULL,
    counterfactual_out INTEGER NOT NULL, actual_out INTEGER NOT NULL,
    victim_loss INTEGER NOT NULL, victim_loss_bps INTEGER NOT NULL
);
"""


class VortexEngine:
    """
    Motor shadow: processa blocos, audita sandwich, detecta e 'executa'
    arbitragens apenas na simulação local, registrando tudo no SQLite.
    Idempotente por block_hash: reprocessar um bloco não duplica nada.
    """

    def __init__(self, db_path: str = ":memory:",
                 config: Optional[VortexConfig] = None,
                 genesis_pools: Optional[Dict[str, Pool]] = None):
        self.config = config or VortexConfig()
        # isolation_level=None: transações controladas manualmente
        # (BEGIN IMMEDIATE / COMMIT / ROLLBACK explícitos).
        self.db = sqlite3.connect(db_path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()
        row = self.db.execute(
            "SELECT value FROM meta WHERE key='balance'").fetchone()
        if row is None:
            self.pools = genesis_pools or default_pools()
            self.balance = self.config.starting_balance
            self._persist_state()
        else:
            self.balance = int(row["value"])
            self.pools = {}
            for r in self.db.execute("SELECT * FROM pools_current"):
                pool = Pool(r["pool_id"], r["dex"], r["token0"], r["token1"],
                            r["reserve0"], r["reserve1"], r["fee_bps"])
                self.pools[pool.pool_id] = pool

    # -- persistência ------------------------------------------------------
    def _persist_state(self) -> None:
        self.db.execute(
            "INSERT INTO meta(key, value) VALUES('balance', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(self.balance),))
        self.db.execute("DELETE FROM pools_current")
        self.db.executemany(
            "INSERT INTO pools_current VALUES (?,?,?,?,?,?,?)",
            [(p.pool_id, p.dex, p.token0, p.token1,
              p.reserve0, p.reserve1, p.fee_bps)
             for p in self.pools.values()])

    def _snapshot(self, block_id: int, phase: str,
                  pools: Dict[str, Pool]) -> None:
        self.db.executemany(
            "INSERT OR IGNORE INTO pool_snapshots VALUES (?,?,?,?,?)",
            [(block_id, p.pool_id, phase, p.reserve0, p.reserve1)
             for p in pools.values()])

    # -- processamento de bloco --------------------------------------------
    def process_block(self, block: dict) -> dict:
        block_id = int(block["block_id"])
        block_hash = block.get("block_hash") or _block_hash(block)
        txs = block.get("txs", [])
        race = bool(block.get("race", False))

        self.db.execute("BEGIN IMMEDIATE")
        try:
            existing = self.db.execute(
                "SELECT block_id FROM blocks WHERE block_hash=?",
                (block_hash,)).fetchone()
            if existing is not None:
                self.db.execute("COMMIT")
                return {"block_id": block_id, "duplicate": True,
                        "opportunities": 0, "sandwich": 0,
                        "executed": 0, "reverted": 0}

            working = {pid: p.clone() for pid, p in self.pools.items()}
            new_balance = self.balance
            self._snapshot(block_id, "before", working)

            # 1) Aplica as txs do bloco auditando sandwich (defensivo).
            patterns, working, _results = detect_sandwich(working, txs)
            for pattern in patterns:
                pattern_id = hashlib.sha256(
                    f"{block_hash}:{pattern['victim_tx_id']}".encode()
                ).hexdigest()
                self.db.execute(
                    "INSERT OR IGNORE INTO sandwich_patterns VALUES "
                    "(?,?,?,?,?,?,?,?,?,?)",
                    (pattern_id, block_id, pattern["pool_id"],
                     pattern["attacker"], pattern["victim"],
                     pattern["victim_tx_id"], pattern["counterfactual_out"],
                     pattern["actual_out"], pattern["victim_loss"],
                     pattern["victim_loss_bps"]))

            # 2) Varre arbitragens 2/3-hop com tamanho ótimo.
            candidates = scan_opportunities(working, self.config,
                                            new_balance)
            best = candidates[0] if candidates and \
                candidates[0]["net_profit"] > 0 else None
            executed = reverted = 0

            for candidate in candidates:
                status: str
                realized_net = 0
                gas_charged = 0
                priority_charged = 0
                if best is not None and candidate is best:
                    route = candidate["route"]
                    if race:
                        # Concorrente altera o estado antes da inclusão:
                        # swap na primeira pool da rota, mesma direção.
                        first_pool_id, first_token_in, _ = route[0]
                        competitor_amount = max(candidate["amount_in"] // 2, 1)
                        try:
                            working[first_pool_id].apply_swap(
                                first_token_in, competitor_amount)
                        except VortexError:
                            pass
                    minimum_out = (candidate["amount_in"]
                                   + candidate["gas_cost"]
                                   + candidate["priority_fee"] + 1)
                    try:
                        execute_route_atomic(
                            working, route, candidate["amount_in"],
                            amount_out_min=minimum_out,
                            expected_fingerprint=candidate["fingerprint"])
                        status = "executed"
                        realized_net = candidate["net_profit"]
                        gas_charged = candidate["gas_cost"]
                        priority_charged = candidate["priority_fee"]
                        new_balance += realized_net
                        executed += 1
                    except Reverted:
                        # Reversão atômica: reservas da rota intactas;
                        # registra apenas o custo da tentativa falhada.
                        status = "reverted_state_change"
                        gas_charged = self.config.failed_gas_cost
                        realized_net = -gas_charged
                        new_balance += realized_net
                        reverted += 1
                elif candidate["net_profit"] <= 0:
                    status = "discarded_insufficient_profit"
                else:
                    status = "discarded_not_selected"

                opp_id = hashlib.sha256(
                    f"{block_hash}:{candidate['route_label']}:"
                    f"{candidate['amount_in']}".encode()).hexdigest()
                self.db.execute(
                    "INSERT OR IGNORE INTO opportunities VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (opp_id, block_id, candidate["route_label"],
                     candidate["hops"], candidate["amount_in"],
                     candidate["amount_out"], candidate["gross_profit"],
                     gas_charged, priority_charged,
                     candidate["net_profit"], realized_net, status))

            self._snapshot(block_id, "after", working)
            self.db.execute(
                "INSERT INTO blocks VALUES (?,?,?,?)",
                (block_id, block_hash, 1 if race else 0, len(txs)))

            # Commit do estado em memória + persistência, na mesma transação.
            self.pools = working
            self.balance = new_balance
            self._persist_state()
            self.db.execute("COMMIT")
            return {"block_id": block_id, "duplicate": False,
                    "opportunities": len(candidates),
                    "sandwich": len(patterns),
                    "executed": executed, "reverted": reverted}
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # -- relatório ----------------------------------------------------------
    def report(self) -> dict:
        def scalar(sql: str) -> int:
            row = self.db.execute(sql).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

        by_status = {
            row["status"]: int(row["n"])
            for row in self.db.execute(
                "SELECT status, COUNT(*) AS n FROM opportunities "
                "GROUP BY status")
        }
        executed = by_status.get("executed", 0)
        reverted = by_status.get("reverted_state_change", 0)
        attempts = executed + reverted
        report = {
            "blocks_processed": scalar("SELECT COUNT(*) FROM blocks"),
            "starting_balance": self.config.starting_balance,
            "final_balance": self.balance,
            "net_profit_total": self.balance - self.config.starting_balance,
            "opportunities_total": scalar(
                "SELECT COUNT(*) FROM opportunities"),
            "opportunities_by_status": by_status,
            "executed_2hop": scalar(
                "SELECT COUNT(*) FROM opportunities "
                "WHERE status='executed' AND hops=2"),
            "executed_3hop": scalar(
                "SELECT COUNT(*) FROM opportunities "
                "WHERE status='executed' AND hops=3"),
            "gross_profit_executed": scalar(
                "SELECT COALESCE(SUM(gross_profit),0) FROM opportunities "
                "WHERE status='executed'"),
            "gas_cost_total": scalar(
                "SELECT COALESCE(SUM(gas_cost),0) FROM opportunities"),
            "priority_fees_total": scalar(
                "SELECT COALESCE(SUM(priority_fee),0) FROM opportunities"),
            "hit_rate_bps": (executed * BPS_DENOMINATOR // attempts)
                            if attempts else 0,
            "sandwich_patterns_detected": scalar(
                "SELECT COUNT(*) FROM sandwich_patterns"),
            "sandwich_victim_loss_total": scalar(
                "SELECT COALESCE(SUM(victim_loss),0) "
                "FROM sandwich_patterns"),
            "final_pools": [self.pools[pid].to_dict()
                            for pid in sorted(self.pools)],
        }
        canonical = json.dumps(report, separators=(",", ":"), sort_keys=True)
        report["report_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
        return report

    def close(self) -> None:
        self.db.close()


def replay_events(events: List[dict], db_path: str = ":memory:",
                  config: Optional[VortexConfig] = None) -> dict:
    """Replay determinístico: gênese + blocos -> relatório final."""
    genesis_pools = None
    blocks = []
    for event in events:
        if event.get("type") == "genesis":
            genesis_pools = {
                p["pool_id"]: Pool.from_dict(p) for p in event["pools"]}
        elif event.get("type") == "block":
            blocks.append(event)
    engine = VortexEngine(db_path=db_path, config=config,
                          genesis_pools=genesis_pools)
    try:
        for block in sorted(blocks, key=lambda b: int(b["block_id"])):
            engine.process_block(block)
        return engine.report()
    finally:
        engine.close()


def run_demo(output_dir: str, blocks: int = 500, seed: int = 42) -> dict:
    os.makedirs(output_dir, exist_ok=True)
    events = generate_events(blocks=blocks, seed=seed)
    events_path = os.path.join(output_dir, "events.jsonl")
    write_jsonl(events, events_path)

    db_path = os.path.join(output_dir, "vortex_ledger.db")
    if os.path.exists(db_path):
        os.remove(db_path)
    report = replay_events(events, db_path=db_path)

    # Segunda execução independente (banco em memória) para provar
    # determinismo: mesmo saldo final, mesmo hash, 0 diferenças.
    report_again = replay_events(events, db_path=":memory:")
    report["determinism_check"] = {
        "second_run_final_balance": report_again["final_balance"],
        "second_run_report_hash": report_again["report_hash"],
        "balance_difference": report["final_balance"]
                              - report_again["final_balance"],
        "hashes_equal": report["report_hash"]
                        == report_again["report_hash"],
    }
    report_path = os.path.join(output_dir, "shadow_report.json")
    with open(report_path, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    return report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="vortex_core",
        description="PROJECT VORTEX — arbitragem/liquidação shadow e "
                    "auditoria defensiva de sandwich (sem dinheiro real).")
    sub = parser.add_subparsers(dest="command")

    p_demo = sub.add_parser("demo", help="gera, executa shadow e reporta")
    p_demo.add_argument("--output-dir", default="output")
    p_demo.add_argument("--blocks", type=int, default=500)
    p_demo.add_argument("--seed", type=int, default=42)

    p_gen = sub.add_parser("generate", help="gera eventos JSONL sintéticos")
    p_gen.add_argument("--output", default="output/events.jsonl")
    p_gen.add_argument("--blocks", type=int, default=500)
    p_gen.add_argument("--seed", type=int, default=42)

    p_rep = sub.add_parser("replay", help="replay determinístico de JSONL")
    p_rep.add_argument("--input", required=True)
    p_rep.add_argument("--db", default="output/vortex_ledger.db")
    p_rep.add_argument("--report", default="output/shadow_report.json")

    p_quote = sub.add_parser("quote", help="cotação AMM exata (inteiros)")
    p_quote.add_argument("--amount-in", type=int, required=True)
    p_quote.add_argument("--reserve-in", type=int, required=True)
    p_quote.add_argument("--reserve-out", type=int, required=True)
    p_quote.add_argument("--fee-bps", type=int, default=30)

    args = parser.parse_args(argv)
    command = args.command or "demo"

    if command == "demo":
        output_dir = getattr(args, "output_dir", "output")
        blocks = getattr(args, "blocks", 500)
        seed = getattr(args, "seed", 42)
        report = run_demo(output_dir, blocks=blocks, seed=seed)
        summary = {k: v for k, v in report.items() if k != "final_pools"}
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    if command == "generate":
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        events = generate_events(blocks=args.blocks, seed=args.seed)
        write_jsonl(events, args.output)
        print(f"{len(events) - 1} blocos gerados em {args.output}")
        return 0
    if command == "replay":
        events = read_jsonl(args.input)
        if os.path.exists(args.db):
            os.remove(args.db)
        os.makedirs(os.path.dirname(args.db) or ".", exist_ok=True)
        report = replay_events(events, db_path=args.db)
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
        summary = {k: v for k, v in report.items() if k != "final_pools"}
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0
    if command == "quote":
        amount_out = get_amount_out(args.amount_in, args.reserve_in,
                                    args.reserve_out, args.fee_bps)
        print(json.dumps({"amount_in": args.amount_in,
                          "amount_out": amount_out,
                          "fee_bps": args.fee_bps}, indent=2))
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
