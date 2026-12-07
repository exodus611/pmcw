Purpose: Canonical project skills registry and foreign-agent path note.
Status — verified 2026-12-07

# Skills registry

| skill | when it fires | procedure owner | last verified | status |
| --- | --- | --- | --- | --- |

Active skills: 0 (cap 12). Routing table and first skills wait for the owner's pattern-table confirmation under core v5.6 («Building the library», items 2–4).

Each live or retired folder keeps its `## Changelog` as the last `##` section of `SKILL.md` (no sidecar `CHANGELOG.md`). Retiring keeps the folder in place, removes its live row, and adds one dated `Retired: <name> — YYYY-MM-DD — <reason>` line below the table plus a dated retirement entry in `SKILL.md`.

Foreign-agent lookup note: Codex, Cursor, Gemini CLI, and OpenCode read `.agents/skills/` directly; Claude Code reads `.claude/skills`, which is a relative symlink (`../.agents/skills`). Consequential skills carry `disable-model-invocation: true` where supported and never grant authority by themselves.
