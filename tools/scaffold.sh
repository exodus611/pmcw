#!/usr/bin/env bash
set -euo pipefail

ROOT="."
DATE_YMD=$(date -u +%Y-%m-%d)
AREAS=""
DRY_RUN=0
QUIET=0

while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOT="$2"; shift 2 ;;
    --date) DATE_YMD="$2"; shift 2 ;;
    --areas) AREAS="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --quiet) QUIET=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { [ "$QUIET" -eq 1 ] || echo "$@"; }

mk_file() {
  local rel="$1"
  local content="$2"
  local full="$ROOT/$rel"
  if [ -e "$full" ]; then
    return 0
  fi
  log "create $rel"
  if [ "$DRY_RUN" -eq 0 ]; then
    mkdir -p "$(dirname "$full")"
    printf "%s\n" "$content" > "$full"
  fi
}

if [ "$DRY_RUN" -eq 0 ]; then
  mkdir -p "$ROOT/.agents/skills" "$ROOT/.claude" "$ROOT/.state"
  if [ ! -e "$ROOT/.claude/skills" ]; then
    ln -s ../.agents/skills "$ROOT/.claude/skills" && log "link .claude/skills -> ../.agents/skills"
  fi
else
  [ -e "$ROOT/.claude/skills" ] || log "link .claude/skills -> ../.agents/skills"
fi

mk_file ".agents/skills/README.md" "Purpose: Skills registry and foreign-agent path note.
Status — verified ${DATE_YMD}

# Skills registry

| skill | when it fires | procedure owner | last verified | status |
| --- | --- | --- | --- | --- |

Note: canonical folder is .agents/skills/, linked from .claude/skills."

NOW_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)
mk_file "NOTES.md" "# Project notes

Status — verified ${DATE_YMD}

## Goal

Define project goal.

## Repository map

- \`NOTES.md\` — project memory.

## Now

- ${NOW_UTC} — Initialized T0 scaffold.

## In flight

- None.

## Decisions

- Initialized Master Block v5.6 scaffold.

## Dead ends

- None recorded yet.

## Next three tasks

1. Add initial project files through checkpoint.py.

## External services

- None.

## Recent sessions

- ${DATE_YMD} — T0 scaffold created."

mk_file "ARCHITECTURE.md" "# Architecture

Status — verified ${DATE_YMD}

- \`NOTES.md\` — project state and decisions."

mk_file ".state/session.json" "{
  \"block_version\": \"5.6\",
  \"phase\": \"working\",
  \"updated_utc\": \"${NOW_UTC}\",
  \"next_action\": \"Run initial checkpoint\",
  \"exempt_authors\": []
}"

mk_file "DECISIONS.md" "# Decisions

Status — verified ${DATE_YMD}

- ${DATE_YMD} — Initialized Master Block v5.6 memory trio."

GITIGNORE="$ROOT/.gitignore"
if [ "$DRY_RUN" -eq 0 ]; then
  touch "$GITIGNORE"
  for pat in "__pycache__/" "*.pyc" ".env" "memory-*.bundle" "memory-*.patch"; do
    grep -qxF "$pat" "$GITIGNORE" || printf "%s\n" "$pat" >> "$GITIGNORE"
  done
fi

if [ -n "$AREAS" ]; then
  IFS=',' read -ra PAIRS <<< "$AREAS"
  for pair in "${PAIRS[@]}"; do
    dir_name="${pair%%:*}"
    purpose="${pair#*:}"
    mk_file "${dir_name}/README.md" "Purpose: ${purpose}
Status — verified ${DATE_YMD}"
  done
fi
