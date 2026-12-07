# Agent instructions

Status — verified 2026-12-07

Protocol: Master Block **v5.6** (`docs/master-block-v5.6.txt` is the law; `docs/reference-v5.6.txt` is opened for T0, repair, upgrade, or unexplained gate failure). Owner replies are in Russian.

## Session start

1. Run `python3 tools/resume.py` before answering or editing files; report four lines: stopped at (UTC), phase, next action, uncommitted entry count. Pre-existing owner changes are never reset, stashed, cleaned, or restaged.
2. After a sandbox snapshot restore, recover `origin` with `bash tools/repair_remote.sh` and protected `.ssh` modes (`700` directories, `600` config and private keys) without printing key material.
3. Precedence: platform rules → owner's latest explicit instruction → core v5.6 → this file → older memory. Mark superseded rules in the same commit that replaces them.

## Checkpoints and push triggers

1. Save mid-task without asking every ≤3 changed files or ~10 minutes, after each finished piece or test result, before long operations, and before replying after edits: `python3 tools/checkpoint.py --now "..." --next "..." --files ... --push`.
2. Stamps come from `date -u +%Y-%m-%dT%H:%M:%SZ` and match across `## Now`, `.state/session.json` `updated_utc`, author date, and committer date; commits carry `State-Updated:`, `Next-Action:`, and full-parent `Base:` trailers. Correct mistakes forward; never amend, rebase, or force-push.
3. This repository is public: standard GitHub-hosted Linux minutes are $0. However, pushing `main` with changes under `scanner.py`, `config.json`, `export_ml_inputs.py`, `rotation_tracker.py`, `load_private_artifact.py`, `tests/**`, `publish_bundle_to_private_repo.py`, `ml-config.json`, `ml/**`, or `.github/workflows/daily-scan.yml` starts the ~20-minute daily scan and publishes to `exodus611/pmcw-private`. Put such completed work on `agent-complete/main-<UTC-date>` (unfinished or failing work on `agent-checkpoints/pmcw/main/<UTC-date>`) and run `checkpoint.py --branch <side-branch> --push` unless the owner explicitly approves that scan/publish. Protocol-only paths (`NOTES.md`, `AGENTS.md`, `docs/**`, `tools/**`, root `README.md`, `statefile.yml`) do not trigger `daily-scan.yml`.
4. `--inflight` is not implemented in `checkpoint.py`; edit `## In flight` in `NOTES.md` directly.

## Security and gates

1. `checkpoint.py` runs `statefile check --state-file NOTES.md --max-age-days 7 --strict`, `check_skills.py --strict`, and `releasecheck check .` before committing; `secrets` or `archives` findings block the commit and roll back protocol stamps. Other `releasecheck` categories print separately and receive an explicit verdict; `--strict-release` blocks on any category.
2. Keep `PRIVATE_REPO_TOKEN`, `PMCW_GITHUB_TOKEN`, `.env`, private watchlists, `scan_stats.json`, `.ml-state/`, `.ml-input/`, `.ml-output/`, and `book_snapshots.parquet` out of the public tree, commits, memory, skills, and chat output. Public logs print counts and stats, not private tokens.
3. `third_party_review.py` and `check_block.py` are not installed (private `exodus611/master-block` / `exodus-memory` unreachable without token; free reviewer keys unset) — independent third-party review is not run, never reported clean.

## Project invariants

1. Polymarket Data API **v2 only** (`/v2/trades`, `/v2/positions`, `/v2/resolutions`, `/v2/tokens`, `/v2/prices-history`); v1 returns HTTP 410. Closed-position reads pass explicit `sort_by=TIMESTAMP` + cursor because default order is `REALIZED_PNL DESC`.
2. Honest wallet accounting counts `CLOSED` plus unredeemed losing positions (`REDEEMABLE_LOST`); exited-only WR is never presented as wallet WR. Historical backfill resolves each episode against market resolution and token final price without look-ahead (`known_ts < t`).
3. Selection rails: 1–4 live open positions, all live positions ending ≤7 days, median closed hold ≤7 days, honest WR ≥55%, PF ≥1.2, median closed PnL ≥0, drawdown ≤50%, spread ≤3¢, depth within 2¢ ≥$100 (10× the $10 clip). Structural/copyability failures remove immediately; `blocked_addresses` and the Railway paper rule (5 closed copies ≤−10%) block new signals.
4. Backfill universe stays bounded (`.ml-input/backfill_wallets.json` / roster + near misses + top candidates) with warm Actions cache and cold bootstrap from `pmcw-private`; never reintroduce unbounded cold backfill into the 45-minute job.
5. ML stays `SHADOW_ONLY` and never edits the allowlist until all promotion gates pass: ≥60 OOS selected trades, mean PnL >0, 95% CI lower bound >0, +2¢ stress >0, beats blind and rules baseline (n≥20), ≤10% degradation vs champion, `FEATURE_SCHEMA_VERSION=2`.
6. Quote `'pytest>=8,<9'` in YAML shell steps; keep unique step `id:` values, `mkdir -p .ml-state` before cache save, and `if: always()` where cache persistence is required. Avoid `pyarrow` thread crashes by keeping the pinned ML requirements.
7. Risk ceiling: private wallet data, tokens, Actions quota, and unrequested publication to `pmcw-private` or Railway.

## Closing

1. Refresh `NOTES.md` (`## Now`, `## In flight`, `## Dead ends`, `## Next three tasks`; `## Recent sessions` keeps 3 entries).
2. Run `python3 -m pytest tests ml/tests -q`, strict state/sync/skills gates, both security layers, and `bash tools/selftest.sh`; quote outputs.
3. Push via `tools/checkpoint.py --push` on the allowed branch, remove task-created temporary files, and report sha, branch, reachability, tests, security result, observed CI, and free disk space.
