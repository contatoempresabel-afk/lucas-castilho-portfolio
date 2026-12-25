# Project Vortex v7 — Pattern Lab (pre-registered hypotheses, locked vault)

Quant research lab testing frozen hypotheses (momentum, breakout, weekday, funding extremes) on daily BTC/ETH/SOL history since 2017 (3,393 candles). Hypotheses and parameters declared in `HIPOTESES.md` BEFORE downloading data; discovery ≤2022, vault ≥2023 opened once; 159 counted trials; 15 bps cost per position change.

**Tech:** Python (stdlib), Binance Vision public archives, unittest (8 tests).

**Method:** Pre-registration, locked out-of-sample vault, trial counting, neighborhood/plateau checks, costs inside.

**Honest result:** Momentum/breakout passed the declared criterion in the vault — with the caveat documented in the report: the vault was a strong bull market, 71% of profit came from 2023, and 2025–2026 was near zero/negative. Weekday and funding hypotheses died.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
