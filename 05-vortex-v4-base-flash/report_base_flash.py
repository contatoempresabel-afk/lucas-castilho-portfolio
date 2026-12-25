#!/usr/bin/env python3
"""
Relatório auditável do Base Flash Shadow (lê o SQLite coletado no VPS).

Blocos processados/perdidos, erros e RTT p50/p95/p99 por RPC, atraso de
propagação, oportunidades e distribuição de duração em blocos, lucro
hipotético após flash fee + gas L2 + L1 fee sob tips de 0/50/70/85/95%
e veredito objetivo. Inteiros exatos (micro-USD, microssegundos, ms).

Uso: python3 report_base_flash.py --db output/base_shadow.db \
         --json-out output/base_report.json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import List, Optional

TIP_SCENARIOS_BPS = [0, 5_000, 7_000, 8_500, 9_500]


def percentile_int(values: List[int], pct: int) -> Optional[int]:
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, (pct * len(ordered) + 99) // 100)
    return ordered[rank - 1]


def ms_str(us: Optional[int]) -> str:
    if us is None:
        return "n/a"
    return f"{us // 1000}.{us % 1000:03d}"


def build_report(db_path: str) -> dict:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        runs = [dict(r) for r in db.execute(
            "SELECT run_id, started_wall_ms, ended_wall_ms, "
            "shutdown_reason, hostname FROM runs "
            "ORDER BY started_wall_ms")]
        blocks = db.execute(
            "SELECT COUNT(*) AS n, MIN(block_number) AS first_block, "
            "MAX(block_number) AS last_block FROM blocks").fetchone()
        gaps = db.execute(
            "SELECT COALESCE(SUM(missed_blocks),0) AS missed, "
            "COUNT(*) AS gap_events FROM gaps").fetchone()
        delays = [r["propagation_delay_ms"] for r in db.execute(
            "SELECT propagation_delay_ms FROM blocks")]

        errors = {row["error_kind"]: row["n"] for row in db.execute(
            "SELECT error_kind, COUNT(*) AS n FROM rpc_samples "
            "WHERE error_kind IS NOT NULL GROUP BY error_kind")}
        latency = {}
        for row in db.execute(
                "SELECT DISTINCT rpc_url FROM rpc_samples"):
            url = row["rpc_url"]
            samples = db.execute(
                "SELECT rtt_us, error_kind FROM rpc_samples "
                "WHERE rpc_url=?", (url,)).fetchall()
            rtts = [s["rtt_us"] for s in samples
                    if s["rtt_us"] is not None
                    and s["error_kind"] is None]
            failures = sum(1 for s in samples
                           if s["error_kind"] is not None)
            latency[url] = {
                "samples": len(samples),
                "ok_samples": len(rtts),
                "failures": failures,
                "error_rate_bps": failures * 10_000 // len(samples)
                                  if samples else 0,
                "p50_us": percentile_int(rtts, 50),
                "p95_us": percentile_int(rtts, 95),
                "p99_us": percentile_int(rtts, 99),
            }

        opps = [dict(r) for r in db.execute(
            "SELECT * FROM opportunities ORDER BY open_block")]
        closed = [o for o in opps if o["status"] == "CLOSED"
                  and o["duration_blocks"] is not None]
        durations = [o["duration_blocks"] for o in closed]
        buckets = {
            "1_block": sum(1 for d in durations if d <= 1),
            "2_to_3_blocks": sum(1 for d in durations if 2 <= d <= 3),
            "4_to_10_blocks": sum(1 for d in durations if 4 <= d <= 10),
            "gt_10_blocks": sum(1 for d in durations if d > 10),
        }
        hypothetical = {}
        for tip_bps in TIP_SCENARIOS_BPS:
            hypothetical[f"tip_{tip_bps // 100}pct"] = {
                "at_open_net_micro_usd": sum(
                    max(o["open_net_micro_usd"], 0)
                    * (10_000 - tip_bps) // 10_000 for o in closed),
                "at_peak_net_micro_usd": sum(
                    max(o["peak_net_micro_usd"], 0)
                    * (10_000 - tip_bps) // 10_000 for o in closed),
            }

        best_observation = db.execute(
            "SELECT MAX(net_profit_micro_usd) AS best FROM observations"
        ).fetchone()["best"]
        median_duration = percentile_int(durations, 50)
        net_at_70 = hypothetical["tip_70pct"]["at_open_net_micro_usd"]
        if not closed:
            verdict = ("sem oportunidades líquidas fechadas no período: "
                       "após flash fee + gas L2 + L1 fee, o spread entre "
                       "as DEXs não pagou")
        elif len(closed) >= 10 and median_duration is not None \
                and median_duration >= 2 and net_at_70 > 0:
            verdict = ("viável neste VPS: janelas medianas >= 2 blocos e "
                       "líquido positivo mesmo com tip de 70%")
        elif median_duration is not None and median_duration >= 1 \
                and net_at_70 > 0:
            verdict = ("marginal: janelas curtas; só execução no bloco "
                       "seguinte e oportunidades grandes pagam")
        else:
            verdict = ("fechado no mesmo bloco por bots mais rápidos: "
                       "janela mediana < 1 bloco ou líquido some com "
                       "tip de 70%")

        return {
            "runs": runs,
            "blocks_processed": blocks["n"],
            "first_block": blocks["first_block"],
            "last_block": blocks["last_block"],
            "missed_blocks_in_gaps": gaps["missed"],
            "gap_events": gaps["gap_events"],
            "propagation_delay_ms_percentiles": {
                "p50": percentile_int(delays, 50),
                "p95": percentile_int(delays, 95),
                "p99": percentile_int(delays, 99),
            },
            "errors_by_kind": errors,
            "latency_by_rpc": latency,
            "opportunities_total": len(opps),
            "opportunities_open_now": sum(
                1 for o in opps if o["status"] == "OPEN"),
            "opportunities_closed": len(closed),
            "duration_block_buckets": buckets,
            "duration_blocks_percentiles": {
                "p50": median_duration,
                "p95": percentile_int(durations, 95),
                "max": max(durations) if durations else None,
            },
            "best_observation_net_micro_usd": best_observation,
            "hypothetical_profit_by_tip": hypothetical,
            "verdict": verdict,
            "notes": [
                "Líquido já desconta flash loan fee, gas L2 estimado e "
                "L1 data fee estimada via GasPriceOracle.getL1Fee.",
                "Pools V3 usam reservas virtuais do tick atual "
                "(aproximação dentro do range).",
                "Shadow somente-leitura: nenhum lucro foi realizado.",
                "Atraso de propagação de blocos processados em backlog "
                "(após gap/erro) inclui o tempo de recuperação, não só "
                "a propagação da rede.",
            ],
        }
    finally:
        db.close()


def print_text(report: dict) -> None:
    print("=== VORTEX BASE FLASH — RELATÓRIO SHADOW ===")
    print(f"blocos processados: {report['blocks_processed']} "
          f"({report['first_block']}..{report['last_block']}) | "
          f"perdidos em gaps: {report['missed_blocks_in_gaps']} | "
          f"erros: {report['errors_by_kind']}")
    delays = report["propagation_delay_ms_percentiles"]
    print(f"atraso de propagação ms p50/p95/p99: "
          f"{delays['p50']}/{delays['p95']}/{delays['p99']}")
    print("\nRTT por RPC (ms):")
    for url, lat in report["latency_by_rpc"].items():
        print(f"  {url}: p50={ms_str(lat['p50_us'])} "
              f"p95={ms_str(lat['p95_us'])} p99={ms_str(lat['p99_us'])} "
              f"amostras={lat['samples']} erro={lat['error_rate_bps']}bps")
    print(f"\nOportunidades: total={report['opportunities_total']} "
          f"fechadas={report['opportunities_closed']} "
          f"abertas agora={report['opportunities_open_now']}")
    print(f"Duração em blocos: {report['duration_block_buckets']} | "
          f"percentis: {report['duration_blocks_percentiles']}")
    print(f"Melhor observação líquida (micro-USD): "
          f"{report['best_observation_net_micro_usd']}")
    print("\nLucro hipotético por tip (micro-USD):")
    for scenario, values in report["hypothetical_profit_by_tip"].items():
        print(f"  {scenario}: abertura={values['at_open_net_micro_usd']} "
              f"pico={values['at_peak_net_micro_usd']}")
    print(f"\nVEREDITO: {report['verdict']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="output/base_shadow.db")
    parser.add_argument("--json-out", default=None)
    args = parser.parse_args()
    if not os.path.exists(args.db):
        print(f"banco não encontrado: {args.db}", file=sys.stderr)
        return 2
    report = build_report(args.db)
    print_text(report)
    if args.json_out:
        os.makedirs(os.path.dirname(args.json_out) or ".", exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, sort_keys=True)
        print(f"\nJSON salvo em {args.json_out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
