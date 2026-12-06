"""Replay recent CLOSED source positions at a fixed $10 entry size.

This is a trade-level screening proxy, not a historical order-book replay. It
scales each source position's realized PnL to a $10 initial clip. It cannot
prove that the maker order would have filled at the same time or price.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import re
import statistics
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API = "https://data-api.polymarket.com/v2/positions"
WALLETS = {
    "primm": "0xd38b71f3e8ed1af71983e5c309eac3dfa9b35029",
    "lightotunnel35": "0xeecca68c6ba447d104fe8945aa143344dd858392",
    "fg383dgjdflk2": "0x13d95965cda650390fce572d53da417368b49d81",
    "Parkan312": "0xe8ca3f758c93f44f3ec210542ab78afb7c0bcccb",
    "dashattacker": "0x8191c793fd7edbadf0fae651f55c1da3b638da72",
}

SPORTS = re.compile(
    r"^(nfl|nba|nhl|mlb|cfb|ncaaf|ncaab|ufc|boxing|tennis|atp|wta|epl|"
    r"laliga|seriea|bundesliga|ligue1|ucl|mls|nascar|f1|cricket|rugby)-"
)
ESPORTS = re.compile(
    r"(esports|counter-strike|cs2|c s 2|dota|league-of-legends|lol-|valorant|"
    r"mouz|spirit|vitality|navi|faze|g2-|team-liquid|aurora|xtreme-gaming|"
    r"team-spirit|the-spirit|liquid-|m80|pain-gaming|furia|ninjas-in-pyjamas)"
)


def category(row: dict[str, Any]) -> str:
    text = f"{row.get('slug') or ''} {row.get('title') or ''}".lower()
    if ESPORTS.search(text):
        return "esports"
    if SPORTS.search((row.get("slug") or "").lower()):
        return "sports"
    return "other"


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pnls = [row["clip_pnl_usd"] for row in rows if math.isfinite(row["clip_pnl_usd"])]
    if not pnls:
        return {"n": 0}
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x < 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    roi = [row["clip_pnl_usd"] / row["source_cost_usdc"] * 100.0 for row in rows]
    return {
        "n": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(100 * len(wins) / len(pnls), 2),
        "sum_pnl_usd": round(sum(pnls), 2),
        "avg_pnl_usd": round(statistics.mean(pnls), 2),
        "median_pnl_usd": round(statistics.median(pnls), 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else (99.0 if gross_win else 0.0),
        "avg_roi_pct": round(statistics.mean(roi), 2),
        "median_roi_pct": round(statistics.median(roi), 2),
        "worst_pnl_usd": round(min(pnls), 2),
        "best_pnl_usd": round(max(pnls), 2),
    }


def fetch_positions(address: str, limit: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cursor = None
    while len(rows) < limit:
        params = {
            "user": address,
            "status": "CLOSED",
            "limit": min(500, limit - len(rows)),
            "sort_by": "TIMESTAMP",
            "sort_direction": "DESC",
        }
        if cursor:
            params["cursor"] = cursor
        url = f"{API}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, headers={"User-Agent": "pmcw-trade-replay/1.0"})
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
        rows.extend(payload.get("data") or [])
        cursor = (payload.get("pagination") or {}).get("next_cursor")
        if not cursor:
            break
    return rows[:limit]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--output", default="/home/user/pmcw_trade_replay_2026-12-06.json")
    args = parser.parse_args()
    out: dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": "realized source position PnL scaled to a fixed $10 initial clip; not an order-book replay",
        "wallets": {},
    }
    for name, address in WALLETS.items():
        positions = fetch_positions(address, args.limit)
        rows = []
        for pos in positions:
            try:
                avg = float(pos.get("avg_price"))
                size = float(pos.get("total_size"))
                pnl = float(pos.get("realized_pnl"))
            except (TypeError, ValueError):
                continue
            cost = avg * size
            if not (avg > 0 and size > 0 and cost > 0 and math.isfinite(pnl)):
                continue
            first = int(pos.get("first_entry_at") or 0)
            last = int(pos.get("last_event_at") or 0)
            rows.append({
                "condition_id": pos.get("condition_id"),
                "token_id": pos.get("token_id"),
                "title": pos.get("title"),
                "slug": pos.get("slug"),
                "category": category(pos),
                "end_date": pos.get("end_date"),
                "first_entry_at": first,
                "last_event_at": last,
                "hold_hours": round((last - first) / 3600, 2) if first and last >= first else None,
                "source_cost_usdc": round(cost, 2),
                "source_avg_price": avg,
                "source_size": size,
                "source_realized_pnl_usd": round(pnl, 2),
                "clip_pnl_usd": round(10.0 * pnl / cost, 4),
            })
        wallet = {
            "address": address,
            "positions_returned": len(positions),
            "usable_positions": len(rows),
            "all": metrics(rows),
            "by_category": {
                key: metrics([row for row in rows if row["category"] == key])
                for key in ("sports", "esports", "other")
            },
            "rows": rows,
        }
        out["wallets"][name] = wallet
        print(name, json.dumps({k: v for k, v in wallet.items() if k != "rows"}, ensure_ascii=False), flush=True)
    Path(args.output).write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"saved {args.output}")


if __name__ == "__main__":
    main()
