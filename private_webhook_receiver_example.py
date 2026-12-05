"""Minimal private webhook receiver for the pmcw watchlist.

Add this endpoint to your existing Railway bot, or use it as a reference.
The watchlist stays in memory and is never written to a public location.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict

from fastapi import FastAPI, Header, HTTPException, Request

app = FastAPI()
SECRET = os.environ["PMCW_WEBHOOK_SECRET"]
MIN_SCORE = float(os.getenv("MIN_WATCHLIST_SCORE", "70"))

_lock = threading.Lock()
_watchlist: Dict[str, Dict[str, Any]] = {}
_generated_at: str | None = None


@app.post("/pmcw/watchlist")
async def receive_watchlist(request: Request, authorization: str | None = Header(default=None)):
    global _generated_at

    if authorization != f"Bearer {SECRET}":
        raise HTTPException(status_code=401, detail="unauthorized")

    payload = await request.json()
    wallets = payload.get("wallets")
    if not isinstance(wallets, list):
        raise HTTPException(status_code=400, detail="wallets must be a list")

    fresh = {
        str(wallet["address"]).lower(): wallet
        for wallet in wallets
        if wallet.get("passed") and float(wallet.get("score", 0)) >= MIN_SCORE
    }

    # Keep the last good list if an empty payload is ever delivered.
    if not fresh:
        raise HTTPException(status_code=400, detail="empty watchlist")

    with _lock:
        _watchlist.clear()
        _watchlist.update(fresh)
        _generated_at = payload.get("generated_at")

    return {"ok": True, "wallets": len(fresh), "generated_at": _generated_at}


def wallet_allowed(address: str) -> bool:
    with _lock:
        return address.lower() in _watchlist


def wallet_config(address: str) -> Dict[str, Any] | None:
    with _lock:
        return _watchlist.get(address.lower())
