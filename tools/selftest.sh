#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STATEFILE_PY="$REPO_ROOT/tools/vendor/statefile.py"
RELEASECHECK_PY="$REPO_ROOT/tools/vendor/releasecheck.py"
CHECK_SYNC_PY="$REPO_ROOT/tools/check_state_sync.py"
CHECK_SKILLS_PY="$REPO_ROOT/tools/check_skills.py"
CHECKPOINT_PY="$REPO_ROOT/tools/checkpoint.py"
SCAFFOLD_SH="$REPO_ROOT/tools/scaffold.sh"

TMP_BASE="$(mktemp -d)"
trap 'rm -rf "$TMP_BASE"' EXIT

PASSED=0
FAILED=0
PENDING=0

pass_case() { echo "T-pass $1"; PASSED=$((PASSED + 1)); }
fail_case() { echo "T-FAIL $1: $2"; FAILED=$((FAILED + 1)); }
pend_case() { echo "T-pending $1: $2"; PENDING=$((PENDING + 1)); }

# T1: empty project + fresh memory passes strict gate
if [ ! -f "$STATEFILE_PY" ]; then
  pend_case "T1" "missing tools/vendor/statefile.py"
else
  D1="$TMP_BASE/t1"
  mkdir -p "$D1"
  (cd "$D1" && git init -q -b main && bash "$SCAFFOLD_SH" --quiet)
  if (cd "$D1" && python3 "$STATEFILE_PY" check --strict >/dev/null 2>&1); then
    pass_case "T1"
  else
    fail_case "T1" "fresh scaffold failed statefile check --strict"
  fi
fi

# T2: memory missing Next heading fails strict gate
if [ ! -f "$STATEFILE_PY" ]; then
  pend_case "T2" "missing tools/vendor/statefile.py"
else
  D2="$TMP_BASE/t2"
  mkdir -p "$D2"
  (cd "$D2" && git init -q -b main && bash "$SCAFFOLD_SH" --quiet)
  python3 -c 'import pathlib, re; p=pathlib.Path("'"$D2"'/NOTES.md"); p.write_text(re.sub(r"## Next three tasks.*", "", p.read_text(), flags=re.S))'
  if (cd "$D2" && python3 "$STATEFILE_PY" check --strict >/dev/null 2>&1); then
    fail_case "T2" "missing Next heading unexpectedly passed statefile --strict"
  else
    pass_case "T2"
  fi
fi

# T3: runtime-assembled fake key shape in source file caught by releasecheck while statefile stays clean
if [ ! -f "$RELEASECHECK_PY" ] || [ ! -f "$STATEFILE_PY" ]; then
  pend_case "T3" "missing statefile.py or releasecheck.py"
else
  D3="$TMP_BASE/t3"
  mkdir -p "$D3"
  (cd "$D3" && git init -q -b main && bash "$SCAFFOLD_SH" --quiet)
  python3 -c '
import pathlib
p1, p2 = "ghp_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
(pathlib.Path("'"$D3"'" ) / "leak_sample.py").write_text("TOK = \"" + p1 + p2 + "\"\n")
'
  SF_OK=0
  RC_CAUGHT=0
  (cd "$D3" && python3 "$STATEFILE_PY" check --strict >/dev/null 2>&1) && SF_OK=1 || true
  if ! (cd "$D3" && python3 "$RELEASECHECK_PY" check . >/dev/null 2>&1); then
    RC_CAUGHT=1
  fi
  rm -f "$D3/leak_sample.py"
  if [ "$SF_OK" -eq 1 ] && [ "$RC_CAUGHT" -eq 1 ]; then
    pass_case "T3"
  else
    fail_case "T3" "expected statefile=clean ($SF_OK) and releasecheck=caught ($RC_CAUGHT)"
  fi
fi

# T4: work commit without memory fails R1; same work through checkpoint.py passes R1-R6
D4="$TMP_BASE/t4"
mkdir -p "$D4/tools/vendor"
cp "$CHECK_SYNC_PY" "$CHECKPOINT_PY" "$CHECK_SKILLS_PY" "$D4/tools/"
cp "$STATEFILE_PY" "$RELEASECHECK_PY" "$D4/tools/vendor/"
(
  cd "$D4"
  git init -q -b main
  git config user.name "owner-init"
  git config user.email "owner@example.com"
  bash "$SCAFFOLD_SH" --quiet
  python3 -c 'import json, pathlib; p=pathlib.Path(".state/session.json"); d=json.loads(p.read_text()); d["exempt_authors"]=["owner-init"]; p.write_text(json.dumps(d))'
  git add .
  git commit -q -m "baseline"
  echo "x = 1" > work.py
  git config user.name "untracked-bot"
  git config user.email "bot@example.com"
  git add work.py
  git commit -q -m "bad commit without memory"
)
R1_OUT=$(cd "$D4" && python3 tools/check_state_sync.py --commit HEAD --strict || true)
if echo "$R1_OUT" | grep -q "^R1 "; then
  (
    cd "$D4"
    git reset -q --hard HEAD~1
    echo "x = 2" > work.py
  )
  if (cd "$D4" && python3 tools/checkpoint.py --now "Added work.py cleanly." --next "Check T4" --files work.py >/dev/null 2>&1) && \
     (cd "$D4" && python3 tools/check_state_sync.py --commit HEAD --strict >/dev/null 2>&1); then
    pass_case "T4"
  else
    fail_case "T4" "checkpoint.py commit failed check_state_sync"
  fi
else
  fail_case "T4" "commit without memory did not trigger R1 ($R1_OUT)"
fi

# T5: v5.6 inline ## Changelog, in-place retirement, S2-S5 + .claude/skills symlink
D5="$TMP_BASE/t5"
mkdir -p "$D5"
(cd "$D5" && git init -q -b main && bash "$SCAFFOLD_SH" --quiet)
mkdir -p "$D5/.agents/skills/demo-skill"
cat > "$D5/.agents/skills/demo-skill/SKILL.md" << 'EOF'
---
name: demo-skill
description: Use this whenever the owner asks to inspect demo status, even if the word skill is not said.
---

Inspect `NOTES.md` and report status.

## Changelog

- 2026-12-07 — Created and tested on `python3 tools/resume.py --short` returning 4 lines; requested by owner.
EOF
cat > "$D5/.agents/skills/README.md" << 'EOF'
Purpose: Skills registry.
Status — verified 2026-12-07

| skill | when it fires | procedure owner | last verified | status |
| --- | --- | --- | --- | --- |
| demo-skill | demo status check | owner | 2026-12-07 | active |
EOF

T5_OK=1
[ -f "$D5/.claude/skills/demo-skill/SKILL.md" ] || T5_OK=0
(cd "$D5" && python3 "$CHECK_SKILLS_PY" --strict >/dev/null 2>&1) || T5_OK=0

# v5.6: inline changelog replaces a second file beside SKILL.md
echo "- 2026-12-07 — Legacy sidecar log." > "$D5/.agents/skills/demo-skill/CHANGELOG.md"
OUT_SIDE=$(cd "$D5" && python3 "$CHECK_SKILLS_PY" || true)
echo "$OUT_SIDE" | grep -q "demo-skill S5" || T5_OK=0
rm -f "$D5/.agents/skills/demo-skill/CHANGELOG.md"

# v5.6: retire in place (folder stays, live row removed, dated reason recorded)
cat > "$D5/.agents/skills/README.md" << 'EOF'
Purpose: Skills registry.
Status — verified 2026-12-07

| skill | when it fires | procedure owner | last verified | status |
| --- | --- | --- | --- | --- |

Retired: demo-skill — 2026-12-07 — merged into demo-status-v2.
EOF
printf '\n- 2026-12-07 — Retired: merged into demo-status-v2; requested by owner.\n' >> "$D5/.agents/skills/demo-skill/SKILL.md"
(cd "$D5" && python3 "$CHECK_SKILLS_PY" --strict >/dev/null 2>&1) || T5_OK=0

# Restore active row for break checks
sed -i 's/^Retired: demo-skill.*$/| demo-skill | demo status check | owner | 2026-12-07 | active |/' "$D5/.agents/skills/README.md"
mv "$D5/.agents/skills/demo-skill" "$D5/.agents/skills/wrong-folder"
OUT_B1=$(cd "$D5" && python3 "$CHECK_SKILLS_PY" || true)
echo "$OUT_B1" | grep -q "wrong-folder S2" || T5_OK=0
echo "$OUT_B1" | grep -q "S5" || T5_OK=0
mv "$D5/.agents/skills/wrong-folder" "$D5/.agents/skills/demo-skill"

sed -i 's/description:.*/description: Summary of demo diagnostics procedure./' "$D5/.agents/skills/demo-skill/SKILL.md"
OUT_B2=$(cd "$D5" && python3 "$CHECK_SKILLS_PY" || true)
echo "$OUT_B2" | grep -q "demo-skill S3" || T5_OK=0
sed -i 's/description:.*/description: Use this whenever the owner asks to inspect demo status, even if the word skill is not said./' "$D5/.agents/skills/demo-skill/SKILL.md"

sed -i '/^## Changelog/i See `scripts/missing_helper.py` for details.\n' "$D5/.agents/skills/demo-skill/SKILL.md"
OUT_B3=$(cd "$D5" && python3 "$CHECK_SKILLS_PY" || true)
echo "$OUT_B3" | grep -q "demo-skill S4" || T5_OK=0

sed -i '/demo-skill/d' "$D5/.agents/skills/README.md"
OUT_B4=$(cd "$D5" && python3 "$CHECK_SKILLS_PY" || true)
echo "$OUT_B4" | grep -q "demo-skill S5" || T5_OK=0

if [ "$T5_OK" -eq 1 ]; then
  pass_case "T5"
else
  fail_case "T5" "v5.6 inline changelog / in-place retire / S2-S5 check failed"
fi

# T6: v5.6 block stamp, UTC parity, whole-worktree secret block, exodus611 allowlist, side-branch push
D6="$TMP_BASE/t6"
BARE6="$TMP_BASE/t6-remote.git"
mkdir -p "$D6/tools/vendor"
git init -q --bare "$BARE6"
cp "$CHECK_SYNC_PY" "$CHECKPOINT_PY" "$CHECK_SKILLS_PY" "$D6/tools/"
cp "$STATEFILE_PY" "$RELEASECHECK_PY" "$D6/tools/vendor/"
(
  cd "$D6"
  git init -q -b main
  git config user.name "owner-init"
  git config user.email "owner@example.com"
  bash "$SCAFFOLD_SH" --quiet
  echo "base" > base_seed.txt
  git add base_seed.txt
  git commit -q -m "baseline"
  git remote add origin "https://github.com/exodus611/selftest-v56.git"
  git config "url.$BARE6.insteadOf" "https://github.com/exodus611/selftest-v56.git"
  echo "VALUE = 6" > work6.py
  python3 -c '
import pathlib
p1, p2 = "ghp_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
pathlib.Path("untracked_leak.py").write_text("TOK = \"" + p1 + p2 + "\"\n")
'
)
T6_OK=1
mkdir -p "$D6/docs"
echo "guide" > "$D6/docs/guide.txt"
FILES6=(work6.py ARCHITECTURE.md DECISIONS.md .gitignore .agents/skills/README.md .claude/skills docs/guide.txt tools/checkpoint.py tools/check_skills.py tools/check_state_sync.py tools/vendor/statefile.py tools/vendor/releasecheck.py)
NOTES_BEFORE=$(sha256sum "$D6/NOTES.md" | awk '{print $1}')
# Untracked leak anywhere in worktree must block commit even when not in --files, rolling back stamps
if (cd "$D6" && python3 tools/checkpoint.py --now "T6 work" --next "T6 next" --files "${FILES6[@]}" >/dev/null 2>&1); then
  T6_OK=0
fi
[ "$(cd "$D6" && git log -1 --format=%s)" = "baseline" ] || T6_OK=0
[ "$(sha256sum "$D6/NOTES.md" | awk '{print $1}')" = "$NOTES_BEFORE" ] || T6_OK=0
rm -f "$D6/untracked_leak.py"

# Non-exodus611 origin must be refused before push
(cd "$D6" && git remote set-url origin "https://github.com/not-exodus611/selftest-v56.git")
(cd "$D6" && git config --remove-section "url.$BARE6" 2>/dev/null || true)
(cd "$D6" && git config "url.$BARE6.insteadOf" "https://github.com/not-exodus611/selftest-v56.git")
if (cd "$D6" && python3 tools/checkpoint.py --now "T6 work" --next "T6 next" --files "${FILES6[@]}" --push >/dev/null 2>&1); then
  T6_OK=0
fi

# Allowed exodus611 origin -> consequential side branch only; main on remote stays absent
(cd "$D6" && git config --remove-section "url.$BARE6" 2>/dev/null || true)
(cd "$D6" && git remote set-url origin "https://github.com/exodus611/selftest-v56.git")
(cd "$D6" && git config "url.$BARE6.insteadOf" "https://github.com/exodus611/selftest-v56.git")
(cd "$D6" && git checkout -q -b agent-complete/main-t6)
if ! (cd "$D6" && python3 tools/checkpoint.py --branch agent-complete/main-t6 --now "T6 work" --next "T6 next" --files "${FILES6[@]}" --note "T6 note" --push >/dev/null 2>&1); then
  T6_OK=0
fi
python3 - "$D6" "$BARE6" << 'PY' || T6_OK=0
import datetime as dt, json, pathlib, re, subprocess, sys
d, bare = pathlib.Path(sys.argv[1]), sys.argv[2]
sess = json.loads((d / ".state/session.json").read_text())
notes = (d / "NOTES.md").read_text()
now = re.search(r"^## Now\n+\- (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z) ", notes, re.M).group(1)
raw_dates = subprocess.run(["git", "show", "-s", "--format=%aI%n%cI", "HEAD"], cwd=d, capture_output=True, text=True).stdout.splitlines()
dates = [dt.datetime.fromisoformat(x).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for x in raw_dates]
refs = subprocess.run(["git", "ls-remote", bare], cwd=d, capture_output=True, text=True).stdout
head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=d, capture_output=True, text=True).stdout.strip()
recent = re.search(r"^## Recent sessions\n+([\s\S]*?)(?=^## |\Z)", notes, re.M).group(1)
recent_count = sum(1 for ln in recent.splitlines() if ln.startswith("- "))
ok = (
    sess.get("block_version") == "5.6"
    and sess.get("updated_utc") == now
    and sess.get("dirty_files") == []
    and isinstance(sess.get("checkpoints"), list) and sess["checkpoints"]
    and dates == [now, now]
    and recent_count <= 3
    and f"{head}\trefs/heads/agent-complete/main-t6" in refs
    and "refs/heads/main" not in refs
)
sys.exit(0 if ok else 1)
PY
if [ "$T6_OK" -eq 1 ]; then
  pass_case "T6"
else
  fail_case "T6" "v5.6 stamp/date parity, worktree secret block, allowlist or side-branch push failed"
fi

# T7: failed push retries once, keeps commit, writes non-empty untracked bundle + patch, says not saved
D7="$TMP_BASE/t7"
mkdir -p "$D7/tools/vendor"
cp "$CHECK_SYNC_PY" "$CHECKPOINT_PY" "$CHECK_SKILLS_PY" "$D7/tools/"
cp "$STATEFILE_PY" "$RELEASECHECK_PY" "$D7/tools/vendor/"
(
  cd "$D7"
  git init -q -b main
  git config user.name "owner-init"
  git config user.email "owner@example.com"
  bash "$SCAFFOLD_SH" --quiet
  git add .
  git commit -q -m "baseline"
  git remote add origin "https://github.com/exodus611/selftest-unreachable.git"
  git config "url.$TMP_BASE/does-not-exist.git.insteadOf" "https://github.com/exodus611/selftest-unreachable.git"
  echo "VALUE = 7" > work7.py
)
T7_OUT=$(cd "$D7" && python3 tools/checkpoint.py --now "T7 work" --next "T7 next" --files work7.py --push 2>&1 || true)
T7_OK=1
echo "$T7_OUT" | grep -q "not saved to GitHub:" || T7_OK=0
[ "$(cd "$D7" && git log -1 --format=%s)" != "baseline" ] || T7_OK=0
python3 - "$D7" << 'PY' || T7_OK=0
import pathlib, subprocess, sys
d = pathlib.Path(sys.argv[1])
bundles = list(d.glob("memory-*.bundle"))
patches = list(d.glob("memory-*.patch"))
ok = len(bundles) == 1 and len(patches) == 1
if ok:
    ok = bundles[0].stat().st_size > 0 and "work7.py" in patches[0].read_text()
    ok = ok and subprocess.run(["git", "bundle", "verify", str(bundles[0])], cwd=d, capture_output=True).returncode == 0
    ok = ok and "memory-" not in subprocess.run(["git", "show", "--name-only", "--format=", "HEAD"], cwd=d, capture_output=True, text=True).stdout
sys.exit(0 if ok else 1)
PY
if [ "$T7_OK" -eq 1 ]; then
  pass_case "T7"
else
  fail_case "T7" "failed-push handoff bundle/patch or notice missing"
fi

echo "selftest summary: passed=$PASSED failed=$FAILED pending=$PENDING"
[ "$FAILED" -eq 0 ]
