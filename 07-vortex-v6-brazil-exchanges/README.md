# Project Vortex v6/v6.1 — Brazilian exchange arbitrage audit (BRL)

Live cross-exchange arbitrage audit across 8 BRL venues (Mercado Bitcoin, Foxbit, Brasil Bitcoin, Binance, OKX, MEXC, Bitget, Coinbase) using real order books walked level by level. Two capital scenarios: R$1,000 split across venues (R$62.50/leg) and R$10,000 concentrated on Binance+Bitget (R$2,500/leg) vs. spread out, 60 live cycles each.

**Tech:** Python (stdlib), public order-book endpoints, SQLite, unittest (19 tests).

**Method:** Asks to buy / bids to sell (never last price); integer cents; taker fees, slippage and rebalancing cost inside the verdict; pre-positioned inventory model.

**Honest result:** Negative verdict, with numbers: concentrated scenario had 0/360 positive evaluations (best net −R$1.28/leg); apparent profits elsewhere traced to one thin/stale book (MEXC) and do not repeat after inventory depletion. No real, repeatable, withdrawable profit at these sizes.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
