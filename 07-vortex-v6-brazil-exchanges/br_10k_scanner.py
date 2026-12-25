#!/usr/bin/env python3
"""
PROJECT VORTEX v6.1 — Teste concentrado R$ 10.000 (2 venues baratas vs. 8 venues)

Reaproveita br_arb_scanner.py (v6.0). Somente leitura, endpoints públicos,
zero float (micro-BRL / bps / escalados inteiros).

Cenário A: R$ 10.000 em Binance + Bitget (R$ 5.000/venue, perna R$ 2.500).
Cenário B: R$ 10.000 nas 8 venues do v6.0 (R$ 1.250/venue, perna R$ 625),
           reportado COM e SEM MEXC.
Os dois cenários são avaliados sobre os MESMOS livros de cada ciclo.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from pathlib import Path

import br_arb_scanner as v6

MICRO = v6.MICRO
BASES_B = ["BTC", "ETH", "USDT", "SOL", "USDC", "XRP"]
VENUES_A = ["binance", "bitget"]
LEG_A_MICRO = 2500 * MICRO
LEG_B_MICRO = 625 * MICRO


def evaluate_slippage(buy_book, sell_book, budget_micro, buy_fee_bps, sell_fee_bps,
                      buy_min_notional=0, sell_min_notional=0,
                      buy_min_qty=0, sell_min_qty=0):
    """Igual ao evaluate do v6.0 + VWAP e slippage vs. topo do livro (bps)."""
    ev = v6.evaluate(buy_book, sell_book, budget_micro, buy_fee_bps, sell_fee_bps,
                     buy_min_notional, sell_min_notional, buy_min_qty, sell_min_qty)
    ev["buy_slippage_bps"] = None
    ev["sell_slippage_bps"] = None
    if ev["status"] != "OK":
        return ev
    _, asks = buy_book
    bids, _ = sell_book
    qty = ev["qty_scaled"]
    vwap_buy = budget_micro * v6.VALUE_DEN // qty
    ev["buy_slippage_bps"] = (vwap_buy - asks[0][0]) * 10000 // asks[0][0]
    qty_after_fee = qty * (10000 - buy_fee_bps) // 10000
    vwap_sell = ev["sell_notional_micro"] * v6.VALUE_DEN // qty_after_fee
    ev["sell_slippage_bps"] = (bids[0][0] - vwap_sell) * 10000 // bids[0][0]
    return ev


class ShadowLedger:
    """Saldos pré-posicionados; no máx. 1 execução/ciclo (a melhor executável)."""

    def __init__(self, venues, leg_micro):
        self.brl = {v: leg_micro for v in venues}
        self.crypto = {v: leg_micro for v in venues}  # valor de aquisição
        self.leg = leg_micro
        self.executed = []
        self.blocked_cycles = 0
        self.positive_cycles = 0

    def try_cycle(self, cycle, ranked):
        """ranked: [(net, base, buy_v, sell_v, sell_notional)] desc por net."""
        positives = [r for r in ranked if r[0] > 0]
        if not positives:
            return None
        self.positive_cycles += 1
        for net, base, buy_v, sell_v, sell_notional in positives:
            if self.brl.get(buy_v, 0) >= self.leg and self.crypto.get(sell_v, 0) >= self.leg:
                self.brl[buy_v] -= self.leg
                self.crypto[buy_v] += self.leg
                self.crypto[sell_v] -= self.leg
                self.brl[sell_v] += self.leg + net
                trade = {"cycle": cycle, "base": base, "buy_venue": buy_v,
                         "sell_venue": sell_v, "net_micro": net,
                         "sell_notional_micro": sell_notional}
                self.executed.append(trade)
                return trade
        self.blocked_cycles += 1
        return None

    def summary(self):
        net = sum(t["net_micro"] for t in self.executed)
        return {
            "executed": len(self.executed),
            "blocked_cycles": self.blocked_cycles,
            "positive_cycles": self.positive_cycles,
            "net_accumulated_micro": net,
            "sell_volume_micro": sum(t["sell_notional_micro"] for t in self.executed),
            "trades": self.executed,
            "final_brl_micro": self.brl,
            "final_crypto_value_micro": self.crypto,
        }


def run(cycles, interval_ms, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "br_10k_shadow.db"
    if db_path.exists():
        db_path.unlink()
    db = sqlite3.connect(db_path)
    db.executescript("""
    CREATE TABLE evaluations(cycle INTEGER, ts_ms INTEGER, scenario TEXT, base TEXT,
      buy_venue TEXT, sell_venue TEXT, status TEXT, budget_micro INTEGER,
      gross_micro INTEGER, net_micro INTEGER, spread_bps INTEGER, fee_bps_sum INTEGER,
      buy_levels INTEGER, sell_levels INTEGER, buy_slippage_bps INTEGER,
      sell_slippage_bps INTEGER, sell_notional_micro INTEGER);
    CREATE TABLE requests(cycle INTEGER, venue TEXT, base TEXT, status TEXT, rtt_ms INTEGER);
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
    """)

    started_ms = int(time.time() * 1000)
    print("[v6.1] descoberta de pares BRL (reaproveitando v6.0)...", flush=True)
    universe, probes = v6.discover()
    active = [v for v in v6.VENUES if universe[v]]
    bases_a = [b for b in BASES_B if all(b in universe[v] for v in VENUES_A)]
    bases_a_missing = [b for b in BASES_B if b not in bases_a]
    print(f"  venues ativas: {active}", flush=True)
    print(f"  Cenário A pares com livro nas 2 venues: {bases_a} | sem livro nos dois lados: {bases_a_missing}", flush=True)
    print(f"  Cenário A perna {v6.fmt_brl(LEG_A_MICRO)} | Cenário B perna {v6.fmt_brl(LEG_B_MICRO)}", flush=True)

    ledgers = {
        "A_concentrado": ShadowLedger(VENUES_A, LEG_A_MICRO),
        "B_8venues_com_mexc": ShadowLedger(active, LEG_B_MICRO),
        "B_8venues_sem_mexc": ShadowLedger(active, LEG_B_MICRO),
    }
    trackers = {k: v6.WindowTracker() for k in ledgers}
    usdt_ask_scaled = None

    for cycle in range(1, cycles + 1):
        cycle_started = time.perf_counter_ns()
        ts_ms = int(time.time() * 1000)
        jobs = []
        for base in BASES_B:
            for venue in active:
                if base in universe[venue]:
                    jobs.append(((venue, base), v6.book_url(venue, base, universe)))
        results = v6.fetch_many(jobs, workers=20)
        books, ok, err, req_rows = {}, 0, 0, []
        for (venue, base), _url in jobs:
            status, data, rtt_ms, _err = results[(venue, base)]
            req_rows.append((cycle, venue, base, status, rtt_ms))
            if status == "200" and data is not None:
                try:
                    books[(venue, base)] = v6.parse_book(venue, data)
                    ok += 1
                    continue
                except Exception:
                    pass
            err += 1
        db.executemany("INSERT INTO requests VALUES (?,?,?,?,?)", req_rows)
        if ("binance", "USDT") in books and books[("binance", "USDT")][1]:
            usdt_ask_scaled = books[("binance", "USDT")][1][0][0]

        eval_rows = []
        ranked = {k: [] for k in ledgers}
        seen = {k: set() for k in ledgers}

        def do_eval(scenario, base, buy_v, sell_v, leg):
            ev = evaluate_slippage(
                books[(buy_v, base)], books[(sell_v, base)], leg,
                v6.venue_fee_bps(buy_v, base, universe),
                v6.venue_fee_bps(sell_v, base, universe),
                v6.venue_min_notional_micro(buy_v, base, universe),
                v6.venue_min_notional_micro(sell_v, base, universe),
                v6.venue_min_qty_scaled(buy_v, base, universe),
                v6.venue_min_qty_scaled(sell_v, base, universe))
            eval_rows.append((cycle, ts_ms, scenario, base, buy_v, sell_v, ev["status"],
                              leg, ev["gross_micro"], ev["net_micro"], ev["spread_bps"],
                              ev["fee_bps_sum"], ev["buy_levels"], ev["sell_levels"],
                              ev["buy_slippage_bps"], ev["sell_slippage_bps"],
                              ev["sell_notional_micro"]))
            if ev["status"] == "OK":
                ranked[scenario].append((ev["net_micro"], base, buy_v, sell_v,
                                         ev["sell_notional_micro"]))
            key = (base, buy_v, sell_v)
            seen[scenario].add(key)
            trackers[scenario].update(key, ts_ms, ev["net_micro"] if ev["status"] == "OK" else 0)
            return ev

        # Cenário A: só Binance <-> Bitget, perna R$ 2.500
        for base in bases_a:
            if all((v, base) in books for v in VENUES_A):
                do_eval("A_concentrado", base, "binance", "bitget", LEG_A_MICRO)
                do_eval("A_concentrado", base, "bitget", "binance", LEG_A_MICRO)
        # Cenário B: 8 venues, perna R$ 625 (com e sem MEXC sobre os mesmos livros)
        for base in BASES_B:
            venues_here = [v for v in active if (v, base) in books]
            for buy_v in venues_here:
                for sell_v in venues_here:
                    if buy_v == sell_v:
                        continue
                    do_eval("B_8venues_com_mexc", base, buy_v, sell_v, LEG_B_MICRO)
                    if buy_v != "mexc" and sell_v != "mexc":
                        do_eval("B_8venues_sem_mexc", base, buy_v, sell_v, LEG_B_MICRO)
        for scen, tracker in trackers.items():
            for key in list(tracker.open_windows):
                if key not in seen[scen]:
                    tracker.update(key, ts_ms, 0)
        db.executemany("INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", eval_rows)

        best_txt = []
        for scen, ledger in ledgers.items():
            ranked[scen].sort(reverse=True)
            trade = ledger.try_cycle(cycle, ranked[scen])
            best = ranked[scen][0] if ranked[scen] else None
            best_txt.append(
                f"{scen}: melhor {v6.fmt_brl(best[0]) if best else '—'}"
                + (f" EXEC {trade['base']} {trade['buy_venue']}->{trade['sell_venue']}" if trade else ""))
        db.commit()
        print(f"[v6.1] ciclo {cycle}/{cycles} livros ok={ok} err={err} | " + " | ".join(best_txt), flush=True)

        elapsed_ms = (time.perf_counter_ns() - cycle_started) // 1_000_000
        sleep_ms = interval_ms - elapsed_ms
        if sleep_ms > 0 and cycle < cycles:
            time.sleep(sleep_ms / 1000)

    end_ms = int(time.time() * 1000)
    windows = {}
    for scen, tracker in trackers.items():
        windows[scen] = [{"base": w["key"][0], "buy_venue": w["key"][1],
                          "sell_venue": w["key"][2], "duration_ms": w["duration_ms"],
                          "peak_net_micro": w["peak_net_micro"], "cycles": w["cycles"]}
                         for w in tracker.close_all(end_ms)]
    meta = {"started_ms": str(started_ms), "ended_ms": str(end_ms),
            "cycles": str(cycles), "active_venues": ",".join(active),
            "bases_a": ",".join(bases_a), "bases_a_missing": ",".join(bases_a_missing),
            "usdt_ask_scaled": str(usdt_ask_scaled or 0)}
    db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", list(meta.items()))
    db.commit()
    db.close()
    print(f"[v6.1] coleta encerrada: {db_path}", flush=True)
    return db_path, ledgers, windows, meta


def scenario_stats(db, scenario):
    row = db.execute(
        "SELECT COUNT(*) n, SUM(CASE WHEN status='OK' AND net_micro>0 THEN 1 ELSE 0 END) pos, "
        "MAX(CASE WHEN status='OK' THEN net_micro END) best_net, "
        "MAX(CASE WHEN status='OK' THEN gross_micro END) best_gross, "
        "SUM(CASE WHEN status='BELOW_MIN_ORDER' THEN 1 ELSE 0 END) below_min, "
        "SUM(CASE WHEN status LIKE 'INSUFFICIENT%' THEN 1 ELSE 0 END) thin "
        "FROM evaluations WHERE scenario=?", (scenario,)).fetchone()
    stats = dict(row)
    # Melhor avaliação de cada ciclo (o que um bot perfeito capturaria)
    best_per_cycle = [r[0] for r in db.execute(
        "SELECT MAX(net_micro) FROM evaluations WHERE scenario=? AND status='OK' GROUP BY cycle",
        (scenario,))]
    best_per_cycle.sort()
    stats["best_per_cycle_median_micro"] = best_per_cycle[len(best_per_cycle) // 2] if best_per_cycle else None
    stats["cycles_with_positive_best"] = sum(1 for x in best_per_cycle if x > 0)
    # Slippage médio (bps) nas avaliações OK e nas melhores de cada ciclo
    slip = db.execute(
        "SELECT AVG(buy_slippage_bps), AVG(sell_slippage_bps), MAX(buy_slippage_bps), "
        "MAX(sell_slippage_bps) FROM evaluations WHERE scenario=? AND status='OK'",
        (scenario,)).fetchone()
    stats["avg_buy_slippage_bps_x100"] = int(slip[0] * 100) if slip[0] is not None else None
    stats["avg_sell_slippage_bps_x100"] = int(slip[1] * 100) if slip[1] is not None else None
    stats["max_buy_slippage_bps"] = slip[2]
    stats["max_sell_slippage_bps"] = slip[3]
    per_base = {}
    for r in db.execute(
            "SELECT base, MAX(spread_bps) best_spread, "
            "MAX(CASE WHEN status='OK' THEN net_micro END) best_net, "
            "SUM(CASE WHEN status='OK' AND net_micro>0 THEN 1 ELSE 0 END) pos, COUNT(*) n "
            "FROM evaluations WHERE scenario=? GROUP BY base", (scenario,)):
        per_base[r["base"]] = dict(r)
    stats["per_base"] = per_base
    return stats


def build_report(db_path, ledgers, windows, meta, json_path, md_path):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    cycles = int(meta["cycles"])
    duration_s = max(1, (int(meta["ended_ms"]) - int(meta["started_ms"])) // 1000)
    # Custo de 1 rebalanceamento de cripto ~US$1 ao USDT/BRL ao vivo (ask Binance)
    usdt_ask_scaled = int(meta["usdt_ask_scaled"])
    rebalance_micro = usdt_ask_scaled // 10 ** 6 if usdt_ask_scaled else 5_680_000
    # Pix BRL: grátis Binance/Bitget/MB/Foxbit; Brasil Bitcoin 0,5%+R$1,99 no saque.
    scenarios = {}
    for scen in ledgers:
        stats = scenario_stats(db, scen)
        shadow = ledgers[scen].summary()
        avg_net = shadow["net_accumulated_micro"] // shadow["executed"] if shadow["executed"] else None
        ops_to_pay = None
        if avg_net and avg_net > 0:
            ops_to_pay = (rebalance_micro + avg_net - 1) // avg_net
        elif stats["best_net"] and stats["best_net"] > 0:
            ops_to_pay = (rebalance_micro + stats["best_net"] - 1) // stats["best_net"]
        scenarios[scen] = {
            "stats": stats, "shadow": shadow, "windows": windows[scen],
            "avg_net_per_executed_micro": avg_net,
            "rebalance_cost_micro": rebalance_micro,
            "rebalance_pct_of_accumulated_profit_x100": (
                rebalance_micro * 10000 // shadow["net_accumulated_micro"]
                if shadow["net_accumulated_micro"] > 0 else None),
            "perfect_ops_to_pay_one_rebalance": ops_to_pay,
        }
    report = {"meta": meta, "duration_s": duration_s, "cycles": cycles,
              "rebalance_cost_micro_usd1_at_live_usdt": rebalance_micro,
              "scenarios": scenarios}
    Path(json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    labels = {
        "A_concentrado": "A — R$ 10.000 em 2 venues (Binance+Bitget, perna R$ 2.500)",
        "B_8venues_com_mexc": "B — R$ 10.000 em 8 venues COM MEXC (perna R$ 625)",
        "B_8venues_sem_mexc": "B — R$ 10.000 em 8 venues SEM MEXC (perna R$ 625; fatia da MEXC parada)",
    }
    L = []
    L.append("# PROJECT VORTEX v6.1 — R$ 10.000 concentrado (2 venues) vs. espalhado (8 venues)")
    L.append("")
    L.append(f"Coleta ao vivo somente-leitura: **{cycles} ciclos**, sessão de **{duration_s}s**, "
             "mesmos livros para os dois cenários, order book varrido (nunca last price), zero float. "
             f"Cenário A pares com livro nos dois lados: **{meta['bases_a']}** "
             f"(sem livro Binance+Bitget: {meta['bases_a_missing']} — a Bitget só lista BTC/ETH/USDT/BGB em BRL). "
             f"Custo de 1 rebalanceamento de cripto assumido: **~US$ 1 = {v6.fmt_brl(rebalance_micro)}** "
             "ao USDT/BRL ao vivo (ask Binance no fim da coleta); Pix BRL grátis nas venues do Cenário A.")
    L.append("")
    L.append("## Comparação")
    L.append("")
    L.append("| Métrica | A: 2 venues, perna R$ 2.500 | B: 8 venues COM MEXC, perna R$ 625 | B: 8 venues SEM MEXC |")
    L.append("|---|---|---|---|")
    def cell(scen, fn):
        return fn(scenarios[scen])
    rows = [
        ("Avaliações", lambda s: str(s["stats"]["n"])),
        ("Avaliações com líquido > 0", lambda s: str(s["stats"]["pos"] or 0)),
        ("Ciclos com melhor líquido > 0", lambda s: f"{s['stats']['cycles_with_positive_best']}/{cycles}"),
        ("Melhor líquido (1 arb)", lambda s: v6.fmt_brl(s["stats"]["best_net"] or 0)),
        ("Mediana do melhor líquido/ciclo", lambda s: v6.fmt_brl(s["stats"]["best_per_cycle_median_micro"] or 0)),
        ("Slippage médio compra/venda (bps)", lambda s: f"{(s['stats']['avg_buy_slippage_bps_x100'] or 0)/100:.2f} / {(s['stats']['avg_sell_slippage_bps_x100'] or 0)/100:.2f}"),
        ("Slippage máximo compra/venda (bps)", lambda s: f"{s['stats']['max_buy_slippage_bps']} / {s['stats']['max_sell_slippage_bps']}"),
        ("BELOW_MIN_ORDER / livro raso", lambda s: f"{s['stats']['below_min'] or 0} / {s['stats']['thin'] or 0}"),
        ("Janelas líquido>0 (OPEN→CLOSED)", lambda s: str(len(s["windows"]))),
        ("Shadow executadas (saldos reais)", lambda s: str(s["shadow"]["executed"])),
        ("Ciclos positivos bloqueados por saldo", lambda s: str(s["shadow"]["blocked_cycles"])),
        ("Lucro shadow acumulado", lambda s: v6.fmt_brl(s["shadow"]["net_accumulated_micro"])),
        ("1 rebalanceamento = % do lucro acumulado", lambda s: (
            f"{s['rebalance_pct_of_accumulated_profit_x100']/100:.1f}%"
            if s["rebalance_pct_of_accumulated_profit_x100"] is not None else "— (sem lucro)")),
        ("Operações perfeitas p/ pagar 1 rebalanceamento", lambda s: (
            str(s["perfect_ops_to_pay_one_rebalance"])
            if s["perfect_ops_to_pay_one_rebalance"] is not None else "nunca (líquido ≤ 0)")),
    ]
    for label, fn in rows:
        L.append(f"| {label} | {cell('A_concentrado', fn)} | {cell('B_8venues_com_mexc', fn)} | {cell('B_8venues_sem_mexc', fn)} |")
    L.append("")
    for scen, label in labels.items():
        s = scenarios[scen]
        L.append(f"## {label}")
        L.append("")
        L.append("| Par | Avaliações | Melhor spread bruto (bps) | Melhor líquido | Avaliações > 0 |")
        L.append("|---|---|---|---|---|")
        for base in sorted(s["stats"]["per_base"]):
            r = s["stats"]["per_base"][base]
            L.append(f"| {base}/BRL | {r['n']} | {r['best_spread']} | {v6.fmt_brl(r['best_net'] or 0)} | {r['pos'] or 0} |")
        L.append("")
        if s["shadow"]["trades"]:
            L.append("Execuções shadow: " + "; ".join(
                f"ciclo {t['cycle']} {t['base']} {t['buy_venue']}→{t['sell_venue']} {v6.fmt_brl(t['net_micro'])}"
                for t in s["shadow"]["trades"]) + ".")
            L.append("")
    a, b, bsem = scenarios["A_concentrado"], scenarios["B_8venues_com_mexc"], scenarios["B_8venues_sem_mexc"]
    L.append("## Veredito")
    L.append("")
    L.append(f"Concentrar ajudou no tamanho da perna (R$ 2.500 vs. R$ 625) e o slippage de varrer "
             f"R$ 2.500 nos livros Binance/Bitget foi pequeno (médio de compra "
             f"{(a['stats']['avg_buy_slippage_bps_x100'] or 0)/100:.2f} bps) — o problema do Cenário A não é impacto no livro, "
             f"é que **o spread entre os dois livros líquidos quase nunca paga as taxas**: melhor líquido de "
             f"{v6.fmt_brl(a['stats']['best_net'] or 0)} por arbitragem, mediana do melhor do ciclo de "
             f"{v6.fmt_brl(a['stats']['best_per_cycle_median_micro'] or 0)}, "
             f"{a['shadow']['executed']} execuções shadow e lucro acumulado de {v6.fmt_brl(a['shadow']['net_accumulated_micro'])} "
             f"em {cycles} ciclos. Um único rebalanceamento de cripto ({v6.fmt_brl(rebalance_micro)}) equivale a "
             f"{a['perfect_ops_to_pay_one_rebalance'] if a['perfect_ops_to_pay_one_rebalance'] is not None else '∞'} "
             "operações perfeitas nesse ritmo — antes de imposto (pernas em venue estrangeira sem isenção de R$ 35.000; "
             "15% anual no regime da Lei 14.754) e antes de qualquer saque de BRL.")
    L.append("")
    L.append(f"O Cenário B com MEXC repete o v6.0: lucro de papel concentrado no livro fino/stale da MEXC "
             f"({b['shadow']['executed']} execução(ões), {v6.fmt_brl(b['shadow']['net_accumulated_micro'])} acumulado, "
             f"{b['shadow']['blocked_cycles']} ciclos positivos bloqueados por saldo). Sem a MEXC, "
             f"o melhor líquido cai para {v6.fmt_brl(bsem['stats']['best_net'] or 0)} por perna de R$ 625 e o acumulado shadow é "
             f"{v6.fmt_brl(bsem['shadow']['net_accumulated_micro'])}.")
    L.append("")
    L.append("**Resposta direta: concentrar R$ 10.000 em 2 corretoras baratas NÃO gera lucro real, repetível e sacável "
             "nesta janela — continua preso em centavos (ou negativo) por operação, e o custo fixo de rebalanceamento "
             "consome o acumulado. A concentração resolve slippage e ordem mínima, mas não cria spread onde os livros "
             "líquidos já estão arbitrados entre si. O único 'lucro' consistente segue sendo o artefato do livro fino da MEXC, "
             "que não escala nem se repete sem rebalancear.**")
    L.append("")
    L.append("Limitações: janela curta (60 ciclos, RTT ~1s via proxy); taxas de varejo declaradas no v6.0; "
             "shadow executa no máx. 1 arb/ciclo/cenário (a melhor executável); custo de rebalanceamento é a "
             "hipótese declarada de ~US$ 1, não uma taxa de saque cotada em conta real.")
    Path(md_path).write_text("\n".join(L) + "\n", encoding="utf-8")
    db.close()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vortex v6.1 — R$10k concentrado vs espalhado (somente leitura)")
    parser.add_argument("--cycles", type=int, default=60)
    parser.add_argument("--interval-ms", type=int, default=2500)
    parser.add_argument("--out-dir", default="output")
    parser.add_argument("--report-md", default="RELATORIO_BR_10K.md")
    args = parser.parse_args(argv)
    db_path, ledgers, windows, meta = run(args.cycles, args.interval_ms, args.out_dir)
    report = build_report(db_path, ledgers, windows, meta,
                          Path(args.out_dir) / "br_10k_report.json", args.report_md)
    for scen, s in report["scenarios"].items():
        print(f"[v6.1] {scen}: pos {s['stats']['pos'] or 0}/{s['stats']['n']}, "
              f"melhor líquido {v6.fmt_brl(s['stats']['best_net'] or 0)}, "
              f"shadow {s['shadow']['executed']} exec / {v6.fmt_brl(s['shadow']['net_accumulated_micro'])} acumulado, "
              f"bloqueados {s['shadow']['blocked_cycles']}")
    print(f"[v6.1] relatório: {args.report_md} + {args.out_dir}/br_10k_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
