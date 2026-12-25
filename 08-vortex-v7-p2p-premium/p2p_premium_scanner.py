#!/usr/bin/env python3
"""PROJECT VORTEX v7 — Prêmio P2P do USDT no Brasil (shadow, somente leitura).

Mede, com dados públicos reais:
  A) taker-taker: comprar USDT no livro spot BRL e vender no anúncio de
     compra do P2P (Bybit/OKX);
  B) maker-P2P: comprar no spot e anunciar a venda no P2P no preço do
     melhor anúncio de venda vigente (tempo de espera desconhecido,
     declarado como limitação).
Zero dinheiro real, zero chave, zero float para dinheiro/preço/taxa/PnL.
Preços em micro-BRL (1e6), quantidades USDT em 1e8, dinheiro em micro-BRL.
"""
import argparse
import json
import os
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

MICRO = 1_000_000
QTY_SCALE = 100_000_000
BUDGETS_MICRO = [1_000 * MICRO, 5_000 * MICRO, 10_000 * MICRO]
# Taxas taker spot ASSUMIDAS (cenário declarado, não cotação da venue):
SPOT_FEE_BPS = {"mercadobitcoin": 30, "foxbit": 25, "binance": 10,
                "okx": 10, "bitget": 10}
RISK_PROVISIONS_BPS = [0, 10, 25, 50]
TAX_ON_PROFIT_BPS = 1500  # 15% sobre o lucro, cenário com imposto


def parse_scaled(text, scale_exp):
    """'5.714' com exp=6 -> 5714000. Sem float."""
    s = str(text).strip()
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    whole, _, frac = s.partition(".")
    frac = (frac + "0" * scale_exp)[:scale_exp]
    value = int(whole or "0") * (10 ** scale_exp) + int(frac or "0")
    return -value if neg else value


def bps_of(part, whole):
    if whole == 0:
        return 0
    return part * 10_000 // whole


def sweep_buy(asks, budget_micro, fee_bps):
    """Compra varrendo asks [(preço_micro, qtd_1e8)]. Retorna
    (qtd_liquida_1e8, gasto_micro) já descontada a taxa sobre a qtd."""
    remaining = budget_micro
    qty = 0
    spent = 0
    for price, avail in asks:
        if remaining <= 0:
            break
        # custo de comprar `avail` inteiro, em micro-BRL
        cost_full = price * avail // QTY_SCALE
        if cost_full <= remaining:
            qty += avail
            spent += cost_full
            remaining -= cost_full
        else:
            part = remaining * QTY_SCALE // price
            qty += part
            spent += remaining
            remaining = 0
    qty_net = qty * (10_000 - fee_bps) // 10_000
    return qty_net, spent


def evaluate_cycle(spot_books, p2p_buy_ads, p2p_sell_ads):
    """Retorna lista de avaliações (dicts inteiros) do ciclo."""
    out = []
    for budget in BUDGETS_MICRO:
        for venue, asks in spot_books.items():
            if not asks:
                continue
            fee = SPOT_FEE_BPS.get(venue, 10)
            qty, spent = sweep_buy(asks, budget, fee)
            if qty <= 0 or spent <= 0:
                continue
            avg_buy = spent * QTY_SCALE // qty
            # A) taker: vender no melhor anúncio de compra que aceita o valor
            for ad_venue, ads in p2p_buy_ads.items():
                best = None
                for ad in ads:
                    proceeds = qty * ad["price_micro"] // QTY_SCALE
                    if ad["min_micro"] <= proceeds <= ad["max_micro"]:
                        if best is None or proceeds > best[0]:
                            best = (proceeds, ad)
                if best:
                    proceeds, ad = best
                    out.append({
                        "model": "taker_p2p", "budget_micro": budget,
                        "spot_venue": venue, "p2p_venue": ad_venue,
                        "avg_buy_micro": avg_buy,
                        "sell_price_micro": ad["price_micro"],
                        "qty_1e8": qty, "spent_micro": spent,
                        "proceeds_micro": proceeds,
                        "gross_micro": proceeds - spent,
                        "gross_bps": bps_of(proceeds - spent, spent),
                    })
            # B) maker: anunciar no preço do melhor anúncio de venda
            for ad_venue, ads in p2p_sell_ads.items():
                if not ads:
                    continue
                price = min(a["price_micro"] for a in ads)
                proceeds = qty * price // QTY_SCALE
                out.append({
                    "model": "maker_p2p", "budget_micro": budget,
                    "spot_venue": venue, "p2p_venue": ad_venue,
                    "avg_buy_micro": avg_buy, "sell_price_micro": price,
                    "qty_1e8": qty, "spent_micro": spent,
                    "proceeds_micro": proceeds,
                    "gross_micro": proceeds - spent,
                    "gross_bps": bps_of(proceeds - spent, spent),
                })
    return out


def net_after_provisions(gross_micro, spent_micro, risk_bps,
                         with_tax=False):
    risk = spent_micro * risk_bps // 10_000
    net = gross_micro - risk
    if with_tax and net > 0:
        net -= net * TAX_ON_PROFIT_BPS // 10_000
    return net


# ---------------- coleta pública ----------------

def fetch_json(url, data=None, timeout=20):
    headers = {"User-Agent": "Mozilla/5.0",
               "Content-Type": "application/json"}
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(
        url, data=body, headers=headers,
        method="POST" if body else "GET")
    started = time.perf_counter_ns()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode())
        rtt_ms = (time.perf_counter_ns() - started) // 1_000_000
        return payload, None, rtt_ms
    except Exception as exc:  # erro registrado, nunca inventado
        rtt_ms = (time.perf_counter_ns() - started) // 1_000_000
        kind = (f"http_{exc.code}" if isinstance(exc, urllib.error.HTTPError)
                else type(exc).__name__)
        return None, kind, rtt_ms


def parse_asks(rows):
    asks = []
    for row in rows or []:
        price = parse_scaled(row[0], 6)
        qty = parse_scaled(row[1], 8)
        if price > 0 and qty > 0:
            asks.append((price, qty))
    return sorted(asks)


SPOT_SOURCES = {
    "binance": "https://data-api.binance.vision/api/v3/depth?symbol=USDTBRL&limit=20",
    "mercadobitcoin": "https://api.mercadobitcoin.net/api/v4/USDT-BRL/orderbook",
    "foxbit": "https://api.foxbit.com.br/rest/v3/markets/usdtbrl/orderbook",
    "okx": "https://www.okx.com/api/v5/market/books?instId=USDT-BRL&sz=20",
    "bitget": "https://api.bitget.com/api/v2/spot/market/orderbook?symbol=USDTBRL&type=step0&limit=20",
}


def fetch_spot(venue):
    data, err, rtt = fetch_json(SPOT_SOURCES[venue])
    if err or not data:
        return venue, [], err, rtt
    try:
        if venue in ("binance", "mercadobitcoin", "foxbit"):
            asks = parse_asks(data.get("asks"))
        elif venue == "okx":
            asks = parse_asks(data["data"][0].get("asks"))
        elif venue == "bitget":
            asks = parse_asks(data["data"].get("asks"))
        else:
            asks = []
    except (KeyError, IndexError, TypeError, ValueError):
        return venue, [], "parse_error", rtt
    return venue, asks, None, rtt


def fetch_bybit_p2p(side):
    """side '0' = anúncios de compra (você vende); '1' = de venda."""
    data, err, rtt = fetch_json(
        "https://api2.bybit.com/fiat/otc/item/online",
        {"userId": "", "tokenId": "USDT", "currencyId": "BRL",
         "payment": [], "side": side, "size": "20", "page": "1",
         "amount": "", "authMaker": False, "canTrade": False})
    if err or not data:
        return [], err, rtt
    ads = []
    for it in data.get("result", {}).get("items", []):
        rate = it.get("recentExecuteRate") or 0
        if rate and rate < 90:  # filtra anunciante com execução ruim
            continue
        ads.append({
            "price_micro": parse_scaled(it["price"], 6),
            "min_micro": parse_scaled(it["minAmount"], 6),
            "max_micro": parse_scaled(it["maxAmount"], 6),
            "qty_1e8": parse_scaled(it.get("lastQuantity", "0"), 8),
        })
    return ads, None, rtt


def fetch_okx_p2p(side):
    """side 'buy' = anúncios de compra; 'sell' = de venda."""
    url = ("https://www.okx.com/v3/c2c/tradingOrders/books?"
           "quoteCurrency=brl&baseCurrency=usdt&side=" + side +
           "&paymentMethod=pix&userType=all&showTrade=false"
           "&showFollow=false&showAlreadyTraded=false&isAbleFilter=false")
    data, err, rtt = fetch_json(url)
    if err or not data:
        return [], err, rtt
    ads = []
    for it in data.get("data", {}).get(side, []):
        compl = it.get("30DayCompletionRate") or "0"
        if parse_scaled(compl, 4) < 9000:  # < 90% de conclusão
            continue
        ads.append({
            "price_micro": parse_scaled(it["price"], 6),
            "min_micro": parse_scaled(it["quoteMinAmountPerOrder"], 6),
            "max_micro": parse_scaled(it["quoteMaxAmountPerOrder"], 6),
            "qty_1e8": parse_scaled(it.get("availableAmount", "0"), 8),
        })
    return ads, None, rtt


def collect_cycle():
    jobs = {}
    with ThreadPoolExecutor(max_workers=9) as pool:
        futs = {v: pool.submit(fetch_spot, v) for v in SPOT_SOURCES}
        futs["bybit_buy"] = pool.submit(fetch_bybit_p2p, "0")
        futs["bybit_sell"] = pool.submit(fetch_bybit_p2p, "1")
        futs["okx_buy"] = pool.submit(fetch_okx_p2p, "buy")
        futs["okx_sell"] = pool.submit(fetch_okx_p2p, "sell")
        for name, fut in futs.items():
            jobs[name] = fut.result()
    spot_books, sources = {}, {}
    for venue in SPOT_SOURCES:
        _v, asks, err, rtt = jobs[venue]
        spot_books[venue] = asks
        sources[venue] = {"status": "ok" if asks else (err or "empty"),
                          "rtt_ms": rtt,
                          "best_ask_micro": asks[0][0] if asks else None}
    p2p_buy, p2p_sell = {}, {}
    for venue, key_buy, key_sell in (("bybit", "bybit_buy", "bybit_sell"),
                                     ("okx", "okx_buy", "okx_sell")):
        ads, err, rtt = jobs[key_buy]
        p2p_buy[venue] = ads
        sources[key_buy] = {"status": "ok" if ads else (err or "empty"),
                            "rtt_ms": rtt, "ads": len(ads),
                            "best_price_micro":
                                max((a["price_micro"] for a in ads),
                                    default=None)}
        ads, err, rtt = jobs[key_sell]
        p2p_sell[venue] = ads
        sources[key_sell] = {"status": "ok" if ads else (err or "empty"),
                             "rtt_ms": rtt, "ads": len(ads),
                             "best_price_micro":
                                 min((a["price_micro"] for a in ads),
                                     default=None)}
    return spot_books, p2p_buy, p2p_sell, sources


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(run_id TEXT PRIMARY KEY, started_at TEXT,
  cycles INTEGER);
CREATE TABLE IF NOT EXISTS observations(run_id TEXT, cycle INTEGER,
  ts TEXT, model TEXT, budget_micro INTEGER, spot_venue TEXT,
  p2p_venue TEXT, avg_buy_micro INTEGER, sell_price_micro INTEGER,
  qty_1e8 INTEGER, spent_micro INTEGER, proceeds_micro INTEGER,
  gross_micro INTEGER, gross_bps INTEGER);
CREATE TABLE IF NOT EXISTS sources(run_id TEXT, cycle INTEGER, source TEXT,
  status TEXT, rtt_ms INTEGER, best_price_micro INTEGER);
"""


def fmt_brl(micro):
    sign = "-" if micro < 0 else ""
    micro = abs(micro)
    return f"{sign}{micro // MICRO}.{micro % MICRO:06d}"


def percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, (len(ordered) * pct) // 100)
    return ordered[idx]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=30)
    parser.add_argument("--interval-s", type=int, default=20)
    parser.add_argument("--db", default="output/p2p_shadow.db")
    parser.add_argument("--report-json", default="output/p2p_report.json")
    parser.add_argument("--report-md", default="RELATORIO_P2P_V7.md")
    args = parser.parse_args()

    run_id = uuid.uuid4().hex[:16]
    os.makedirs(os.path.dirname(args.db) or ".", exist_ok=True)
    conn = sqlite3.connect(args.db)
    conn.executescript(SCHEMA)
    conn.execute("INSERT INTO runs VALUES (?,?,?)",
                 (run_id, datetime.now(timezone.utc).isoformat(),
                  args.cycles))
    conn.commit()

    all_obs, source_log = [], []
    for cycle in range(1, args.cycles + 1):
        spot, p2p_buy, p2p_sell, sources = collect_cycle()
        obs = evaluate_cycle(spot, p2p_buy, p2p_sell)
        ts = datetime.now(timezone.utc).isoformat()
        for o in obs:
            conn.execute(
                "INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, cycle, ts, o["model"], o["budget_micro"],
                 o["spot_venue"], o["p2p_venue"], o["avg_buy_micro"],
                 o["sell_price_micro"], o["qty_1e8"], o["spent_micro"],
                 o["proceeds_micro"], o["gross_micro"], o["gross_bps"]))
            o["cycle"] = cycle
            all_obs.append(o)
        for name, info in sources.items():
            conn.execute("INSERT INTO sources VALUES (?,?,?,?,?,?)",
                         (run_id, cycle, name, info["status"],
                          info["rtt_ms"], info.get("best_price_micro")
                          or info.get("best_ask_micro")))
            source_log.append({"cycle": cycle, "source": name, **info})
        conn.commit()
        best = max(obs, key=lambda o: o["gross_bps"], default=None)
        print(json.dumps({
            "cycle": cycle, "observations": len(obs),
            "best_model": best["model"] if best else None,
            "best_gross_bps": best["gross_bps"] if best else None,
            "best_route": (f"{best['spot_venue']}->{best['p2p_venue']}"
                           if best else None),
        }), flush=True)
        if cycle < args.cycles:
            time.sleep(args.interval_s)

    report = build_report(run_id, all_obs, source_log, args.cycles)
    with open(args.report_json, "w", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    with open(args.report_md, "w", encoding="utf-8") as handle:
        handle.write(render_md(report))
    print(json.dumps({"verdict": report["verdict"],
                      "cycles": args.cycles,
                      "observations": len(all_obs)}), flush=True)
    conn.close()


def summarize(obs):
    if not obs:
        return None
    bps = [o["gross_bps"] for o in obs]
    best = max(obs, key=lambda o: o["gross_bps"])
    scenarios = {}
    for risk in RISK_PROVISIONS_BPS:
        nets = [net_after_provisions(o["gross_micro"], o["spent_micro"],
                                     risk) for o in obs]
        nets_tax = [net_after_provisions(o["gross_micro"],
                                         o["spent_micro"], risk, True)
                    for o in obs]
        scenarios[f"risk_{risk}bps"] = {
            "positive": sum(1 for n in nets if n > 0),
            "total": len(nets),
            "median_net_micro": int(statistics.median(nets)),
            "positive_after_tax": sum(1 for n in nets_tax if n > 0),
            "median_net_after_tax_micro": int(statistics.median(nets_tax)),
        }
    return {
        "observations": len(obs),
        "gross_bps_p50": percentile(bps, 50),
        "gross_bps_p90": percentile(bps, 90),
        "gross_bps_max": max(bps),
        "positive_gross": sum(1 for b in bps if b > 0),
        "best": {k: best[k] for k in
                 ("cycle", "model", "budget_micro", "spot_venue",
                  "p2p_venue", "avg_buy_micro", "sell_price_micro",
                  "gross_micro", "gross_bps")},
        "scenarios": scenarios,
    }


def build_report(run_id, all_obs, source_log, cycles):
    by_model = {}
    for model in ("taker_p2p", "maker_p2p"):
        for budget in BUDGETS_MICRO:
            obs = [o for o in all_obs if o["model"] == model
                   and o["budget_micro"] == budget]
            by_model[f"{model}_{budget // MICRO}brl"] = summarize(obs)
    # melhor rota taker por ciclo (o que um operador capturaria)
    taker_best_per_cycle = []
    for cycle in range(1, cycles + 1):
        obs = [o for o in all_obs if o["cycle"] == cycle
               and o["model"] == "taker_p2p"
               and o["budget_micro"] == 5_000 * MICRO]
        if obs:
            taker_best_per_cycle.append(
                max(obs, key=lambda o: o["gross_bps"])["gross_bps"])
    maker_best_per_cycle = []
    for cycle in range(1, cycles + 1):
        obs = [o for o in all_obs if o["cycle"] == cycle
               and o["model"] == "maker_p2p"
               and o["budget_micro"] == 5_000 * MICRO]
        if obs:
            maker_best_per_cycle.append(
                max(obs, key=lambda o: o["gross_bps"])["gross_bps"])
    sources_summary = {}
    for entry in source_log:
        s = sources_summary.setdefault(entry["source"],
                                       {"ok": 0, "errors": {}})
        if entry["status"] == "ok":
            s["ok"] += 1
        else:
            s["errors"][entry["status"]] = \
                s["errors"].get(entry["status"], 0) + 1
    taker_med = percentile(taker_best_per_cycle, 50)
    maker_med = percentile(maker_best_per_cycle, 50)
    if taker_med is not None and taker_med > 25:
        verdict = ("prêmio taker-taker positivo e relevante na amostra: "
                   "comprar spot e vender no anúncio P2P pagou os custos "
                   "modelados na mediana dos ciclos.")
    elif maker_med is not None and maker_med > 50:
        verdict = ("taker-taker não paga; a margem está em ser o "
                   "anunciante P2P (maker), capturando o spread do "
                   "varejo em troca de espera, estoque e risco de Pix.")
    else:
        verdict = ("nem taker nem maker pagaram os custos modelados na "
                   "mediana: o prêmio P2P já está dentro do preço spot "
                   "BRL e o spread restante é fino demais.")
    return {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cycles": cycles,
        "assumptions": {
            "spot_fee_bps": SPOT_FEE_BPS,
            "risk_provisions_bps": RISK_PROVISIONS_BPS,
            "tax_on_profit_bps": TAX_ON_PROFIT_BPS,
            "p2p_taker_fee_bps": 0,
            "note": "taxas spot são cenário assumido; P2P taker "
                    "tipicamente sem taxa; transferência entre venues "
                    "não cobrada quando spot e P2P são a mesma casa, "
                    "e não modelada nas rotas cruzadas (limitação).",
        },
        "sources": sources_summary,
        "by_model_budget": by_model,
        "taker_best_gross_bps_per_cycle_5000brl": taker_best_per_cycle,
        "maker_best_gross_bps_per_cycle_5000brl": maker_best_per_cycle,
        "verdict": verdict,
        "limitations": [
            "Maker-P2P assume venda no preço do melhor anúncio vigente; "
            "tempo até um comprador aparecer não é medido e o preço do "
            "USDT/BRL pode se mover durante a espera.",
            "Risco de golpe de Pix, estorno e congelamento de conta "
            "entra só como provisão em bps, não como perda observada.",
            "Anúncios filtrados por taxa de execução/conclusão >= 90%; "
            "anúncio no topo pode não aceitar o tamanho ou o perfil.",
            "Imposto modelado como 15% sobre o lucro do giro; isenção "
            "mensal e regras vigentes podem mudar o líquido real.",
            "Shadow somente leitura: nenhum giro foi executado.",
        ],
    }


def render_md(report):
    lines = [
        "# PROJECT VORTEX v7 — Prêmio P2P do USDT (shadow)",
        "",
        f"Gerado em {report['generated_at']} | run `{report['run_id']}` "
        f"| ciclos: {report['cycles']}",
        "",
        "## Veredito",
        "",
        report["verdict"],
        "",
        "## Fontes",
        "",
        "| Fonte | Ciclos ok | Erros |",
        "|---|---:|---|",
    ]
    for name, info in sorted(report["sources"].items()):
        lines.append(f"| {name} | {info['ok']} | {info['errors']} |")
    lines += ["", "## Resultado por modelo e tamanho", "",
              "| Modelo/tamanho | Obs. | Bruto p50 (bps) | Bruto p90 "
              "(bps) | Máx (bps) | Positivas | Melhor rota |",
              "|---|---:|---:|---:|---:|---:|---|"]
    for key, s in report["by_model_budget"].items():
        if not s:
            lines.append(f"| {key} | 0 | - | - | - | - | - |")
            continue
        b = s["best"]
        lines.append(
            f"| {key} | {s['observations']} | {s['gross_bps_p50']} | "
            f"{s['gross_bps_p90']} | {s['gross_bps_max']} | "
            f"{s['positive_gross']} | {b['spot_venue']}->"
            f"{b['p2p_venue']} compra {fmt_brl(b['avg_buy_micro'])} "
            f"venda {fmt_brl(b['sell_price_micro'])} |")
    lines += ["", "## Cenários de provisão de risco (R$ 5.000)", ""]
    for key in ("taker_p2p_5000brl", "maker_p2p_5000brl"):
        s = report["by_model_budget"].get(key)
        if not s:
            continue
        lines.append(f"### {key}")
        lines.append("")
        lines.append("| Provisão | Positivas | Mediana líquida (R$) | "
                     "Positivas após imposto | Mediana após imposto (R$) |")
        lines.append("|---|---:|---:|---:|---:|")
        for name, sc in s["scenarios"].items():
            lines.append(
                f"| {name} | {sc['positive']}/{sc['total']} | "
                f"{fmt_brl(sc['median_net_micro'])} | "
                f"{sc['positive_after_tax']}/{sc['total']} | "
                f"{fmt_brl(sc['median_net_after_tax_micro'])} |")
        lines.append("")
    lines += ["## Limitações", ""]
    lines += [f"- {item}" for item in report["limitations"]]
    lines.append("")
    return "\n".join(lines)


if __name__ == "__main__":
    main()
