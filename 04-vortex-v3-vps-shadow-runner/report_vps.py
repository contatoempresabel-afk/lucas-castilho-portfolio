#!/usr/bin/env python3
"""
Relatório auditável do Shadow Runner (lê o SQLite coletado no VPS).

Imprime texto e, opcionalmente, grava JSON com: uptime, ciclos, erros,
latência p50/p95/p99 por endpoint, oportunidades abertas/fechadas,
distribuição de duração das janelas, lucro hipotético por cenário de
tip e veredito objetivo. Dinheiro em inteiros (micro-USD); percentis
nearest-rank sobre microssegundos/milissegundos inteiros.

Uso: python3 report_vps.py --db output/shadow.db --json-out output/report.json
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import List, Optional

TIP_SCENARIOS_BPS = [0, 5_000, 7_000, 8_500]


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
            "shutdown_reason, hostname FROM runs ORDER BY started_wall_ms")]
        cycles = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(endpoints_ok),0) AS ok, "
            "COALESCE(SUM(endpoints_failed),0) AS failed, "
            "MIN(started_wall_ms) AS first_ms, "
            "MAX(started_wall_ms) AS last_ms FROM cycles").fetchone()

        errors = {row["error_kind"]: row["n"] for row in db.execute(
            "SELECT error_kind, COUNT(*) AS n FROM latency_samples "
            "WHERE error_kind IS NOT NULL GROUP BY error_kind")}

        latency = {}
        endpoints = [r["endpoint"] for r in db.execute(
            "SELECT DISTINCT endpoint FROM latency_samples")]
        for endpoint in sorted(endpoints):
            rows = db.execute(
                "SELECT rtt_us, error_kind FROM latency_samples "
                "WHERE endpoint=?", (endpoint,)).fetchall()
            rtts = [r["rtt_us"] for r in rows
                    if r["rtt_us"] is not None
                    and r["error_kind"] is None]
            failures = sum(1 for r in rows if r["error_kind"] is not None)
            latency[endpoint] = {
                "samples": len(rows),
                "ok_samples": len(rtts),
                "failures": failures,
                "error_rate_bps": failures * 10_000 // len(rows)
                                  if rows else 0,
                "p50_us": percentile_int(rtts, 50),
                "p95_us": percentile_int(rtts, 95),
                "p99_us": percentile_int(rtts, 99),
            }

        opps = [dict(r) for r in db.execute(
            "SELECT * FROM opportunities ORDER BY opened_wall_ms")]
        closed = [o for o in opps if o["status"] == "CLOSED"
                  and o["duration_ms"] is not None]
        durations = [o["duration_ms"] for o in closed]
        buckets = {
            "lt_200ms": sum(1 for d in durations if d < 200),
            "200ms_to_1s": sum(1 for d in durations if 200 <= d < 1_000),
            "1s_to_5s": sum(1 for d in durations if 1_000 <= d < 5_000),
            "gt_5s": sum(1 for d in durations if d >= 5_000),
        }
        by_kind = {}
        for opp in opps:
            by_kind[opp["kind"]] = by_kind.get(opp["kind"], 0) + 1

        # Lucro hipotético: uma execução por janela fechada, no líquido de
        # abertura (conservador) e no pico (limite superior). Tip é uma
        # fração do líquido positivo entregue ao builder/competição.
        hypothetical = {}
        for tip_bps in TIP_SCENARIOS_BPS:
            open_total = sum(
                max(o["open_net_micro"], 0) * (10_000 - tip_bps) // 10_000
                for o in closed)
            peak_total = sum(
                max(o["peak_net_micro"], 0) * (10_000 - tip_bps) // 10_000
                for o in closed)
            hypothetical[f"tip_{tip_bps // 100}pct"] = {
                "at_open_net_micro": open_total,
                "at_peak_net_micro": peak_total,
            }

        uptime_ms = 0
        for run in runs:
            if run["ended_wall_ms"]:
                uptime_ms += run["ended_wall_ms"] - run["started_wall_ms"]
        wall_span_ms = None
        if cycles["first_ms"] is not None and cycles["last_ms"] is not None:
            wall_span_ms = cycles["last_ms"] - cycles["first_ms"]

        median_duration = percentile_int(durations, 50)
        net_at_70 = hypothetical["tip_70pct"]["at_open_net_micro"]
        if not closed:
            verdict = ("sem oportunidades líquidas fechadas no período: "
                       "spread líquido não apareceu ou não fechou")
        elif len(closed) >= 10 and median_duration is not None \
                and median_duration >= 1_000 and net_at_70 > 0:
            verdict = ("competitivo a partir deste VPS: janelas medianas "
                       ">= 1s e líquido positivo mesmo com tip de 70%")
        elif median_duration is not None and median_duration >= 200 \
                and net_at_70 > 0:
            verdict = ("marginal: janelas medianas entre 200ms e 1s; só "
                       "oportunidades grandes e execução rápida pagam")
        else:
            verdict = ("fechado rápido demais: janela mediana < 200ms "
                       "ou líquido some com tip de 70%")

        return {
            "runs": runs,
            "uptime_ms_completed_runs": uptime_ms,
            "wall_span_cycles_ms": wall_span_ms,
            "cycles_completed": cycles["n"],
            "endpoint_calls_ok": cycles["ok"],
            "endpoint_calls_failed": cycles["failed"],
            "errors_by_kind": errors,
            "latency_by_endpoint": latency,
            "opportunities_total": len(opps),
            "opportunities_open_now": sum(
                1 for o in opps if o["status"] == "OPEN"),
            "opportunities_closed": len(closed),
            "opportunities_by_kind": by_kind,
            "duration_buckets": buckets,
            "duration_ms_percentiles": {
                "p50": median_duration,
                "p95": percentile_int(durations, 95),
                "p99": percentile_int(durations, 99),
                "max": max(durations) if durations else None,
            },
            "hypothetical_profit_by_tip": hypothetical,
            "verdict": verdict,
            "notes": [
                "RTT inclui conexão+TLS por requisição (limite superior "
                "conservador).",
                "Lucro hipotético assume uma execução por janela; "
                "at_open é conservador, at_peak é limite superior.",
                "Shadow somente-leitura: nenhum lucro foi realizado.",
            ],
        }
    finally:
        db.close()


def print_text(report: dict) -> None:
    print("=== VORTEX SHADOW — RELATÓRIO DO VPS ===")
    print(f"runs: {len(report['runs'])} | uptime (runs concluídos): "
          f"{report['uptime_ms_completed_runs'] / 1000:.1f}s | "
          f"ciclos: {report['cycles_completed']}")
    print(f"chamadas ok/falha: {report['endpoint_calls_ok']}/"
          f"{report['endpoint_calls_failed']} | erros: "
          f"{report['errors_by_kind']}")
    print("\nLatência RTT por endpoint (ms):")
    for endpoint, lat in report["latency_by_endpoint"].items():
        print(f"  {endpoint}: p50={ms_str(lat['p50_us'])} "
              f"p95={ms_str(lat['p95_us'])} p99={ms_str(lat['p99_us'])} "
              f"amostras={lat['samples']} erro={lat['error_rate_bps']}bps")
    print(f"\nOportunidades: total={report['opportunities_total']} "
          f"fechadas={report['opportunities_closed']} "
          f"abertas agora={report['opportunities_open_now']} "
          f"por tipo={report['opportunities_by_kind']}")
    print(f"Duração das janelas: {report['duration_buckets']} | "
          f"percentis ms: {report['duration_ms_percentiles']}")
    print("\nLucro hipotético por cenário de tip (micro-USD):")
    for scenario, values in report["hypothetical_profit_by_tip"].items():
        print(f"  {scenario}: abertura={values['at_open_net_micro']} "
              f"pico={values['at_peak_net_micro']}")
    print(f"\nVEREDITO: {report['verdict']}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="output/shadow.db")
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
