# Project Vortex v7 (P2P) — USDT P2P premium measurement

Measures the USDT P2P premium in Brazil across Binance/Bitget/Bybit/OKX P2P books vs. spot venues, filtering ads by completion rate (≥90%) and modeling taker-taker round trips at R$1k/5k/10k sizes over repeated live cycles.

**Tech:** Python, public endpoints, SQLite.

**Method:** Executable-size modeling instead of headline ad prices; shadow only.

**Honest result:** Verdict: the ~1% P2P premium is already inside the BRL spot price; taker-taker margin is dead (max gross ~6 bps). Any margin sits with the maker/advertiser, in exchange for wait time, inventory and Pix risk.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
