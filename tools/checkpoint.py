#!/usr/bin/env python3
"""Atomic checkpoint writer and auto-pusher for Master Block v5.6."""

import argparse
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
from typing import Dict, List, Optional, Set, Tuple

BLOCK_VERSION = "5.6"
ALLOWED_OWNER = "exodus611"
SECURITY_CHECKS = {"secrets", "archives"}
UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def git(cwd: pathlib.Path, *args: str, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env=env)


def clock_utc(cwd: pathlib.Path) -> str:
    res = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], cwd=str(cwd), capture_output=True, text=True)
    stamp = res.stdout.strip()
    if res.returncode != 0 or not UTC_RE.match(stamp):
        raise RuntimeError("date -u +%Y-%m-%dT%H:%M:%SZ did not return a UTC stamp")
    return stamp


def raw_origin(cwd: pathlib.Path) -> str:
    # git config reads the configured URL without expanding url.*.insteadOf rewrites.
    res = git(cwd, "config", "--get", "remote.origin.url")
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    res = git(cwd, "remote", "get-url", "origin")
    return res.stdout.strip() if res.returncode == 0 else ""


def normalize_origin(cwd: pathlib.Path, url: str) -> Tuple[bool, str]:
    """Return (allowed, normalized 'github.com/owner/repo' or refusal reason)."""
    u = (url or "").strip()
    if not u:
        return False, "no origin configured"
    host = ""
    path = ""
    m = re.match(r"^https://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", u, re.IGNORECASE)
    if m:
        host, path = "github.com", f"{m.group(1)}/{m.group(2)}"
    if not path:
        m = re.match(r"^(?:ssh://)?git@([A-Za-z0-9._-]+)[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", u)
        if m:
            alias = m.group(1)
            if alias.lower() == "github.com":
                host = "github.com"
            else:
                sg = subprocess.run(["ssh", "-G", alias], cwd=str(cwd), capture_output=True, text=True, timeout=10)
                cfg: Dict[str, str] = {}
                for ln in sg.stdout.splitlines():
                    parts = ln.split(None, 1)
                    if len(parts) == 2 and parts[0].lower() not in cfg:
                        cfg[parts[0].lower()] = parts[1].strip()
                if sg.returncode != 0 or cfg.get("hostname", "").lower() != "github.com" or cfg.get("user", "") != "git":
                    return False, f"SSH alias '{alias}' does not resolve to git@github.com"
                host = "github.com"
            path = f"{m.group(2)}/{m.group(3)}"
    if not path:
        return False, f"unsupported origin '{u}'"
    owner, repo = path.split("/", 1)
    norm = f"{host}/{owner}/{repo}"
    if owner.lower() != ALLOWED_OWNER or not repo or ".." in repo:
        return False, f"origin '{norm}' is outside github.com/{ALLOWED_OWNER}/"
    allow_prefix = os.environ.get("CHECKPOINT_ALLOW_ORIGIN_PREFIX", "")
    if allow_prefix and not (norm.startswith(allow_prefix) or u.startswith(allow_prefix)):
        return False, f"origin '{norm}' does not match CHECKPOINT_ALLOW_ORIGIN_PREFIX '{allow_prefix}'"
    return True, norm


def restamp_readme(rd_path: pathlib.Path, ymd: str) -> bool:
    if not rd_path.is_file() or rd_path.is_symlink():
        return False
    orig = rd_path.read_text(encoding="utf-8")
    updated, n = re.subn(
        r"(Status\s+(?:—|--|-)\s+verified\s+)\d{4}-\d{2}-\d{2}",
        rf"\g<1>{ymd}",
        orig,
        count=1,
    )
    if n > 0 and updated != orig:
        rd_path.write_text(updated, encoding="utf-8")
        return True
    return False


def trim_recent_sessions(text: str, limit: int = 3) -> str:
    m = re.search(r"(^## Recent sessions[^\n]*\n+)([\s\S]*?)(?=^## |\Z)", text, flags=re.MULTILINE)
    if not m:
        return text
    lines = m.group(2).splitlines(keepends=True)
    bullets = [ln for ln in lines if ln.lstrip().startswith("- ")]
    if len(bullets) <= limit:
        return text
    kept: List[str] = []
    count = 0
    for ln in lines:
        if ln.lstrip().startswith("- "):
            count += 1
            if count > limit:
                break
        kept.append(ln)
    return text[: m.start(2)] + "".join(kept) + text[m.end(2) :]


def precommit_gates(cwd: pathlib.Path, mem_rel: str, strict_release: bool) -> int:
    """Run both security layers plus the skills gate before any commit; fail closed."""
    py = sys.executable
    sf = cwd / "tools" / "vendor" / "statefile.py"
    if not sf.is_file():
        print("security review: not performed (missing tools/vendor/statefile.py)", file=sys.stderr)
        return 2
    r = subprocess.run([py, str(sf), "check", "--state-file", mem_rel, "--max-age-days", "7", "--strict"], cwd=str(cwd))
    if r.returncode != 0:
        return 2

    sk = cwd / "tools" / "check_skills.py"
    if not sk.is_file():
        print("skills gate: not performed (missing tools/check_skills.py)", file=sys.stderr)
        return 2
    r = subprocess.run([py, str(sk), "--strict"], cwd=str(cwd))
    if r.returncode != 0:
        return 2

    rc = cwd / "tools" / "vendor" / "releasecheck.py"
    if not rc.is_file():
        print("security review: not performed (missing tools/vendor/releasecheck.py)", file=sys.stderr)
        return 2
    fd, json_out = tempfile.mkstemp(prefix="checkpoint-releasecheck-", suffix=".json")
    os.close(fd)
    try:
        r = subprocess.run([py, str(rc), "check", ".", "--json", json_out], cwd=str(cwd))
        if r.returncode not in (0, 1):
            print(f"security review: not performed (releasecheck exit {r.returncode})", file=sys.stderr)
            return 2
        try:
            report = json.loads(pathlib.Path(json_out).read_text(encoding="utf-8"))
            rc_findings = report.get("findings") or []
        except Exception:
            print("security review: not performed (unreadable releasecheck JSON report)", file=sys.stderr)
            return 2
    finally:
        pathlib.Path(json_out).unlink(missing_ok=True)

    sec_fails = [f for f in rc_findings if f.get("status") == "fail" and f.get("check") in SECURITY_CHECKS]
    other_fails = [f for f in rc_findings if f.get("status") == "fail" and f.get("check") not in SECURITY_CHECKS]
    for f in other_fails:
        print(f"releasecheck non-security FAIL: {f.get('check')}: {f.get('message')} [{f.get('path') or '.'}]")
    if sec_fails or (strict_release and r.returncode != 0):
        print("security review: failed (secrets/archives finding" + (" or --strict-release" if strict_release else "") + ")", file=sys.stderr)
        return 2
    print("security review: statefile strict + check_skills strict + releasecheck secrets/archives clean")
    return 0


def write_handoff(cwd: pathlib.Path, base_sha: str, new_sha: str, utc_str: str, reason: str) -> None:
    safe_utc = utc_str.replace(":", "-")
    bundle_rel = f"memory-{safe_utc}.bundle"
    patch_rel = f"memory-{safe_utc}.patch"
    git(cwd, "bundle", "create", bundle_rel, "HEAD")
    diff_out = git(cwd, "diff", "--binary", base_sha, new_sha).stdout
    (cwd / patch_rel).write_text(diff_out, encoding="utf-8")
    print(f"handoff: {bundle_rel}, {patch_rel} (untracked)", file=sys.stderr)
    print(f"not saved to GitHub: {reason}", file=sys.stderr)


def main() -> int:
    ap = argparse.ArgumentParser(description="Write a verified project memory checkpoint and optionally push.")
    ap.add_argument("--now", default=None, help="Single-line current state summary")
    ap.add_argument("--next", dest="next_action", default=None, help="Exact next action")
    ap.add_argument("--files", nargs="+", default=None, help="Task-owned files to include")
    ap.add_argument("--note", default=None, help="Optional line to prepend under ## Recent sessions (kept to last 3)")
    ap.add_argument("--memory", default=None, help="Memory file path (default NOTES.md)")
    ap.add_argument("--phase", choices=["working", "blocked", "complete"], default="working")
    ap.add_argument("--subject", default=None, help="Commit subject line")
    ap.add_argument("--branch", default=None, help="Expected current branch")
    ap.add_argument("--gate", default=None, help="Shell command that must exit 0 before writing")
    ap.add_argument("--bar-note", default=None, help="Required note when a diff loosens a gate or threshold")
    ap.add_argument("--strict-release", action="store_true", help="Also fail commit on non-security releasecheck findings")
    ap.add_argument("--push", action="store_true", help="Fetch, verify ancestry, push current branch, confirm remote ref")
    ap.add_argument("--dry-run", action="store_true", help="Print checkpoint plan without writing")
    args = ap.parse_args()

    if not args.now or not args.next_action or not args.files:
        print("error: --now, --next, and --files are required", file=sys.stderr)
        return 2

    cwd = pathlib.Path.cwd().resolve()
    head_res = git(cwd, "rev-parse", "HEAD")
    if head_res.returncode != 0:
        print("error: repository has no commits yet", file=sys.stderr)
        return 2
    base_sha = head_res.stdout.strip()

    cur_branch = git(cwd, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if args.branch and cur_branch != args.branch:
        print(f"error: current branch '{cur_branch}' != expected '{args.branch}'", file=sys.stderr)
        return 2
    if cur_branch in ("HEAD", ""):
        print("error: detached or ambiguous HEAD", file=sys.stderr)
        return 2

    for f in args.files:
        fp = cwd / f
        tracked = git(cwd, "ls-files", "--error-unmatch", f).returncode == 0
        if not fp.exists() and not fp.is_symlink() and not tracked:
            print(f"error: named path neither exists nor is tracked: {f}", file=sys.stderr)
            return 2

    origin_str = raw_origin(cwd)
    if args.push:
        try:
            ok_origin, origin_detail = normalize_origin(cwd, origin_str)
        except Exception as exc:
            ok_origin, origin_detail = False, f"origin check failed: {exc}"
        if not ok_origin:
            print(f"error: {origin_detail}", file=sys.stderr)
            return 3

    if args.gate:
        g = subprocess.run(args.gate, shell=True, cwd=str(cwd))
        if g.returncode != 0:
            print("error: pre-checkpoint --gate command failed", file=sys.stderr)
            return 2

    mem_rel = args.memory
    if not mem_rel:
        for cand in ("NOTES.md", "PROJECT.md", ".agents/NOTES.md"):
            if (cwd / cand).is_file():
                mem_rel = cand
                break
    if not mem_rel or not (cwd / mem_rel).is_file():
        print("error: memory file not found", file=sys.stderr)
        return 2

    skills_touched = any(f.startswith(".agents/") or f.startswith(".claude/") for f in args.files)
    try:
        utc_str = clock_utc(cwd)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    ymd_str = utc_str[:10]

    if args.dry_run:
        print(f"dry-run checkpoint @ {utc_str} on branch {cur_branch} (base {base_sha[:7]})")
        print(f"  now: {args.now}")
        print(f"  next: {args.next_action}")
        print(f"  files: {args.files}")
        print(f"  push: {args.push} ({origin_str or 'no origin'})")
        return 0

    st_named = git(cwd, "status", "--porcelain", "--", *args.files)
    if not st_named.stdout.strip():
        print("checkpoint: nothing changed in named files; no empty commit created")
        return 0

    # Snapshot every protocol file this call rewrites so a red pre-commit gate rolls back cleanly.
    snapshots: Dict[pathlib.Path, Optional[bytes]] = {}

    def snap(rel: str) -> None:
        p = cwd / rel
        if p not in snapshots:
            snapshots[p] = p.read_bytes() if p.is_file() else None

    def rollback() -> None:
        for p, data in snapshots.items():
            if data is None:
                p.unlink(missing_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)

    mem_path = cwd / mem_rel
    snap(mem_rel)
    orig_mem = mem_path.read_text(encoding="utf-8")
    new_mem = re.sub(
        r"(Status\s+(?:—|--|-)\s+verified\s+)\d{4}-\d{2}-\d{2}",
        rf"\g<1>{ymd_str}",
        orig_mem,
        count=1,
    )
    new_mem = re.sub(
        r"(^## Now[^\n]*\n+)(?:-\s+[^\n]+\n?)+",
        rf"\g<1>- {utc_str} — {args.now}\n",
        new_mem,
        count=1,
        flags=re.MULTILINE,
    )
    if args.note and "## Recent sessions" in new_mem:
        new_mem = re.sub(
            r"(^## Recent sessions[^\n]*\n+)",
            rf"\g<1>- {ymd_str} — {args.note}\n",
            new_mem,
            count=1,
            flags=re.MULTILINE,
        )
        new_mem = trim_recent_sessions(new_mem, limit=3)
    mem_path.write_text(new_mem, encoding="utf-8")

    extra_readmes: List[str] = []
    touched_dirs: Set[str] = set()
    for f in args.files:
        p = pathlib.PurePosixPath(f)
        d = "" if str(p.parent) == "." else str(p.parent)
        if not d.startswith("tools/vendor"):
            touched_dirs.add(d)
    if skills_touched:
        touched_dirs.add(".agents/skills")

    for d in sorted(touched_dirs):
        rd_rel = "README.md" if d == "" else f"{d}/README.md"
        snap(rd_rel)
        if restamp_readme(cwd / rd_rel, ymd_str):
            extra_readmes.append(rd_rel)

    sess_rel = ".state/session.json"
    sess_path = cwd / sess_rel
    snap(sess_rel)
    sess_data = {}
    if sess_path.is_file():
        try:
            sess_data = json.loads(sess_path.read_text(encoding="utf-8"))
        except Exception:
            sess_data = {}

    to_stage = list(dict.fromkeys([*args.files, mem_rel, sess_rel, *extra_readmes]))
    st_all = git(cwd, "status", "--porcelain").stdout.splitlines()
    remaining_dirty: List[str] = []
    for ln in st_all:
        if not ln.strip():
            continue
        path_part = ln[3:]
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1]
        path_part = path_part.strip().strip('"')
        covered = path_part in to_stage or (
            path_part.endswith("/") and any(t.startswith(path_part) for t in to_stage)
        )
        if not covered and not path_part.startswith("memory-"):
            remaining_dirty.append(path_part)

    chain = list(sess_data.get("checkpoints") or [])
    chain.insert(0, {"sha": base_sha, "updated_utc": sess_data.get("updated_utc", "unknown")})
    repo_identity = sess_data.get("repository") or f"{ALLOWED_OWNER}/{cwd.name}"
    sess_data.update(
        {
            "block_version": BLOCK_VERSION,
            "repository": repo_identity,
            "origin": origin_str or sess_data.get("origin", ""),
            "branch": cur_branch,
            "phase": args.phase,
            "now": args.now,
            "next_action": args.next_action,
            "base": base_sha,
            "updated_utc": utc_str,
            "dirty_files": sorted(set(remaining_dirty)),
            "checkpoints": chain[:10],
            "exempt_authors": sess_data.get("exempt_authors", [ALLOWED_OWNER]),
        }
    )
    sess_path.parent.mkdir(parents=True, exist_ok=True)
    sess_path.write_text(json.dumps(sess_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if precommit_gates(cwd, mem_rel, args.strict_release) != 0:
        rollback()
        print("error: pre-commit gate failed; protocol file stamps rolled back, work files kept", file=sys.stderr)
        return 2

    add_res = git(cwd, "add", "--", *to_stage)
    if add_res.returncode != 0:
        rollback()
        print(f"error staging files: {add_res.stderr}", file=sys.stderr)
        return 2

    subj = args.subject or f"checkpoint({args.phase}): {args.now[:64]}"
    trailers = [
        f"State-Updated: {mem_rel}, {sess_rel}",
        f"Next-Action: {args.next_action}",
        f"Base: {base_sha}",
    ]
    if args.bar_note:
        trailers.append(f"Bar-Change: {args.bar_note}")
    msg = f"{subj}\n\n" + "\n".join(trailers) + "\n"

    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = env.get("CHECKPOINT_AUTHOR_NAME", "project-memory agent")
    env["GIT_AUTHOR_EMAIL"] = env.get("CHECKPOINT_AUTHOR_EMAIL", "memory-agent@localhost")
    env["GIT_COMMITTER_NAME"] = env["GIT_AUTHOR_NAME"]
    env["GIT_COMMITTER_EMAIL"] = env["GIT_AUTHOR_EMAIL"]
    env["GIT_AUTHOR_DATE"] = utc_str
    env["GIT_COMMITTER_DATE"] = utc_str

    cm_res = git(cwd, "commit", "-m", msg, env=env)
    if cm_res.returncode != 0:
        print(f"error committing checkpoint: {cm_res.stderr or cm_res.stdout}", file=sys.stderr)
        return 2

    new_sha = git(cwd, "rev-parse", "HEAD").stdout.strip()
    short_sha = new_sha[:7]

    gate_script = cwd / "tools" / "check_state_sync.py"
    if gate_script.is_file():
        gr = subprocess.run([sys.executable, str(gate_script), "--commit", "HEAD", "--strict"], cwd=str(cwd))
        if gr.returncode != 0:
            print(f"error: check_state_sync failed on {short_sha}; commit kept local", file=sys.stderr)
            return 2
    sk_post = cwd / "tools" / "check_skills.py"
    if sk_post.is_file():
        sr = subprocess.run([sys.executable, str(sk_post), "--strict"], cwd=str(cwd))
        if sr.returncode != 0:
            print(f"error: check_skills failed after {short_sha}; commit kept local", file=sys.stderr)
            return 2

    print(f"checkpoint committed: {short_sha} ({cur_branch}) @ {utc_str}")

    if args.push:
        f_res = git(cwd, "fetch", "origin")
        if f_res.returncode == 0:
            rem_ref = git(cwd, "rev-parse", f"origin/{cur_branch}")
            if rem_ref.returncode == 0:
                anc = git(cwd, "merge-base", "--is-ancestor", rem_ref.stdout.strip(), new_sha)
                if anc.returncode != 0:
                    write_handoff(cwd, base_sha, new_sha, utc_str, f"remote {cur_branch} diverged from HEAD ({rem_ref.stdout.strip()[:7]})")
                    return 3

        push_args = ["push", "-u", "origin", cur_branch] if cur_branch == "main" else ["push", "-u", "origin", f"HEAD:refs/heads/{cur_branch}"]
        p_res = git(cwd, *push_args)
        if p_res.returncode != 0:
            p_res = git(cwd, *push_args)
        if p_res.returncode != 0:
            raw = (p_res.stderr or p_res.stdout or f_res.stderr).strip()
            err_line = raw.splitlines()[-1] if raw else "push failed"
            write_handoff(cwd, base_sha, new_sha, utc_str, err_line)
            return 3

        ls_rem = git(cwd, "ls-remote", "origin", f"refs/heads/{cur_branch}")
        reachable = ls_rem.returncode == 0 and new_sha in ls_rem.stdout
        print(f"pushed: {short_sha} -> origin/{cur_branch} (remote reachable: {reachable})")
        if not reachable:
            write_handoff(cwd, base_sha, new_sha, utc_str, f"remote ref {cur_branch} did not confirm {short_sha}")
            return 3

    return 0


if __name__ == "__main__":
    sys.exit(main())
