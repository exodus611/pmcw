#!/usr/bin/env bash
set -euo pipefail

ROOT="${1:-.}"
cd "$ROOT"

if [ ! -f ".state/session.json" ]; then
  echo "error: .state/session.json not found" >&2
  exit 1
fi

ORIGIN_URL=$(python3 -c 'import json; d=json.load(open(".state/session.json")); print(d.get("origin",""))')
if [ -z "$ORIGIN_URL" ]; then
  echo "error: origin is empty in .state/session.json" >&2
  exit 1
fi

if git remote get-url origin >/dev/null 2>&1; then
  git remote set-url origin "$ORIGIN_URL"
else
  git remote add origin "$ORIGIN_URL"
fi

echo "restored origin -> $ORIGIN_URL"
