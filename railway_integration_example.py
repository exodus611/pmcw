"""Example integration for a Railway bot reading the private pmcw repository."""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Dict, Any

import requests

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
WATCHLIST_REPO = os.environ["WATCHLIST_REPO"]  # e.g. yourname/pmcw
WATCHLIST_REF = os.getenv("WATCHLIST_REF", "main")
MIN_SCORE = float(os.getenv("MIN_WATCHLIST_SCORE", "70"))
REFRESH_TTL_SECONDS = int(os.getenv("WATCHLIST_REFRESH_TTL", "21600"))  # 6 hours

_watchlist_cache: Dict[str, Dict[str, Any]] = {}
_last_refresh = 0.0


def refresh_watchlist(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """Load watchlist.json from the private GitHub repository.

    Keeps the last good in-memory list if GitHub is unavailable or returns
    an empty/bad payload.
    """
    global _watchlist_cache, _last_refresh

    now = time.time()
    if not force and _watchlist_cache and now - _last_refresh < REFRESH_TTL_SECONDS:
        return _watchlist_cache

    url = f"https://api.github.com/repos/{WATCHLIST_REPO}/contents/watchlist.json"
    response = requests.get(
        url,
        headers={
            "Authorization": f"Bearer {GITHUB_TOKEN}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        params={"ref": WATCHLIST_REF, "_": int(now)},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    raw = base64.b64decode(payload["content"]).decode("utf-8")
    data = json.loads(raw)

    fresh = {
        wallet["address"].lower(): wallet
        for wallet in data.get("wallets", [])
        if wallet.get("passed") and float(wallet.get("score", 0)) >= MIN_SCORE
    }

    if fresh:
        _watchlist_cache = fresh
        _last_refresh = now

    return _watchlist_cache


def wallet_allowed(address: str) -> bool:
    return address.lower() in refresh_watchlist()


def wallet_config(address: str) -> Dict[str, Any] | None:
    return refresh_watchlist().get(address.lower())
