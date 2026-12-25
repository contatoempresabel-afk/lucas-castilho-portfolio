# Project Vortex v4 — Base flash-loan arbitrage shadow + Solidity simulator

Read-only scanner of Aerodrome/Uniswap-style pools on Base (chain 8453) evaluating flash-loan arbitrage cycles net of pool fees, flash fee, price impact and builder tips (0/50/70/85/95%), plus a Solidity `FlashArbSimulator` contract modeling the on-chain leg.

**Tech:** Python, public RPC endpoints, Solidity (simulator contract), systemd deploy.

**Method:** Integer math; full cost stack inside every evaluation; no keys, no transactions sent.

**Honest result:** Live shadow runs executed and reported. The Solidity contract was NOT compiled in the build environment (no solc/Foundry available) — documented as unverified, not hidden.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
