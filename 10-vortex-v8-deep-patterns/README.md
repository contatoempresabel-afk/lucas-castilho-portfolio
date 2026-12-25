# Project Vortex v8 — Deep Patterns (walk-forward, permutation, multiple-testing correction)

Deeper quant audit: 81,301 hourly BTC/ETH candles since 2017 plus funding/basis/open-interest/long-short series since 2021; walk-forward with purge+embargo; 2025–2026 vault; 363 counted trials; permutation tests; ridge ML on engineered features; multi-timeframe and positioning signals.

**Tech:** Python (stdlib), Binance Vision archives, unittest (8 tests).

**Method:** Pre-declared hypotheses (`HIPOTESES_V8.md`), purged walk-forward, Bonferroni correction across the 20 central rules, honest Sharpe-vs-chance comparison.

**Honest result:** Hourly taker flow, BTC→alt lead-lag, cascade/reversal and basis strategies died with evidence; the v7 momentum baseline also lost in the 2025–2026 vault. Three cells survived the pre-declared criterion (long/short positioning BTC +29.6%, ridge ML BTC +36.1% p=0.004, multi-timeframe ETH +69.0%) — but NONE passes Bonferroni (p<0.0025). Reported as weak-signal indication, not proof.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
