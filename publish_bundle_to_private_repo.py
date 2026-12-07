#!/usr/bin/env python3
"""Atomically publish multiple files to pmcw-private in ONE git commit (Git Data API).

Why not N x Contents API PUT:
  * Each Contents API PUT creates a separate commit. Any `on: push` workflow in the
    private repo would run N times per scan and burn the account's shared $12 /
    2,000-minute private quota (PAT pushes DO trigger workflows).
  * Readers never observe a half-updated state (watchlist new, ml_scores old).
  * Unchanged files are skipped; if nothing changed, NO commit is created at all.

Env: PRIVATE_REPO_TOKEN, PRIVATE_REPO, PRIVATE_BRANCH=main, COMMIT_MESSAGE (optional).
Usage: python publish_bundle_to_private_repo.py remote/path1=local1 remote/path2=local2 ...
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable

import requests

API = "https://api.github.com"
MAX_BLOB_BYTES = 950_000  # keep private repo lightweight; big caches live in Actions cache


def _http(
    method: str,
    url: str,
    headers: dict[str, str],
    json_body: dict[str, Any] | None = None,
    allow_404: bool = False,
) -> requests.Response:
    """Single retried HTTP entry point for all Git Data calls."""
    last_error = "unknown"
    for attempt in range(4):
        try:
            r = requests.request(method, url, headers=headers, json=json_body, timeout=30)
            if 200 <= r.status_code < 300:
                return r
            if allow_404 and r.status_code in (404, 409):
                return r
            if r.status_code in (422, 429) or 500 <= r.status_code < 600:
                last_error = f"HTTP {r.status_code}: {r.text[:200]}"
                if r.status_code == 422:
                    return r  # let caller handle non-fast-forward ref races
                time.sleep(1.5 * (2**attempt))
                continue
            r.raise_for_status()
        except requests.RequestException as exc:
            last_error = repr(exc)
            time.sleep(1.5 * (2**attempt))
    raise RuntimeError(f"GitHub API {method} {url} failed: {last_error}")


def publish_bundle(
    files: dict[str, bytes],
    repo: str,
    token: str,
    branch: str = "main",
    message: str | None = None,
    max_bytes: int = MAX_BLOB_BYTES,
    http: Callable[..., requests.Response] = _http,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pmcw-bundle/1.0",
    }
    base = f"{API}/repos/{repo.strip('/')}"
    ref = f"heads/{branch}"
    message = message or f"Update PMCW scan + ML artifacts {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}"

    for attempt in range(5):
        r_ref = http("GET", f"{base}/git/ref/{ref}", headers, allow_404=True)
        parent_sha: str | None = None
        base_tree_sha: str | None = None
        existing_shas: dict[str, str] = {}
        if r_ref.status_code == 200:
            parent_sha = r_ref.json()["object"]["sha"]
            commit = http("GET", f"{base}/git/commits/{parent_sha}", headers).json()
            base_tree_sha = commit["tree"]["sha"]
            tree = http("GET", f"{base}/git/trees/{base_tree_sha}?recursive=1", headers).json()
            existing_shas = {
                item["path"]: item["sha"]
                for item in tree.get("tree", [])
                if item.get("type") == "blob"
            }
        elif r_ref.status_code not in (404, 409):
            r_ref.raise_for_status()

        tree_items: list[dict[str, Any]] = []
        skipped = 0
        for remote_path, content in sorted(files.items()):
            rp = remote_path.lstrip("/")
            if len(content) > max_bytes:
                print(f"[bundle] skip {rp}: {len(content)} bytes > {max_bytes} (kept in Actions cache)")
                continue
            git_sha = hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()
            if existing_shas.get(rp) == git_sha:
                skipped += 1
                continue
            blob = http(
                "POST",
                f"{base}/git/blobs",
                headers,
                {"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
            ).json()
            tree_items.append({"path": rp, "mode": "100644", "type": "blob", "sha": blob["sha"]})

        if not tree_items:
            return {"committed": False, "reason": "no_changes", "unchanged": skipped}

        tree_body: dict[str, Any] = {"tree": tree_items}
        if base_tree_sha:
            tree_body["base_tree"] = base_tree_sha
        new_tree = http("POST", f"{base}/git/trees", headers, tree_body).json()
        commit_body: dict[str, Any] = {
            "message": message,
            "tree": new_tree["sha"],
            "parents": [parent_sha] if parent_sha else [],
        }
        new_commit = http("POST", f"{base}/git/commits", headers, commit_body).json()

        if parent_sha:
            upd = http(
                "PATCH",
                f"{base}/git/refs/{ref}",
                headers,
                {"sha": new_commit["sha"], "force": False},
            )
        else:
            upd = http(
                "POST",
                f"{base}/git/refs",
                headers,
                {"ref": f"refs/{ref}", "sha": new_commit["sha"]},
            )
        if upd.status_code == 422 and attempt < 4:
            time.sleep(1.5 * (attempt + 1))  # concurrent writer moved ref; rebase onto new head
            continue
        upd.raise_for_status()

        return {
            "committed": True,
            "commit_sha": new_commit["sha"],
            "files_updated": len(tree_items),
            "unchanged": skipped,
        }
    raise RuntimeError("Failed to update private ref after 5 retries")


def main(argv: list[str]) -> int:
    token = (os.environ.get("PRIVATE_REPO_TOKEN") or "").strip()
    repo = (os.environ.get("PRIVATE_REPO") or "").strip("/")
    if not token or not repo:
        print("PRIVATE_REPO_TOKEN / PRIVATE_REPO not set", file=sys.stderr)
        return 1
    branch = os.getenv("PRIVATE_BRANCH", "main")
    files: dict[str, bytes] = {}
    for spec in argv:
        if "=" not in spec:
            print(f"Bad spec {spec!r}, expected remote=local", file=sys.stderr)
            return 2
        remote, local = spec.split("=", 1)
        p = Path(local)
        if not p.exists():
            print(f"[bundle] missing local file {p}, skipping", file=sys.stderr)
            continue
        files[remote] = p.read_bytes()
    result = publish_bundle(files, repo, token, branch=branch, message=os.getenv("COMMIT_MESSAGE"))
    print("[bundle]", json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
