#!/usr/bin/env python3
"""State synchronization gate (R1-R6, W0-W2) for Master Block v5.6."""

import argparse
import datetime
import json
import pathlib
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

DEFAULT_MEMORY_FILES = {"NOTES.md", "ARCHITECTURE.md", "PROJECT.md", "DECISIONS.md", "CHANGELOG.md", ".agents/NOTES.md"}
NOW_RE = re.compile(r"^-\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\s+(?:—|--|-)\s+\S+.*$")
STATUS_RE = re.compile(r"Status\s+(?:—|--|-)\s+verified\s+(\d{4}-\d{2}-\d{2})")


def git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True)


def parse_utc(ts: str) -> Optional[datetime.datetime]:
    try:
        if not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", ts.strip()):
            return None
        return datetime.datetime.strptime(ts.strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return None


def get_trailer(cwd: pathlib.Path, sha: str, key: str) -> str:
    fmt = "%(trailers:key=" + key + ",valueonly)"
    res = git(cwd, "log", "-1", f"--format={fmt}", sha)
    if res.returncode != 0:
        return ""
    vals = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return vals[-1] if vals else ""


def show_file_at(cwd: pathlib.Path, sha: str, rel_path: str) -> Optional[str]:
    res = git(cwd, "show", f"{sha}:{rel_path}")
    return res.stdout if res.returncode == 0 else None


def resolve_baseline(cwd: pathlib.Path, state_file: str) -> Optional[str]:
    res = git(cwd, "log", "--diff-filter=A", "--format=%H", "--", state_file)
    lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return lines[-1] if lines else None


def load_exempt_authors(cwd: pathlib.Path, sha: str, state_file: str) -> Set[str]:
    exempt: Set[str] = set()
    for content in (show_file_at(cwd, sha, state_file), (cwd / state_file).read_text(encoding="utf-8") if (cwd / state_file).is_file() else None):
        if content:
            try:
                data = json.loads(content)
                for a in data.get("exempt_authors") or []:
                    exempt.add(str(a).strip().lower())
            except Exception:
                pass
    return exempt


def check_single_commit(
    cwd: pathlib.Path,
    sha: str,
    memory_set: Set[str],
    state_file: str,
    now_wall: datetime.datetime,
) -> List[Dict[str, str]]:
    findings: List[Dict[str, str]] = []
    meta = git(cwd, "show", "-s", "--format=%H%n%h%n%P%n%an%n%ae%n%aI%n%cI", sha)
    if meta.returncode != 0:
        return [{"rule": "R4", "severity": "error", "id": sha[:7], "author": "unknown", "detail": "unreadable commit"}]

    lines = meta.stdout.splitlines()
    full_sha, short_sha = lines[0].strip(), lines[1].strip()
    parents = [p for p in lines[2].strip().split() if p]
    author_name, author_email = lines[3].strip(), lines[4].strip()
    author_iso = lines[5].strip()
    author_disp = f"{author_name} <{author_email}>"

    if len(parents) > 1:
        findings.append({"rule": "W0", "severity": "warning", "id": short_sha, "author": author_disp, "detail": "merge commit"})
        return findings

    skip_val = get_trailer(cwd, full_sha, "State-Skip")
    if skip_val.lower() == "owner":
        return findings

    exempt = load_exempt_authors(cwd, full_sha, state_file)
    if author_name.lower() in exempt or author_email.lower() in exempt:
        return findings

    # Parse commit date in UTC
    try:
        c_dt = datetime.datetime.fromisoformat(author_iso.replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
    except Exception:
        findings.append({"rule": "R4", "severity": "error", "id": short_sha, "author": author_disp, "detail": f"invalid commit date {author_iso}"})
        return findings

    if c_dt > now_wall + datetime.timedelta(minutes=5):
        findings.append({"rule": "R4", "severity": "error", "id": short_sha, "author": author_disp, "detail": f"future commit date {c_dt.isoformat()}"})

    commit_ymd = c_dt.strftime("%Y-%m-%d")

    # Changed files in this commit
    diff_res = git(cwd, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", full_sha)
    changed = [ln.strip() for ln in diff_res.stdout.splitlines() if ln.strip()]
    all_mem = memory_set | {state_file}
    mem_touched = [f for f in changed if f in all_mem]
    work_touched = [f for f in changed if f not in all_mem]

    # R1: work files changed without any memory file in the same commit
    if work_touched and not mem_touched:
        findings.append({"rule": "R1", "severity": "error", "id": short_sha, "author": author_disp, "detail": f"work changed ({work_touched[0]}) without memory update"})

    # R2: State-Updated and Next-Action trailers
    st_upd = get_trailer(cwd, full_sha, "State-Updated")
    nxt_act = get_trailer(cwd, full_sha, "Next-Action")
    if not st_upd or not nxt_act:
        findings.append({"rule": "R2", "severity": "error", "id": short_sha, "author": author_disp, "detail": "missing State-Updated or Next-Action trailer"})

    # R5: Base trailer must equal full 40-char parent sha
    base_tr = get_trailer(cwd, full_sha, "Base")
    if not parents:
        if base_tr not in ("", "0" * 40):
            findings.append({"rule": "R5", "severity": "error", "id": short_sha, "author": author_disp, "detail": f"root commit invalid Base {base_tr}"})
    else:
        if base_tr != parents[0]:
            findings.append({"rule": "R5", "severity": "error", "id": short_sha, "author": author_disp, "detail": f"Base '{base_tr}' != parent '{parents[0]}'"})

    # R6 & R4 & W2 on primary memory file
    mem_content = None
    mem_used = None
    for cand in sorted(memory_set):
        c = show_file_at(cwd, full_sha, cand)
        if c is not None and "## Now" in c:
            mem_content = c
            mem_used = cand
            break
    if mem_content is None:
        for cand in sorted(memory_set):
            c = show_file_at(cwd, full_sha, cand)
            if c is not None:
                mem_content = c
                mem_used = cand
                break

    if mem_content is None:
        findings.append({"rule": "W2", "severity": "warning", "id": "NOTES.md", "author": author_disp, "detail": "memory file missing"})
    else:
        m_sec = re.search(r"^## Now[^\n]*\n(.*?)(?=^## |\Z)", mem_content, flags=re.MULTILINE | re.DOTALL)
        if not m_sec:
            findings.append({"rule": "R6", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": "missing ## Now section"})
        else:
            bullets = [ln.strip() for ln in m_sec.group(1).splitlines() if ln.strip().startswith("-")]
            if len(bullets) != 1:
                findings.append({"rule": "R6", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": f"expected 1 ## Now bullet, found {len(bullets)}"})
            else:
                bm = NOW_RE.match(bullets[0])
                if not bm:
                    findings.append({"rule": "R6", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": "malformed ## Now UTC bullet"})
                else:
                    b_dt = parse_utc(bm.group(1))
                    if b_dt is None:
                        findings.append({"rule": "R4", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": "unparseable ## Now timestamp"})
                    else:
                        if b_dt > now_wall + datetime.timedelta(minutes=5):
                            findings.append({"rule": "R4", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": f"future ## Now timestamp {bm.group(1)}"})
                        if b_dt.strftime("%Y-%m-%d") != commit_ymd:
                            findings.append({"rule": "R6", "severity": "error", "id": mem_used or "NOTES.md", "author": author_disp, "detail": f"## Now date {b_dt.strftime('%Y-%m-%d')} != commit date {commit_ymd}"})

    # R3 & W1: touched area README status lines (skip tools/vendor)
    touched_dirs: Set[str] = set()
    for f in work_touched:
        p = pathlib.PurePosixPath(f)
        parent_str = "" if str(p.parent) == "." else str(p.parent)
        if parent_str.startswith("tools/vendor"):
            continue
        touched_dirs.add(parent_str)

    for d in sorted(touched_dirs):
        rd_rel = "README.md" if d == "" else f"{d}/README.md"
        rd_txt = show_file_at(cwd, full_sha, rd_rel)
        if rd_txt is None:
            continue
        sm = STATUS_RE.search(rd_txt)
        if not sm:
            findings.append({"rule": "W1", "severity": "warning", "id": rd_rel, "author": author_disp, "detail": "README missing Status — verified YYYY-MM-DD"})
        elif sm.group(1) < commit_ymd:
            findings.append({"rule": "R3", "severity": "error", "id": rd_rel, "author": author_disp, "detail": f"stale status {sm.group(1)} < {commit_ymd}"})

    return findings


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify R1-R6 commit state sync rules.")
    ap.add_argument("--commit", default=None, help="Single commit to check")
    ap.add_argument("--range", dest="commit_range", default=None, help="Commit range before..after")
    ap.add_argument("--strict", action="store_true", help="Treat warnings as failures")
    ap.add_argument("--quiet", action="store_true", help="Suppress clean output")
    ap.add_argument("--json", dest="json_path", default=None, help="Write findings JSON to path")
    ap.add_argument("--memory-file", action="append", default=[], help="Additional memory filename")
    ap.add_argument("--state-file", default=".state/session.json", help="Machine state file path")
    args = ap.parse_args()

    cwd = pathlib.Path.cwd()
    memory_set = set(DEFAULT_MEMORY_FILES) | set(args.memory_file)
    baseline = resolve_baseline(cwd, args.state_file)
    now_wall = datetime.datetime.now(datetime.timezone.utc)

    commits: List[str] = []
    if args.commit:
        res = git(cwd, "rev-parse", args.commit)
        if res.returncode != 0:
            print(f"R4 | error | {args.commit} | unknown | commit does not resolve")
            return 1
        commits = [res.stdout.strip()]
    elif args.commit_range and ".." in args.commit_range:
        before, after = args.commit_range.split("..", 1)
        after = after or "HEAD"
        if not before or set(before) == {"0"} or git(cwd, "cat-file", "-e", f"{before}^{{commit}}").returncode != 0:
            r = git(cwd, "rev-parse", after)
            commits = [r.stdout.strip()] if r.returncode == 0 else []
        else:
            r = git(cwd, "rev-list", "--reverse", f"{before}..{after}")
            commits = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    else:
        r = git(cwd, "rev-parse", "HEAD")
        if r.returncode == 0:
            commits = [r.stdout.strip()]

    # Filter out commits strictly before install baseline
    if baseline:
        filtered: List[str] = []
        for c in commits:
            if c == baseline or git(cwd, "merge-base", "--is-ancestor", baseline, c).returncode == 0:
                filtered.append(c)
        commits = filtered

    all_findings: List[Dict[str, str]] = []
    for c in commits:
        all_findings.extend(check_single_commit(cwd, c, memory_set, args.state_file, now_wall))

    for f in all_findings:
        print(f"{f['rule']} | {f['severity']} | {f['id']} | {f['author']} | {f['detail']}")

    if args.json_path:
        pathlib.Path(args.json_path).write_text(json.dumps(all_findings, indent=2) + "\n", encoding="utf-8")

    errors = [f for f in all_findings if f["severity"] == "error" or (args.strict and f["severity"] == "warning")]
    if not all_findings and not args.quiet:
        print(f"check_state_sync: clean ({len(commits)} commit(s) checked)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
