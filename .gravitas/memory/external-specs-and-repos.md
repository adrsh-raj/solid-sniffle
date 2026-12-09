---
type: reference
name: external-specs-and-repos
description: GitHub remote, local Gravitas repo, design PDFs, and Upstox/Kite/NSE/MCX references
created: 2026-12-09
updated: 2026-12-09
---

Authoritative project and runtime references:
- Project GitHub remote (`origin`): `https://github.com/adrsh-raj/solid-sniffle.git`
- Design specifications in repo: `docs/design/Astra_Design_Brief_Quant_Strategy.pdf`, `docs/design/Astra_Hedge_Fund_System_Design_Guide.pdf`
- Experiment configs: `configs/mandate.toml`, `configs/research.toml`, `configs/pods.toml`
- Gravitas upstream & local bundle clone: `https://github.com/udaysharmadev/Gravitas` cloned at `/home/kali/Gravitas` (Antigravity Native bundle at `/home/kali/Gravitas/dist/gravitas-antigravity`)
- Market data / exchange specifications cited in `ARCHITECTURE.md` and `workstation/README.md`:
  - Upstox API v3 (instruments, historical candles, corporate actions, market data feed)
  - Kite Connect v3 historical API (`workstation/history.py`)
  - NSE Nifty 200 & INR currency derivative contract specs; MCX India contract specs/historical data; FBIL reference rates

**Why:** Keeps canonical design docs, configs, and upstream tool paths immediately locatable across sessions.
**How to apply:** Check `configs/` and `ARCHITECTURE.md` before changing strategy parameters, market-data endpoints, or instrument mappings.
**Related:** [[project-overview]], [[data-and-acceptance-gates]]
