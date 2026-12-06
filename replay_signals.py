"""Screen first-BUY/source-SELL cycles for recent CLOSED source positions.

Assumptions: a $10 clip enters at the source's first eligible taker BUY and
exits at the source's first SELL for that token. No historical order book is
available, so maker fills and the bot's dead-bid stop are NOT simulated. This
is deliberately a screening proxy, not proof of live PnL.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
import statistics
import time
from pathlib import Path
from typing import Any

import requests

from replay_closed import API, WALLETS, category, fetch_positions, metrics

TRADES_API = "https://data-api.polymarket.com/v2/trades"
ELIGIBLE_MIN_PRICE = 0.03
ELIGIBLE_MAX_PRICE = 0.92
ELIGIBLE_MIN_USDC = 50.0


def fetch_condition_trades(address: str, condition: str) -> list[dict[str, Any]]:
    response = requests.get(
        TRADES_API,
        params={"user": address, "condition": condition, "limit": 500, "taker_only": "true"},
        headers={"User-Agent": "pmcw-signal-replay/1.0"},
        timeout=30,
    )
    response.raise_for_status()
    return response.json().get("data") or []


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    out = metrics(rows)
    holds = [row["hold_hours"] for row in rows if row["hold_hours"] is not None]
    if holds:
        out["median_hold_hours"] = round(statistics.median(holds), 2)
        out["max_hold_hours"] = round(max(holds), 2)
    return out


def replay_wallet(name: str, address: str, limit: int) -> dict[str, Any]:
    positions = fetch_positions(address, limit)
    by_condition: dict[str, dict[str, Any]] = {}
    for pos in positions:
        by_condition.setdefault(pos.get("condition_id"), {})[pos.get("token_id")] = pos
    conditions = list(by_condition)
    trades_by_condition: dict[str, list[dict[str, Any]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(fetch_condition_trades, address, cid): cid for cid in conditions}
        for future in concurrent.futures.as_completed(futures):
            cid = futures[future]
            try:
                trades_by_condition[cid] = future.result()
            except Exception as exc:
                trades_by_condition[cid] = []
                print(f"[warn] {name} {cid[:12]} {exc}", flush=True)

    cycles: list[dict[str, Any]] = []
    for cid, tokens in by_condition.items():
        trades = sorted(trades_by_condition.get(cid, []), key=lambda row: int(row.get("timestamp") or 0))
        open_trade: dict[str, Any] | None = None
        for trade in trades:
            tid = trade.get("token_id")
            side = trade.get("side")
            try:
                px = float(trade.get("price"))
                size = float(trade.get("size"))
            except (TypeError, ValueError):
                continue
            ts = int(trade.get("timestamp") or 0)
            if side == "BUY" and open_trade is None and ELIGIBLE_MIN_PRICE <= px <= ELIGIBLE_MAX_PRICE and px * size >= ELIGIBLE_MIN_USDC:
                open_trade = {"trade": trade, "entry_price": px, "entry_at": ts}
                continue
            if side == "SELL" and open_trade is not None and tid == open_trade["trade"].get("token_id") and px > 0:
                entry = open_trade
                pnl = 10.0 * (px / entry["entry_price"] - 1.0)
                pos = tokens.get(tid) or next(iter(tokens.values()))
                cycles.append({
                    "condition_id": cid,
                    "token_id": tid,
                    "title": entry["trade"].get("title"),
                    "slug": entry["trade"].get("slug"),
                    "category": category(entry["trade"]),
                    "entry_at": entry["entry_at"],
                    "exit_at": ts,
                    "entry_price": entry["entry_price"],
                    "exit_price": px,
                    "hold_hours": round((ts - entry["entry_at"]) / 3600, 2),
                    "exit_reason": "source_sell",
                    "clip_pnl_usd": round(pnl, 4),
                    "source_cost_usdc": 10.0,
                })
                open_trade = None
        if open_trade is not None:
            tid = open_trade["trade"].get("token_id")
            pos = tokens.get(tid) or next(iter(tokens.values()))
            try:
                settle = float(pos.get("current_price"))
            except (TypeError, ValueError):
                settle = None
            if settle in (0.0, 1.0):
                entry = open_trade
                pnl = 10.0 * (settle / entry["entry_price"] - 1.0)
                cycles.append({
                    "condition_id": cid,
                    "token_id": tid,
                    "title": entry["trade"].get("title"),
                    "slug": entry["trade"].get("slug"),
                    "category": category(entry["trade"]),
                    "entry_at": entry["entry_at"],
                    "exit_at": int(pos.get("last_event_at") or 0),
                    "entry_price": entry["entry_price"],
                    "exit_price": settle,
                    "hold_hours": round((int(pos.get("last_event_at") or entry["entry_at"]) - entry["entry_at"]) / 3600, 2),
                    "exit_reason": "settlement",
                    "clip_pnl_usd": round(pnl, 4),
                    "source_cost_usdc": 10.0,
                })
    return {
        "address": address,
        "positions_returned": len(positions),
        "conditions_scanned": len(conditions),
        "cycles": len(cycles),
        "all": summarize(cycles),
        "by_category": {
            key: summarize([row for row in cycles if row["category"] == key])
            for key in ("sports", "esports", "other")
        },
        "rows": cycles,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--output", default="/home/user/pmcw_signal_replay_2026-12-06.json")
    args = parser.parse_args()
    out = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": "first eligible taker BUY at source price, first source SELL/settlement; no historical maker-fill or dead-bid-stop simulation",
        "wallets": {},
    }
    for name, address in WALLETS.items():
        result = replay_wallet(name, address, args.limit)
        out["wallets"][name] = result
        print(name, json.dumps({k: v for k, v in result.items() if k != "rows"}, ensure_ascii=False), flush=True)
    Path(args.output).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"saved {args.output}")


if __name__ == "__main__":
    main()
