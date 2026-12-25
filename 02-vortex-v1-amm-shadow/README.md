# Project Vortex v1 — AMM arbitrage shadow simulator

Shadow/replay simulator of cross-pool AMM arbitrage: constant-product pool math in integer units, route search, gas/tip modeling and a SQLite ledger of simulated executions over 500 replayed blocks (seed 42).

**Tech:** Python (stdlib), SQLite, unittest (21 tests).

**Method:** Read-only/shadow only — zero real money, zero private keys; integer arithmetic for prices, fees and PnL (no float).

**Honest result:** The simulator produced a large *paper* profit in replay. That number is explicitly NOT claimed as real: v2 was built precisely to audit why replay profits evaporate under latency, competition and real fees.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
