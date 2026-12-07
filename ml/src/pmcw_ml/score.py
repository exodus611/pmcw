"""Shadow-mode scoring of scanner candidates + wallet audit utilities.

Contract with the existing bot (language-agnostic):
  input  candidates.json: [{"address": "0x...", "name": "primm"}, ...]
  output ml_scores.json : per-wallet honest stats + per-open-position ML EV,
                          book rails, top contributing factors, and retire flags.
Never mutates the bot's allowlist unless explicitly wired in `enforce` mode.
"""

from __future__ import annotations

import math
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import pandas as pd

from . import FEATURE_SCHEMA_VERSION
from .accounting import fetch_true_position_stats
from .bayesian import BetaPrior, should_retire_wallet
from .book_logger import check_execution_rails, log_book_snapshots
from .config import PipelineConfig
from .features import (
    CATEGORIES,
    FEATURE_COLUMNS,
    MarketInfo,
    attach_point_in_time_wallet_features,
    build_market_info,
    reconstruct_episodes,
)
from .polymarket_api import PolymarketClient, summarize_book
from .train import CopyEVModel


def load_model(data_dir: str | Path, mode: str = "shadow") -> tuple[CopyEVModel | None, str]:
    base = Path(data_dir)
    champ = base / "champion" / "model.joblib"
    chall = base / "challenger" / "model.joblib"
    def _compatible(model: Any) -> bool:
        return getattr(model, "feature_schema_version", 1) == FEATURE_SCHEMA_VERSION

    if champ.exists():
        model = joblib.load(champ)
        if _compatible(model):
            return model, "champion"
    if mode == "shadow" and chall.exists():
        model = joblib.load(chall)
        if _compatible(model):
            return model, "challenger_shadow_unpromoted"
    return None, "none"


def audit_wallet(
    client: PolymarketClient,
    cfg: PipelineConfig,
    address: str,
    name: str = "",
    max_rows: int = 500,
    since_days: int = 30,
) -> dict[str, Any]:
    since_ts = int(time.time()) - since_days * 86400
    stats = fetch_true_position_stats(client, address, max_rows_per_status=max_rows, since_ts=since_ts)
    pf = stats.profit_factor
    return {
        "address": address.lower(),
        "name": name,
        "window_days": since_days,
        "n_total": stats.n_total,
        "n_closed_exited": stats.n_closed,
        "n_unredeemed_lost": stats.n_unredeemed_lost,
        "n_unredeemed_won": stats.n_unredeemed_won,
        "wins": stats.wins,
        "losses": stats.losses,
        "true_win_rate": round(stats.win_rate, 4),
        "true_profit_factor": round(min(pf, 999.0), 3),
        "net_pnl_usd": round(stats.net_pnl, 2),
        "gross_win_usd": round(stats.gross_win, 2),
        "gross_loss_usd": round(stats.gross_loss, 2),
        "top1_win_share": round(stats.top1_win_share, 4),
        "sample_truncated": stats.sample_truncated,
        "warnings": stats.warnings,
    }


def score_candidates(
    client: PolymarketClient,
    cfg: PipelineConfig,
    candidates: list[dict[str, Any]],
    mode: str = "shadow",
    paper_copies: list[dict[str, Any]] | None = None,
    log_books_path: str | Path | None = None,
    now_ts: int | None = None,
) -> dict[str, Any]:
    now_ts = int(now_ts or time.time())
    model, model_source = load_model(cfg.data_dir, mode=mode)
    prior = BetaPrior(base_rate=cfg.bayes_base_wr, strength=cfg.bayes_kappa)
    fetch_since = now_ts - (cfg.lookback_days + cfg.warmup_days) * 86400

    copies_by_wallet: dict[str, list[float]] = defaultdict(list)
    for c in paper_copies or []:
        addr = str(c.get("wallet") or c.get("address") or "").lower()
        if c.get("closed", True) and addr and c.get("ret_pct") is not None:
            copies_by_wallet[addr].append(float(c["ret_pct"]))

    output_wallets: list[dict[str, Any]] = []
    book_signal_buffer: list[dict[str, Any]] = []

    for cand in candidates:
        addr = str(cand.get("address") or cand.get("wallet") or "").lower()
        if not addr.startswith("0x"):
            continue
        name = str(cand.get("name") or addr[:10])
        try:
            accounting = audit_wallet(client, cfg, addr, name=name, max_rows=300, since_days=30)
            trades = client.get_user_trades(addr, max_rows=cfg.max_trades_per_wallet, since_ts=fetch_since)
            raw_open_preview = client.paginate_positions(addr, "OPEN", limit_cap=1000)[0]
            open_tids = {
                str(p.get("token_id") or "")
                for p in raw_open_preview
                if p.get("redeemable") is not True and float(p.get("current_size") or 0.0) > 0
            }
            token_ids = list({str(t["token_id"]) for t in trades if t.get("token_id")} | (open_tids - {""}))
            tokens = client.get_tokens(token_ids)
            resolutions = client.get_resolutions([tk.get("condition_id") for tk in tokens.values()])
            events = client.get_events([tk.get("event_id") for tk in tokens.values() if tk.get("event_id") is not None])
            markets: dict[str, MarketInfo] = {}
            for tid, tk in tokens.items():
                cid = str(tk.get("condition_id") or "").lower()
                ev_id = str(tk.get("event_id")) if tk.get("event_id") is not None else None
                markets[tid] = build_market_info(tk, resolutions.get(cid), events.get(ev_id))

            history_complete = bool(trades) and len(trades) < cfg.max_trades_per_wallet and (
                min(int(t["timestamp"]) for t in trades) > fetch_since + 86400
            )
            closed_eps, recon_meta = reconstruct_episodes(addr, trades, markets, history_complete)

            # Build live signals from TRUE unexpired OPEN positions (excludes expired / redeemable).
            open_eps = _reconstruct_open_episodes(
                client, addr, trades, markets, now_ts=now_ts, raw_open=raw_open_preview
            )
            live_rows: list[dict[str, Any]] = []
            for ep in open_eps:
                info = markets.get(ep.token_id)
                if info is None:
                    continue
                last_sig = ep.entry_signals[-1]
                last_buy_ts = int(last_sig["ts"])
                if info.event_end_ts is not None:
                    end_ref = info.event_end_ts
                elif getattr(ep, "end_date_ts", None):
                    end_ref = int(ep.end_date_ts)
                else:
                    end_ref = now_ts + 7 * 86400
                px_hist = client.get_price_history(
                    ep.token_id, max(0, now_ts - 7200), now_ts, bucket_seconds=300
                )
                mkt_now = float(px_hist[-1]["price"]) if px_hist else float(last_sig["src_price"])
                p15 = next(
                    (float(p["price"]) for p in reversed(px_hist) if int(p["timestamp"]) <= now_ts - 900),
                    None,
                )
                p60 = next(
                    (float(p["price"]) for p in reversed(px_hist) if int(p["timestamp"]) <= now_ts - 3600),
                    None,
                )
                row: dict[str, Any] = {
                    "signal_id": f"{addr[:10]}:{ep.token_id[-8:]}:{now_ts}",
                    "wallet": addr,
                    "wallet_name": name,
                    "token_id": ep.token_id,
                    "condition_id": ep.condition_id,
                    "event_id": ep.event_id or "",
                    "title": info.title,
                    "outcome": info.outcome,
                    "category": info.category,
                    "signal_ts": last_buy_ts,
                    "decision_ts": now_ts,
                    "resolved_at": info.resolved_at or 0,
                    "outcome_known_ts": 0,
                    "src_price": float(last_sig["src_price"]),
                    "src_fill_usd_raw": float(last_sig["src_fill_usd"]),
                    "mkt_price_t": mkt_now,
                    "drift_delay_c": (mkt_now - float(last_sig["src_price"])) * 100.0,
                    "mom_15m_c": (mkt_now - p15) * 100.0 if p15 is not None else 0.0,
                    "mom_60m_c": (mkt_now - p60) * 100.0 if p60 is not None else 0.0,
                    "price_updates_1h": float(sum(1 for p in px_hist if int(p["timestamp"]) >= now_ts - 3600)),
                    "time_to_end_h_log": float(math.log1p(max(0.0, (end_ref - now_ts) / 3600.0))),
                    "is_in_play": int(info.event_start_ts is not None and now_ts >= info.event_start_ts),
                    "src_fill_usd_log": float(math.log1p(float(last_sig["src_fill_usd"]))),
                    "is_add": int(last_sig["is_add"]),
                    "adds_so_far": int(ep.adds),
                    "open_positions_n": len(open_eps),
                    "same_event_open_legs": sum(
                        1 for e in open_eps if e is not ep and e.event_id and e.event_id == ep.event_id
                    ),
                    "hour_utc": datetime.fromtimestamp(now_ts, tz=timezone.utc).hour,
                    "y_copy_px": min(cfg.max_copy_price, mkt_now + cfg.primary_slippage_cents / 100.0),
                    "holding_min": (now_ts - ep.start_ts) / 60.0,
                }
                for cat in CATEGORIES:
                    row[f"cat_{cat}"] = int(info.category == cat)
                live_rows.append(row)

            attach_point_in_time_wallet_features(
                wallet=addr,
                closed_episodes=closed_eps,
                signal_rows=live_rows,
                first_trade_ts=recon_meta["first_trade_ts"],
                history_complete=recon_meta["history_complete"],
                prior=prior,
            )

            books = client.get_books([r["token_id"] for r in live_rows]) if live_rows else {}
            if live_rows and model is not None:
                live_df = pd.DataFrame(live_rows)
                for col in FEATURE_COLUMNS:
                    if col not in live_df.columns:
                        live_df[col] = 0.0
                preds = model.predict(live_df)
                live_df = pd.concat([live_df, preds], axis=1)
            else:
                live_df = pd.DataFrame(live_rows)
                if not live_df.empty:
                    live_df["ml_ev"] = float("nan")
                    live_df["p_win"] = float("nan")
                    live_df["ml_score"] = float("nan")

            retire, retire_reason, p_pos_ev = should_retire_wallet(copies_by_wallet.get(addr, []))
            wallet_signals: list[dict[str, Any]] = []
            wallet_evs: list[float] = []
            for idx, r in live_df.iterrows():
                bs = summarize_book(books[r["token_id"]], band_cents=2.0) if r["token_id"] in books else {
                    "spread_c": None, "best_ask": None, "best_bid": None, "ask_depth_band_usd": None
                }
                rail_ok, reasons = check_execution_rails(
                    bs, float(r["src_price"]), float(r["src_fill_usd_raw"]), cfg
                )
                rt_min = math.expm1(float(r["w_roundtrip_med_min_log"]))
                if not cfg.copy_source_sells and r["w_n_closed"] >= 5 and rt_min < cfg.min_roundtrip_minutes_for_buy_only:
                    rail_ok = False
                    reasons.append(f"scalper_roundtrip_{rt_min:.1f}m<{cfg.min_roundtrip_minutes_for_buy_only:.0f}m")
                if int(r["same_event_open_legs"]) >= cfg.max_legs_per_event:
                    rail_ok = False
                    reasons.append("already_holds_same_event_leg")
                hours_to_end = float(math.expm1(float(r["time_to_end_h_log"])))
                if hours_to_end > cfg.max_signal_horizon_hours:
                    rail_ok = False
                    reasons.append(
                        f"horizon_{hours_to_end:.0f}h>max_{cfg.max_signal_horizon_hours:.0f}h"
                    )
                elif hours_to_end < cfg.time_stop_hours_before_end:
                    rail_ok = False
                    reasons.append("inside_time_stop_window")
                if retire:
                    rail_ok = False
                    reasons.append(f"paper_feedback_retire:{retire_reason}")

                ev = float(r["ml_ev"]) if pd.notna(r["ml_ev"]) else None
                if ev is not None:
                    wallet_evs.append(ev)
                would_copy = bool(rail_ok and ev is not None and ev >= cfg.min_ev_per_trade)
                top_factors = model.explain_row(r) if (model is not None) else []
                book_signal_buffer.append(
                    {
                        "wallet": addr,
                        "token_id": r["token_id"],
                        "condition_id": r["condition_id"],
                        "event_id": r["event_id"],
                        "category": r["category"],
                        "signal_ts": int(r["signal_ts"]),
                        "src_price": float(r["src_price"]),
                        "src_fill_usd": float(r["src_fill_usd_raw"]),
                    }
                )
                wallet_signals.append(
                    {
                        "token_id": r["token_id"],
                        "title": r["title"],
                        "outcome": r["outcome"],
                        "category": r["category"],
                        "event_id": r["event_id"],
                        "holding_min": round(float(r["holding_min"]), 1),
                        "open_positions_n": int(r["open_positions_n"]),
                        "hours_to_end": round(float(math.expm1(r["time_to_end_h_log"])), 2),
                        "source_entry_price": round(float(r["src_price"]), 4),
                        "ml_ev": round(ev, 5) if ev is not None else None,
                        "p_win": round(float(r["p_win"]), 4) if pd.notna(r["p_win"]) else None,
                        "rail_pass": rail_ok,
                        "rail_reasons": reasons,
                        "book": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in bs.items()},
                        "top_factors": top_factors,
                        "shadow_action": "would_copy" if would_copy else "skip",
                    }
                )

            output_wallets.append(
                {
                    "address": addr,
                    "name": name,
                    "true_accounting_30d": accounting,
                    "paper_copy_feedback": {
                        "n_closed_copies": len(copies_by_wallet.get(addr, [])),
                        "posterior_p_positive_ev": round(p_pos_ev, 4),
                        "retire": retire,
                        "reason": retire_reason,
                    },
                    "wallet_ml_ev_max": round(max(wallet_evs), 5) if wallet_evs else None,
                    "wallet_ml_score": (
                        round(100.0 / (1.0 + math.exp(-8.0 * max(wallet_evs))), 2) if wallet_evs else None
                    ),
                    "open_signals": wallet_signals,
                }
            )
        except Exception as exc:
            output_wallets.append({"address": addr, "name": name, "error": str(exc)})

    logged_n = 0
    if log_books_path and book_signal_buffer:
        logged_n = len(log_book_snapshots(client, book_signal_buffer, cfg, log_books_path, now_ts=now_ts))

    return {
        "generated_at": now_ts,
        "generated_at_iso": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(),
        "mode": mode,
        "model_source": model_source,
        "book_snapshots_logged": logged_n,
        "wallets": output_wallets,
    }


def _parse_iso_ts(value: Any) -> int | None:
    if not value:
        return None
    s = str(value).strip()
    try:
        # Date-only 'YYYY-MM-DD' on daily sports markets means that match day,
        # NOT midnight 00:00 UTC (which would expire same-day evening games).
        if len(s) == 10 and s[4] == "-" and s[7] == "-":
            dt_d = datetime.fromisoformat(s).replace(tzinfo=timezone.utc)
            return int(dt_d.timestamp()) + 86400 - 1
        dt_v = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt_v.tzinfo is None:
            dt_v = dt_v.replace(tzinfo=timezone.utc)
        return int(dt_v.timestamp())
    except (TypeError, ValueError):
        return None


def _reconstruct_open_episodes(
    client: Any,
    wallet: str,
    trades: list[dict[str, Any]],
    markets: dict[str, MarketInfo],
    now_ts: int | None = None,
    raw_open: list[dict[str, Any]] | None = None,
) -> list[Any]:
    """Return episodes for genuinely LIVE positions from Data API `/v2/positions?status=OPEN`.

    Excludes `redeemable=True` (settled winners awaiting redeem) and markets whose
    `end_date` / `event_end_ts` has already passed (finished matches awaiting UMA).
    Uses on-chain position balances instead of reconstructing from a truncated trade
    window (which created phantom open positions when a wallet exceeded max_trades).
    """
    from .features import EPS_SHARES, Episode

    now_ts = int(now_ts or time.time())
    if raw_open is None:
        raw_open = client.paginate_positions(wallet, "OPEN", limit_cap=1000)[0] if client is not None else []
    live_rows: list[dict[str, Any]] = []
    for p in raw_open:
        if p.get("redeemable") is True:
            continue
        size = float(p.get("current_size") or p.get("size") or 0.0)
        if size <= EPS_SHARES:
            continue
        tid = str(p.get("token_id") or p.get("asset") or "")
        end_ts = _parse_iso_ts(p.get("end_date") or p.get("endDate"))
        info = markets.get(tid)
        if end_ts is not None and end_ts <= now_ts:
            continue
        if info is not None:
            if info.resolved_at is not None or info.final_price is not None:
                continue
            if info.event_end_ts is not None and info.event_end_ts <= now_ts:
                continue
        p["_live_end_ts"] = end_ts
        p["_tid"] = tid
        live_rows.append(p)

    live_tokens = {p["_tid"] for p in live_rows}
    by_token_buys: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in trades:
        tid = str(t.get("token_id") or "")
        if tid in live_tokens and str(t.get("side") or "").upper() == "BUY":
            by_token_buys[tid].append(t)

    episodes: list[Any] = []
    for p in live_rows:
        tid = p["_tid"]
        info = markets.get(tid)
        buys = sorted(by_token_buys.get(tid, []), key=lambda t: int(t.get("timestamp") or 0))
        avg_px = float(p.get("avg_price") or p.get("avgPrice") or 0.0)
        cur_px = float(p.get("current_price") or p.get("curPrice") or avg_px or 0.5)
        last_ev = int(_parse_iso_ts(p.get("last_event_at")) or float(p.get("last_event_at") or 0) or now_ts)
        size = float(p.get("current_size") or p.get("size") or 0.0)
        first_price = float(buys[0].get("price") or 0.0) if buys else (avg_px or cur_px)
        first_usd = (
            float(buys[0].get("size") or 0.0) * float(buys[0].get("price") or 0.0)
            if buys
            else size * first_price
        )
        ep = Episode(
            wallet=wallet,
            token_id=tid,
            condition_id=str(p.get("condition_id") or (info.condition_id if info else "")),
            event_id=str(p.get("event_id")) if p.get("event_id") is not None else (info.event_id if info else None),
            category=info.category if info else "other",
            start_ts=int(buys[0]["timestamp"]) if buys else last_ev,
            first_price=first_price,
            first_fill_usd=first_usd,
            is_in_play=bool(info.event_start_ts and now_ts >= info.event_start_ts) if info else False,
        )
        ep.buy_shares = size
        ep.buy_usdc = size * first_price
        ep.adds = max(0, len(buys) - 1)
        ep.end_date_ts = p["_live_end_ts"]  # type: ignore[attr-defined]
        if buys:
            for i, b in enumerate(buys):
                ep.entry_signals.append(
                    {
                        "ts": int(b["timestamp"]),
                        "src_price": float(b.get("price") or 0.0),
                        "src_fill_usd": float(b.get("size") or 0.0) * float(b.get("price") or 0.0),
                        "is_add": int(i > 0),
                        "adds_so_far": i,
                    }
                )
        else:
            ep.entry_signals.append(
                {
                    "ts": last_ev,
                    "src_price": first_price,
                    "src_fill_usd": first_usd,
                    "is_add": 0,
                    "adds_so_far": 0,
                }
            )
        episodes.append(ep)
    return episodes


def _legacy_reconstruct_open_episodes(
    wallet: str, trades: list[dict[str, Any]], markets: dict[str, MarketInfo], now_ts: int | None = None
) -> list[Any]:
    """Offline fallback when no API client is supplied (used in unit tests)."""
    from .features import EPS_SHARES, Episode

    now_ts = int(now_ts or time.time())
    ordered = sorted(reversed(trades), key=lambda t: int(t.get("timestamp") or 0))

    open_by_token: dict[str, Episode] = {}
    for t in ordered:
        tok = str(t.get("token_id") or "")
        info = markets.get(tok)
        if info is None or (info.final_price is not None and info.resolved_at is not None):
            continue
        if info.event_end_ts is not None and info.event_end_ts <= now_ts:
            continue
        ts = int(t.get("timestamp") or 0)
        side = str(t.get("side") or "").upper()
        size = float(t.get("size") or 0.0)
        price = float(t.get("price") or 0.0)
        if size <= 0 or price <= 0:
            continue
        if side == "BUY":
            ep = open_by_token.get(tok)
            if ep is None or ep.remaining_shares <= EPS_SHARES:
                open_positions = sum(1 for e in open_by_token.values() if e.remaining_shares > EPS_SHARES)
                same_event = sum(
                    1 for e in open_by_token.values()
                    if info.event_id and e.event_id == info.event_id and e.remaining_shares > EPS_SHARES
                )
                ep = Episode(
                    wallet=wallet, token_id=tok, condition_id=info.condition_id,
                    event_id=info.event_id, category=info.category, start_ts=ts,
                    first_price=price, first_fill_usd=size * price,
                    is_in_play=bool(info.event_start_ts and ts >= info.event_start_ts),
                    open_positions_at_entry=open_positions, same_event_open_legs=same_event,
                )
                open_by_token[tok] = ep
            else:
                ep.adds += 1
                if price < ep.first_price - 0.005:
                    ep.avgdown_adds += 1
            ep.buy_shares += size
            ep.buy_usdc += size * price
            ep.entry_signals.append(
                {
                    "ts": ts, "src_price": price, "src_fill_usd": size * price,
                    "is_add": int(len(ep.entry_signals) > 0), "adds_so_far": ep.adds,
                }
            )
        elif side == "SELL":
            ep = open_by_token.get(tok)
            if ep is None:
                continue
            ep.sell_shares += min(size, ep.remaining_shares)
            ep.sell_usdc += min(size, ep.remaining_shares) * price
            if ep.first_sell_ts is None:
                ep.first_sell_ts = ts
            if ep.remaining_shares <= EPS_SHARES:
                open_by_token.pop(tok, None)
    return [e for e in open_by_token.values() if e.remaining_shares > EPS_SHARES]
