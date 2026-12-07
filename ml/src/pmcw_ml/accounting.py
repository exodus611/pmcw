"""Bias-free wallet PnL accounting on Polymarket Data API v2.

Two production traps fixed here:
1. `status=CLOSED` only contains exited/redeemed positions. Losing settled
   tokens pay $0 on redeem, so wallets rarely redeem them: they stay in
   `REDEEMABLE` / `REDEEMABLE_LOST` with current_price=0. Ignoring them
   massively inflates win rate and profit factor.
2. `/v2/positions?status=CLOSED` defaults to `sort_by=REALIZED_PNL DESC`
   (biggest historical wins first). Always pass `sort_by=TIMESTAMP` and
   paginate with `next_cursor`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


@dataclass
class PositionStats:
    n_total: int = 0
    n_closed: int = 0
    n_unredeemed_lost: int = 0
    n_unredeemed_won: int = 0
    wins: int = 0
    losses: int = 0
    breakeven: int = 0
    gross_win: float = 0.0
    gross_loss: float = 0.0
    net_pnl: float = 0.0
    median_pnl: float = 0.0
    top1_win_share: float = 1.0
    duplicates_removed: int = 0
    latest_event_ts: int = 0
    sample_truncated: bool = False
    warnings: list[str] = field(default_factory=list)

    @property
    def win_rate(self) -> float:
        decided = self.wins + self.losses
        return self.wins / decided if decided else 0.0

    @property
    def profit_factor(self) -> float:
        if self.gross_loss > 0:
            return self.gross_win / self.gross_loss
        return float("inf") if self.gross_win > 0 else 0.0


def _row_effective_pnl(row: dict[str, Any]) -> float:
    """Total economic PnL of an exited or settled position.

    For settled-but-unredeemed rows `total_pnl` includes realized sells plus
    the mark at final settlement (current_price in {0, 1}); prefer it when
    present, otherwise fall back to realized_pnl + unrealized_pnl.
    """
    if row.get("total_pnl") is not None:
        return float(row["total_pnl"])
    return float(row.get("realized_pnl") or 0.0) + float(row.get("unrealized_pnl") or 0.0)


def _parse_ts(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    from datetime import datetime

    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def dedupe_positions(rows: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Deduplicate rows across CLOSED / REDEEMABLE / REDEEMABLE_LOST.

    REDEEMABLE and REDEEMABLE_LOST overlap on losing rows in practice; a row
    partially sold and later settled can also appear in both CLOSED and
    REDEEMABLE_LOST. Keep the settled row (total_pnl covers realized part).
    """
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    dupes = 0
    for row in rows:
        key = (str(row.get("condition_id") or ""), str(row.get("token_id") or ""))
        if key in by_key:
            dupes += 1
            prev = by_key[key]
            # Prefer non-CLOSED (settled remainder) because total_pnl already
            # embeds realized_pnl from earlier partial sells.
            if prev.get("_bucket") == "CLOSED" and row.get("_bucket") != "CLOSED":
                by_key[key] = row
        else:
            by_key[key] = row
    return list(by_key.values()), dupes


def summarize_positions(rows: Iterable[dict[str, Any]], truncated: bool = False) -> PositionStats:
    unique, dupes = dedupe_positions(rows)
    stats = PositionStats(duplicates_removed=dupes, sample_truncated=truncated)
    pnls: list[float] = []
    win_pnls: list[float] = []
    for row in unique:
        bucket = row.get("_bucket", "CLOSED")
        pnl = _row_effective_pnl(row)
        price = float(row.get("current_price") or 0.0)
        if bucket == "CLOSED":
            stats.n_closed += 1
        elif bucket == "REDEEMABLE_LOST" or (bucket == "REDEEMABLE" and price < 0.5):
            stats.n_unredeemed_lost += 1
        else:
            stats.n_unredeemed_won += 1
        pnls.append(pnl)
        stats.net_pnl += pnl
        if pnl > 1e-6:
            stats.wins += 1
            stats.gross_win += pnl
            win_pnls.append(pnl)
        elif pnl < -1e-6:
            stats.losses += 1
            stats.gross_loss += -pnl
        else:
            stats.breakeven += 1
        ts = _parse_ts(row.get("last_event_at") or row.get("end_date"))
        stats.latest_event_ts = max(stats.latest_event_ts, ts)

    stats.n_total = len(unique)
    if pnls:
        import numpy as np

        stats.median_pnl = float(np.median(pnls))
    if win_pnls:
        stats.top1_win_share = max(win_pnls) / sum(win_pnls) if sum(win_pnls) > 0 else 1.0
    if truncated:
        stats.warnings.append("pagination_cap_reached: stats cover most recent positions only")
    return stats


def fetch_true_position_stats(
    client: Any,
    user: str,
    max_rows_per_status: int = 1000,
    since_ts: int | None = None,
) -> PositionStats:
    """Fetch CLOSED + REDEEMABLE_LOST + REDEEMABLE with explicit TIMESTAMP sort.

    `client` must implement `paginate_positions(user, status, sort_by, limit_cap)`.
    """
    all_rows: list[dict[str, Any]] = []
    truncated = False
    for status in ("CLOSED", "REDEEMABLE_LOST", "REDEEMABLE"):
        sort_by = "CURRENT_VALUE" if status == "REDEEMABLE" else "TIMESTAMP"
        rows, hit_cap = client.paginate_positions(
            user=user,
            status=status,
            sort_by=sort_by,
            limit_cap=max_rows_per_status,
        )
        truncated = truncated or hit_cap
        for r in rows:
            ts = _parse_ts(r.get("last_event_at") or r.get("end_date"))
            if since_ts is not None and ts < since_ts:
                continue
            r["_bucket"] = status
            all_rows.append(r)
    return summarize_positions(all_rows, truncated=truncated)
