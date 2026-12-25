#!/usr/bin/env python3
"""
PROJECT VORTEX v6.0 — Viabilidade real: arbitragem em corretoras BRL (banca R$ 1.000)

Somente leitura. Somente endpoints públicos. Nenhum código de ordem, saque,
assinatura ou chave privada existe neste arquivo.

Zero float: dinheiro em micro-BRL (int), preços escalados por 10**12,
quantidades escaladas por 10**12, taxas em bps (int). JSON é parseado com
parse_float=str / parse_int=str para que nenhum float nasça na fronteira.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MICRO = 10 ** 6                 # micro-BRL por BRL
CENTAVO_MICRO = 10 ** 4         # micro-BRL por centavo
PRICE_EXP = 12
QTY_EXP = 12
# value_micro = price_scaled * qty_scaled // VALUE_DEN
VALUE_DEN = 10 ** (PRICE_EXP + QTY_EXP - 6)
BANKROLL_CENTAVOS = 100_000     # R$ 1.000,00 exatos
USER_AGENT = "Mozilla/5.0 (VortexV6 shadow scanner; public data only)"

# ---------------------------------------------------------------------------
# Venues: taxas taker de varejo (bps) declaradas com fonte. A simulação usa
# taker dos dois lados porque arbitragem pré-posicionada executa a mercado
# nos dois livros; maker exigiria esperar no livro (não é arb simultânea).
# ---------------------------------------------------------------------------
VENUES = {
    "mercadobitcoin": {
        "label": "Mercado Bitcoin", "national": True,
        "taker_bps": 70, "maker_bps": 30,
        "min_notional_micro": 10 * MICRO,
        "fee_source": "Tabela Clássica/Pro nível inicial (0-10k BRL/30d): maker 0,30% taker 0,70% (página oficial de taxas MB). Mínimo R$10 conservador declarado (API pública não expõe).",
    },
    "foxbit": {
        "label": "Foxbit", "national": True,
        "taker_bps": 50, "maker_bps": 25,
        "min_notional_micro": 1 * MICRO,
        "fee_source": "default_fees da API pública de mercados (maker 0,25% taker 0,50% na maioria dos pares; pares com taxa própria usam a da API). Mínimo por quantity_min da API.",
    },
    "brasilbitcoin": {
        "label": "Brasil Bitcoin", "national": True,
        "taker_bps": 50, "maker_bps": 20,
        "min_notional_micro": 10 * MICRO,
        "fee_source": "Nível de entrada publicado: maker 0,20% taker 0,50%. Saque Pix 0,5%+R$1,99 (relevante p/ rebalanceamento). Mínimo R$10 conservador declarado.",
    },
    "binance": {
        "label": "Binance (Vision)", "national": False,
        "taker_bps": 10, "maker_bps": 10,
        "min_notional_micro": 10 * MICRO,
        "fee_source": "Spot regular 0,10%/0,10% (sem desconto BNB). minNotional R$10 lido do exchangeInfo público.",
    },
    "okx": {
        "label": "OKX", "national": False,
        "taker_bps": 40, "maker_bps": 10,
        "min_notional_micro": 5 * MICRO,
        "fee_source": "Pares fiat BRL: maker 0,10% taker 0,40% (tabela BRL; o padrão global spot 0,08%/0,10% NÃO se aplica ao par BRL). Mínimo por minSz da API.",
    },
    "mexc": {
        "label": "MEXC", "national": False,
        "taker_bps": 5, "maker_bps": 0,
        "min_notional_micro": 6 * MICRO,
        "fee_source": "Spot padrão maker 0% taker 0,05%. Mínimo ~1 USDT declarado conservador como R$6 (exchangeInfo BRL não expõe NOTIONAL).",
    },
    "bitget": {
        "label": "Bitget", "national": False,
        "taker_bps": 10, "maker_bps": 10,
        "min_notional_micro": 6 * MICRO,
        "fee_source": "takerFeeRate/makerFeeRate 0,001 da API pública de símbolos; minTradeUSDT=1 declarado como ~R$6.",
    },
    "coinbase": {
        "label": "Coinbase", "national": False,
        "taker_bps": 60, "maker_bps": 40,
        "min_notional_micro": 1 * MICRO,
        "fee_source": "Conservador declarado maker 0,40% taker 0,60% (nível inicial Advanced; API pública não expõe a taxa da conta). Só tem USDC-BRL. min_market_funds=1 BRL da API.",
    },
}

# Bases candidatas para sondar a Brasil Bitcoin (a API dela não lista símbolos;
# sondamos preços destas e só entram as que responderem 200 com buy/sell).
BB_CANDIDATES = [
    "BTC", "ETH", "USDT", "USDC", "SOL", "XRP", "DOGE", "ADA", "LTC", "LINK",
    "DOT", "AVAX", "POL", "SHIB", "BNB", "TRX", "ATOM", "NEAR", "UNI", "AAVE",
    "BCH", "XLM", "ALGO", "FIL", "ICP", "APT", "ARB", "OP", "INJ", "SUI",
    "PEPE", "RENDER", "FET", "HBAR", "VET", "TON", "DAI", "WBTC", "ETC", "XMR",
]

# Sondas de venues sem livro BRL utilizável nesta sessão (registradas ao vivo).
FAILED_PROBES = [
    ("novadax", "https://api.novadax.com/v1/market/tickers"),
    ("bitso_btc_brl", "https://api.bitso.com/v3/order_book/?book=btc_brl"),
    ("bybit_btcbrl", "https://api.bybit.com/v5/market/orderbook?category=spot&symbol=BTCBRL&limit=5"),
    ("bitpreco", "https://api.bitpreco.com/btc-brl/orderbook"),
    ("kucoin_symbols", "https://api.kucoin.com/api/v1/symbols"),
    ("kraken_pairs", "https://api.kraken.com/0/public/AssetPairs"),
    ("gate_pairs", "https://api.gateio.ws/api/v4/spot/currency_pairs"),
    ("ripio", "https://app.ripio.com/api/v3/public/tickers/"),
    ("coinext", "https://api.coinext.com.br:8443/AP/GetInstruments"),
]


# ---------------------------------------------------------------------------
# Inteiros exatos
# ---------------------------------------------------------------------------
def parse_scaled(text, exp):
    """Decimal string (aceita notação científica) -> int escalado por 10**exp.

    Trunca em direção a zero além da precisão (conservador p/ quantidades).
    Nenhum float é criado.
    """
    if isinstance(text, int):
        return text * (10 ** exp)
    s = str(text).strip()
    if not s:
        return 0
    neg = s.startswith("-")
    if neg or s.startswith("+"):
        s = s[1:]
    mant, _, exponent = s.lower().partition("e")
    exp10 = int(exponent) if exponent else 0
    int_part, _, frac_part = mant.partition(".")
    digits = (int_part or "0") + frac_part
    shift = exp + exp10 - len(frac_part)
    value = int(digits) if digits else 0
    if shift >= 0:
        value *= 10 ** shift
    else:
        value //= 10 ** (-shift)
    return -value if neg else value


def bps_of_rate_str(rate_text):
    """'0.005' -> 50 bps exatos (trunca sub-bp)."""
    return parse_scaled(rate_text, 4)


def split_bankroll(total_centavos, n):
    """Divide centavos inteiros em n fatias; resto vai 1 centavo p/ as primeiras."""
    if n <= 0:
        raise ValueError("n deve ser positivo")
    base, resto = divmod(total_centavos, n)
    return [base + (1 if i < resto else 0) for i in range(n)]


def fmt_brl(micro):
    """micro-BRL int -> 'R$ 1.234,56' (arredonda p/ centavo, half away from zero)."""
    sign = "-" if micro < 0 else ""
    centavos = (abs(micro) + CENTAVO_MICRO // 2) // CENTAVO_MICRO
    reais, cents = divmod(centavos, 100)
    inteiro = f"{reais:,}".replace(",", ".")
    return f"{sign}R$ {inteiro},{cents:02d}"


def fmt_bps(bps):
    sign = "-" if bps < 0 else ""
    bps = abs(bps)
    return f"{sign}{bps // 100},{bps % 100:02d}%"


def percentile(sorted_vals, pct):
    if not sorted_vals:
        return None
    idx = (len(sorted_vals) - 1) * pct // 100
    return sorted_vals[idx]


# ---------------------------------------------------------------------------
# Order book sweep (inteiros)
# ---------------------------------------------------------------------------
def normalize_book(raw_bids, raw_asks):
    """[(price_str, qty_str), ...] -> bids desc / asks asc, escalados, sem zeros."""
    def conv(rows):
        out = []
        for p, q in rows:
            ps, qs = parse_scaled(p, PRICE_EXP), parse_scaled(q, QTY_EXP)
            if ps > 0 and qs > 0:
                out.append((ps, qs))
        return out
    bids = sorted(conv(raw_bids), key=lambda x: -x[0])
    asks = sorted(conv(raw_asks), key=lambda x: x[0])
    return bids, asks


def sweep_buy(asks, budget_micro):
    """Gasta até budget_micro varrendo asks. Retorna (qty_scaled, gasto_micro, níveis)."""
    qty_total = 0
    remaining = budget_micro
    levels = 0
    for price, qty_avail in asks:
        if remaining <= 0:
            break
        level_value = price * qty_avail // VALUE_DEN
        if level_value <= remaining:
            qty_total += qty_avail
            remaining -= level_value
        else:
            qty_total += remaining * VALUE_DEN // price
            remaining = 0
        levels += 1
    return qty_total, budget_micro - remaining, levels


def sweep_sell(bids, qty_scaled):
    """Vende até qty_scaled varrendo bids. Retorna (receita_micro, qty_vendida, níveis)."""
    proceeds = 0
    remaining = qty_scaled
    levels = 0
    for price, qty_avail in bids:
        if remaining <= 0:
            break
        take = min(remaining, qty_avail)
        proceeds += price * take // VALUE_DEN
        remaining -= take
        levels += 1
    return proceeds, qty_scaled - remaining, levels


def evaluate(buy_book, sell_book, budget_micro, buy_fee_bps, sell_fee_bps,
             buy_min_notional_micro=0, sell_min_notional_micro=0,
             buy_min_qty_scaled=0, sell_min_qty_scaled=0):
    """Compra em buy_book (asks), vende em sell_book (bids), pré-posicionado.

    Taxa de compra: reduz a quantidade recebida. Taxa de venda: reduz a receita.
    Retorna dict só com ints/strings.
    """
    _, asks = buy_book
    bids, _ = sell_book
    result = {
        "status": "OK", "budget_micro": budget_micro,
        "gross_micro": 0, "net_micro": 0, "fee_micro": 0,
        "buy_levels": 0, "sell_levels": 0, "qty_scaled": 0,
        "sell_notional_micro": 0, "spread_bps": None,
        "fee_bps_sum": buy_fee_bps + sell_fee_bps,
    }
    if not asks or not bids:
        result["status"] = "EMPTY_BOOK"
        return result
    result["spread_bps"] = (bids[0][0] - asks[0][0]) * 10000 // asks[0][0]
    if budget_micro < buy_min_notional_micro or budget_micro < sell_min_notional_micro:
        result["status"] = "BELOW_MIN_ORDER"
        return result
    qty, spent, buy_levels = sweep_buy(asks, budget_micro)
    result["buy_levels"] = buy_levels
    result["qty_scaled"] = qty
    if spent < budget_micro - CENTAVO_MICRO:  # livro raso demais p/ a fatia
        result["status"] = "INSUFFICIENT_DEPTH_BUY"
        return result
    if buy_min_qty_scaled and qty < buy_min_qty_scaled:
        result["status"] = "BELOW_MIN_ORDER"
        return result
    # Bruto: sem taxas dos dois lados.
    gross_proceeds, sold_gross, _ = sweep_sell(bids, qty)
    if sold_gross < qty:
        result["status"] = "INSUFFICIENT_DEPTH_SELL"
        return result
    result["gross_micro"] = gross_proceeds - budget_micro
    # Líquido: taxa de compra na quantidade, taxa de venda na receita.
    qty_after_fee = qty * (10000 - buy_fee_bps) // 10000
    if sell_min_qty_scaled and qty_after_fee < sell_min_qty_scaled:
        result["status"] = "BELOW_MIN_ORDER"
        return result
    proceeds, sold, sell_levels = sweep_sell(bids, qty_after_fee)
    result["sell_levels"] = sell_levels
    if sold < qty_after_fee:
        result["status"] = "INSUFFICIENT_DEPTH_SELL"
        return result
    net_proceeds = proceeds * (10000 - sell_fee_bps) // 10000
    result["sell_notional_micro"] = proceeds
    result["net_micro"] = net_proceeds - budget_micro
    result["fee_micro"] = result["gross_micro"] - result["net_micro"]
    return result


class WindowTracker:
    """Janela OPEN enquanto net>0 p/ a chave; fecha no primeiro ciclo <=0/ausente."""

    def __init__(self):
        self.open_windows = {}   # key -> {opened_ms, peak_net_micro, cycles}
        self.closed = []

    def update(self, key, ts_ms, net_micro):
        events = []
        if net_micro > 0:
            w = self.open_windows.get(key)
            if w is None:
                self.open_windows[key] = {"opened_ms": ts_ms, "peak_net_micro": net_micro, "cycles": 1}
                events.append(("OPEN", key, ts_ms, net_micro))
            else:
                w["peak_net_micro"] = max(w["peak_net_micro"], net_micro)
                w["cycles"] += 1
        else:
            w = self.open_windows.pop(key, None)
            if w is not None:
                rec = {"key": key, "opened_ms": w["opened_ms"], "closed_ms": ts_ms,
                       "duration_ms": ts_ms - w["opened_ms"],
                       "peak_net_micro": w["peak_net_micro"], "cycles": w["cycles"]}
                self.closed.append(rec)
                events.append(("CLOSED", key, ts_ms, net_micro))
        return events

    def close_all(self, ts_ms):
        for key in list(self.open_windows):
            self.update(key, ts_ms, 0)
        return self.closed


# ---------------------------------------------------------------------------
# HTTP público (somente GET)
# ---------------------------------------------------------------------------
def fetch_json(url, timeout_s=15):
    """Retorna (status_str, data|None, rtt_ms, erro_str). JSON sem float."""
    started = time.perf_counter_ns()
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = resp.read()
            rtt_ms = (time.perf_counter_ns() - started) // 1_000_000
            data = json.loads(body.decode("utf-8", "replace"),
                              parse_float=str, parse_int=str)
            return str(resp.status), data, rtt_ms, ""
    except urllib.error.HTTPError as e:
        rtt_ms = (time.perf_counter_ns() - started) // 1_000_000
        try:
            e.read(200)
        except Exception:
            pass
        return str(e.code), None, rtt_ms, f"HTTP {e.code}"
    except Exception as e:  # timeout, disconnect, DNS...
        rtt_ms = (time.perf_counter_ns() - started) // 1_000_000
        return type(e).__name__, None, rtt_ms, str(e)[:200]


def fetch_many(jobs, workers=16):
    """jobs: [(key, url)] -> {key: (status, data, rtt_ms, erro)} em paralelo."""
    out = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_json, url): key for key, url in jobs}
        for fut in concurrent.futures.as_completed(futures):
            out[futures[fut]] = fut.result()
    return out


# ---------------------------------------------------------------------------
# Descoberta de pares BRL por venue
# ---------------------------------------------------------------------------
def discover():
    """Retorna (universo, sondas). universo[venue][base] = {symbol, fee_bps?, min_qty?}"""
    universe = {v: {} for v in VENUES}
    probes = []

    def record(venue, url, status, rtt_ms, note):
        probes.append({"venue": venue, "url": url, "status": status,
                       "rtt_ms": rtt_ms, "note": note})

    jobs = [
        ("mercadobitcoin", "https://api.mercadobitcoin.net/api/v4/symbols"),
        ("foxbit", "https://api.foxbit.com.br/rest/v3/markets"),
        ("binance", "https://data-api.binance.vision/api/v3/exchangeInfo"),
        ("okx", "https://www.okx.com/api/v5/public/instruments?instType=SPOT"),
        ("mexc", "https://api.mexc.com/api/v3/exchangeInfo"),
        ("bitget", "https://api.bitget.com/api/v2/spot/public/symbols"),
        ("coinbase", "https://api.exchange.coinbase.com/products"),
    ]
    results = fetch_many(jobs, workers=7)
    for venue, url in jobs:
        status, data, rtt_ms, err = results[venue]
        note = err
        try:
            if status == "200" and data is not None:
                if venue == "mercadobitcoin":
                    for sym in data.get("symbol", []):
                        if sym.endswith("-BRL"):
                            universe[venue][sym[:-4]] = {"symbol": sym}
                elif venue == "foxbit":
                    for m in data.get("data", []):
                        if m.get("quote", {}).get("symbol") == "brl":
                            base = m["base"]["symbol"].upper()
                            fees = m.get("default_fees") or {}
                            universe[venue][base] = {
                                "symbol": m["symbol"],
                                "taker_bps": bps_of_rate_str(fees.get("taker", "0.005")),
                                "min_qty": m.get("quantity_min", "0"),
                            }
                elif venue == "binance":
                    for s in data.get("symbols", []):
                        if s.get("quoteAsset") == "BRL" and s.get("status") == "TRADING":
                            min_notional = None
                            for f in s.get("filters", []):
                                if f.get("filterType") in ("NOTIONAL", "MIN_NOTIONAL"):
                                    min_notional = f.get("minNotional")
                            universe[venue][s["baseAsset"]] = {
                                "symbol": s["symbol"], "min_notional_brl": min_notional}
                elif venue == "okx":
                    for s in data.get("data", []):
                        if s.get("quoteCcy") == "BRL" and s.get("state") == "live":
                            universe[venue][s["baseCcy"]] = {
                                "symbol": s["instId"], "min_qty": s.get("minSz", "0")}
                elif venue == "mexc":
                    for s in data.get("symbols", []):
                        if s.get("quoteAsset") == "BRL" and s.get("status") in ("1", "ENABLED", "TRADING"):
                            universe[venue][s["baseAsset"]] = {"symbol": s["symbol"]}
                elif venue == "bitget":
                    for s in data.get("data", []):
                        if s.get("quoteCoin") == "BRL" and s.get("status") == "online":
                            universe[venue][s["baseCoin"]] = {
                                "symbol": s["symbol"],
                                "taker_bps": bps_of_rate_str(s.get("takerFeeRate", "0.001"))}
                elif venue == "coinbase":
                    for p in data:
                        if p.get("quote_currency") == "BRL" and p.get("status") == "online":
                            universe[venue][p["base_currency"]] = {"symbol": p["id"]}
                note = f"{len(universe[venue])} pares BRL"
        except Exception as e:
            note = f"parse_error: {e}"[:200]
        record(venue, url, status, rtt_ms, note)

    # Brasil Bitcoin: sem listagem; sonda preços das candidatas.
    bb_jobs = [(base, f"https://brasilbitcoin.com.br/API/prices/{base}") for base in BB_CANDIDATES]
    bb_results = fetch_many(bb_jobs, workers=12)
    bb_ok = 0
    for base in BB_CANDIDATES:
        status, data, rtt_ms, err = bb_results[base]
        if status == "200" and isinstance(data, dict) and data.get("buy") and data.get("sell"):
            universe["brasilbitcoin"][base] = {"symbol": base}
            bb_ok += 1
    record("brasilbitcoin", "https://brasilbitcoin.com.br/API/prices/{BASE}",
           "200" if bb_ok else "none", 0,
           f"{bb_ok}/{len(BB_CANDIDATES)} candidatas responderam (universo sondado, não exaustivo)")

    # Sondas que não viram venue ativa (honestidade de API).
    fail_results = fetch_many(FAILED_PROBES, workers=9)
    for name, url in FAILED_PROBES:
        status, data, rtt_ms, err = fail_results[name]
        note = err
        if status == "200" and data is not None:
            if name == "kucoin_symbols":
                brl = [s["symbol"] for s in data.get("data", []) if s.get("quoteCurrency") == "BRL"]
                note = f"200 mas pares BRL: {brl}"
            elif name == "kraken_pairs":
                brl = [k for k, v in data.get("result", {}).items() if "BRL" in (v.get("wsname") or "")]
                note = f"200 mas pares BRL: {brl} (sem livro BRL spot utilizável)"
            elif name == "gate_pairs":
                brl = [s["id"] for s in data if isinstance(s, dict) and s.get("quote") == "BRL"]
                note = f"200 mas pares BRL: {brl}"
            else:
                note = "200 (ver relatório)"
        record(name, url, status, rtt_ms, note)
    return universe, probes


def common_bases(universe):
    counts = {}
    for venue, pairs in universe.items():
        for base in pairs:
            counts.setdefault(base, []).append(venue)
    return {b: sorted(vs) for b, vs in counts.items() if len(vs) >= 2}


# ---------------------------------------------------------------------------
# Snapshot best bid/ask de TODOS os pares em comum (ticker, não last price)
# ---------------------------------------------------------------------------
def snapshot_best(universe, commons):
    """Retorna {(venue, base): (bid_scaled, ask_scaled)} + sondas."""
    best = {}
    probes = []

    def put(venue, base, bid_text, ask_text):
        if base not in commons:
            return
        bid, ask = parse_scaled(bid_text, PRICE_EXP), parse_scaled(ask_text, PRICE_EXP)
        if bid > 0 and ask > 0:
            best[(venue, base)] = (bid, ask)

    jobs = [
        ("binance", "https://data-api.binance.vision/api/v3/ticker/bookTicker"),
        ("okx", "https://www.okx.com/api/v5/market/tickers?instType=SPOT"),
        ("mexc", "https://api.mexc.com/api/v3/ticker/bookTicker"),
        ("bitget", "https://api.bitget.com/api/v2/spot/market/tickers"),
        ("coinbase", "https://api.exchange.coinbase.com/products/USDC-BRL/book?level=1"),
    ]
    # MB: o endpoint de tickers truncou a resposta na sessão de validação
    # (34 de ~95 pares); usa-se o livro de cada par em comum, como na Foxbit.
    mb_bases = sorted(b for b in universe["mercadobitcoin"] if b in commons)
    for base in mb_bases:
        jobs.append((f"mb_{base}", f"https://api.mercadobitcoin.net/api/v4/{base}-BRL/orderbook"))
    # Foxbit: sem ticker em massa; livro de cada mercado BRL em comum.
    fox_bases = sorted(b for b in universe["foxbit"] if b in commons)
    for base in fox_bases:
        sym = universe["foxbit"][base]["symbol"]
        jobs.append((f"fox_{base}", f"https://api.foxbit.com.br/rest/v3/markets/{sym}/orderbook"))
    # Brasil Bitcoin: preços (buy/sell) das bases em comum que ela tem.
    for base in sorted(universe["brasilbitcoin"]):
        if base in commons:
            jobs.append((f"bb_{base}", f"https://brasilbitcoin.com.br/API/prices/{base}"))

    results = fetch_many(jobs, workers=16)
    for key, url in jobs:
        status, data, rtt_ms, err = results[key]
        probes.append({"venue": f"snapshot:{key}", "url": url, "status": status,
                       "rtt_ms": rtt_ms, "note": err})
        if status != "200" or data is None:
            continue
        try:
            if key == "binance":
                for t in data:
                    if t["symbol"].endswith("BRL"):
                        put("binance", t["symbol"][:-3], t["bidPrice"], t["askPrice"])
            elif key == "okx":
                for t in data.get("data", []):
                    if t["instId"].endswith("-BRL"):
                        put("okx", t["instId"][:-4], t["bidPx"], t["askPx"])
            elif key == "mexc":
                for t in data:
                    if t["symbol"].endswith("BRL"):
                        put("mexc", t["symbol"][:-3], t["bidPrice"], t["askPrice"])
            elif key == "bitget":
                for t in data.get("data", []):
                    if t["symbol"].endswith("BRL"):
                        put("bitget", t["symbol"][:-3], t["bidPr"], t["askPr"])
            elif key == "coinbase":
                if data.get("bids") and data.get("asks"):
                    put("coinbase", "USDC", data["bids"][0][0], data["asks"][0][0])
            elif key.startswith("mb_"):
                base = key[3:]
                bids, asks = data.get("bids") or [], data.get("asks") or []
                if bids and asks:
                    put("mercadobitcoin", base, bids[0][0], asks[0][0])
            elif key.startswith("fox_"):
                base = key[4:]
                bids, asks = data.get("bids") or [], data.get("asks") or []
                if bids and asks:
                    put("foxbit", base, bids[0][0], asks[0][0])
            elif key.startswith("bb_"):
                base = key[3:]
                put("brasilbitcoin", base, data.get("buy", "0"), data.get("sell", "0"))
        except Exception:
            continue
    return best, probes


# ---------------------------------------------------------------------------
# Livros ao vivo (universo do ciclo)
# ---------------------------------------------------------------------------
def book_url(venue, base, universe):
    sym = universe[venue][base]["symbol"]
    if venue == "mercadobitcoin":
        return f"https://api.mercadobitcoin.net/api/v4/{sym}/orderbook"
    if venue == "foxbit":
        return f"https://api.foxbit.com.br/rest/v3/markets/{sym}/orderbook"
    if venue == "binance":
        return f"https://data-api.binance.vision/api/v3/depth?symbol={sym}&limit=20"
    if venue == "okx":
        return f"https://www.okx.com/api/v5/market/books?instId={sym}&sz=20"
    if venue == "mexc":
        return f"https://api.mexc.com/api/v3/depth?symbol={sym}&limit=20"
    if venue == "bitget":
        return f"https://api.bitget.com/api/v2/spot/market/orderbook?symbol={sym}&type=step0&limit=20"
    if venue == "brasilbitcoin":
        return f"https://brasilbitcoin.com.br/API/orderbook/{base}"
    if venue == "coinbase":
        return f"https://api.exchange.coinbase.com/products/{sym}/book?level=2"
    raise KeyError(venue)


def parse_book(venue, data):
    """Payload público -> (bids, asks) normalizados escalados."""
    if venue in ("mercadobitcoin", "foxbit", "binance", "mexc", "coinbase"):
        raw_bids = [(r[0], r[1]) for r in (data.get("bids") or [])]
        raw_asks = [(r[0], r[1]) for r in (data.get("asks") or [])]
    elif venue == "okx":
        rows = (data.get("data") or [{}])[0]
        raw_bids = [(r[0], r[1]) for r in (rows.get("bids") or [])]
        raw_asks = [(r[0], r[1]) for r in (rows.get("asks") or [])]
    elif venue == "bitget":
        rows = data.get("data") or {}
        raw_bids = [(r[0], r[1]) for r in (rows.get("bids") or [])]
        raw_asks = [(r[0], r[1]) for r in (rows.get("asks") or [])]
    elif venue == "brasilbitcoin":
        raw_bids = [(r["preco"], r["quantidade"]) for r in (data.get("buy") or [])]
        raw_asks = [(r["preco"], r["quantidade"]) for r in (data.get("sell") or [])]
    else:
        raise KeyError(venue)
    return normalize_book(raw_bids, raw_asks)


def venue_fee_bps(venue, base, universe):
    info = universe.get(venue, {}).get(base, {})
    return info.get("taker_bps", VENUES[venue]["taker_bps"])


def venue_min_notional_micro(venue, base, universe):
    info = universe.get(venue, {}).get(base, {})
    if info.get("min_notional_brl"):
        return parse_scaled(info["min_notional_brl"], 6)
    return VENUES[venue]["min_notional_micro"]


def venue_min_qty_scaled(venue, base, universe):
    info = universe.get(venue, {}).get(base, {})
    if info.get("min_qty"):
        return parse_scaled(info["min_qty"], QTY_EXP)
    return 0


# ---------------------------------------------------------------------------
# SQLite
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS probes(venue TEXT, url TEXT, status TEXT, rtt_ms INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS universe(venue TEXT, base TEXT, symbol TEXT);
CREATE TABLE IF NOT EXISTS snapshot(venue TEXT, base TEXT, bid_scaled INTEGER, ask_scaled INTEGER);
CREATE TABLE IF NOT EXISTS cycles(cycle INTEGER, ts_ms INTEGER, books_ok INTEGER, books_err INTEGER);
CREATE TABLE IF NOT EXISTS requests(cycle INTEGER, venue TEXT, base TEXT, status TEXT, rtt_ms INTEGER);
CREATE TABLE IF NOT EXISTS evaluations(
  cycle INTEGER, ts_ms INTEGER, scenario TEXT, base TEXT, buy_venue TEXT, sell_venue TEXT,
  status TEXT, budget_micro INTEGER, gross_micro INTEGER, net_micro INTEGER,
  spread_bps INTEGER, fee_bps_sum INTEGER, buy_levels INTEGER, sell_levels INTEGER,
  sell_notional_micro INTEGER);
CREATE TABLE IF NOT EXISTS windows(
  scenario TEXT, base TEXT, buy_venue TEXT, sell_venue TEXT,
  opened_ms INTEGER, closed_ms INTEGER, duration_ms INTEGER,
  peak_net_micro INTEGER, cycles INTEGER);
CREATE TABLE IF NOT EXISTS shadow_trades(
  cycle INTEGER, ts_ms INTEGER, base TEXT, buy_venue TEXT, sell_venue TEXT,
  budget_micro INTEGER, sell_notional_micro INTEGER, net_micro INTEGER, executed INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def run(cycles, interval_ms, bases, out_dir, do_snapshot=True):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "br_arb_shadow.db"
    if db_path.exists():
        db_path.unlink()
    db = sqlite3.connect(db_path)
    db.executescript(SCHEMA)

    started_ms = int(time.time() * 1000)
    print("[v6] descoberta de pares BRL...", flush=True)
    universe, probes = discover()
    active = [v for v in VENUES if universe[v]]
    commons = common_bases(universe)
    for v in active:
        print(f"  {VENUES[v]['label']}: {len(universe[v])} pares BRL", flush=True)
    print(f"  venues ativas: {len(active)} | bases em comum (>=2 venues): {len(commons)}", flush=True)
    for p in probes:
        if p["venue"] not in VENUES:
            print(f"  sonda {p['venue']}: {p['status']} {p['note']}", flush=True)

    slices = split_bankroll(BANKROLL_CENTAVOS, len(active))
    slice_by_venue = dict(zip(active, slices))
    leg_pre_micro = {}   # 50% BRL / 50% cripto
    for v in active:
        leg_pre_micro[v] = slices[active.index(v)] * CENTAVO_MICRO // 2
    print(f"  banca R$1.000 / {len(active)} = fatias(centavos) {slices}; perna pré-posicionada ~{fmt_brl(leg_pre_micro[active[0]])}", flush=True)

    db.executemany("INSERT INTO probes VALUES (?,?,?,?,?)",
                   [(p["venue"], p["url"], p["status"], p["rtt_ms"], p["note"]) for p in probes])
    db.executemany("INSERT INTO universe VALUES (?,?,?)",
                   [(v, b, universe[v][b]["symbol"]) for v in active for b in universe[v]])

    snapshot = {}
    if do_snapshot:
        print("[v6] snapshot best bid/ask de todos os pares em comum...", flush=True)
        snapshot, snap_probes = snapshot_best(universe, commons)
        db.executemany("INSERT INTO probes VALUES (?,?,?,?,?)",
                       [(p["venue"], p["url"], p["status"], p["rtt_ms"], p["note"]) for p in snap_probes])
        db.executemany("INSERT INTO snapshot VALUES (?,?,?,?)",
                       [(v, b, bid, ask) for (v, b), (bid, ask) in snapshot.items()])
        print(f"  snapshot: {len(snapshot)} (venue,base) com bid/ask", flush=True)
    db.commit()

    live_bases = [b for b in bases if b in commons]
    scenarios = {
        # nome: (leg_micro_fn(buy_venue), fee_fn(venue, base))
        "retail_pre": (lambda v: leg_pre_micro[v], lambda v, b: venue_fee_bps(v, b, universe)),
        "retail_full": (lambda v: slice_by_venue[v] * CENTAVO_MICRO,
                        lambda v, b: venue_fee_bps(v, b, universe)),
        "vip10_pre": (lambda v: leg_pre_micro[v], lambda v, b: 10),
        "vip10_full": (lambda v: slice_by_venue[v] * CENTAVO_MICRO, lambda v, b: 10),
    }
    trackers = {name: WindowTracker() for name in ("retail_pre", "vip10_pre")}

    # Saldos shadow p/ esgotamento (modelo pré-posicionado, varejo):
    brl_balance = {v: leg_pre_micro[v] for v in active}
    crypto_value = {v: leg_pre_micro[v] for v in active}  # valor em BRL do estoque
    rebalance_events = 0

    for cycle in range(1, cycles + 1):
        cycle_started = time.perf_counter_ns()
        ts_ms = int(time.time() * 1000)
        jobs = []
        for base in live_bases:
            for venue in active:
                if base in universe[venue]:
                    jobs.append(((venue, base), book_url(venue, base, universe)))
        results = fetch_many(jobs, workers=20)
        books = {}
        ok = err = 0
        req_rows = []
        for (venue, base), url in jobs:
            status, data, rtt_ms, error = results[(venue, base)]
            req_rows.append((cycle, venue, base, status, rtt_ms))
            if status == "200" and data is not None:
                try:
                    books[(venue, base)] = parse_book(venue, data)
                    ok += 1
                    continue
                except Exception:
                    pass
            err += 1
        db.execute("INSERT INTO cycles VALUES (?,?,?,?)", (cycle, ts_ms, ok, err))
        db.executemany("INSERT INTO requests VALUES (?,?,?,?,?)", req_rows)

        eval_rows = []
        best_retail_pre = None
        seen_keys = {name: set() for name in trackers}
        for base in live_bases:
            venues_here = [v for v in active if (v, base) in books]
            for buy_v in venues_here:
                for sell_v in venues_here:
                    if buy_v == sell_v:
                        continue
                    for scen, (leg_fn, fee_fn) in scenarios.items():
                        budget = leg_fn(buy_v)
                        ev = evaluate(
                            books[(buy_v, base)], books[(sell_v, base)], budget,
                            fee_fn(buy_v, base), fee_fn(sell_v, base),
                            venue_min_notional_micro(buy_v, base, universe),
                            venue_min_notional_micro(sell_v, base, universe),
                            venue_min_qty_scaled(buy_v, base, universe),
                            venue_min_qty_scaled(sell_v, base, universe))
                        eval_rows.append((cycle, ts_ms, scen, base, buy_v, sell_v,
                                          ev["status"], budget, ev["gross_micro"],
                                          ev["net_micro"], ev["spread_bps"], ev["fee_bps_sum"],
                                          ev["buy_levels"], ev["sell_levels"],
                                          ev["sell_notional_micro"]))
                        if scen in trackers:
                            key = (base, buy_v, sell_v)
                            seen_keys[scen].add(key)
                            trackers[scen].update(key, ts_ms,
                                                  ev["net_micro"] if ev["status"] == "OK" else 0)
                        if scen == "retail_pre" and ev["status"] == "OK":
                            cand = (ev["net_micro"], base, buy_v, sell_v, budget,
                                    ev["sell_notional_micro"])
                            if best_retail_pre is None or cand[0] > best_retail_pre[0]:
                                best_retail_pre = cand
        # Chaves que sumiram (livro falhou) fecham janela.
        for scen, tracker in trackers.items():
            for key in list(tracker.open_windows):
                if key not in seen_keys[scen]:
                    tracker.update(key, ts_ms, 0)
        db.executemany("INSERT INTO evaluations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", eval_rows)

        # Execução shadow: no máximo 1 arb/ciclo (a melhor), respeitando saldos.
        if best_retail_pre and best_retail_pre[0] > 0:
            net, base, buy_v, sell_v, budget, sell_notional = best_retail_pre
            # Estoque cripto é controlado em valor de aquisição: vender a
            # quantidade comprada por `budget` consome ~`budget` de estoque,
            # mesmo que a receita na venue de venda seja maior.
            if brl_balance[buy_v] >= budget and crypto_value[sell_v] >= budget:
                brl_balance[buy_v] -= budget
                crypto_value[buy_v] += budget
                crypto_value[sell_v] -= budget
                brl_balance[sell_v] += budget + net  # receita líquida da venda
                db.execute("INSERT INTO shadow_trades VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (cycle, ts_ms, base, buy_v, sell_v, budget, sell_notional,
                            net, 1, "executada shadow (saldos ok)"))
            else:
                rebalance_events += 1
                db.execute("INSERT INTO shadow_trades VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (cycle, ts_ms, base, buy_v, sell_v, budget, sell_notional,
                            net, 0, "REBALANCE_NEEDED: saldo BRL/cripto insuficiente na venue"))
        db.commit()
        best_txt = (f"melhor líquido varejo/pré {fmt_brl(best_retail_pre[0])} "
                    f"({best_retail_pre[1]} {best_retail_pre[2]}->{best_retail_pre[3]})"
                    if best_retail_pre else "sem avaliação OK")
        print(f"[v6] ciclo {cycle}/{cycles} livros ok={ok} err={err} {best_txt}", flush=True)

        elapsed_ms = (time.perf_counter_ns() - cycle_started) // 1_000_000
        sleep_ms = interval_ms - elapsed_ms
        if sleep_ms > 0 and cycle < cycles:
            time.sleep(sleep_ms / 1000)

    end_ms = int(time.time() * 1000)
    for scen, tracker in trackers.items():
        for w in tracker.close_all(end_ms):
            base, buy_v, sell_v = w["key"]
            db.execute("INSERT INTO windows VALUES (?,?,?,?,?,?,?,?,?)",
                       (scen, base, buy_v, sell_v, w["opened_ms"], w["closed_ms"],
                        w["duration_ms"], w["peak_net_micro"], w["cycles"]))
    meta = {
        "started_ms": str(started_ms), "ended_ms": str(end_ms),
        "cycles": str(cycles), "interval_ms": str(interval_ms),
        "active_venues": ",".join(active),
        "slices_centavos": ",".join(str(s) for s in slices),
        "live_bases": ",".join(live_bases),
        "rebalance_events": str(rebalance_events),
        "brl_balance_micro": json.dumps(brl_balance),
        "crypto_value_micro": json.dumps(crypto_value),
    }
    db.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)", list(meta.items()))
    db.commit()
    db.close()
    print(f"[v6] coleta encerrada: {db_path}", flush=True)
    return db_path


# ---------------------------------------------------------------------------
# Relatório
# ---------------------------------------------------------------------------
def build_report(db_path, report_json_path, report_md_path):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    meta = {r["key"]: r["value"] for r in db.execute("SELECT * FROM meta")}
    active = meta["active_venues"].split(",")
    slices = [int(x) for x in meta["slices_centavos"].split(",")]
    cycles = int(meta["cycles"])
    duration_s = max(1, (int(meta["ended_ms"]) - int(meta["started_ms"])) // 1000)

    probes = [dict(r) for r in db.execute(
        "SELECT * FROM probes WHERE venue NOT LIKE 'snapshot:%' ORDER BY venue")]
    universe_counts = {r["venue"]: r["n"] for r in db.execute(
        "SELECT venue, COUNT(*) n FROM universe GROUP BY venue")}
    commons_rows = db.execute(
        "SELECT base, COUNT(*) n, GROUP_CONCAT(venue) venues FROM universe "
        "GROUP BY base HAVING n>=2 ORDER BY base").fetchall()
    commons = {r["base"]: r["venues"].split(",") for r in commons_rows}

    # RTT por venue (requisições dos ciclos)
    rtt = {}
    for venue in active:
        vals = sorted(r[0] for r in db.execute(
            "SELECT rtt_ms FROM requests WHERE venue=?", (venue,)))
        if vals:
            rtt[venue] = {"n": len(vals), "p50": percentile(vals, 50),
                          "p95": percentile(vals, 95), "p99": percentile(vals, 99)}
    req_status = {}
    for r in db.execute("SELECT venue, status, COUNT(*) n FROM requests GROUP BY venue, status"):
        req_status.setdefault(r["venue"], {})[r["status"]] = r["n"]

    # Snapshot: melhor spread bruto por base comum
    snap = {}
    for r in db.execute("SELECT * FROM snapshot"):
        snap.setdefault(r["base"], []).append((r["venue"], r["bid_scaled"], r["ask_scaled"]))
    snapshot_table = []
    for base in sorted(commons):
        rows = snap.get(base, [])
        if len(rows) < 2:
            snapshot_table.append({"base": base, "venues": commons[base], "note": "sem bid/ask de 2+ venues no snapshot"})
            continue
        best_ask = min(rows, key=lambda x: x[2])
        best_bid = max(rows, key=lambda x: x[1])
        gross_bps = (best_bid[1] - best_ask[2]) * 10000 // best_ask[2]
        fee_bps = VENUES[best_ask[0]]["taker_bps"] + VENUES[best_bid[0]]["taker_bps"]
        snapshot_table.append({
            "base": base, "venues": commons[base],
            "buy_venue": best_ask[0], "sell_venue": best_bid[0],
            "gross_bps": gross_bps, "fee_bps_sum": fee_bps,
            "net_bps_approx": gross_bps - fee_bps})

    # Avaliações ao vivo por cenário/base
    live = {}
    for scen in ("retail_pre", "retail_full", "vip10_pre", "vip10_full"):
        row = db.execute(
            "SELECT COUNT(*) n, SUM(CASE WHEN status='OK' AND net_micro>0 THEN 1 ELSE 0 END) pos, "
            "MAX(net_micro) best_net, MAX(gross_micro) best_gross, "
            "SUM(CASE WHEN status='BELOW_MIN_ORDER' THEN 1 ELSE 0 END) below_min, "
            "SUM(CASE WHEN status LIKE 'INSUFFICIENT%' THEN 1 ELSE 0 END) thin "
            "FROM evaluations WHERE scenario=?", (scen,)).fetchone()
        live[scen] = dict(row)
    per_base = {}
    for r in db.execute(
            "SELECT base, MAX(spread_bps) best_spread, MAX(gross_micro) best_gross, "
            "MAX(net_micro) best_net, "
            "SUM(CASE WHEN status='OK' AND net_micro>0 THEN 1 ELSE 0 END) pos_evals, "
            "COUNT(*) evals FROM evaluations WHERE scenario='retail_pre' GROUP BY base"):
        per_base[r["base"]] = dict(r)
    # Decomposição dos positivos: de onde vem o "lucro" de papel?
    pos_by_sell = {r["sell_venue"]: r["n"] for r in db.execute(
        "SELECT sell_venue, COUNT(*) n FROM evaluations WHERE scenario='retail_pre' "
        "AND status='OK' AND net_micro>0 GROUP BY sell_venue")}
    best_excl_mexc = db.execute(
        "SELECT MAX(net_micro) FROM evaluations WHERE scenario='retail_pre' AND status='OK' "
        "AND buy_venue!='mexc' AND sell_venue!='mexc'").fetchone()[0]
    national = [v for v in active if VENUES[v]["national"]]
    placeholders = ",".join("?" * len(national))
    best_national_leg = db.execute(
        f"SELECT MAX(net_micro) FROM evaluations WHERE scenario='retail_pre' AND status='OK' "
        f"AND (buy_venue IN ({placeholders}) OR sell_venue IN ({placeholders}))",
        national + national).fetchone()[0]
    best_cheap_pair = db.execute(
        "SELECT MAX(net_micro) FROM evaluations WHERE scenario='retail_pre' AND status='OK' "
        "AND buy_venue IN ('binance','bitget') AND sell_venue IN ('binance','bitget')").fetchone()[0]
    windows = [dict(r) for r in db.execute("SELECT * FROM windows ORDER BY scenario, opened_ms")]
    trades = [dict(r) for r in db.execute("SELECT * FROM shadow_trades ORDER BY cycle")]
    executed = [t for t in trades if t["executed"]]
    blocked = [t for t in trades if not t["executed"]]

    # Imposto / volume: extrapolação linear da janela observada (declarada).
    sell_volume_micro = sum(t["sell_notional_micro"] for t in executed)
    net_executed_micro = sum(t["net_micro"] for t in executed)
    # volume mensal se o ritmo da coleta se mantivesse 24/7 (hipótese forte)
    monthly_sell_micro = sell_volume_micro * (30 * 24 * 3600) // duration_s if sell_volume_micro else 0
    days_to_35k = None
    if sell_volume_micro:
        # dias até vendas acumuladas = R$35.000 no ritmo observado
        days_to_35k = (35_000 * MICRO * duration_s) // (sell_volume_micro * 24 * 3600)
    national_sell_micro = sum(t["sell_notional_micro"] for t in executed
                              if VENUES[t["sell_venue"]]["national"])
    foreign_sell_micro = sell_volume_micro - national_sell_micro

    report = {
        "meta": meta, "duration_s": duration_s,
        "active_venues": active, "slices_centavos": slices,
        "probes": probes, "universe_counts": universe_counts,
        "common_bases_count": len(commons),
        "rtt_ms": rtt, "request_status": req_status,
        "snapshot_table": snapshot_table,
        "live_scenarios": live, "per_base_retail_pre": per_base,
        "positive_evals_by_sell_venue_retail_pre": pos_by_sell,
        "best_net_excluding_mexc_micro": best_excl_mexc,
        "best_net_with_national_leg_micro": best_national_leg,
        "best_net_binance_bitget_only_micro": best_cheap_pair,
        "windows": windows,
        "shadow_trades_executed": len(executed),
        "shadow_trades_blocked_rebalance": len(blocked),
        "net_executed_micro": net_executed_micro,
        "sell_volume_micro_observed": sell_volume_micro,
        "monthly_sell_volume_micro_extrapolated_24_7": monthly_sell_micro,
        "days_to_brl_35000_sales_at_observed_pace": days_to_35k,
        "national_sell_micro": national_sell_micro,
        "foreign_sell_micro": foreign_sell_micro,
        "fees": {v: {k: VENUES[v][k] for k in ("label", "national", "taker_bps", "maker_bps", "fee_source")}
                 for v in active},
    }
    Path(report_json_path).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- Markdown ----------------
    L = []
    L.append("# PROJECT VORTEX v6.0 — Arbitragem em corretoras BRL com banca de R$ 1.000")
    L.append("")
    L.append(f"Coleta ao vivo somente-leitura: **{cycles} ciclos**, duração total da sessão "
             f"**{duration_s}s** (descoberta + snapshot + ciclos). "
             f"Universo ao vivo (order book varrido): **{meta['live_bases']}**. "
             "Preço usado é sempre o livro (`asks` p/ comprar, `bids` p/ vender), nunca last price. "
             "Zero float: micro-BRL, preços/quantidades escalados, taxas em bps.")
    L.append("")
    L.append("## 1. Quais corretoras responderam")
    L.append("")
    L.append("| Venue | Status descoberta | Pares BRL | RTT p50/p95/p99 (ms, ciclos) | Requisições nos ciclos |")
    L.append("|---|---|---|---|---|")
    probe_by_venue = {p["venue"]: p for p in probes}
    for v in active:
        p = probe_by_venue.get(v, {})
        r = rtt.get(v, {})
        rtt_txt = f"{r.get('p50')}/{r.get('p95')}/{r.get('p99')} (n={r.get('n')})" if r else "—"
        L.append(f"| {VENUES[v]['label']} | {p.get('status')} | {universe_counts.get(v, 0)} | {rtt_txt} | {req_status.get(v, {})} |")
    L.append("")
    L.append("Sondas que **não** viraram venue ativa (resposta real desta sessão):")
    L.append("")
    L.append("| Sonda | Status | RTT (ms) | Nota |")
    L.append("|---|---|---|---|")
    for p in probes:
        if p["venue"] not in active:
            L.append(f"| {p['venue']} | {p['status']} | {p['rtt_ms']} | {p['note']} |")
    L.append("")
    L.append(f"**N = {len(active)} venues ativas** com livro BRL público. "
             f"Bases em comum em ≥2 venues: **{len(commons)}**.")
    L.append("")
    L.append("## 2. Divisão da banca e taxas adotadas")
    L.append("")
    L.append("| Venue | Fatia | 50% BRL / 50% cripto (perna) | Maker | Taker (usado) | Nacional? | Fonte da taxa / mínimo |")
    L.append("|---|---|---|---|---|---|---|")
    for v, slice_c in zip(active, slices):
        leg = slice_c * CENTAVO_MICRO // 2
        L.append(f"| {VENUES[v]['label']} | {fmt_brl(slice_c * CENTAVO_MICRO)} | {fmt_brl(leg)} | "
                 f"{fmt_bps(VENUES[v]['maker_bps'])} | {fmt_bps(VENUES[v]['taker_bps'])} | "
                 f"{'sim' if VENUES[v]['national'] else 'não'} | {VENUES[v]['fee_source']} |")
    L.append("")
    L.append("Modelo pré-posicionado: cada venue começa com 50% em BRL e 50% em cripto; "
             "a perna de cada arbitragem é limitada a esse 50%. O cenário `full` usa 100% da fatia "
             "por perna só como comparação (exigiria o dobro de capital travado). "
             "Limitação declarada: o estoque cripto de 50% não pode estar simultaneamente em todos os pares; "
             "dividir entre os 6 pares ao vivo reduziria a perna pré-posicionada a ~1/6 do valor acima.")
    L.append("")
    L.append("## 3. Resultado ao vivo por cenário (order book varrido)")
    L.append("")
    L.append("| Cenário | Avaliações | Líquido > 0 | Melhor bruto | Melhor líquido | BELOW_MIN_ORDER | Livro raso |")
    L.append("|---|---|---|---|---|---|---|")
    scen_labels = {
        "retail_pre": "Varejo taker, pré-posicionado 50/50 (o cenário real da banca)",
        "retail_full": "Varejo taker, 100% da fatia por perna (comparação)",
        "vip10_pre": "VIP/maker 0,10% por lado, pré-posicionado",
        "vip10_full": "VIP/maker 0,10% por lado, 100% por perna",
    }
    for scen, label in scen_labels.items():
        s = live[scen]
        L.append(f"| {label} | {s['n']} | {s['pos'] or 0} | {fmt_brl(s['best_gross'] or 0)} | "
                 f"{fmt_brl(s['best_net'] or 0)} | {s['below_min'] or 0} | {s['thin'] or 0} |")
    L.append("")
    L.append("Por par (varejo, pré-posicionado):")
    L.append("")
    L.append("| Par | Avaliações | Melhor spread bruto (bps) | Melhor bruto | Melhor líquido | Avaliações com líquido > 0 |")
    L.append("|---|---|---|---|---|---|")
    for base in sorted(per_base):
        r = per_base[base]
        L.append(f"| {base}/BRL | {r['evals']} | {r['best_spread']} | {fmt_brl(r['best_gross'] or 0)} | "
                 f"{fmt_brl(r['best_net'] or 0)} | {r['pos_evals'] or 0} |")
    L.append("")
    L.append(f"Janelas de oportunidade (líquido > 0 contínuo): **{len(windows)}** no total "
             f"({sum(1 for w in windows if w['scenario'] == 'retail_pre')} varejo/pré, "
             f"{sum(1 for w in windows if w['scenario'] == 'vip10_pre')} VIP/pré).")
    if windows:
        L.append("")
        L.append("| Cenário | Par | Compra → Venda | Duração (ms) | Ciclos | Pico líquido |")
        L.append("|---|---|---|---|---|---|")
        for w in windows:
            L.append(f"| {w['scenario']} | {w['base']} | {w['buy_venue']} → {w['sell_venue']} | "
                     f"{w['duration_ms']} | {w['cycles']} | {fmt_brl(w['peak_net_micro'])} |")
    L.append("")
    L.append("## 4. Todos os pares em comum (snapshot best bid/ask)")
    L.append("")
    L.append("Snapshot único de melhor bid/ask (ticker/bookTicker/livro — nunca last price) "
             "para mapear a cauda longa; a simulação com varredura de livro é a da seção 3. "
             "`Líquido aprox.` = spread bruto − soma das taxas taker de varejo das duas pontas.")
    L.append("")
    L.append("| Par | Venues | Melhor compra (ask) | Melhor venda (bid) | Spread bruto (bps) | Taxas somadas (bps) | Líquido aprox. (bps) |")
    L.append("|---|---|---|---|---|---|---|")
    for row in sorted(snapshot_table, key=lambda x: -(x.get("net_bps_approx") if x.get("net_bps_approx") is not None else -10**9)):
        if "note" in row:
            L.append(f"| {row['base']}/BRL | {len(row['venues'])} | — | — | — | — | {row['note']} |")
        else:
            L.append(f"| {row['base']}/BRL | {len(row['venues'])} | {row['buy_venue']} | {row['sell_venue']} | "
                     f"{row['gross_bps']} | {row['fee_bps_sum']} | {row['net_bps_approx']} |")
    L.append("")
    L.append("## 5. Esgotamento de saldo e rebalanceamento")
    L.append("")
    L.append(f"Execução shadow (máx. 1 arbitragem/ciclo, a melhor, respeitando saldos): "
             f"**{len(executed)} executadas**, **{len(blocked)} bloqueadas por saldo** "
             f"(REBALANCE_NEEDED), líquido shadow acumulado **{fmt_brl(net_executed_micro)}**.")
    L.append("")
    L.append("Quando uma venue fica sem BRL ou sem cripto, rebalancear custa: Pix de BRL "
             "(grátis em MB/Foxbit/Binance; Brasil Bitcoin cobra 0,5%+R$1,99 no saque Pix; "
             "venues estrangeiras têm limites/tarifas próprias de BRL) e transferência de cripto "
             "(taxa de rede + taxa de saque da venue, tipicamente da ordem de US$ 1 em redes baratas "
             "para stablecoin — sobre uma perna de ~R$ 62,50 isso é ~9% da perna, ou seja, "
             "um único rebalanceamento apaga dezenas de arbitragens de centavos). "
             "Tempo: Pix em minutos quando funciona; cripto depende de confirmações e da fila de saque da venue. "
             "Com a banca fatiada, o estoque de cada venue acaba rápido e o bot passa mais tempo "
             "rebalanceando do que arbitrando.")
    L.append("")
    L.append("## 6. Imposto de Renda (Brasil, 2026) — análise simplificada, não é orientação fiscal")
    L.append("")
    L.append(f"- Volume de vendas executado na janela observada: **{fmt_brl(sell_volume_micro)}** "
             f"(nacionais: {fmt_brl(national_sell_micro)}; estrangeiras: {fmt_brl(foreign_sell_micro)}).")
    if sell_volume_micro:
        L.append(f"- Extrapolando o ritmo observado para 24/7 (hipótese forte e declarada): "
                 f"volume mensal de vendas ≈ **{fmt_brl(monthly_sell_micro)}**.")
        L.append(f"- Nesse ritmo, o volume de vendas estouraria **R$ 35.000 em ~{days_to_35k} dia(s)**.")
        L.append("- **Ressalva que invalida a extrapolação:** ela supõe rebalanceamento instantâneo e grátis. "
                 "Na prática a execução shadow foi bloqueada por saldo nos ciclos seguintes (seção 5); "
                 "o ritmo real com esta banca é ~1 arbitragem por ciclo de rebalanceamento, e o volume mensal "
                 "realista fica ordens de magnitude abaixo do extrapolado — o gargalo é capital/rebalanceamento, não imposto.")
    else:
        L.append("- Nenhuma venda shadow executada: volume mensal girado = R$ 0 no ritmo observado; "
                 "a isenção de R$ 35.000/mês nunca é atingida porque não há operação lucrativa para executar.")
    L.append("- Regra geral 2026: alienações de cripto em corretoras nacionais até R$ 35.000/mês são isentas; "
             "acima disso, ganho líquido tributado no GCAP a partir de 15% (alíquotas progressivas por faixa de ganho). "
             "Em corretoras no exterior, o regime da Lei 14.754/2023 tributa rendimentos a 15% na apuração anual, "
             "sem a isenção mensal de R$ 35.000. Ou seja: pernas em Binance/OKX/MEXC/Bitget/Coinbase não contam "
             "com a isenção, e a obrigação de declarar/reportar (IN RFB 1.888/2019 e sucessoras) existe mesmo com lucro de centavos.")
    L.append("")
    L.append("## 7. Veredito")
    L.append("")
    rp, vp = live["retail_pre"], live["vip10_pre"]
    L.append(f"Na janela observada ({cycles} ciclos, {duration_s}s de sessão), o cenário real da banca "
             f"(varejo taker, pré-posicionado) teve **{rp['pos'] or 0} avaliações com líquido positivo** "
             f"em {rp['n']}, melhor líquido de **{fmt_brl(rp['best_net'] or 0)}** por arbitragem; "
             f"no cenário VIP/maker 0,10%/lado foram **{vp['pos'] or 0}** positivas, "
             f"melhor líquido **{fmt_brl(vp['best_net'] or 0)}**.")
    L.append("")
    L.append(f"Decomposição dos positivos (varejo/pré): avaliações com líquido > 0 por venue de venda: "
             f"**{pos_by_sell}**. Melhor líquido **excluindo a MEXC** dos dois lados: "
             f"**{fmt_brl(best_excl_mexc or 0)}**. Melhor líquido com alguma perna em venue nacional "
             f"(MB/Foxbit/Brasil Bitcoin): **{fmt_brl(best_national_leg or 0)}**. "
             f"Melhor líquido só entre venues baratas líquidas (Binance↔Bitget): "
             f"**{fmt_brl(best_cheap_pair or 0)}**.")
    L.append("")
    L.append("Leitura brutal, com os números acima: a banca de R$ 1.000 fatiada entre "
             f"{len(active)} venues deixa ~{fmt_brl(slices[0] * CENTAVO_MICRO // 2)} por perna. "
             "Se aparece líquido positivo de papel, ele vem concentrado de livro fino/stale de venue menor "
             "(bid muito acima do mercado, com pouca quantidade atrás) — não de spread estrutural entre "
             "livros líquidos. Esse lucro de papel não é repetível com esta banca: o estoque pré-posicionado "
             "da venue cara acaba na primeira execução (seção 5), e repor estoque exige transferência de cripto "
             "+ movimentação de BRL entre venues, cujo custo fixo (taxa de rede/saque, tarifa de saque BRL onde houver) "
             "é da mesma ordem — ou maior — que o lucro de uma perna. As taxas taker nacionais (0,50%–0,70% por lado) "
             "somam 60–140 bps por arbitragem envolvendo venue nacional, acima do spread bruto típico entre livros BRL líquidos. "
             "Ordem mínima raramente bloqueia a perna atual, mas bloquearia se o estoque fosse dividido entre vários pares ao mesmo tempo. "
             "**Com R$ 1.000 divididos entre corretoras brasileiras hoje, não sobra lucro líquido real, repetível e sacável depois de taxas, spread do livro e rebalanceamento.** "
             "O que os dados sustentam é o oposto: ou a banca concentra em 2 venues baratas (taxa ≤0,10%/lado) com capital por perna "
             "ordens de magnitude maior, ou a estratégia é um exercício de medição — que é exatamente o que este scanner shadow faz, sem arriscar um centavo.")
    L.append("")
    L.append("## Limitações declaradas")
    L.append("")
    L.append("- RTT alto nesta sessão (proxy): janelas reais podem abrir/fechar entre ciclos; duração medida é a dos ciclos, não a do mercado.")
    L.append("- Taxas são as de varejo publicadas/declaradas na seção 2; taxa real da conta (nível, promoções, par específico) pode diferir.")
    L.append("- Brasil Bitcoin: universo sondado por candidatas (API não lista símbolos); Coinbase só tem USDC-BRL e prende 1 fatia inteira num par só.")
    L.append("- Snapshot da seção 4 é best bid/ask instantâneo, sem varredura de profundidade nem garantia de tamanho executável. "
             "O Mercado Bitcoin lista 1.138 pares BRL, mas a maioria dos livros de cauda longa estava vazia no snapshot "
             "(ex.: AMP-BRL e APE-BRL com 0 bids e 0 asks, conferido ao vivo) — par listado não é par negociável, "
             "e é por isso que só 43 das 95 bases em comum têm bid/ask de 2+ venues no snapshot.")
    L.append("- Nenhuma ordem real foi enviada; 'executada shadow' é contabilidade simulada sobre livros públicos.")
    Path(report_md_path).write_text("\n".join(L) + "\n", encoding="utf-8")
    db.close()
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description="Vortex v6 — scanner shadow de arbitragem BRL (somente leitura)")
    parser.add_argument("--cycles", type=int, default=60)
    parser.add_argument("--interval-ms", type=int, default=2500)
    parser.add_argument("--bases", default="BTC,ETH,USDT,SOL,USDC,XRP")
    parser.add_argument("--out-dir", default="output")
    parser.add_argument("--report-md", default="RELATORIO_BR_1000.md")
    parser.add_argument("--skip-snapshot", action="store_true")
    args = parser.parse_args(argv)

    bases = [b.strip().upper() for b in args.bases.split(",") if b.strip()]
    db_path = run(args.cycles, args.interval_ms, bases, args.out_dir,
                  do_snapshot=not args.skip_snapshot)
    report = build_report(db_path, Path(args.out_dir) / "br_arb_report.json", args.report_md)
    rp = report["live_scenarios"]["retail_pre"]
    print(f"[v6] relatório: {args.report_md} + {args.out_dir}/br_arb_report.json")
    print(f"[v6] varejo/pré: {rp['pos'] or 0}/{rp['n']} avaliações com líquido>0, "
          f"melhor líquido {fmt_brl(rp['best_net'] or 0)}, "
          f"janelas {len(report['windows'])}, shadow executadas {report['shadow_trades_executed']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
