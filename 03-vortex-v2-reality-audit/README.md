# Project Vortex v2 — reality audit: latency, auction and funding

Follow-up audit of v1 against real market data: fetches real prices/funding, measures a latency sensitivity matrix (what survives ~150 ms from Brazil), models the priority-gas auction, and backtests funding-rate carry over 90 days of real BTC/ETH/SOL data, including a +35%/1h stress test at 1x/2x/5x leverage.

**Tech:** Python (stdlib), public read-only endpoints, SQLite.

**Method:** Real order-book/funding data instead of screen prices; costs inside the model; sensitivity tables instead of a single cherry-picked number.

**Honest result:** Most v1-style opportunities do not survive realistic latency and auction competition; leverage verdict documented from the stress test (higher leverage liquidates in the modeled spike).

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
