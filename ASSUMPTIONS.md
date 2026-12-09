# QuantDesk assumptions

- Extend existing workstation and src/quantdesk rather than replace them.
- Upstox remains supported; Kite is optional historical-only ingestion as requested in the new specification.
- Research and paper testing only; no broker order placement or routing.
- Synthetic fixtures are explicitly labelled and cannot establish investable edge.
- Historical membership, corporate actions, availability timestamps and statutory costs require evidence; missing inputs block dependent research.
- Preserve main until integration and tests are verified; use feat/quantdesk-institutional.
- Existing README claims are not independently tested in this session. Direct clone failed due to DNS; connector reads/writes remain available.
- No phase is accepted without executable test evidence.
