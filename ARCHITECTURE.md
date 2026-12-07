# Architecture

Status — verified 2026-12-07

```text
pmcw/ (public code repo — exodus611/pmcw)
├── scanner.py                        Discovery (leaderboard + large BUY flow + liquid ≤7d Gamma markets), 7-stage filters, honest WR/PF, dynamic paper block
├── rotation_tracker.py               Idempotent RU rotation ledger, reasons/alerts, self-contained DASHBOARD.html/md → private ml/rotation.json + dashboard
├── replay_closed.py / replay_signals.py   $10 trade-level screening proxies (no historical L2 book)
├── export_ml_inputs.py               Watchlist + scan_stats + Railway paper copies → .ml-input/ for PIT backfill/scoring
├── load_previous_watchlist.py / load_private_artifact.py   Read-only private bootstrap inputs via PRIVATE_REPO_TOKEN
├── publish_bundle_to_private_repo.py Single atomic Git Data tree/commit to pmcw-private (skips unchanged blobs, never force-updates)
├── publish_to_private_repo.py        Legacy single-file watchlist publisher
├── config.json / ml-config.json      Scanner shortlist/grace policy + ML backfill/gate bounds
├── ml/                               pmcw-ml v0.2.0 package: accounting, backfill, PIT features, CopyEVModel, purged walk-forward, gate, book logger
├── tests/ + ml/tests/                Offline unit suites (46 tests total)
├── .github/workflows/
│   ├── daily-scan.yml                04:00 UTC daily + path-filtered main push: tests → scan → backfill/train/score → atomic private bundle
│   ├── ml-hourly.yml                 Every 2 h at :17 odd UTC: book snapshots, live shadow scoring, rotation merge
│   └── statefile.yml                 Memory freshness (7d) + R1–R6 push-range gate + skills gate (public runner, $0)
├── NOTES.md / DECISIONS.md / CHANGELOG.md / AGENTS.md   Human memory, decisions, protocol history, agent rules
├── docs/                             Verbatim Master Block v5.6 core + reference
├── .agents/skills/                   Skills registry (.claude/skills → ../.agents/skills)
├── .state/session.json               Machine session state and checkpoint chain
└── tools/                            checkpoint, resume, R1–R6 gate, skills gate, scaffold, selftest, pinned vendor CLIs
```

## Data boundary

Public Polymarket APIs + public Railway `/api/state` → ephemeral `.scan-output/`, `.ml-input/`, `.ml-output/`, `.ml-state/` (ignored by Git; warm state lives in Actions cache) → **one** atomic commit into private `exodus611/pmcw-private` (`watchlist.json`, `scan_stats.json`, `ml/*`). Railway reads `pmcw-private` read-only. Private watchlists, rejected-wallet metrics, datasets, books, and reports are never committed here.
