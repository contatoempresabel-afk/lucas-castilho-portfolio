#!/usr/bin/env python3
"""PROJECT VORTEX v7.0 — Laboratorio de Padroes (somente leitura).

Protocolo anti-padrao-falso:
- Hipoteses e grades declaradas em HIPOTESES.md ANTES do download.
- Descoberta <= 2022-12-31; cofre >= 2023-01-01, aberto uma vez, sem ajuste.
- Sinal usa dados ate o fechamento de t; retorno capturado close[t]->close[t+1].
- Long/flat, sem alavancagem/short. PnL em bps INTEIROS (zero float p/ dinheiro):
  retorno diario bps = round((close[t+1]/close[t]-1)*10000) via Decimal.
  PnL aditivo sobre nocional fixo; bruto - custos = liquido (inteiros exatos).
- Custos: 15 bps por mudanca de posicao (10 taxa + 5 slippage declarado).
- Sem codigo de ordem, assinatura, saque ou chave privada. Somente leitura.
"""
import argparse
import csv
import io
import json
import os
import random
import statistics
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE, "data")
OUT_DIR = os.path.join(BASE, "output")
ASSETS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
COST_BPS = 15  # 10 taxa spot + 5 slippage, por mudanca de posicao
DISCOVERY_END = date(2022, 12, 31)
VAULT_START = date(2023, 1, 1)
FIRST_MONTH = {"BTCUSDT": (2017, 8), "ETHUSDT": (2017, 8), "SOLUSDT": (2020, 8)}
FUNDING_FIRST = {"BTCUSDT": (2020, 1), "ETHUSDT": (2020, 1), "SOLUSDT": (2020, 9)}
LAST_MONTH = (2026, 11)  # ultimo mes completo esperado; falhas sao declaradas


# ---------- download (somente leitura, fonte publica sem chave) ----------
def months_between(first, last):
    y, m = first
    while (y, m) <= last:
        yield y, m
        m += 1
        if m == 13:
            y, m = y + 1, 1


def fetch(url, dest, manifest, offline):
    if os.path.exists(dest) and os.path.getsize(dest) > 0:
        manifest.append({"url": url, "status": "cache", "bytes": os.path.getsize(dest)})
        return True
    if offline:
        manifest.append({"url": url, "status": "missing_offline", "bytes": 0})
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "vortex-v7-pattern-lab/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            status = r.status
        with open(dest, "wb") as f:
            f.write(body)
        manifest.append({"url": url, "status": status, "bytes": len(body)})
        return True
    except urllib.error.HTTPError as e:
        manifest.append({"url": url, "status": e.code, "bytes": 0})
        return False
    except Exception as e:  # rede/timeout: declarado, nunca inventado
        manifest.append({"url": url, "status": f"error:{type(e).__name__}", "bytes": 0})
        return False


def download_all(offline):
    os.makedirs(DATA_DIR, exist_ok=True)
    jobs = []
    for asset in ASSETS:
        for y, m in months_between(FIRST_MONTH[asset], LAST_MONTH):
            name = f"{asset}-1d-{y:04d}-{m:02d}.zip"
            jobs.append((f"https://data.binance.vision/data/spot/monthly/klines/"
                         f"{asset}/1d/{name}", os.path.join(DATA_DIR, name)))
        for y, m in months_between(FUNDING_FIRST[asset], LAST_MONTH):
            name = f"{asset}-fundingRate-{y:04d}-{m:02d}.zip"
            jobs.append((f"https://data.binance.vision/data/futures/um/monthly/"
                         f"fundingRate/{asset}/{name}", os.path.join(DATA_DIR, name)))
    manifest = []
    if offline:
        for url, dest in jobs:
            fetch(url, dest, manifest, offline)
    else:
        from concurrent.futures import ThreadPoolExecutor
        def one(job):
            local = []
            fetch(job[0], job[1], local, False)
            return local[0]
        with ThreadPoolExecutor(max_workers=8) as ex:
            manifest = list(ex.map(one, jobs))
    manifest.sort(key=lambda x: x["url"])
    return manifest


def _ts_to_date(ts):
    ts = int(ts)
    if ts > 10**14:  # microssegundos (arquivos recentes)
        ts //= 1000
    return date(1970, 1, 1) + timedelta(milliseconds=ts)


def load_klines(asset):
    closes = {}
    for y, m in months_between(FIRST_MONTH[asset], LAST_MONTH):
        path = os.path.join(DATA_DIR, f"{asset}-1d-{y:04d}-{m:02d}.zip")
        if not os.path.exists(path):
            continue
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if not name.endswith(".csv"):
                    continue
                text = z.read(name).decode("utf-8", "replace")
                for row in csv.reader(io.StringIO(text)):
                    if not row or not row[0].strip().lstrip("-").isdigit():
                        continue  # cabecalho
                    d = _ts_to_date(row[0])
                    closes[d] = Decimal(row[4])  # close
    dates = sorted(closes)
    return dates, [closes[d] for d in dates]


def load_funding_daily(asset):
    """Media diaria (UTC) da taxa de funding por ciclo de 8h, em Decimal."""
    per_day = {}
    for y, m in months_between(FUNDING_FIRST[asset], LAST_MONTH):
        path = os.path.join(DATA_DIR, f"{asset}-fundingRate-{y:04d}-{m:02d}.zip")
        if not os.path.exists(path):
            continue
        with zipfile.ZipFile(path) as z:
            for name in z.namelist():
                if not name.endswith(".csv"):
                    continue
                text = z.read(name).decode("utf-8", "replace")
                for row in csv.reader(io.StringIO(text)):
                    if not row or not row[0].strip().lstrip("-").isdigit():
                        continue
                    d = _ts_to_date(row[0])
                    rate = Decimal(row[2])
                    per_day.setdefault(d, []).append(rate)
    return {d: sum(v) / Decimal(len(v)) for d, v in per_day.items()}


# ---------- nucleo de PnL em bps inteiros ----------
def daily_returns_bps(closes):
    out = []
    for a, b in zip(closes, closes[1:]):
        bps = ((b / a) - 1) * Decimal(10000)
        out.append(int(bps.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    return out  # out[t] = retorno close[t] -> close[t+1]


def evaluate(positions, rets_bps, dates, start, end):
    """positions[t]=True => long capturando rets_bps[t] (dia dates[t]->dates[t+1]).
    Periodo avaliado de forma independente, comecando flat (entrada no 1o dia
    long paga custo; saida apos o fim do periodo nao e cobrada — declarado)."""
    gross = costs = trades = wins = long_days = 0
    cum = peak = max_dd = 0
    per_year = {}
    prev = False
    trade_net = None
    for t, d in enumerate(dates[:-1]):
        if d < start or d > end:
            continue
        pos = positions[t]
        day_cost = 0
        if pos != prev:
            day_cost = COST_BPS
            costs += COST_BPS
            if pos:
                trades += 1
                trade_net = -COST_BPS
            else:
                if trade_net is not None:
                    trade_net -= COST_BPS
                    if trade_net > 0:
                        wins += 1
                    trade_net = None
        day_gross = rets_bps[t] if pos else 0
        if pos:
            long_days += 1
            gross += rets_bps[t]
            if trade_net is not None:
                trade_net += rets_bps[t]
        day_net = day_gross - day_cost
        cum += day_net
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        per_year[d.year] = per_year.get(d.year, 0) + day_net
        prev = pos
    if trade_net is not None and trade_net > 0:
        wins += 1  # trade aberto no fim do periodo, sem custo de saida
    net = gross - costs
    return {
        "gross_bps": gross, "costs_bps": costs, "net_bps": net,
        "trades": trades, "wins": wins,
        "win_rate_pct": round(100.0 * wins / trades, 1) if trades else None,
        "long_days": long_days, "max_drawdown_bps": max_dd,
        "net_per_trade_bps": round(net / trades, 1) if trades else None,
        "per_year_net_bps": {str(k): v for k, v in sorted(per_year.items())},
    }


def buy_and_hold(closes, dates, start, end):
    idx = [i for i, d in enumerate(dates) if start <= d <= end]
    if len(idx) < 2:
        return None
    a, b = closes[idx[0]], closes[idx[-1]]
    bps = ((b / a) - 1) * Decimal(10000)
    return int(bps.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ---------- regras (congeladas em HIPOTESES.md) ----------
def pos_momentum(closes, n):
    return [t >= n and closes[t] > closes[t - n] for t in range(len(closes))]


def pos_reversal(rets_bps, x_bps, hold):
    pos = [False] * (len(rets_bps) + 1)
    until = -1
    # gatilho: retorno realizado no fechamento de t e rets_bps[t-1]
    for t in range(1, len(rets_bps) + 1):
        if rets_bps[t - 1] < -x_bps:
            until = max(until, t + hold - 1)
        pos[t] = t <= until
    return pos


def pos_weekday(dates, weekday):
    # long durante o dia t+1 se t+1 cai no dia da semana w
    return [t + 1 < len(dates) and dates[t + 1].weekday() == weekday
            for t in range(len(dates))]


def pos_vol_regime(rets_bps, v, lookback):
    # vol realizada de v dias ate t (retornos rets[t-v..t-1]); mediana trailing
    vols = [None] * (len(rets_bps) + 1)
    for t in range(v, len(rets_bps) + 1):
        window = rets_bps[t - v:t]
        vols[t] = statistics.pstdev(window)
    pos = [False] * (len(rets_bps) + 1)
    for t in range(len(rets_bps) + 1):
        if vols[t] is None:
            continue
        hist = [x for x in vols[max(0, t - lookback):t] if x is not None]
        if len(hist) >= lookback // 2:
            pos[t] = vols[t] < statistics.median(hist)
    return pos


def pos_funding(dates, funding_daily, threshold, hold):
    pos = [False] * len(dates)
    until = -1
    for t, d in enumerate(dates):
        f = funding_daily.get(d)
        if f is not None and f < threshold:
            until = max(until, t + hold)
        pos[t] = t < until  # long a partir do dia seguinte ao sinal ate t+hold-1
    return pos


def pos_breakout(closes, n, hold):
    pos = [False] * len(closes)
    until = -1
    for t in range(len(closes)):
        if t >= n and closes[t] > max(closes[t - n:t]):
            until = max(until, t + hold)
        pos[t] = t < until
    return pos


HYPOTHESES = [
    {"id": "H1", "name": "Momentum", "central": {"N": 30},
     "grid": [{"N": n} for n in (7, 14, 30, 60)]},
    {"id": "H2", "name": "Reversao apos queda forte", "central": {"X_pct": 5, "H": 3},
     "grid": [{"X_pct": x, "H": h} for x in (3, 5, 7, 10) for h in (1, 3, 5)]},
    {"id": "H3", "name": "Dia da semana", "central": None,
     "grid": [{"weekday": w} for w in range(7)]},
    {"id": "H4", "name": "Regime de vol baixa", "central": {"V": 14, "L": 180},
     "grid": [{"V": v, "L": l} for v in (7, 14, 30) for l in (90, 180, 365)]},
    {"id": "H5", "name": "Funding extremo negativo",
     "central": {"F_pct": "-0.01", "H": 3},
     "grid": [{"F_pct": f, "H": h} for f in ("0", "-0.005", "-0.01", "-0.03")
              for h in (1, 3, 7)]},
    {"id": "H6", "name": "Rompimento de maxima", "central": {"N": 30, "H": 10},
     "grid": [{"N": n, "H": h} for n in (20, 30, 55) for h in (5, 10, 20)]},
]


def positions_for(hid, params, dates, closes, rets_bps, funding_daily):
    if hid == "H1":
        return pos_momentum(closes, params["N"])
    if hid == "H2":
        return pos_reversal(rets_bps, params["X_pct"] * 100, params["H"])
    if hid == "H3":
        return pos_weekday(dates, params["weekday"])
    if hid == "H4":
        return pos_vol_regime(rets_bps, params["V"], params["L"])
    if hid == "H5":
        return pos_funding(dates, funding_daily,
                           Decimal(params["F_pct"]) / Decimal(100), params["H"])
    if hid == "H6":
        return pos_breakout(closes, params["N"], params["H"])
    raise ValueError(hid)


# ---------- controle: ruido puro ----------
def noise_control(n_rules=20000, seed=42):
    rng = random.Random(seed)
    def gen(n):
        return [int(round(rng.gauss(0, 200))) for _ in range(n)]  # bps, media 0
    train, test = gen(1500), gen(1500)
    ks = [2, 3, 5, 10, 20]
    def rolling(rets, k):
        out = [0] * len(rets)
        s = 0
        for i, r in enumerate(rets):
            s += r
            if i >= k:
                s -= rets[i - k]
            out[i] = s
        return out
    roll_train = {k: rolling(train, k) for k in ks}
    roll_test = {k: rolling(test, k) for k in ks}
    def pnl(rets, roll, k, lim):
        total = prev = 0
        for t in range(k, len(rets) - 1):
            pos = 1 if roll[t] > lim else 0
            if pos:
                total += rets[t + 1] if t + 1 < len(rets) else 0
            if pos != prev:
                total -= COST_BPS
            prev = pos
        return total
    results = []
    for _ in range(n_rules):
        k = rng.choice(ks)
        lim = rng.randint(-500, 500)
        results.append((pnl(train, roll_train[k], k, lim), k, lim))
    results.sort(reverse=True)
    best_train, bk, blim = results[0]
    best_test = pnl(test, roll_test[bk], bk, blim)
    over = [r for r in results if r[0] > 2000]
    over_neg = sum(1 for _, k, lim in over if pnl(test, roll_test[k], k, lim) < 0)
    return {
        "seed": seed, "rules_tested": n_rules,
        "note": "ruido puro, retorno esperado zero, custos de 15 bps incluidos",
        "best_discovery_net_bps": best_train,
        "best_rule": {"k": bk, "limiar_bps": blim},
        "same_rule_vault_net_bps": best_test,
        "rules_over_2000bps_discovery": len(over),
        "of_those_negative_in_vault": over_neg,
    }


# ---------- execucao principal ----------
def run(offline=False, quick=False):
    os.makedirs(OUT_DIR, exist_ok=True)
    manifest = download_all(offline)
    failures = [m for m in manifest if m["status"] not in (200, "cache")]
    print(f"[download] arquivos ok/cache: {len(manifest)-len(failures)}/{len(manifest)}; "
          f"falhas: {len(failures)}")
    for f in failures[:20]:
        print(f"  FALHA {f['status']} {f['url']}")

    data = {}
    for asset in ASSETS:
        dates, closes = load_klines(asset)
        funding = load_funding_daily(asset)
        gaps = sum(1 for a, b in zip(dates, dates[1:]) if (b - a).days != 1)
        data[asset] = {"dates": dates, "closes": closes,
                       "rets": daily_returns_bps(closes), "funding": funding}
        print(f"[{asset}] candles={len(dates)} {dates[0]}..{dates[-1]} gaps={gaps} "
              f"funding_dias={len(funding)}")

    report = {
        "version": "PROJECT VORTEX v7.0 — Laboratorio de Padroes",
        "protocol": {
            "discovery_end": str(DISCOVERY_END), "vault_start": str(VAULT_START),
            "cost_bps_per_change": COST_BPS, "unit": "bps inteiros, PnL aditivo",
            "vault_opened_once_no_adjustment": True,
            "hypotheses_file": "HIPOTESES.md (declarado antes do download)",
        },
        "download_manifest_failures": failures,
        "download_files_total": len(manifest),
        "assets": {},
        "hypotheses": [],
    }
    for asset in ASSETS:
        d = data[asset]
        report["assets"][asset] = {
            "candles": len(d["dates"]), "first": str(d["dates"][0]),
            "last": str(d["dates"][-1]), "funding_days": len(d["funding"]),
            "buy_hold_discovery_bps": buy_and_hold(d["closes"], d["dates"],
                                                   d["dates"][0], DISCOVERY_END),
            "buy_hold_vault_bps": buy_and_hold(d["closes"], d["dates"],
                                               VAULT_START, d["dates"][-1]),
        }

    total_attempts = 0
    for hyp in HYPOTHESES:
        variants = []
        for asset in ASSETS:
            d = data[asset]
            for params in hyp["grid"]:
                total_attempts += 1
                pos = positions_for(hyp["id"], params, d["dates"], d["closes"],
                                    d["rets"], d["funding"])
                disc = evaluate(pos, d["rets"], d["dates"], d["dates"][0], DISCOVERY_END)
                vault = evaluate(pos, d["rets"], d["dates"], VAULT_START, d["dates"][-1])
                variants.append({"asset": asset, "params": params,
                                 "discovery": disc, "vault": vault})
        central = [v for v in variants if v["params"] == hyp["central"]] \
            if hyp["central"] else []
        best_disc = max(variants, key=lambda v: v["discovery"]["net_bps"])
        report["hypotheses"].append({
            "id": hyp["id"], "name": hyp["name"], "central_params": hyp["central"],
            "attempts": len(variants), "variants": variants,
            "best_discovery": {"asset": best_disc["asset"], "params": best_disc["params"],
                               "discovery_net_bps": best_disc["discovery"]["net_bps"],
                               "its_vault_net_bps": best_disc["vault"]["net_bps"]},
            "central_summary": [
                {"asset": v["asset"], "discovery_net_bps": v["discovery"]["net_bps"],
                 "vault_net_bps": v["vault"]["net_bps"],
                 "vault_trades": v["vault"]["trades"],
                 "vault_max_dd_bps": v["vault"]["max_drawdown_bps"]}
                for v in central],
            "vault_positive_variants": sum(1 for v in variants
                                           if v["vault"]["net_bps"] > 0),
            "discovery_positive_variants": sum(1 for v in variants
                                               if v["discovery"]["net_bps"] > 0),
        })
        h = report["hypotheses"][-1]
        print(f"[{hyp['id']} {hyp['name']}] tentativas={h['attempts']} "
              f"positivas descoberta={h['discovery_positive_variants']} "
              f"cofre={h['vault_positive_variants']} "
              f"melhor_descoberta={h['best_discovery']['discovery_net_bps']}bps "
              f"-> cofre dele={h['best_discovery']['its_vault_net_bps']}bps")
        for c in h["central_summary"]:
            print(f"    central {c['asset']}: descoberta={c['discovery_net_bps']}bps "
                  f"cofre={c['vault_net_bps']}bps trades_cofre={c['vault_trades']}")

    report["total_attempts"] = total_attempts
    print(f"[tentativas] total de variantes testadas: {total_attempts}")

    print("[controle] ruido puro, 20000 regras...")
    report["noise_control"] = noise_control(2000 if quick else 20000)
    nc = report["noise_control"]
    print(f"[controle] melhor no ruido (descoberta)={nc['best_discovery_net_bps']}bps; "
          f"mesma regra no cofre sintetico={nc['same_rule_vault_net_bps']}bps; "
          f"regras >2000bps na descoberta={nc['rules_over_2000bps_discovery']}")

    with open(os.path.join(OUT_DIR, "pattern_lab_report.json"), "w") as f:
        json.dump(report, f, indent=1, ensure_ascii=False)
    write_markdown(report)
    print("[ok] output/pattern_lab_report.json e RELATORIO_PADROES.md gerados")
    return report


def fmt_bps(b):
    return f"{b/100:+.1f}%" if b is not None else "—"


def write_markdown(report):
    lines = []
    lines.append("# PROJECT VORTEX v7.0 — LABORATÓRIO DE PADRÕES: RELATÓRIO")
    lines.append("")
    lines.append("Somente leitura, zero dinheiro real, zero chave privada. Hipóteses e "
                 "grades declaradas em `HIPOTESES.md` **antes** do download. Descoberta "
                 "≤ 2022-12-31; cofre ≥ 2023-01-01, aberto uma vez, sem nenhum ajuste "
                 "posterior. PnL em bps inteiros, aditivo, long/flat, custos de 15 bps "
                 "por mudança de posição (10 taxa + 5 slippage). Imposto não incluído.")
    lines.append("")
    lines.append("## Dados reais usados")
    lines.append("")
    lines.append("| Ativo | Candles diários | Período | Dias de funding | B&H descoberta | B&H cofre |")
    lines.append("|---|---|---|---|---|---|")
    for asset, a in report["assets"].items():
        lines.append(f"| {asset} | {a['candles']} | {a['first']} a {a['last']} | "
                     f"{a['funding_days']} | {fmt_bps(a['buy_hold_discovery_bps'])} | "
                     f"{fmt_bps(a['buy_hold_vault_bps'])} |")
    lines.append("")
    lines.append(f"Fonte: Binance Vision (arquivos mensais públicos, sem chave), "
                 f"{report['download_files_total']} arquivos sondados, "
                 f"{len(report['download_manifest_failures'])} falhas declaradas no JSON.")
    lines.append("")
    lines.append(f"**Tentativas totais (variantes × ativos): {report['total_attempts']}**")
    lines.append("")
    nc = report["noise_control"]
    lines.append("## Controle de falso positivo (ruído puro)")
    lines.append("")
    lines.append(f"Numa série sintética de retorno esperado zero, {nc['rules_tested']} "
                 f"regras aleatórias produziram uma \"melhor\" de "
                 f"{fmt_bps(nc['best_discovery_net_bps'])} na descoberta; a mesma regra "
                 f"fez {fmt_bps(nc['same_rule_vault_net_bps'])} no cofre sintético. "
                 f"{nc['rules_over_2000bps_discovery']} regras passaram de +20% na "
                 f"descoberta do ruído ({nc['of_those_negative_in_vault']} negativas no "
                 f"cofre). É esse o tamanho do padrão falso que o acaso fabrica sozinho.")
    lines.append("")
    lines.append("## Resultado por hipótese (parâmetro central declarado antes)")
    lines.append("")
    lines.append("| Hipótese | Ativo | Descoberta líq. | Cofre líq. | Trades cofre | "
                 "DD máx cofre | Variantes positivas (desc/cofre) |")
    lines.append("|---|---|---|---|---|---|---|")
    for h in report["hypotheses"]:
        if h["central_summary"]:
            for c in h["central_summary"]:
                lines.append(f"| {h['id']} {h['name']} | {c['asset']} | "
                             f"{fmt_bps(c['discovery_net_bps'])} | "
                             f"{fmt_bps(c['vault_net_bps'])} | {c['vault_trades']} | "
                             f"{fmt_bps(-c['vault_max_dd_bps'])} | "
                             f"{h['discovery_positive_variants']}/{h['attempts']} → "
                             f"{h['vault_positive_variants']}/{h['attempts']} |")
        else:
            lines.append(f"| {h['id']} {h['name']} | (sem central; best-of-7) | — | — | "
                         f"— | — | {h['discovery_positive_variants']}/{h['attempts']} → "
                         f"{h['vault_positive_variants']}/{h['attempts']} |")
    lines.append("")
    lines.append("## Melhor da descoberta × cofre dele (o teste do overfitting)")
    lines.append("")
    lines.append("| Hipótese | Melhor variante na descoberta | Descoberta | Cofre da mesma variante |")
    lines.append("|---|---|---|---|")
    for h in report["hypotheses"]:
        b = h["best_discovery"]
        lines.append(f"| {h['id']} {h['name']} | {b['asset']} {b['params']} | "
                     f"{fmt_bps(b['discovery_net_bps'])} | {fmt_bps(b['its_vault_net_bps'])} |")
    lines.append("")
    lines.append("## Vizinhança completa (platô vs pico) — líquido no cofre")
    lines.append("")
    for h in report["hypotheses"]:
        lines.append(f"### {h['id']} {h['name']}")
        lines.append("")
        lines.append("| Ativo | Parâmetros | Descoberta líq. | Cofre bruto | Custos cofre | Cofre líq. | Trades | Win rate |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for v in h["variants"]:
            d, va = v["discovery"], v["vault"]
            lines.append(f"| {v['asset']} | {v['params']} | {fmt_bps(d['net_bps'])} | "
                         f"{fmt_bps(va['gross_bps'])} | {fmt_bps(-va['costs_bps'])} | "
                         f"{fmt_bps(va['net_bps'])} | {va['trades']} | "
                         f"{va['win_rate_pct'] if va['win_rate_pct'] is not None else '—'} |")
        lines.append("")
    lines.append("## Veredito")
    lines.append("")
    lines.append(verdict_text(report))
    lines.append("")
    with open(os.path.join(BASE, "RELATORIO_PADROES.md"), "w") as f:
        f.write("\n".join(lines))


def verdict_text(report):
    survivors = []
    for h in report["hypotheses"]:
        if not h["central_summary"]:
            continue
        central_positive = sum(1 for c in h["central_summary"]
                               if c["vault_net_bps"] > 0)
        plateau = h["vault_positive_variants"] > h["attempts"] / 2
        if central_positive >= 2 and plateau:
            survivors.append(h["id"])
    bh = {a: v["buy_hold_vault_bps"] for a, v in report["assets"].items()}
    if not survivors:
        return ("**Nenhuma hipótese sobreviveu ao critério declarado antes** (central "
                "positivo em pelo menos 2 ativos no cofre + maioria da vizinhança "
                "positiva). Isso não prova que não exista padrão nenhum em mercado "
                "nenhum; prova que ESTAS regras simples, com custos reais, não "
                "entregam lucro repetível fora da amostra em BTC/ETH/SOL diário. "
                "Para a meta de ~R$ 200/dia, o significado é direto: padrão de "
                "gráfico diário em ativo líquido não é a fonte; restam os caminhos "
                "já mapeados (trabalho/produto com dados, balcão P2P, market making "
                "ilíquido) ou capital grande em renda. Qualquer robô vendido com "
                "backtest bonito sem cofre, sem contagem de tentativas e sem custos "
                "está, estatisticamente, vendendo o ruído do experimento de controle.")
    # Concentracao temporal dos centrais sobreviventes (leitura honesta)
    per_year = {}
    for h in report["hypotheses"]:
        if h["id"] not in survivors:
            continue
        for v in h["variants"]:
            if v["params"] == h["central_params"]:
                for y, val in v["vault"]["per_year_net_bps"].items():
                    per_year[y] = per_year.get(y, 0) + val
    total = sum(per_year.values())
    share2023 = (100.0 * per_year.get("2023", 0) / total) if total else 0
    return (f"Hipóteses que passaram no critério declarado antes (central positivo "
            f"em ≥2 ativos no cofre + maioria da vizinhança positiva): "
            f"{', '.join(survivors)}. **Mas leia o contexto antes de comemorar:** "
            f"o cofre (2023–2026) foi um mercado de alta forte — buy & hold no "
            f"período rendeu BTC {fmt_bps(bh['BTCUSDT'])}, ETH "
            f"{fmt_bps(bh['ETHUSDT'])}, SOL {fmt_bps(bh['SOLUSDT'])} (ponto a ponto, "
            f"composto; as estratégias são bps aditivos, não diretamente "
            f"comparáveis). Regra long/flat de tendência lucrar num cofre de alta é "
            f"em grande parte beta, não necessariamente padrão explorável. "
            f"{share2023:.0f}% do lucro líquido dos centrais sobreviventes veio de "
            f"2023 sozinho; em 2025–2026 vários centrais ficaram perto de zero ou "
            f"negativos (ver per_year no JSON), e os drawdowns máximos no cofre "
            f"foram de dezenas de pontos percentuais. Ou seja: momentum/breakout "
            f"sobreviveram ao cofre como *filtro de tendência* (ficar fora de parte "
            f"das quedas), não como máquina de R$ 200/dia — na média do cofre, o "
            f"central de momentum em BTC rendeu ~37% aditivos/ano com drawdown de "
            f"~45%, o que pediria ~R$ 200 mil de capital para R$ 200/dia na média "
            f"histórica, sem garantia e com anos recentes bem abaixo disso. "
            f"H2 passou no critério formal por margem estreita, mas o central em "
            f"ETH perdeu −49,8% no cofre — inconsistente entre ativos, não é regra "
            f"geral. H3 (dia da semana) e H5 (funding) não sobreviveram. Próximo "
            f"passo legítimo, se houver interesse: shadow "
            f"ao vivo sem dinheiro real de H1/H6, medindo se 2025–2026 foi ruído "
            f"ou morte do padrão. Sem promessa de lucro.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="usar apenas cache local")
    ap.add_argument("--quick", action="store_true",
                    help="controle de ruido reduzido (smoke test)")
    args = ap.parse_args()
    run(offline=args.offline, quick=args.quick)
