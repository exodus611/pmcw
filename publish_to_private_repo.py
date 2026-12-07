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

    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    result = None
    # Re-fetch SHA on every attempt so concurrent commits (dashboard / hourly ML)
    # producing HTTP 409/422 are retried cleanly instead of failing the workflow.
    for attempt in range(5):
        sha = None
        existing = requests.get(url, headers=headers, params={"ref": branch}, timeout=20)
        if existing.status_code == 200:
            sha = existing.json().get("sha")
        elif existing.status_code == 404:
            sha = None
        elif existing.status_code in (429, 500, 502, 503, 504):
            time.sleep(2**attempt)
            continue
        else:
            existing.raise_for_status()

        payload = {
            "message": f"Update {remote_path} {timestamp}",
            "content": content,
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha

        response = requests.put(url, headers=headers, json=payload, timeout=60)
        if response.status_code in (409, 422) and attempt < 4:
            time.sleep(1.5 * (attempt + 1))
            continue
        response.raise_for_status()
        result = response.json()
        break

    if result is None:
        raise RuntimeError(f"Failed to publish {remote_path} after retries")
    print(
        f"Published {remote_path} to {repo}@{branch}: "
        f"{result.get('commit', {}).get('sha', '')[:12]}"
    )


if __name__ == "__main__":
    path = Path(sys.argv[1] if len(sys.argv) > 1 else ".scan-output/watchlist.json")
    publish(path)
