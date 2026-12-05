#!/usr/bin/env python3
"""Publish watchlist.json to a private GitHub repository.

Required environment variables:
  PRIVATE_REPO_TOKEN        fine-grained token with Contents: Read and Write
  PRIVATE_REPO              owner/repository, e.g. yourname/pmcw-private

Optional:
  PRIVATE_BRANCH             default: main
  PRIVATE_WATCHLIST_PATH     default: watchlist.json
"""

from __future__ import annotations

import base64
import datetime as dt
import os
import sys
import time
from pathlib import Path

import requests

API = "https://api.github.com"


def publish(watchlist_path: Path) -> None:
    token = os.environ.get("PRIVATE_REPO_TOKEN") or os.environ["GITHUB_TOKEN"]
    repo = os.environ["PRIVATE_REPO"].strip("/")
    branch = os.getenv("PRIVATE_BRANCH", "main")
    remote_path = os.getenv("PRIVATE_WATCHLIST_PATH", "watchlist.json").lstrip("/")

    if not watchlist_path.exists():
        raise FileNotFoundError(watchlist_path)

    content = base64.b64encode(watchlist_path.read_bytes()).decode("ascii")
    url = f"{API}/repos/{repo}/contents/{remote_path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    sha = None
    for attempt in range(3):
        existing = requests.get(url, headers=headers, params={"ref": branch}, timeout=20)
        if existing.status_code == 200:
            sha = existing.json().get("sha")
            break
        if existing.status_code == 404:
            sha = None
            break
        if existing.status_code in (429, 500, 502, 503, 504):
            time.sleep(2**attempt)
            continue
        existing.raise_for_status()

    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    payload = {
        "message": f"Update watchlist {timestamp}",
        "content": content,
        "branch": branch,
    }
    if sha:
        payload["sha"] = sha

    response = requests.put(url, headers=headers, json=payload, timeout=30)
    response.raise_for_status()
    result = response.json()
    print(
        f"Published {remote_path} to {repo}@{branch}: "
        f"{result.get('commit', {}).get('sha', '')[:12]}"
    )


if __name__ == "__main__":
    path = Path(sys.argv[1] if len(sys.argv) > 1 else ".scan-output/watchlist.json")
    publish(path)
