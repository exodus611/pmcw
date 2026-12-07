#!/usr/bin/env python3
"""Read-only session resume inspector for Master Block v5.6."""

import argparse
import json
import pathlib
import re
import subprocess
import sys


def git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Inspect repository memory state without modifying files.")
    ap.add_argument("--short", action="store_true", help="Print only the 4-line session header")
    ap.add_argument("--cwd", default=".", help="Repository root path")
    args = ap.parse_args()

    cwd = pathlib.Path(args.cwd).resolve()
    chk = git(cwd, "rev-parse", "--is-inside-work-tree")
    if chk.returncode != 0 or chk.stdout.strip() != "true":
        print(f"error: not a git repository: {cwd}", file=sys.stderr)
        return 2

    stopped_at = "unknown"
    phase = "unknown"
    next_action = "unknown"

    sess_path = cwd / ".state" / "session.json"
    if sess_path.is_file():
        try:
            sess = json.loads(sess_path.read_text(encoding="utf-8"))
            phase = str(sess.get("phase") or "unknown")
            next_action = str(sess.get("next_action") or "unknown")
            stopped_at = str(sess.get("updated_utc") or "unknown")
        except Exception:
            pass

    for mem_name in ("NOTES.md", "PROJECT.md", ".agents/NOTES.md"):
        mp = cwd / mem_name
        if mp.is_file():
            txt = mp.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"## Now\s*\n+\s*-\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s+", txt)
            if m:
                stopped_at = m.group(1)
                break

    if next_action == "unknown":
        tr = git(cwd, "log", "-1", "--format=%(trailers:key=Next-Action,valueonly)")
        if tr.returncode == 0 and tr.stdout.strip():
            next_action = tr.stdout.strip().splitlines()[-1].strip()

    st = git(cwd, "status", "--porcelain")
    dirty_lines = [ln for ln in st.stdout.splitlines() if ln.strip()]

    print(f"stopped at: {stopped_at}")
    print(f"phase: {phase}")
    print(f"next action: {next_action}")
    print(f"uncommitted entries: {len(dirty_lines)}")

    if args.short:
        return 0

    head = git(cwd, "rev-parse", "--short", "HEAD").stdout.strip() or "NONE"
    branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "NONE"
    ab = git(cwd, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
    ab_str = ab.stdout.strip().replace("\t", "/") if ab.returncode == 0 else "no-upstream"
    print(f"HEAD: {head}  branch: {branch}  ahead/behind: {ab_str}")

    for rel in ("PROJECT.md", "NOTES.md", ".state/session.json", ".agents/skills/README.md", "tools/checkpoint.py"):
        status = "present" if (cwd / rel).exists() else "MISSING"
        print(f"check {rel}: {status}")

    log5 = git(cwd, "log", "-5", "--format=%h %aI %s")
    if log5.stdout.strip():
        print("recent commits:")
        for ln in log5.stdout.strip().splitlines():
            print(f"  {ln}")

    if dirty_lines:
        print("dirty entries (up to 20):")
        for ln in dirty_lines[:20]:
            print(f"  {ln}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
