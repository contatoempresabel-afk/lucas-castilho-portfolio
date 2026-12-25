#!/usr/bin/env python3
"""
Baixa dados REAIS públicos de mercado (sem chave de API):

  * Spot klines 1h — Binance Vision (data-api.binance.vision),
    BTCUSDT / ETHUSDT / SOLUSDT.
  * Perpétuo (swap) candles 1h + funding rate history — OKX público,
    BTC-USDT-SWAP / ETH-USDT-SWAP / SOL-USDT-SWAP.

Proveniência honesta: na sessão em que o Vortex v2 foi executado,
api.binance.com respondeu HTTP 451 (restrição geográfica) e api.bybit.com
respondeu HTTP 403; data-api.binance.vision e www.okx.com responderam 200.
Este script registra as fontes efetivamente usadas no JSON de saída.

Conversão sem float: preços viram inteiros em micro-USD (preço * 1e6) via
Decimal; funding rate vira inteiro escalado por 1e12 (rate_e12).

Uso: python3 fetch_real_data.py --days 90 --output data/real_market_data.json
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import urllib.request
from decimal import Decimal

SYMBOLS = {
    "BTC": {"binance": "BTCUSDT", "okx_swap": "BTC-USDT-SWAP"},
    "ETH": {"binance": "ETHUSDT", "okx_swap": "ETH-USDT-SWAP"},
    "SOL": {"binance": "SOLUSDT", "okx_swap": "SOL-USDT-SWAP"},
}
USER_AGENT = "vortex-v2-audit/1.0 (public market data)"


def http_get_json(url: str, retries: int = 3) -> object:
    last_error = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(
                url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # rede instável: tenta de novo com espera
            last_error = exc
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"falha ao baixar {url}: {last_error}")


def price_to_micro(value: str) -> int:
    """'49341.94000000' -> 49341940000 (micro-USD, inteiro exato)."""
    return int((Decimal(value) * Decimal(1_000_000)).to_integral_value())


def rate_to_e12(value: str) -> int:
    """'0.0000210254008487' -> 21025400 (rate * 1e12, inteiro)."""
    return int((Decimal(value) * Decimal(10**12)).to_integral_value())


def fetch_binance_spot_klines(symbol: str, days: int) -> list:
    """Klines 1h dos últimos `days` dias, paginando de 1000 em 1000."""
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp()
                 * 1000)
    start_ms = now_ms - days * 24 * 3600 * 1000
    rows = []
    cursor = start_ms
    while cursor < now_ms:
        url = ("https://data-api.binance.vision/api/v3/klines"
               f"?symbol={symbol}&interval=1h&limit=1000"
               f"&startTime={cursor}&endTime={now_ms}")
        batch = http_get_json(url)
        if not batch:
            break
        for k in batch:
            rows.append({
                "ts_ms": int(k[0]),
                "open_micro": price_to_micro(k[1]),
                "high_micro": price_to_micro(k[2]),
                "low_micro": price_to_micro(k[3]),
                "close_micro": price_to_micro(k[4]),
            })
        cursor = int(batch[-1][0]) + 3600 * 1000
        time.sleep(0.15)
    rows.sort(key=lambda r: r["ts_ms"])
    return rows


def fetch_okx_swap_candles(inst_id: str, days: int) -> list:
    """Candles 1h do swap, paginando para trás com `after`."""
    cutoff_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp()
                    * 1000) - days * 24 * 3600 * 1000
    rows = []
    after = None
    while True:
        url = ("https://www.okx.com/api/v5/market/history-candles"
               f"?instId={inst_id}&bar=1H&limit=300")
        if after is not None:
            url += f"&after={after}"
        payload = http_get_json(url)
        batch = payload.get("data", [])
        if not batch:
            break
        for c in batch:
            rows.append({
                "ts_ms": int(c[0]),
                "open_micro": price_to_micro(c[1]),
                "high_micro": price_to_micro(c[2]),
                "low_micro": price_to_micro(c[3]),
                "close_micro": price_to_micro(c[4]),
            })
        after = int(batch[-1][0])
        if after <= cutoff_ms:
            break
        time.sleep(0.15)
    rows = [r for r in rows if r["ts_ms"] >= cutoff_ms]
    rows.sort(key=lambda r: r["ts_ms"])
    return rows


def fetch_okx_funding_history(inst_id: str, days: int) -> list:
    """Histórico de funding rate (ciclos de 8h), paginando para trás."""
    cutoff_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp()
                    * 1000) - days * 24 * 3600 * 1000
    rows = []
    after = None
    while True:
        url = ("https://www.okx.com/api/v5/public/funding-rate-history"
               f"?instId={inst_id}&limit=100")
        if after is not None:
            url += f"&after={after}"
        payload = http_get_json(url)
        batch = payload.get("data", [])
        if not batch:
            break
        for item in batch:
            rows.append({
                "ts_ms": int(item["fundingTime"]),
                "rate_e12": rate_to_e12(item["fundingRate"]),
            })
        after = int(batch[-1]["fundingTime"])
        if after <= cutoff_ms:
            break
        time.sleep(0.15)
    rows = [r for r in rows if r["ts_ms"] >= cutoff_ms]
    rows.sort(key=lambda r: r["ts_ms"])
    return rows


def fetch_all(days: int = 90) -> dict:
    fetched_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
    data = {
        "provenance": {
            "fetched_at_utc": fetched_at,
            "days_requested": days,
            "sources": {
                "spot_klines_1h": "https://data-api.binance.vision/api/v3/klines",
                "swap_candles_1h": "https://www.okx.com/api/v5/market/history-candles",
                "funding_history": "https://www.okx.com/api/v5/public/funding-rate-history",
            },
            "attempted_and_blocked_in_v2_session": {
                "https://api.binance.com/api/v3/ping": "HTTP 451",
                "https://fapi.binance.com/fapi/v1/ping": "HTTP 451",
                "https://api.bybit.com/v5/market/time": "HTTP 403",
            },
            "units": {
                "price": "micro-USD inteiro (preço * 1e6)",
                "funding_rate": "rate_e12 inteiro (rate * 1e12)",
                "ts_ms": "milissegundos UTC (abertura do candle / funding)",
            },
        },
        "symbols": {},
    }
    for base, ids in SYMBOLS.items():
        print(f"baixando {base} ...", file=sys.stderr)
        spot = fetch_binance_spot_klines(ids["binance"], days)
        swap = fetch_okx_swap_candles(ids["okx_swap"], days)
        funding = fetch_okx_funding_history(ids["okx_swap"], days)
        data["symbols"][base] = {
            "spot_klines_1h": spot,
            "swap_candles_1h": swap,
            "funding_history": funding,
            "counts": {"spot": len(spot), "swap": len(swap),
                       "funding": len(funding)},
        }
        print(f"  spot={len(spot)} swap={len(swap)} funding={len(funding)}",
              file=sys.stderr)
    return data


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--output", default="data/real_market_data.json")
    args = parser.parse_args()
    data = fetch_all(days=args.days)
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    print(f"salvo em {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
