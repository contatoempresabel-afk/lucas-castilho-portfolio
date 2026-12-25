#!/usr/bin/env python3
"""Gera relatório a partir do banco de uma coleta longa (48h)."""
import argparse
import json
import sqlite3

from p2p_premium_scanner import build_report, render_md


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="output/p2p_48h.db")
    parser.add_argument("--report-json", default="output/p2p_48h_report.json")
    parser.add_argument("--report-md", default="RELATORIO_P2P_48H.md")
    args = parser.parse_args()
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    runs = conn.execute("SELECT run_id FROM runs").fetchall()
    obs = []
    # ciclo global sequencial por ordem de inserção
    rows = conn.execute(
        "SELECT * FROM observations ORDER BY rowid").fetchall()
    cycle_map = {}
    for row in rows:
        key = (row["run_id"], row["cycle"])
        if key not in cycle_map:
            cycle_map[key] = len(cycle_map) + 1
        obs.append({
            "cycle": cycle_map[key], "model": row["model"],
            "budget_micro": row["budget_micro"],
            "spot_venue": row["spot_venue"],
            "p2p_venue": row["p2p_venue"],
            "avg_buy_micro": row["avg_buy_micro"],
            "sell_price_micro": row["sell_price_micro"],
            "qty_1e8": row["qty_1e8"], "spent_micro": row["spent_micro"],
            "proceeds_micro": row["proceeds_micro"],
            "gross_micro": row["gross_micro"],
            "gross_bps": row["gross_bps"],
        })
    source_log = []
    for row in conn.execute("SELECT * FROM sources ORDER BY rowid"):
        source_log.append({"cycle": row["cycle"], "source": row["source"],
                           "status": row["status"],
                           "rtt_ms": row["rtt_ms"]})
    cycles = len(cycle_map)
    run_label = "+".join(r["run_id"] for r in runs) or "sem-run"
    report = build_report(run_label, obs, source_log, cycles)
    # quebra por hora do dia (America/Sao_Paulo = UTC-3)
    hourly = {}
    ts_rows = conn.execute(
        "SELECT DISTINCT run_id, cycle, ts FROM observations").fetchall()
    cycle_hour = {}
    for row in ts_rows:
        hour_utc = int(row["ts"][11:13])
        cycle_hour[(row["run_id"], row["cycle"])] = (hour_utc - 3) % 24
    # reconstrói hora por ciclo global
    global_hour = {}
    for key, gcycle in cycle_map.items():
        if key in cycle_hour:
            global_hour[gcycle] = cycle_hour[key]
    for o in obs:
        if o["model"] != "maker_p2p" or o["budget_micro"] != 5_000_000_000:
            continue
        hour = global_hour.get(o["cycle"])
        if hour is None:
            continue
        hourly.setdefault(hour, []).append(o["gross_bps"])
    report["maker_gross_bps_by_hour_brt"] = {
        str(h): {"observations": len(v),
                 "median_bps": sorted(v)[len(v) // 2],
                 "max_bps": max(v)}
        for h, v in sorted(hourly.items())}
    with open(args.report_json, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    md = render_md(report)
    md += "\n## Maker por hora do dia (BRT, R$ 5.000)\n\n"
    md += "| Hora | Obs. | Mediana (bps) | Máx (bps) |\n|---:|---:|---:|---:|\n"
    for hour, info in report["maker_gross_bps_by_hour_brt"].items():
        md += (f"| {hour}h | {info['observations']} | "
               f"{info['median_bps']} | {info['max_bps']} |\n")
    with open(args.report_md, "w", encoding="utf-8") as handle:
        handle.write(md)
    print(json.dumps({"cycles": cycles, "observations": len(obs),
                      "verdict": report["verdict"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
