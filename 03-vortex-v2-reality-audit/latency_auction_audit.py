#!/usr/bin/env python3
"""
PROJECT VORTEX v2 — Missão 1: latência real de CPU + guerra de leilão.

1) Mede com time.perf_counter_ns() a latência REAL nesta máquina de:
   - detecção de candidatas (enumeração 2/3-hop + poda por spot);
   - cálculo de optimal_amount_in da melhor rota;
   - simulação da execução atômica;
   - pipeline completo (scan_opportunities do v1 + execução atômica).
   Reporta p50/p95/p99 em microssegundos inteiros (e ms formatado).

2) Matriz de sensibilidade (Monte Carlo determinístico, seed fixa):
   priority_fee ∈ {10%, 50%, 70%, 85%, 95%} do lucro pós-gas
   × latência de rede ∈ {5, 50, 150, 300} ms.
   - Lucro bruto por oportunidade: distribuição EMPÍRICA das 131 execuções
     shadow do Vortex v1 (data/v1_gross_profits.json, extraída do ledger).
   - Janela de competição (tempo até um concorrente fechar a oportunidade):
     mistura declarada — 50% fecha em 150 ms, 35% em 400 ms, 15% em 2000 ms.
   - Chegar dentro da janela: ganha (bruto - gas) * (1 - priority_share).
   - Chegar atrasado: transação reverte e perde o gas da tentativa (25 USDC).
   - Mesmos sorteios em todas as células (common random numbers).

Dinheiro sempre em inteiros (unidades mínimas do v1; 1 USDC = 1e6).
Tempo é medido em ns inteiros; ms só aparece formatado como texto.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from typing import Callable, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from vortex_core import (  # noqa: E402
    UNIT, VortexConfig, default_pools, enumerate_routes,
    execute_route_atomic, find_optimal_amount, route_spot_product,
    scan_opportunities,
)

GAS_COST = 50 * UNIT
FAILED_GAS_COST = 25 * UNIT
PRIORITY_SHARES_BPS = [1_000, 5_000, 7_000, 8_500, 9_500]
NETWORK_LATENCIES_MS = [5, 50, 150, 300]
# Mistura de janelas de competição: (probabilidade em bps, janela ms)
WINDOW_MIXTURE = [(5_000, 150), (3_500, 400), (1_500, 2_000)]


def percentile_us(samples_ns: List[int], pct: int) -> int:
    """Percentil nearest-rank, em microssegundos inteiros."""
    ordered = sorted(samples_ns)
    rank = max(1, (pct * len(ordered) + 99) // 100)
    return ordered[rank - 1] // 1_000


def ms_str(us: int) -> str:
    return f"{us // 1000}.{us % 1000:03d}"


def benchmark(fn: Callable[[], object], iterations: int,
              warmup: int = 20) -> dict:
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(iterations):
        start = time.perf_counter_ns()
        fn()
        samples.append(time.perf_counter_ns() - start)
    result = {}
    for pct in (50, 95, 99):
        us = percentile_us(samples, pct)
        result[f"p{pct}_us"] = us
        result[f"p{pct}_ms"] = ms_str(us)
    result["iterations"] = iterations
    result["min_us"] = min(samples) // 1_000
    result["max_us"] = max(samples) // 1_000
    return result


def measure_cpu_latency(iterations: int = 300) -> dict:
    """Cenário determinístico: pools do v1 com desbalanceamento de 3%."""
    config = VortexConfig()
    pools = default_pools()
    pools["DEX_A:USDC/TOKEN_X"].apply_swap("USDC", 90_000 * UNIT)
    balance = 10_000_000 * UNIT

    def detect_candidates():
        routes = enumerate_routes(pools, config.base_token, max_hops=3)
        return [r for r in routes if route_spot_product(pools, r) > 1]

    candidates = scan_opportunities(pools, config, balance)
    best = candidates[0]

    def optimal():
        return find_optimal_amount(
            pools, best["route"], config.max_trade,
            config.gas_cost, config.priority_fee_bps)

    def atomic_sim():
        working = {pid: p.clone() for pid, p in pools.items()}
        return execute_route_atomic(working, best["route"],
                                    best["amount_in"])

    def full_pipeline():
        found = scan_opportunities(pools, config, balance)
        top = found[0]
        working = {pid: p.clone() for pid, p in pools.items()}
        return execute_route_atomic(working, top["route"],
                                    top["amount_in"])

    return {
        "scenario": "pools v1 (9 pools/3 DEXs) + swap de desbalanceamento "
                    "de 90.000 USDC em DEX_A:USDC/TOKEN_X",
        "best_route": best["route_label"],
        "candidates_found": len(candidates),
        "detect_candidates_2hop_3hop": benchmark(detect_candidates,
                                                  iterations),
        "optimal_amount_in_best_route": benchmark(optimal, iterations),
        "atomic_execution_simulation": benchmark(atomic_sim, iterations),
        "full_pipeline_scan_plus_atomic": benchmark(full_pipeline,
                                                    iterations),
        "method": "time.perf_counter_ns(), percentil nearest-rank, "
                  f"{iterations} iterações após 20 de warmup, nesta máquina",
    }


def draw_window_ms(rng: random.Random) -> int:
    roll = rng.randrange(10_000)
    cumulative = 0
    for prob_bps, window in WINDOW_MIXTURE:
        cumulative += prob_bps
        if roll < cumulative:
            return window
    return WINDOW_MIXTURE[-1][1]


def simulate_cell(gross_samples: List[int], priority_bps: int,
                  network_ms: int, cpu_ms_x1000: int,
                  attempts: int, seed: int) -> dict:
    """
    Uma célula da matriz. cpu_ms_x1000 = latência de CPU em milésimos de ms
    (inteiro, vinda do p50 medido em microssegundos).
    """
    rng = random.Random(seed)
    total_latency_x1000 = network_ms * 1000 + cpu_ms_x1000
    wins = 0
    total_net = 0
    total_priority_paid = 0
    total_failed_gas = 0
    for _ in range(attempts):
        gross = gross_samples[rng.randrange(len(gross_samples))]
        window_ms = draw_window_ms(rng)
        if total_latency_x1000 < window_ms * 1000:
            post_gas = gross - GAS_COST
            if post_gas <= 0:
                # Racional: nem tenta (não deveria ocorrer na amostra v1,
                # cujo bruto mínimo executado foi > gas).
                continue
            priority = post_gas * priority_bps // 10_000
            total_net += post_gas - priority
            total_priority_paid += priority
            wins += 1
        else:
            total_net -= FAILED_GAS_COST
            total_failed_gas += FAILED_GAS_COST
    reverts = attempts - wins
    return {
        "priority_share_bps": priority_bps,
        "network_latency_ms": network_ms,
        "attempts": attempts,
        "wins": wins,
        "reverts_late": reverts,
        "win_rate_bps": wins * 10_000 // attempts,
        "total_net_units": total_net,
        "mean_net_per_attempt_units": total_net // attempts,
        "total_priority_paid_units": total_priority_paid,
        "total_failed_gas_units": total_failed_gas,
        "profitable": total_net > 0,
    }


def breakeven_gross_units(priority_bps: int, win_rate_bps: int) -> int:
    """
    Bruto mínimo para EV >= 0:
      p*(bruto-gas)*(1-tip) >= (1-p)*failed_gas
      bruto >= gas + (1-p)*failed_gas / (p*(1-tip))
    Retorna -1 se win_rate == 0 (nenhum bruto salva).
    """
    if win_rate_bps <= 0:
        return -1
    numerator = (10_000 - win_rate_bps) * FAILED_GAS_COST * 10_000
    denominator = win_rate_bps * (10_000 - priority_bps)
    return GAS_COST + (numerator + denominator - 1) // denominator


def run_audit(gross_path: str, attempts: int = 20_000,
              seed: int = 42) -> dict:
    with open(gross_path, encoding="utf-8") as handle:
        gross_data = json.load(handle)
    gross_samples = [int(g) for g in gross_data["gross_profit_units"]]

    cpu = measure_cpu_latency()
    cpu_p50_us = cpu["full_pipeline_scan_plus_atomic"]["p50_us"]

    matrix = []
    for priority_bps in PRIORITY_SHARES_BPS:
        for network_ms in NETWORK_LATENCIES_MS:
            cell = simulate_cell(gross_samples, priority_bps, network_ms,
                                 cpu_p50_us, attempts, seed)
            cell["breakeven_gross_units"] = breakeven_gross_units(
                priority_bps, cell["win_rate_bps"])
            matrix.append(cell)

    # Cenários puros de janela (sem mistura): win rate determinístico.
    pure_windows = []
    for window_ms in (150, 400, 2_000):
        for network_ms in NETWORK_LATENCIES_MS:
            total_x1000 = network_ms * 1000 + cpu_p50_us
            pure_windows.append({
                "window_ms": window_ms,
                "network_latency_ms": network_ms,
                "arrives_in_time": total_x1000 < window_ms * 1000,
            })

    ordered = sorted(gross_samples)
    return {
        "cpu_latency_measured": cpu,
        "cpu_p50_used_in_matrix_us": cpu_p50_us,
        "assumptions": {
            "gas_cost_units": GAS_COST,
            "failed_gas_cost_units": FAILED_GAS_COST,
            "window_mixture": [
                {"prob_bps": p, "window_ms": w} for p, w in WINDOW_MIXTURE],
            "attempts_per_cell": attempts,
            "seed": seed,
            "gross_distribution": {
                "source": gross_data.get("source", gross_path),
                "n": len(gross_samples),
                "min_units": ordered[0],
                "median_units": ordered[len(ordered) // 2],
                "mean_units": sum(gross_samples) // len(gross_samples),
                "max_units": ordered[-1],
            },
            "note": "priority fee não compra velocidade neste modelo; ela "
                    "só divide o lucro pós-gas. Chegar atrasado reverte e "
                    "perde o gas da tentativa.",
        },
        "matrix": matrix,
        "pure_window_scenarios": pure_windows,
    }


def print_matrix(report: dict) -> None:
    print("Latência de CPU medida (p50/p95/p99 em ms):")
    cpu = report["cpu_latency_measured"]
    for key in ("detect_candidates_2hop_3hop",
                "optimal_amount_in_best_route",
                "atomic_execution_simulation",
                "full_pipeline_scan_plus_atomic"):
        b = cpu[key]
        print(f"  {key}: {b['p50_ms']} / {b['p95_ms']} / {b['p99_ms']}")
    print("\nMatriz: lucro líquido médio por tentativa (USDC) "
          "[linhas=priority, colunas=rede ms]")
    header = "priority\\rede " + " ".join(
        f"{ms:>10}ms" for ms in NETWORK_LATENCIES_MS)
    print(header)
    cells = {(c["priority_share_bps"], c["network_latency_ms"]): c
             for c in report["matrix"]}
    for priority_bps in PRIORITY_SHARES_BPS:
        row = f"{priority_bps // 100:>12}% "
        for network_ms in NETWORK_LATENCIES_MS:
            mean_units = cells[(priority_bps, network_ms)][
                "mean_net_per_attempt_units"]
            sign = "-" if mean_units < 0 else " "
            row += f" {sign}{abs(mean_units) / UNIT:>9.2f} "
        print(row)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gross-data", default="data/v1_gross_profits.json")
    parser.add_argument("--output", default="output/latency_matrix.json")
    parser.add_argument("--attempts", type=int, default=20_000)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    report = run_audit(args.gross_data, attempts=args.attempts,
                       seed=args.seed)
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    print_matrix(report)
    print(f"\nsalvo em {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
