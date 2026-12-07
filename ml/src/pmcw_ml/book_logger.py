"""Live CLOB order-book snapshot logger + execution safety rails.

Polymarket has no historical order-book endpoint, so we persist snapshots from
today onward. Book features are used as hard execution rails immediately and
only enter the trained feature set once enough matured live samples exist.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pandas as pd

from .config import PipelineConfig
from .polymarket_api import PolymarketClient, summarize_book


def check_execution_rails(
    book_stats: dict[str, Any],
    src_price: float,
    src_fill_usd: float,
    cfg: PipelineConfig,
    side: str = "BUY",
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    spread = book_stats.get("spread_c")
    best_ask = book_stats.get("best_ask")
    best_bid = book_stats.get("best_bid")
    depth = book_stats.get("ask_depth_band_usd") if side == "BUY" else book_stats.get("bid_depth_band_usd")
    if spread is None or best_ask is None or best_bid is None:
        return False, ["empty_or_crossed_book"]
    if spread < 0:
        reasons.append("crossed_book")
    if spread > cfg.max_spread_cents:
        reasons.append(f"spread_{spread:.2f}c>{cfg.max_spread_cents:.1f}c")
    if depth is None or depth < cfg.min_depth_2c_usd:
        reasons.append(f"depth_2c_${(depth or 0):.0f}<${cfg.min_depth_2c_usd:.0f}")
    if depth and depth > 0 and src_fill_usd / depth > cfg.max_source_to_depth_ratio:
        reasons.append(
            f"source_sweep_ratio_{src_fill_usd / depth:.1f}x>{cfg.max_source_to_depth_ratio:.0f}x"
        )
    ref_now = best_ask if side == "BUY" else best_bid
    drift_c = (ref_now - src_price) * 100.0 if side == "BUY" else (src_price - ref_now) * 100.0
    if drift_c > 2.0 + 1e-9:
        reasons.append(f"price_chased_{drift_c:.2f}c>2.00c")
    if side == "BUY" and best_ask >= cfg.max_copy_price:
        reasons.append(f"ask_{best_ask:.3f}>={cfg.max_copy_price:.2f}")
    return (len(reasons) == 0), reasons


def log_book_snapshots(
    client: PolymarketClient,
    signals: list[dict[str, Any]],
    cfg: PipelineConfig,
    out_path: str | Path,
    now_ts: int | None = None,
) -> pd.DataFrame:
    """Append live book snapshots for candidate signals to a Parquet ledger.

    Each item in `signals` needs `token_id`; optional: `wallet`, `signal_ts`,
    `src_price`, `src_fill_usd`, `event_id`, `category`.
    """
    now_ts = int(now_ts or time.time())
    token_ids = [str(s["token_id"]) for s in signals if s.get("token_id")]
    books = client.get_books(token_ids)
    rows: list[dict[str, Any]] = []
    for s in signals:
        tid = str(s.get("token_id") or "")
        book = books.get(tid)
        if not book:
            continue
        bs = summarize_book(book, band_cents=2.0)
        src_price = float(s.get("src_price") or (bs.get("mid") or 0.5))
        src_usd = float(s.get("src_fill_usd") or 0.0)
        passed, reasons = check_execution_rails(bs, src_price, src_usd, cfg)
        rows.append(
            {
                "logged_at": now_ts,
                "book_ts": int(book.get("timestamp") or 0) // (1000 if int(book.get("timestamp") or 0) > 10**12 else 1),
                "wallet": s.get("wallet"),
                "token_id": tid,
                "condition_id": s.get("condition_id"),
                "event_id": s.get("event_id"),
                "category": s.get("category"),
                "signal_ts": s.get("signal_ts"),
                "src_price": src_price,
                "src_fill_usd": src_usd,
                "tick_size": float(book.get("tick_size") or 0.01),
                "last_trade_price": float(book.get("last_trade_price") or 0.0),
                **bs,
                "rail_pass": passed,
                "rail_reasons": ",".join(reasons),
            }
        )
    new_df = pd.DataFrame(rows)
    if new_df.empty:
        return new_df
    # Canonicalize dtypes up-front so multi-week parquet appends never hit ArrowInvalid.
    for col in ("wallet", "token_id", "condition_id", "event_id", "category", "rail_reasons"):
        if col in new_df.columns:
            new_df[col] = new_df[col].map(lambda v: str(v) if v is not None and str(v) != "" else None)
    for col in new_df.columns:
        if col not in ("wallet", "token_id", "condition_id", "event_id", "category", "rail_reasons", "rail_pass"):
            new_df[col] = pd.to_numeric(new_df[col], errors="coerce").astype("float64")
    new_df["rail_pass"] = new_df["rail_pass"].astype(bool)

    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            prev = pd.read_parquet(path)
            for col in ("wallet", "token_id", "condition_id", "event_id", "category", "rail_reasons"):
                if col in prev.columns:
                    prev[col] = prev[col].map(lambda v: str(v) if v is not None and str(v) != "" else None)
            all_cols = list(dict.fromkeys(list(prev.columns) + list(new_df.columns)))
            prev = prev.reindex(columns=all_cols)
            new_aligned = new_df.reindex(columns=all_cols)
            combined = pd.concat([prev, new_aligned], ignore_index=True)
            combined = combined.drop_duplicates(subset=["wallet", "token_id", "logged_at"], keep="last")
        except Exception:
            combined = new_df
        # Bound ledger growth on free runners: keep most recent 250k snapshots.
        if len(combined) > 250_000:
            combined = combined.iloc[-250_000:].reset_index(drop=True)
    else:
        combined = new_df
    combined.to_parquet(path, index=False)
    return new_df
