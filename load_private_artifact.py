#!/usr/bin/env python3
"""Download an arbitrary file from pmcw-private into an ephemeral path (exit 0 if absent).

Usage: PRIVATE_REPO_TOKEN=... PRIVATE_REPO=... PRIVATE_REMOTE_PATH=ml/rotation.json \
       python load_private_artifact.py .ml-input/rotation.json
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        return 2
    token = (os.environ.get("PRIVATE_REPO_TOKEN") or "").strip()
    repo = (os.environ.get("PRIVATE_REPO") or "").strip("/")
    if not token or not repo:
        print("Private credentials not set; starting with empty artifact", file=sys.stderr)
        return 0
    branch = urllib.parse.quote(os.environ.get("PRIVATE_BRANCH") or "main", safe="")
    remote = urllib.parse.quote(
        (os.environ.get("PRIVATE_REMOTE_PATH") or os.environ.get("PRIVATE_WATCHLIST_PATH") or "watchlist.json").lstrip("/"),
        safe="/",
    )
    url = f"https://api.github.com/repos/{repo}/contents/{remote}?ref={branch}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pmcw/2.1",
    }
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        raw_url = payload.get("download_url")
        if raw_url:
            req = urllib.request.Request(
                raw_url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github.raw+json", "User-Agent": "pmcw/2.1"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
        else:
            raw = base64.b64decode(payload.get("content") or "")
        out = Path(sys.argv[1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        print(f"Loaded {remote} ({len(raw)} bytes) -> {out}")
        return 0
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            print(f"No {remote} yet (first run)")
            return 0
        print(f"Could not load {remote}: HTTP {exc.code}", file=sys.stderr)
        return 0  # non-fatal: cache copy may still exist
    except Exception as exc:
        print(f"Could not load {remote}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
