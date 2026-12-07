Purpose: Canonical project skills registry, task routing table, and foreign-agent path note.
Status — verified 2026-12-07

# Skills registry

| skill | when it fires | procedure owner | last verified | status |
| --- | --- | --- | --- | --- |
| pmcw-pipeline-check | Scanner / ML Actions run status, step-id failure mapping, real OOS promotion gate, atomic private bundle + protocol-file preservation, workflow quota, PAT expiry | owner + agent (read-only) | 2026-12-07 | active |

Active skills: 1 (cap 12).

## Routing table

| task | owner skill | sibling / boundary when the task drifts one step over |
| --- | --- | --- |
| Check daily-scan / memory CI run, map Jobs API step to YAML `id:`, read real `decide_promotion` OOS verdict, verify atomic bundle + `pmcw-private` protocol files + 0 workflows + PAT date | `pmcw-pipeline-check` | Live Railway copy P/L, per-arm `EXPIRED`, active/retired wallet honest vs exited-only WR in `/api/state` → `pmcw-copy-audit` in `exodus611/polyquant-autopilot`. Rerunning Actions, editing scanner/ML code or thresholds, publishing or merging → normal engineering task under `AGENTS.md` + explicit owner authority. |
| Data API v2 cursor/JSON forms, `REDEEMABLE_LOST` accounting, bundle Git Data API behavior | executable tests `tests/test_v2_fixes.py`, `tests/test_publish_bundle.py` (+ bot `selftest.sh` T6–T7) | `pmcw-pipeline-check` routes to these test owners instead of duplicating parsers. |
| Reply shape across repositories (RU phone-first: deliverable/SHA/numbers → pasted proof → limits; save before reply) | personal `owner-verdict-reply` (outside repo, `~/.agents/skills/`) | Domain figures here belong to `pmcw-pipeline-check` / pytest; the personal skill owns presentation order only. |

Each live or retired folder keeps its `## Changelog` as the last `##` section of `SKILL.md` (no sidecar `CHANGELOG.md`). Retiring keeps the folder in place, removes its live row, and adds one dated `Retired: <name> — YYYY-MM-DD — <reason>` line below the table plus a dated retirement entry in `SKILL.md`.

Duplication boundary: `AGENTS.md` owns session-start, security, saving, and branch authority; `ml/README.md` owns the ML contract; `pmcw-pipeline-check` owns only the conditional read-only pipeline procedure and its seam calling the real `decide_promotion`.

Foreign-agent lookup note: Codex, Cursor, Gemini CLI, and OpenCode read `.agents/skills/` directly; Claude Code reads `.claude/skills`, which is a relative symlink (`../.agents/skills`). Consequential skills carry `disable-model-invocation: true` where supported and never grant authority by themselves; `pmcw-pipeline-check` performs read-only local reads and unauthenticated public GETs only.
