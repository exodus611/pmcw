Purpose: Project memory checkpoints, session resume, state sync gate, skills gate, remote repair, and self-tests.
Status — verified 2026-12-07

# Project memory tools (Master Block v5.6)

- `checkpoint.py` — atomic state update from `date -u`, R3 README restamping, pre-commit `statefile --strict` (max-age 7) + `check_skills --strict` + `releasecheck` (`secrets`/`archives` fail closed; other categories printed separately unless `--strict-release`), R1–R6 post-commit verification, normalized `github.com/exodus611/` origin check (SSH aliases resolved via `ssh -G`), fetch/ancestry check, one push retry, and non-empty untracked `memory-<UTC>.bundle`/`.patch` on failure. `--note` keeps `## Recent sessions` to 3 entries. `--inflight` is not implemented; edit `NOTES.md`. For consequential branches (`main` deploys Railway), create `agent-complete/main-<UTC-date>` or `agent-checkpoints/polyquant-autopilot/main/<UTC-date>` first and pass `--branch <side-branch> --push`.
- `resume.py` — read-only session status report (`--short` for the 4-line header).
- `check_state_sync.py` — R1 to R6 commit and range gate (`--strict`).
- `check_skills.py` — S1 to S5 and W3 to W5 gate (`--strict`) under core v5.6: inline `## Changelog` as the last `##` section of `SKILL.md`, no sidecar `CHANGELOG.md`, in-place retirement with dated reason, valid `last verified` dates, and at most 12 active skills.
- `scaffold.sh` — idempotent T0 directory, memory trio, skills link, and ignore-rule initializer (`block_version: "5.6"`).
- `repair_remote.sh` — restores git `origin` from `.state/session.json`.
- `selftest.sh` — T1 to T7 in an isolated temporary directory (T5 inline changelog/retire; T6 stamp parity, worktree secret block with rollback, origin allowlist, side-branch push; T7 failed-push handoff).
- Not installed: `third_party_review.py` and `check_block.py` (canonical copies live in private `exodus611/master-block` / `exodus-memory`, HTTP 404 without owner token; `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY` are unset).
- Release CI: `releasecheck: pending` — this repository has no versioned release artifact directory plus release build command; workspace zips are ad hoc handoffs.
