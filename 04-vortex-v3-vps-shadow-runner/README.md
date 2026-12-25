# Project Vortex v3 — long-running VPS shadow runner

Production-style shadow runner designed for a VPS: continuous read-only scanning, SQLite persistence, graceful SIGTERM handling, systemd unit and setup script, and a reporting tool that evaluates hypothetical profit under tip scenarios (0/50/70/85%) with an objective competitiveness verdict.

**Tech:** Python, SQLite, systemd, bash deploy scripts.

**Method:** Shadow only; survives restarts; every cycle persisted for later audit.

**Honest result:** Built and live-tested in short runs. The planned 48h–7d VPS soak runs have NOT happened yet — stated plainly rather than implied.

*Part of the portfolio of Lucas Castilho Guimarães. Built Dec 24–25, 2026. Read-only/shadow research: no real money was traded in any Vortex project.*
