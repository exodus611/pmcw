# Decisions

Status — verified 2026-12-07

- 2026-12-05 — Public code / private data split: no Railway scanner, no public watchlist, no Actions artifacts holding private rosters.
- 2026-12-06 — Short-horizon wallet rails (1–4 live positions, all live ≤7d, median hold ≤7d, WR ≥55%, PF ≥1.2, median PnL ≥0, DD ≤50%, spread ≤3¢, depth_2c ≥$100); structural failures bypass grace; `blocked_addresses` + Railway dynamic block after 5 copies ≤−10%.
- 2026-12-07 — Honest accounting (`CLOSED` + `REDEEMABLE_LOST`) in screening and PIT features; source-wallet stats stay separate from our copy P/L.
- 2026-12-07 — `pmcw-ml` v0.2.0: point-in-time LightGBM CopyEVModel + purged walk-forward + Champion–Challenger gate; `SHADOW_ONLY` until all six promotion gates hold; book logger cadence every 2 h.
- 2026-12-07 — Atomic multi-file publication via Git Data API (`publish_bundle_to_private_repo.py`) with `base_tree`, unchanged-blob skip, and `force: false`; `pmcw-private` holds no workflows (0 billed minutes).
- 2026-12-07 — Bounded backfill universe + cold bootstrap from `pmcw-private` + warm Actions cache (`16a2f18`) replaced unbounded cold backfill that caused #22–#24 45-minute cancellations.
- 2026-12-07 — Master Block v5.6 adopted (T0): verbatim core/reference in `docs/`, `block_version: "5.6"`; core v5.6 supersedes reference §12/S5 (inline `## Changelog` in `SKILL.md`, in-place retirement). Scanner/ML path changes go to `agent-complete/*` unless the owner approves triggering `daily-scan.yml` on `main`.
