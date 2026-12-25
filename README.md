# Lucas Castilho Guimarães — Portfolio

Software developer and data/finance analyst based in **Canoas, Rio Grande do Sul, Brazil**.
Native Brazilian Portuguese; reads and writes English. Available for remote work up to **10 hours/day**.

- **LinkedIn:** https://www.linkedin.com/in/lucas-castilho-guimarães-7bb7bb458/
- **Languages:** Python, C++, Rust, JavaScript, PHP, spreadsheets
- **Domains:** finance and data analysis, crypto market microstructure, quantitative research, accounting spreadsheets

## What this portfolio is

Eleven projects designed, built, executed and documented on **December 24–25, 2026**: one
auditable transactional system (ATLAS RAIL CORE), a nine-version research program auditing
crypto arbitrage and trading-pattern claims (Project Vortex v1–v8), and a personal-finance
scenario simulator. Every project ships with source code, automated tests and a written
report that separates what was implemented, executed, tested and **not** verified.

## Engineering principles applied throughout

- **Read-only / shadow by default.** Zero real money, zero private keys, public read-only
  endpoints only. Nothing here trades.
- **No float for money.** Prices, fees, quantities and PnL are integers (cents, bps, or
  smallest-unit amounts) end to end.
- **Real order books, never screen prices.** Buys walk the asks, sells walk the bids,
  level by level, with taker fees, slippage and rebalancing costs inside the verdict.
- **Pre-registered hypotheses and locked out-of-sample vaults** for pattern research,
  with trial counting and multiple-testing correction (Bonferroni) before any claim.
- **Honest negative verdicts.** Most arbitrage hypotheses tested here were killed by
  their own data — and the reports say so, with numbers, instead of dressing up paper profit.

## Projects

| Project | Summary |
|---|---|
| [ATLAS RAIL CORE](01-atlas-rail-core/) | auditable railway reservation engine |
| [Project Vortex v1](02-vortex-v1-amm-shadow/) | AMM arbitrage shadow simulator |
| [Project Vortex v2](03-vortex-v2-reality-audit/) | reality audit: latency, auction and funding |
| [Project Vortex v3](04-vortex-v3-vps-shadow-runner/) | long-running VPS shadow runner |
| [Project Vortex v4](05-vortex-v4-base-flash/) | Base flash-loan arbitrage shadow + Solidity simulator |
| [Project Vortex v5](06-vortex-v5-longtail/) | long-tail pool discovery across chains |
| [Project Vortex v6/v6.1](07-vortex-v6-brazil-exchanges/) | Brazilian exchange arbitrage audit (BRL) |
| [Project Vortex v7 (P2P)](08-vortex-v7-p2p-premium/) | USDT P2P premium measurement |
| [Project Vortex v7](09-vortex-v7-pattern-lab/) | Pattern Lab (pre-registered hypotheses, locked vault) |
| [Project Vortex v8](10-vortex-v8-deep-patterns/) | Deep Patterns (walk-forward, permutation, multiple-testing correction) |
| [Income Scenario Simulator](11-income-scenario-simulator/) | defensive personal-finance engine |

## Highlights

- **ATLAS RAIL CORE** — ~1,900-line single-file reservation engine: idempotent commands,
  event-sourced rebuild, integer-cent payments/refunds, exact branch-and-bound optimizer,
  27 unit tests.
- **Vortex v6/v6.1** — live audit of BRL arbitrage across 8 exchanges: 0/360 positive
  evaluations in the concentrated scenario; apparent profits traced to a thin/stale book.
- **Vortex v7/v8** — pre-registered quant research over 2017–2026 data: momentum that
  "survived" one vault died in the next; three weak signals remained, none significant
  after Bonferroni correction. Reported as indication, not proof.

## A note on honesty

Results quoted in each project README come from the executed runs and reports of
Dec 24–25, 2026. Paper/shadow profits are labeled as such and are never presented as
real earnings. Known gaps are stated where they exist (e.g., the v4 Solidity simulator
was not compiled in the build environment; the v3/v4 long VPS soak runs have not happened).
