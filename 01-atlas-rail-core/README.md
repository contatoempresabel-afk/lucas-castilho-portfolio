# ATLAS RAIL CORE — auditable railway reservation engine

A local, fully auditable train-reservation system: half-open segment intervals, contiguous seat groups, logical clock with hold expiry, waitlist promotion, simulated payments/refunds in integer cents, idempotent commands, an append-only event history with full state rebuild, transactional concurrency on SQLite, and an exact branch-and-bound seat optimizer. Single-file build (`atlas_rail_core.py`, ~1,900 lines) plus CLI.

**Tech:** Python 3.11+ (stdlib only), SQLite, unittest (27 tests).

**Method:** Integer cents everywhere (no float for money); every command idempotent by `command_id`; state rebuildable from the event log and compared against the live DB; invariant fuzzing.

**Honest result:** Implemented, executed and tested end-to-end, including the mandatory T001 scenario (18 commands + follow-up steps) with rebuild verification. No external APIs, no network.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
