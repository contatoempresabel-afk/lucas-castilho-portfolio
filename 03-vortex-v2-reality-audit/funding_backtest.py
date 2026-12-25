#!/usr/bin/env python3
"""
PROJECT VORTEX v2 — Missão 2: Cash & Carry (funding rate) com dados reais.

Estratégia delta-neutral: long spot + short perpétuo, mesmo notional.
Dados: data/real_market_data.json (Binance Vision spot 1h + OKX swap 1h e
funding history, baixados por fetch_real_data.py). Se o arquivo não existir,
rode fetch_real_data.py antes — este motor NÃO inventa dados.

Fricção realista (todas as 4 pernadas):
  * spot taker 10 bps entrada e saída;
  * perp taker 5 bps entrada e saída (sensibilidade maker 2 bps no relatório);
  * spread de execução 3 bps por pernada.

Alavancagem da perna short: 1x, 2x, 5x (margem isolada = notional/alavancagem;
capital comprometido = notional spot + margem).
Liquidação: a cada hora, usando a MÁXIMA do candle do swap, se o equity da
margem (margem + PnL do short no pico + funding recebido - fees do perp)
cair até a margem de manutenção (0,5% do notional no pico), a perna short é
liquidada no pico com slippage extra de 10 bps + taxa de liquidação de
0,5%, o spot é vendido no fechamento da hora e o desbalanceamento é
registrado no ledger.

Regras: entrar quando a média móvel de funding de 3 ciclos >
entry_threshold (padrão 0,5 bp/ciclo); sair quando o funding ficar negativo
por 2 ciclos seguidos. Decisão no timestamp do funding, execução no
fechamento do candle daquela hora (sem lookahead de preço futuro; o funding
do ciclo da saída é recebido, pois a posição estava aberta nele).

Dinheiro: inteiros em micro-USD. Preços em micro-USD. Quantidade em
qty_e8 (moeda * 1e8). Funding rate em rate_e12. Zero float no ledger.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from typing import Dict, List, Optional

MICRO = 1_000_000
BPS = 10_000


@dataclass
class FundingConfig:
    notional_micro: int = 100_000 * MICRO     # 100 mil USD por posição
    spot_fee_bps: int = 10
    perp_fee_bps: int = 5
    spread_bps_per_leg: int = 3
    entry_threshold_rate_e12: int = 50_000_000   # 0,5 bp por ciclo de 8h
    maintenance_margin_bps: int = 50             # 0,5% do notional
    liquidation_slippage_bps: int = 10
    liquidation_fee_bps: int = 50                # 0,5% do notional


def fee_micro(notional_micro: int, bps: int) -> int:
    return notional_micro * bps // BPS


def qty_e8_for_notional(notional_micro: int, price_micro: int) -> int:
    return notional_micro * 10**8 // price_micro


def value_micro(qty_e8: int, price_micro: int) -> int:
    return qty_e8 * price_micro // 10**8


def funding_payment_micro(qty_e8: int, mark_price_micro: int,
                          rate_e12: int) -> int:
    """
    Pagamento de funding do SHORT: recebe se rate > 0, paga se rate < 0.
    Inteiro exato (truncamento em direção a zero via sinal explícito).
    """
    notional = value_micro(qty_e8, mark_price_micro)
    magnitude = notional * abs(rate_e12) // 10**12
    return magnitude if rate_e12 >= 0 else -magnitude


def round_trip_friction_bps(config: FundingConfig) -> int:
    """Fricção total de entrada+saída, em bps do notional (4 pernadas)."""
    return (2 * config.spot_fee_bps + 2 * config.perp_fee_bps
            + 4 * config.spread_bps_per_leg)


def breakeven_days_hundredths(friction_bps: int,
                              avg_funding_rate_e12: int) -> Optional[int]:
    """
    Dias para o funding médio pagar a fricção, em centésimos de dia.
    Funding diário = 3 ciclos. None se o funding médio for <= 0.
    """
    if avg_funding_rate_e12 <= 0:
        return None
    # dias = friction_bps / (3 * avg_rate_bps); avg_rate_bps = rate_e12/1e8
    # centésimos = friction_bps * 1e8 * 100 / (3 * rate_e12)
    return friction_bps * 10**10 // (3 * avg_funding_rate_e12)


def liquidation_price_micro(entry_price_micro: int, leverage: int,
                            maintenance_bps: int) -> int:
    """
    Preço aproximado de liquidação do short isolado (sem funding/fees):
    entry * (1 + 1/alavancagem - manutenção).
    """
    factor_bps = BPS + BPS // leverage - maintenance_bps
    return entry_price_micro * factor_bps // BPS


def stress_test_shock(config: FundingConfig, leverage: int,
                      shock_bps: int = 3_500) -> dict:
    """
    Pico instantâneo de +35% em 1h sobre uma posição recém-aberta
    (preço de referência arbitrário: o resultado em bps independe dele).
    """
    entry_price = 50_000 * MICRO
    qty = qty_e8_for_notional(config.notional_micro, entry_price)
    margin = config.notional_micro // leverage
    shocked_price = entry_price * (BPS + shock_bps) // BPS
    short_pnl = value_micro(qty, entry_price) - value_micro(qty, shocked_price)
    equity = margin + short_pnl
    maintenance = fee_micro(value_micro(qty, shocked_price),
                            config.maintenance_margin_bps)
    liquidated = equity <= maintenance
    spot_pnl = value_micro(qty, shocked_price) - value_micro(qty, entry_price)
    return {
        "leverage": leverage,
        "shock_bps": shock_bps,
        "margin_micro": margin,
        "short_pnl_at_shock_micro": short_pnl,
        "spot_pnl_at_shock_micro": spot_pnl,
        "margin_equity_at_shock_micro": equity,
        "maintenance_required_micro": maintenance,
        "liquidated": liquidated,
        "liquidation_price_bps_above_entry":
            (liquidation_price_micro(entry_price, leverage,
                                     config.maintenance_margin_bps)
             - entry_price) * BPS // entry_price,
    }


class Position:
    def __init__(self, symbol: str, leverage: int, entry_ts_ms: int,
                 spot_price_micro: int, perp_price_micro: int,
                 config: FundingConfig):
        self.symbol = symbol
        self.leverage = leverage
        self.entry_ts_ms = entry_ts_ms
        self.entry_spot_micro = spot_price_micro
        self.entry_perp_micro = perp_price_micro
        self.qty_e8 = qty_e8_for_notional(config.notional_micro,
                                          spot_price_micro)
        self.margin_micro = config.notional_micro // leverage
        self.funding_received_micro = 0
        self.fees_paid_micro = 0
        self.perp_fees_paid_micro = 0
        self.funding_cycles = 0

    def spot_pnl(self, spot_price_micro: int) -> int:
        return (value_micro(self.qty_e8, spot_price_micro)
                - value_micro(self.qty_e8, self.entry_spot_micro))

    def short_pnl(self, perp_price_micro: int) -> int:
        return (value_micro(self.qty_e8, self.entry_perp_micro)
                - value_micro(self.qty_e8, perp_price_micro))

    def margin_equity_at(self, perp_price_micro: int) -> int:
        return (self.margin_micro + self.short_pnl(perp_price_micro)
                + self.funding_received_micro - self.perp_fees_paid_micro)

    def net_pnl(self, spot_price_micro: int, perp_price_micro: int) -> int:
        return (self.spot_pnl(spot_price_micro)
                + self.short_pnl(perp_price_micro)
                + self.funding_received_micro - self.fees_paid_micro)


def run_backtest_symbol(symbol: str, series: dict, leverage: int,
                        config: FundingConfig,
                        ledger: Optional[sqlite3.Connection] = None,
                        run_id: str = "") -> dict:
    spot = {c["ts_ms"]: c for c in series["spot_klines_1h"]}
    swap = {c["ts_ms"]: c for c in series["swap_candles_1h"]}
    funding = sorted(series["funding_history"], key=lambda f: f["ts_ms"])
    funding_by_ts = {f["ts_ms"]: f["rate_e12"] for f in funding}
    timestamps = sorted(set(spot) & set(swap))

    committed = config.notional_micro + config.notional_micro // leverage
    position: Optional[Position] = None
    realized_net = 0
    trades = 0
    liquidations = 0
    total_fees = 0
    total_funding = 0
    hours_in_position = 0
    equity_curve: List[int] = []   # PnL acumulado realizado + não realizado
    recent_rates: List[int] = []
    negative_streak = 0
    pending_action: Optional[str] = None  # "enter" | "exit" no próximo close

    def log_event(ts_ms: int, event: str, amount_micro: int,
                  detail: str) -> None:
        if ledger is not None:
            ledger.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?)",
                (run_id, symbol, leverage, ts_ms, event, amount_micro,
                 detail))

    def entry_fees(notional_micro: int) -> int:
        return (fee_micro(notional_micro, config.spot_fee_bps)
                + fee_micro(notional_micro, config.perp_fee_bps)
                + 2 * fee_micro(notional_micro,
                                config.spread_bps_per_leg))

    def exit_fees(notional_micro: int) -> int:
        return entry_fees(notional_micro)  # simétrico: spot+perp+2 spreads

    for ts in timestamps:
        spot_candle = spot[ts]
        swap_candle = swap[ts]

        # 1) Funding do ciclo (se houver neste timestamp).
        if ts in funding_by_ts:
            rate = funding_by_ts[ts]
            recent_rates.append(rate)
            negative_streak = negative_streak + 1 if rate < 0 else 0
            if position is not None:
                payment = funding_payment_micro(
                    position.qty_e8, swap_candle["close_micro"], rate)
                position.funding_received_micro += payment
                position.funding_cycles += 1
                total_funding += payment
                log_event(ts, "funding", payment,
                          f"rate_e12={rate}")
            # 2) Sinais (decisão agora, execução no fechamento desta hora).
            if position is None and len(recent_rates) >= 3:
                ma3 = sum(recent_rates[-3:]) // 3
                if ma3 > config.entry_threshold_rate_e12:
                    pending_action = "enter"
            elif position is not None and negative_streak >= 2:
                pending_action = "exit"

        # 3) Liquidação intra-hora pela máxima do swap.
        if position is not None:
            hours_in_position += 1
            high = swap_candle["high_micro"]
            equity_at_high = position.margin_equity_at(high)
            maintenance = fee_micro(value_micro(position.qty_e8, high),
                                    config.maintenance_margin_bps)
            if equity_at_high <= maintenance:
                liq_price = high * (BPS + config.liquidation_slippage_bps) \
                    // BPS
                liq_fee = fee_micro(value_micro(position.qty_e8, liq_price),
                                    config.liquidation_fee_bps)
                spot_exit_fee = (fee_micro(
                    value_micro(position.qty_e8,
                                spot_candle["close_micro"]),
                    config.spot_fee_bps)
                    + fee_micro(value_micro(position.qty_e8,
                                            spot_candle["close_micro"]),
                                config.spread_bps_per_leg))
                pnl = (position.spot_pnl(spot_candle["close_micro"])
                       + position.short_pnl(liq_price)
                       + position.funding_received_micro
                       - position.fees_paid_micro - liq_fee - spot_exit_fee)
                realized_net += pnl
                total_fees += liq_fee + spot_exit_fee
                liquidations += 1
                trades += 1
                log_event(ts, "liquidation", pnl,
                          f"high_micro={high} equity_micro={equity_at_high} "
                          f"maintenance_micro={maintenance} "
                          "short liquidado; spot vendido desbalanceado")
                position = None
                pending_action = None

        # 4) Execução de entrada/saída no fechamento da hora do sinal.
        if pending_action == "enter" and position is None:
            position = Position(symbol, leverage, ts,
                                spot_candle["close_micro"],
                                swap_candle["close_micro"], config)
            fees = entry_fees(config.notional_micro)
            position.fees_paid_micro += fees
            position.perp_fees_paid_micro += (
                fee_micro(config.notional_micro, config.perp_fee_bps)
                + fee_micro(config.notional_micro,
                            config.spread_bps_per_leg))
            total_fees += fees
            log_event(ts, "enter", -fees,
                      f"spot_close_micro={spot_candle['close_micro']} "
                      f"perp_close_micro={swap_candle['close_micro']}")
            pending_action = None
        elif pending_action == "exit" and position is not None:
            fees = exit_fees(value_micro(position.qty_e8,
                                         spot_candle["close_micro"]))
            pnl = position.net_pnl(spot_candle["close_micro"],
                                   swap_candle["close_micro"]) - fees
            realized_net += pnl
            total_fees += fees
            trades += 1
            log_event(ts, "exit", pnl,
                      f"cycles={position.funding_cycles}")
            position = None
            pending_action = None

        # 5) Curva de equity (realizado + marcação a mercado).
        unrealized = 0
        if position is not None:
            unrealized = position.net_pnl(spot_candle["close_micro"],
                                          swap_candle["close_micro"])
        equity_curve.append(realized_net + unrealized)
        if ledger is not None:
            ledger.execute(
                "INSERT INTO equity_hourly VALUES (?,?,?,?,?)",
                (run_id, symbol, leverage, ts,
                 realized_net + unrealized))

    # Fechamento forçado no fim da janela (com fees de saída).
    forced_close = False
    if position is not None and timestamps:
        ts = timestamps[-1]
        fees = exit_fees(value_micro(position.qty_e8,
                                     spot[ts]["close_micro"]))
        pnl = position.net_pnl(spot[ts]["close_micro"],
                               swap[ts]["close_micro"]) - fees
        realized_net += pnl
        total_fees += fees
        trades += 1
        forced_close = True
        log_event(ts, "forced_exit_end_of_window", pnl, "")
        position = None

    # Drawdown máximo sobre o capital comprometido.
    peak = 0
    max_drawdown = 0
    for value in equity_curve:
        peak = max(peak, value)
        max_drawdown = max(max_drawdown, peak - value)

    span_days = max(1, (timestamps[-1] - timestamps[0]) // 86_400_000) \
        if len(timestamps) > 1 else 1
    return_bps = realized_net * BPS // committed
    apy_bps = return_bps * 365 // span_days
    avg_rate_e12 = (sum(f["rate_e12"] for f in funding) // len(funding)
                    if funding else 0)
    friction_bps = round_trip_friction_bps(config)
    return {
        "symbol": symbol,
        "leverage": leverage,
        "notional_micro": config.notional_micro,
        "committed_capital_micro": committed,
        "trades_closed": trades,
        "liquidations": liquidations,
        "forced_close_at_end": forced_close,
        "hours_in_position": hours_in_position,
        "total_funding_received_micro": total_funding,
        "total_fees_and_spreads_micro": total_fees,
        "net_pnl_micro": realized_net,
        "return_on_committed_bps": return_bps,
        "apy_net_bps": apy_bps,
        "max_drawdown_micro": max_drawdown,
        "max_drawdown_bps_of_committed": max_drawdown * BPS // committed,
        "avg_funding_rate_e12_all_cycles": avg_rate_e12,
        "round_trip_friction_bps": friction_bps,
        "breakeven_days_hundredths_at_avg_funding":
            breakeven_days_hundredths(friction_bps, avg_rate_e12),
        "span_days": span_days,
    }


def always_in_benchmark(symbol: str, series: dict,
                        config: FundingConfig) -> dict:
    """
    Benchmark passivo: entra no primeiro candle, coleta TODOS os fundings,
    sai no último. Isola o efeito do regime de funding do efeito do churn
    da regra de entrada/saída. Alavancagem 1x (sem liquidação plausível).
    """
    spot = sorted(series["spot_klines_1h"], key=lambda c: c["ts_ms"])
    swap = {c["ts_ms"]: c for c in series["swap_candles_1h"]}
    first, last = spot[0], spot[-1]
    position = Position(symbol, 1, first["ts_ms"], first["close_micro"],
                        swap[first["ts_ms"]]["close_micro"], config)
    entry_fees = (fee_micro(config.notional_micro, config.spot_fee_bps)
                  + fee_micro(config.notional_micro, config.perp_fee_bps)
                  + 2 * fee_micro(config.notional_micro,
                                  config.spread_bps_per_leg))
    position.fees_paid_micro += entry_fees
    total_funding = 0
    for item in series["funding_history"]:
        candle = swap.get(item["ts_ms"])
        mark = candle["close_micro"] if candle else last["close_micro"]
        payment = funding_payment_micro(position.qty_e8, mark,
                                        item["rate_e12"])
        position.funding_received_micro += payment
        total_funding += payment
    exit_notional = value_micro(position.qty_e8, last["close_micro"])
    exit_fees = (fee_micro(exit_notional, config.spot_fee_bps)
                 + fee_micro(exit_notional, config.perp_fee_bps)
                 + 2 * fee_micro(exit_notional,
                                 config.spread_bps_per_leg))
    net = position.net_pnl(last["close_micro"],
                           swap[last["ts_ms"]]["close_micro"]) - exit_fees
    committed = config.notional_micro * 2
    return {
        "symbol": symbol,
        "net_pnl_micro": net,
        "return_on_committed_bps": net * BPS // committed,
        "total_funding_received_micro": total_funding,
        "total_fees_and_spreads_micro": entry_fees + exit_fees,
        "basis_and_price_pnl_micro": net - total_funding
                                     + entry_fees + exit_fees,
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    run_id TEXT NOT NULL, symbol TEXT NOT NULL, leverage INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL, event TEXT NOT NULL,
    amount_micro INTEGER NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS equity_hourly (
    run_id TEXT NOT NULL, symbol TEXT NOT NULL, leverage INTEGER NOT NULL,
    ts_ms INTEGER NOT NULL, equity_pnl_micro INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    run_id TEXT NOT NULL, symbol TEXT NOT NULL, leverage INTEGER NOT NULL,
    net_pnl_micro INTEGER NOT NULL, return_bps INTEGER NOT NULL,
    apy_bps INTEGER NOT NULL, liquidations INTEGER NOT NULL,
    max_drawdown_bps INTEGER NOT NULL,
    PRIMARY KEY (run_id, symbol, leverage)
);
"""


def run_all(data: dict, config: FundingConfig, db_path: str,
            run_id: str = "v2-real-90d") -> dict:
    if os.path.exists(db_path):
        os.remove(db_path)
    os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    ledger = sqlite3.connect(db_path, isolation_level=None)
    ledger.executescript(SCHEMA)
    ledger.execute("BEGIN IMMEDIATE")
    try:
        ledger.execute("INSERT INTO runs VALUES (?,?)",
                       (run_id, "Cash & Carry dados reais 90d, "
                                "threshold MA3>0.5bp, saída 2 ciclos "
                                "negativos"))
        results: Dict[str, Dict[str, dict]] = {}
        for leverage in (1, 2, 5):
            results[str(leverage)] = {}
            for symbol, series in sorted(data["symbols"].items()):
                result = run_backtest_symbol(
                    symbol, series, leverage, config,
                    ledger=ledger, run_id=run_id)
                results[str(leverage)][symbol] = result
                ledger.execute(
                    "INSERT INTO results VALUES (?,?,?,?,?,?,?,?)",
                    (run_id, symbol, leverage, result["net_pnl_micro"],
                     result["return_on_committed_bps"],
                     result["apy_net_bps"], result["liquidations"],
                     result["max_drawdown_bps_of_committed"]))
        ledger.execute("COMMIT")
    except BaseException:
        ledger.execute("ROLLBACK")
        raise
    finally:
        ledger.close()

    # Agregado por alavancagem (3 símbolos, notional igual por símbolo).
    aggregate = {}
    for leverage, per_symbol in results.items():
        net = sum(r["net_pnl_micro"] for r in per_symbol.values())
        committed = sum(r["committed_capital_micro"]
                        for r in per_symbol.values())
        span_days = max(r["span_days"] for r in per_symbol.values())
        return_bps = net * BPS // committed
        aggregate[leverage] = {
            "net_pnl_micro": net,
            "committed_capital_micro": committed,
            "return_on_committed_bps": return_bps,
            "apy_net_bps": return_bps * 365 // span_days,
            "liquidations": sum(r["liquidations"]
                                for r in per_symbol.values()),
            "trades_closed": sum(r["trades_closed"]
                                 for r in per_symbol.values()),
            "total_funding_received_micro": sum(
                r["total_funding_received_micro"]
                for r in per_symbol.values()),
            "total_fees_and_spreads_micro": sum(
                r["total_fees_and_spreads_micro"]
                for r in per_symbol.values()),
        }

    # Sensibilidade: perp maker (2 bps) em vez de taker (5 bps), sem ledger.
    maker_config = FundingConfig(
        notional_micro=config.notional_micro,
        spot_fee_bps=config.spot_fee_bps, perp_fee_bps=2,
        spread_bps_per_leg=config.spread_bps_per_leg,
        entry_threshold_rate_e12=config.entry_threshold_rate_e12)
    maker_results = {}
    for leverage in (1, 2, 5):
        net = 0
        committed = 0
        for symbol, series in sorted(data["symbols"].items()):
            result = run_backtest_symbol(symbol, series, leverage,
                                         maker_config)
            net += result["net_pnl_micro"]
            committed += result["committed_capital_micro"]
        maker_results[str(leverage)] = {
            "net_pnl_micro": net,
            "return_on_committed_bps": net * BPS // committed,
            "round_trip_friction_bps":
                round_trip_friction_bps(maker_config),
        }

    # Sensibilidade de threshold de entrada (alavancagem 1x, sem ledger).
    threshold_sensitivity = {}
    for label, threshold in (("0bp", 0), ("0.25bp", 25_000_000),
                             ("0.5bp", 50_000_000),
                             ("0.75bp", 75_000_000)):
        cfg = FundingConfig(
            notional_micro=config.notional_micro,
            spot_fee_bps=config.spot_fee_bps,
            perp_fee_bps=config.perp_fee_bps,
            spread_bps_per_leg=config.spread_bps_per_leg,
            entry_threshold_rate_e12=threshold)
        per_symbol = {}
        for symbol, series in sorted(data["symbols"].items()):
            result = run_backtest_symbol(symbol, series, 1, cfg)
            per_symbol[symbol] = {
                "net_pnl_micro": result["net_pnl_micro"],
                "trades_closed": result["trades_closed"],
                "hours_in_position": result["hours_in_position"],
            }
        threshold_sensitivity[label] = per_symbol

    return {
        "data_provenance": data.get("provenance", {}),
        "config": {
            "notional_micro_per_symbol": config.notional_micro,
            "spot_fee_bps": config.spot_fee_bps,
            "perp_fee_bps_taker": config.perp_fee_bps,
            "spread_bps_per_leg": config.spread_bps_per_leg,
            "round_trip_friction_bps": round_trip_friction_bps(config),
            "entry_rule": "MA3 funding > 0.5 bp/ciclo",
            "exit_rule": "funding negativo por 2 ciclos seguidos",
            "maintenance_margin_bps": config.maintenance_margin_bps,
        },
        "results_by_leverage": results,
        "aggregate_by_leverage": aggregate,
        "stress_test_plus35pct_1h": [
            stress_test_shock(config, leverage) for leverage in (1, 2, 5)],
        "always_in_benchmark_1x": {
            symbol: always_in_benchmark(symbol, series, config)
            for symbol, series in sorted(data["symbols"].items())},
        "sensitivity_perp_maker_2bps": maker_results,
        "sensitivity_entry_threshold_1x": threshold_sensitivity,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="data/real_market_data.json")
    parser.add_argument("--output", default="output/funding_report.json")
    parser.add_argument("--db", default="output/funding_ledger.db")
    args = parser.parse_args()
    if not os.path.exists(args.data):
        print(f"dados não encontrados em {args.data}; rode antes: "
              "python3 fetch_real_data.py", file=sys.stderr)
        return 2
    with open(args.data, encoding="utf-8") as handle:
        data = json.load(handle)
    report = run_all(data, FundingConfig(), args.db)
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2, sort_keys=True)
    for leverage, agg in sorted(report["aggregate_by_leverage"].items()):
        print(f"alavancagem {leverage}x: líquido "
              f"{agg['net_pnl_micro'] / MICRO:.2f} USD sobre "
              f"{agg['committed_capital_micro'] / MICRO:.0f} USD "
              f"({agg['return_on_committed_bps']} bps, APY "
              f"{agg['apy_net_bps']} bps), liquidações "
              f"{agg['liquidations']}, trades {agg['trades_closed']}")
    print(f"salvo em {args.output} e ledger em {args.db}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
