# Project Vortex v5 — long-tail pool discovery across chains

Long-tail discovery scanner: enumerates Aerodrome pools on Base (30,153 pools found, 165 sampled, 72 tokens confirmed on-chain), filters pairs with ≥2 volatile pools, and probes Optimism, Arbitrum, Gnosis and Sonic RPCs, discarding networks whose DEX factories could not be confirmed safely.

**Tech:** Python, public RPC endpoints, SQLite.

**Method:** On-chain confirmation of token symbol/decimals before trusting a pool; explicit discard log with reasons; shadow only.

**Honest result:** Honest negative verdict: no net-positive niche in the sample — pool fees + flash fee + price impact exceed the gross spread even in the long tail.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
