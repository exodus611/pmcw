#!/usr/bin/env python3
"""Load the private previous watchlist into an ephemeral Actions file."""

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
    branch = urllib.parse.quote(os.environ.get("PRIVATE_BRANCH") or "main", safe="")
    path = urllib.parse.quote((os.environ.get("PRIVATE_WATCHLIST_PATH") or "watchlist.json").lstrip("/"))
    if not token or not repo:
        print("Private repository credentials are not configured", file=sys.stderr)
        return 1
    url = f"https://api.github.com/repos/{repo}/contents/{path}?ref={branch}"
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "pmcw/2.0",
    })
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
        # Use raw media so large watchlists are not truncated by Contents API.
        raw_url = urllib.request.Request(payload["download_url"], headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.raw+json",
            "User-Agent": "pmcw/2.0",
        })
        with urllib.request.urlopen(raw_url, timeout=20) as response:
            raw = response.read()
        parsed = json.loads(raw)
        if not isinstance(parsed.get("wallets"), list):
            raise ValueError("previous watchlist has no wallets array")
        output = Path(sys.argv[1])
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(raw)
        return 0
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            print("No previous private watchlist yet")
            return 0
        print(f"Previous watchlist unavailable (HTTP {exc.code})", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Previous watchlist unavailable ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
