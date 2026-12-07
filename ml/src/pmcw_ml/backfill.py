"""Counterfactual copy-trading dataset builder on public Polymarket history.

Trains on the outcome of OUR simulated $10 copy (entry delay + slippage stress
+ exit rule), not on the source wallet's lifetime PnL.
"""

from __future__ import annotations

import bisect
import json
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

# Eagerly register pandas Arrow extension dtypes before any worker threads start.
# (pyarrow otherwise races on concurrent first registration in threads.)
try:
    import pyarrow.parquet as _pq  # noqa: F401
except Exception:  # pragma: no cover - optional on minimal envs
    _pq = None

from .bayesian import BetaPrior
from .config import PipelineConfig
from .features import (
    CATEGORIES,
    FEATURE_COLUMNS,
    Episode,
    MarketInfo,
    attach_point_in_time_wallet_features,
    build_market_info,
    reconstruct_episodes,
)
from .polymarket_api import PolymarketClient

log = logging.getLogger(__name__)

LABEL_AND_META_COLUMNS = [
    "signal_id",
    "wallet",
    "wallet_name",
    "token_id",
    "condition_id",
    "event_id",
    "title",
    "outcome",
    "category",
    "signal_ts",
    "decision_ts",
    "resolved_at",
    "outcome_known_ts",
    "final_price",
    "entry_price_source",
    "price_granularity_s",
    "y_copy_px",
    "y_ret",
    "y_pnl_usd",
    "y_win",
    "y_exit_reason",
]


class PriceSeries:
    def __init__(self, points: list[dict[str, Any]]) -> None:
        clean = [
            (int(p["timestamp"]), float(p["price"]), int(p.get("resolution_seconds") or 300))
            for p in points
            if p.get("timestamp") is not None and p.get("price") is not None
        ]
        clean.sort(key=lambda x: x[0])
        self.ts = [x[0] for x in clean]
        self.px = [x[1] for x in clean]
        self.granularity = clean[0][2] if clean else 0

    def at_or_before(self, t: int, max_age_s: int | None = None) -> float | None:
        idx = bisect.bisect_right(self.ts, t) - 1
        if idx < 0:
            return None
        if max_age_s is not None and (t - self.ts[idx]) > max_age_s:
            return None
        return self.px[idx]

    def at_or_after(self, t: int, max_wait_s: int | None = None) -> float | None:
        idx = bisect.bisect_left(self.ts, t)
        if idx >= len(self.ts):
            return None
        if max_wait_s is not None and (self.ts[idx] - t) > max_wait_s:
            return None
        return self.px[idx]

    def count_since(self, start_t: int, end_t: int) -> int:
        lo = bisect.bisect_left(self.ts, start_t)
        hi = bisect.bisect_right(self.ts, end_t)
        return max(0, hi - lo)

    def first_stop_hit(self, after_t: int, before_t: int, stop_px: float) -> float | None:
        lo = bisect.bisect_right(self.ts, after_t)
        hi = bisect.bisect_left(self.ts, before_t)
        for i in range(lo, hi):
            if self.px[i] <= stop_px:
                # Gap-aware conservative fill: if bucket already gapped below stop,
                # assume we exit at the observed (worse) price.
                return min(stop_px, self.px[i])
        return None

    def min_price_between(self, start_t: int, end_t: int) -> float | None:
        lo = bisect.bisect_left(self.ts, start_t)
        hi = bisect.bisect_right(self.ts, end_t)
        if lo >= hi:
            return None
        return min(self.px[lo:hi])

    def first_touch_at_or_below(self, start_t: int, end_t: int, limit_px: float) -> int | None:
        lo = bisect.bisect_left(self.ts, start_t)
        hi = bisect.bisect_right(self.ts, end_t)
        for i in range(lo, hi):
            if self.px[i] <= limit_px:
                return self.ts[i]
        return None

    def walk_exit(
        self,
        fill_t: int,
        hard_end_t: int,
        entry_px: float,
        tp_px: float | None,
        sl_px: float | None,
        time_stop_t: int | None,
        mirror_sell_t: int | None,
        exit_slip: float = 0.01,
    ) -> tuple[float, int, str]:
        """Walk forward buckets AFTER fill_t; within one bucket check SL before TP.

        Market exits (stop / mirror / time-stop) pay `exit_slip` penalty; TP is a
        resting limit sell filled at `tp_px`. Returns (exit_px, exit_ts, reason);
        exit_px == -1.0 with reason 'settled' means hold to final settlement.
        """
        lo = bisect.bisect_right(self.ts, fill_t)
        hi = bisect.bisect_left(self.ts, hard_end_t)
        for i in range(lo, hi):
            bt = self.ts[i]
            p = self.px[i]
            if time_stop_t is not None and bt >= time_stop_t:
                return max(0.001, p - exit_slip), bt, "time_stop"
            if mirror_sell_t is not None and bt >= mirror_sell_t:
                return max(0.001, p - exit_slip), bt, "mirror_source_sell"
            if sl_px is not None and p <= sl_px:
                return max(0.001, min(sl_px, p) - exit_slip), bt, "stop_loss"
            if tp_px is not None and p >= tp_px:
                return tp_px, bt, "take_profit"
        pending = sorted(
            [(int(c), r) for c, r in ((time_stop_t, "time_stop"), (mirror_sell_t, "mirror_source_sell")) if c is not None],
            key=lambda x: x[0],
        )
        for cutoff, reason in pending:
            if fill_t < cutoff < hard_end_t:
                p = self.at_or_before(cutoff)
                if p is not None:
                    return max(0.001, p - exit_slip), cutoff, reason
        return -1.0, hard_end_t, "settled"


def discover_universe(client: PolymarketClient, cfg: PipelineConfig) -> dict[str, str]:
    universe: dict[str, str] = {}
    for row in client.leaderboard(cfg.leaderboard_period, cfg.leaderboard_limit):
        addr = str(row.get("user_id") or "").lower()
        if addr.startswith("0x"):
            universe[addr] = str(row.get("user_name") or addr[:10])
    for addr, name in client.discover_large_buyers(min_notional_usd=1000.0, pages=2).items():
        universe.setdefault(addr.lower(), name)
    for name, addr in cfg.extra_wallets.items():
        universe[addr.lower()] = name
    return universe


EXIT_POLICIES: dict[str, dict[str, Any]] = {
    # name: (tp_pct, sl_pct, use_time_stop, use_mirror)
    "railway": (0.45, 0.75, True, True),
    "railway_nomirror": (0.45, 0.75, True, False),
    "tp45_sl35": (0.45, 0.35, True, True),
    "tp45_sl25": (0.45, 0.25, True, True),
    "mirror_only": (None, None, False, True),
    "hold": (None, None, False, False),
}


def _simulate_copy_labels(
    series: PriceSeries | None,
    t: int,
    decision_ts: int,
    src_price: float,
    final_price: float,
    resolved_at: int,
    end_ref_ts: int,
    source_full_sell_ts: int | None,
    cfg: PipelineConfig,
) -> dict[str, Any] | None:
    mkt_t = series.at_or_before(t) if series else None
    # DECISION-TIME feature: strictly <= decision_ts (NEVER next bar -> no lookahead).
    px_decision = series.at_or_before(decision_ts, max_age_s=24 * 3600) if series else None
    if px_decision is None:
        px_decision = mkt_t if mkt_t is not None else src_price

    # EXECUTION-TIME reference: first quote at/after decision_ts (used ONLY for fills, not features).
    mkt_delay = series.at_or_after(decision_ts, max_wait_s=3 * cfg.price_bucket_s) if series else None
    if mkt_delay is not None:
        ref_delay = mkt_delay
        entry_src = "history_after_delay"
    elif px_decision is not None:
        ref_delay = px_decision
        entry_src = "history_at_or_before_decision"
    else:
        ref_delay = src_price
        entry_src = "source_fill_fallback"

    out: dict[str, Any] = {
        "mkt_price_t": float(mkt_t if mkt_t is not None else src_price),
        "drift_delay_c": float((px_decision - src_price) * 100.0),
        "meta_exec_ref_price": float(ref_delay),
        "entry_price_source": entry_src,
        "price_granularity_s": int(series.granularity if series else 0),
    }
    if series is not None:
        p15 = series.at_or_before(t - 900, max_age_s=6 * cfg.price_bucket_s)
        p60 = series.at_or_before(t - 3600, max_age_s=6 * cfg.price_bucket_s)
        base_now = mkt_t if mkt_t is not None else src_price
        out["mom_15m_c"] = float((base_now - p15) * 100.0) if p15 is not None else 0.0
        out["mom_60m_c"] = float((base_now - p60) * 100.0) if p60 is not None else 0.0
        out["price_updates_1h"] = float(series.count_since(t - 3600, t))
    else:
        out["mom_15m_c"] = 0.0
        out["mom_60m_c"] = 0.0
        out["price_updates_1h"] = 0.0

    fee = max(0.0, cfg.fee_bps) / 10_000.0
    exit_slip = cfg.exit_slippage_c / 100.0
    time_stop_t = (
        int(end_ref_ts - cfg.time_stop_hours_before_end * 3600.0)
        if cfg.time_stop_hours_before_end is not None
        else None
    )
    if time_stop_t is not None and time_stop_t <= decision_ts:
        time_stop_t = None  # already inside final hour: Railway skips new copies

    # --- Entry mode A: resting maker at whale print (Railway COPY_MAKER_0FEE) ---
    maker_filled = False
    maker_fill_t = decision_ts
    if series is not None:
        touch_limit = src_price - cfg.maker_touch_buffer_c / 100.0
        ttl_end = min(decision_ts + cfg.maker_fill_ttl_s, resolved_at)
        hit_t = series.first_touch_at_or_below(decision_ts, ttl_end, touch_limit)
        if hit_t is not None:
            maker_filled = True
            maker_fill_t = hit_t
    else:
        # Without price path we cannot verify revisit; do NOT assume free maker fills.
        maker_filled = False
    out["maker_filled"] = int(maker_filled)

    # --- Entry mode B: marketable limit within Railway max_slippage_cents ---
    taker_fills: dict[int, tuple[float, int]] = {}
    for cents in cfg.slippage_stress_cents:
        raw_px = max(src_price, ref_delay) + cents / 100.0
        allowed = (ref_delay - src_price) * 100.0 + cents <= cfg.taker_max_slippage_c + 1e-9
        if allowed and raw_px <= cfg.max_copy_price + 1e-9:
            taker_fills[cents] = (float(raw_px), decision_ts)

    # --- Exit policy matrix ---
    for entry_mode in ("maker", "taker"):
        if entry_mode == "maker":
            fills = {0: (src_price, maker_fill_t)} if maker_filled else {}
        else:
            fills = taker_fills
        for slip_tag, (px, fill_t) in fills.items():
            suffix = "maker" if entry_mode == "maker" else f"taker_s{slip_tag}"
            for pol_name, (tp_pct, sl_pct, use_ts, use_mirror) in EXIT_POLICIES.items():
                if tp_pct is None and sl_pct is None and not use_ts and not use_mirror and series is None:
                    pass
                if series is None and (tp_pct is not None or sl_pct is not None or use_ts or use_mirror):
                    continue
                tp_px = px * (1.0 + tp_pct) if tp_pct is not None else None
                sl_px = px * (1.0 - sl_pct) if sl_pct is not None else None
                ts_cut = time_stop_t if use_ts else None
                mir_cut = source_full_sell_ts if (use_mirror and source_full_sell_ts and source_full_sell_ts > fill_t) else None
                if series is not None:
                    ex_px, ex_t, reason = series.walk_exit(
                        fill_t=fill_t,
                        hard_end_t=resolved_at,
                        entry_px=px,
                        tp_px=tp_px,
                        sl_px=sl_px,
                        time_stop_t=ts_cut,
                        mirror_sell_t=mir_cut,
                        exit_slip=exit_slip,
                    )
                else:
                    ex_px, ex_t, reason = -1.0, resolved_at, "settled"
                if reason == "settled":
                    ex_px = final_price
                ret = ex_px / px - 1.0 - fee
                col = f"ret__{suffix}__{pol_name}"
                out[col] = float(ret)
                if entry_mode == cfg.primary_entry_mode and (
                    (entry_mode == "maker") or slip_tag == cfg.primary_slippage_cents
                ):
                    out[f"exit_reason__{pol_name}"] = reason
                    out[f"exit_ts__{pol_name}"] = int(ex_t)

    prim_col = f"ret__{cfg.primary_entry_mode}__{cfg.primary_exit}" if cfg.primary_entry_mode == "maker" else (
        f"ret__taker_s{cfg.primary_slippage_cents}__{cfg.primary_exit}"
    )
    y_ret = out.get(prim_col, np.nan)
    out["primary_col"] = prim_col
    if np.isfinite(y_ret):
        out["y_copy_px"] = float(src_price if cfg.primary_entry_mode == "maker" else taker_fills[cfg.primary_slippage_cents][0])
        out["y_exit_reason"] = out.get(f"exit_reason__{cfg.primary_exit}", "settled")
        out["y_exit_ts"] = out.get(f"exit_ts__{cfg.primary_exit}", resolved_at)
    else:
        out["y_copy_px"] = float(src_price)
        out["y_exit_reason"] = "unfilled"
        out["y_exit_ts"] = int(decision_ts + cfg.maker_fill_ttl_s)
    out["y_ret"] = float(y_ret) if np.isfinite(y_ret) else np.nan
    out["y_pnl_usd"] = float(cfg.clip_usd * y_ret) if np.isfinite(y_ret) else 0.0
    out["y_filled"] = int(np.isfinite(y_ret))
    out["y_win"] = int(y_ret > 0) if np.isfinite(y_ret) else -1
    return out


def build_wallet_rows(
    wallet: str,
    wallet_name: str,
    trades: list[dict[str, Any]],
    markets: dict[str, MarketInfo],
    price_map: dict[str, PriceSeries],
    cfg: PipelineConfig,
    train_start_ts: int,
    history_complete: bool,
    prior: BetaPrior,
) -> tuple[list[dict[str, Any]], list[Episode], dict[str, int]]:
    closed_eps, recon_meta = reconstruct_episodes(wallet, trades, markets, history_complete)
    ep_by_id = {id(e): e for e in closed_eps}
    # Also include still-open episodes only as signal sources if market already
    # resolved later; reconstruct_episodes settles every resolved market, so all
    # resolved episodes are in closed_eps.
    signals: list[dict[str, Any]] = []
    diag = {
        "episodes_closed": len(closed_eps),
        "signals_emitted": 0,
        "skip_unresolved": 0,
        "skip_before_train_start": 0,
        "skip_disputed": 0,
        "skip_small_fill": 0,
        "skip_after_resolution": 0,
        "orphan_sells": recon_meta["orphan_sells"],
    }

    for ep in closed_eps:
        info = markets.get(ep.token_id)
        if info is None:
            continue
        if info.was_disputed:
            diag["skip_disputed"] += len(ep.entry_signals)
            continue
        if info.final_price is None or info.resolved_at is None:
            diag["skip_unresolved"] += len(ep.entry_signals)
            continue
        if info.final_price not in (0.0, 1.0):
            diag["skip_unresolved"] += len(ep.entry_signals)
            continue

        series = price_map.get(ep.token_id)
        max_sigs = 1 + max(0, cfg.max_add_signals_per_episode)
        end_ref = info.event_end_ts or info.resolved_at
        for sig in ep.entry_signals[:max_sigs]:
            t = int(sig["ts"])
            if t < train_start_ts:
                diag["skip_before_train_start"] += 1
                continue
            if float(sig["src_fill_usd"]) < cfg.min_source_fill_usd:
                diag["skip_small_fill"] += 1
                continue
            if t >= info.resolved_at - 30:
                diag["skip_after_resolution"] += 1
                continue
            src_px = float(sig["src_price"])
            if cfg.enforce_entry_price_band and not (cfg.min_copy_price <= src_px <= cfg.max_copy_price):
                diag["skip_outside_price_band"] = diag.get("skip_outside_price_band", 0) + 1
                continue
            decision_ts = t + cfg.entry_delay_s
            time_to_end_h = max(0.0, (end_ref - t) / 3600.0)
            if cfg.time_stop_hours_before_end is not None and (
                end_ref - decision_ts
            ) <= cfg.time_stop_hours_before_end * 3600.0:
                diag["skip_final_hour"] = diag.get("skip_final_hour", 0) + 1
                continue
            source_full_sell_ts = int(ep.close_ts) if (ep.close_reason == "sold" and ep.close_ts) else None
            labeled = _simulate_copy_labels(
                series=series,
                t=t,
                decision_ts=decision_ts,
                src_price=src_px,
                final_price=float(info.final_price),
                resolved_at=int(info.resolved_at),
                end_ref_ts=int(end_ref),
                source_full_sell_ts=source_full_sell_ts,
                cfg=cfg,
            )
            if labeled is None or not any(np.isfinite(v) for k, v in labeled.items() if k.startswith("ret__")):
                continue
            dt = datetime.fromtimestamp(t, tz=timezone.utc)
            row: dict[str, Any] = {
                "signal_id": f"{wallet[:10]}:{ep.token_id[-8:]}:{t}:{sig['is_add']}",
                "wallet_name": wallet_name,
                "token_id": ep.token_id,
                "condition_id": ep.condition_id,
                "event_id": ep.event_id or "",
                "title": info.title,
                "outcome": info.outcome,
                "category": info.category,
                "signal_ts": t,
                "decision_ts": decision_ts,
                "resolved_at": int(info.resolved_at),
                # Label becomes knowable at settlement; wallet stats at t use known_ts < t.
                "outcome_known_ts": int(info.resolved_at),
                "final_price": float(info.final_price),
                "src_price": float(sig["src_price"]),
                "time_to_end_h_log": float(math.log1p(time_to_end_h)),
                "is_in_play": int(ep.is_in_play if sig["is_add"] == 0 else (
                    info.event_start_ts is not None and t >= info.event_start_ts
                )),
                "src_fill_usd_log": float(math.log1p(float(sig["src_fill_usd"]))),
                "is_add": int(sig["is_add"]),
                "adds_so_far": int(sig["adds_so_far"]),
                "open_positions_n": int(sig["open_positions_n"]),
                "same_event_open_legs": int(sig["same_event_open_legs"]),
                "hour_utc": int(dt.hour),
                "horizon_rail_ok": int(time_to_end_h <= cfg.max_signal_horizon_hours),
                "source_full_sell_ts": source_full_sell_ts or 0,
            }
            for cat in CATEGORIES:
                row[f"cat_{cat}"] = int(info.category == cat)
            row.update(labeled)
            signals.append(row)

    attach_point_in_time_wallet_features(
        wallet=wallet,
        closed_episodes=closed_eps,
        signal_rows=signals,
        first_trade_ts=recon_meta["first_trade_ts"],
        history_complete=recon_meta["history_complete"],
        prior=prior,
    )
    diag["signals_emitted"] = len(signals)
    return signals, closed_eps, diag


def build_dataset(
    client: PolymarketClient,
    cfg: PipelineConfig,
    wallets: dict[str, str] | None = None,
    now_ts: int | None = None,
    max_workers: int = 6,
    checkpoint_dir: str | Any | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    from pathlib import Path

    now_ts = int(now_ts or time.time())
    train_start_ts = now_ts - cfg.lookback_days * 86400
    fetch_since_ts = now_ts - (cfg.lookback_days + cfg.warmup_days) * 86400
    universe = wallets or discover_universe(client, cfg)
    log.info("Building dataset for %d wallets (train_start=%s)", len(universe), train_start_ts)

    SIM_VERSION = "railway-v3-pit-drift-liveopen"
    ckpt = Path(checkpoint_dir) if checkpoint_dir else None
    if ckpt is not None:
        ckpt.mkdir(parents=True, exist_ok=True)

    prior = BetaPrior(base_rate=cfg.bayes_base_wr, strength=cfg.bayes_kappa)
    all_rows: list[dict[str, Any]] = []
    per_wallet_diag: dict[str, Any] = {}

    items = sorted(universe.items())
    for addr, name in items:
        ckpt_file = ckpt / f"{addr}.parquet" if ckpt is not None else None
        if ckpt_file is not None and ckpt_file.exists():
            try:
                cached_df = pd.read_parquet(ckpt_file)
                meta_file = ckpt_file.with_suffix(".json")
                meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
                if meta.get("fetch_since_ts") == fetch_since_ts and meta.get("sim_version") == SIM_VERSION:
                    all_rows.extend(cached_df.to_dict("records"))
                    meta["resumed_from_checkpoint"] = True
                    per_wallet_diag[addr] = meta
                    log.info("%s: resumed %d rows from checkpoint", name, len(cached_df))
                    continue
            except Exception as exc:
                log.warning("Ignoring unreadable checkpoint for %s: %s", addr, exc)
        try:
            trades = client.get_user_trades(
                addr, max_rows=cfg.max_trades_per_wallet, since_ts=fetch_since_ts, taker_only=False
            )
            if not trades:
                per_wallet_diag[addr] = {"name": name, "trades": 0}
                continue
            history_complete = len(trades) < cfg.max_trades_per_wallet and (
                min(int(t["timestamp"]) for t in trades) > fetch_since_ts + 86400
            )
            token_ids = list({str(t["token_id"]) for t in trades if t.get("token_id")})
            tokens = client.get_tokens(token_ids)
            cids = [str(tk.get("condition_id") or "") for tk in tokens.values()]
            resolutions = client.get_resolutions(cids)
            event_ids = [tk.get("event_id") for tk in tokens.values() if tk.get("event_id") is not None]
            events = client.get_events(event_ids)

            # Only tokens with an eligible training BUY need price history at all;
            # warmup-only trades still contribute to wallet stats via episodes.
            first_eligible_ts: dict[str, int] = {}
            for tr in trades:
                if str(tr.get("side") or "").upper() != "BUY":
                    continue
                ts_tr = int(tr.get("timestamp") or 0)
                if ts_tr < train_start_ts:
                    continue
                px_tr = float(tr.get("price") or 0.0)
                notional = float(tr.get("size") or 0.0) * px_tr
                if notional < cfg.min_source_fill_usd:
                    continue
                if cfg.enforce_entry_price_band and not (cfg.min_copy_price <= px_tr <= cfg.max_copy_price):
                    continue
                tid_tr = str(tr.get("token_id") or "")
                if tid_tr and (tid_tr not in first_eligible_ts or ts_tr < first_eligible_ts[tid_tr]):
                    first_eligible_ts[tid_tr] = ts_tr

            markets: dict[str, MarketInfo] = {}
            price_jobs: dict[str, tuple[int, int]] = {}
            for tid, tk in tokens.items():
                cid = str(tk.get("condition_id") or "").lower()
                ev_id = str(tk.get("event_id")) if tk.get("event_id") is not None else None
                mi = build_market_info(tk, resolutions.get(cid), events.get(ev_id))
                markets[tid] = mi
                if mi.final_price in (0.0, 1.0) and mi.resolved_at is not None and not mi.was_disputed:
                    first_t = first_eligible_ts.get(tid)
                    if first_t is not None and first_t < mi.resolved_at - 30:
                        # 1h lookback for momentum + activity; stop at settlement.
                        start_p = max(0, first_t - 3660)
                        end_p = int(mi.resolved_at) + cfg.price_bucket_s
                        if end_p > start_p:
                            price_jobs[tid] = (start_p, end_p)

            def fetch_px(tid: str) -> tuple[str, PriceSeries]:
                s, e = price_jobs[tid]
                pts = client.get_price_history(tid, s, e, bucket_seconds=cfg.price_bucket_s)
                return tid, PriceSeries(pts)

            job_ids = list(price_jobs.keys())
            fetched = client.map_parallel(fetch_px, job_ids, max_workers=max_workers)
            price_map = dict(fetched)

            rows, _, diag = build_wallet_rows(
                wallet=addr,
                wallet_name=name,
                trades=trades,
                markets=markets,
                price_map=price_map,
                cfg=cfg,
                train_start_ts=train_start_ts,
                history_complete=history_complete,
                prior=prior,
            )
            all_rows.extend(rows)
            diag.update({
                "name": name,
                "trades": len(trades),
                "history_complete": int(history_complete),
                "fetch_since_ts": fetch_since_ts,
                "sim_version": SIM_VERSION,
            })
            per_wallet_diag[addr] = diag
            if ckpt_file is not None:
                pd.DataFrame(rows).to_parquet(ckpt_file, index=False)
                ckpt_file.with_suffix(".json").write_text(json.dumps(diag, indent=2, default=str))
            log.info("%s (%s): %d trades -> %d labeled copy signals", name, addr[:10], len(trades), len(rows))
        except Exception as exc:  # keep batch resilient; record failure in diagnostics
            log.warning("Wallet %s (%s) failed: %s", name, addr, exc)
            per_wallet_diag[addr] = {"name": name, "error": str(exc)}

    df = pd.DataFrame(all_rows)
    if not df.empty:
        df = df.sort_values(["signal_ts", "wallet", "signal_id"]).reset_index(drop=True)
        for col in FEATURE_COLUMNS:
            if col not in df.columns:
                df[col] = 0.0
    summary = {
        "now_ts": now_ts,
        "train_start_ts": train_start_ts,
        "wallets_requested": len(universe),
        "wallets_succeeded": sum(1 for v in per_wallet_diag.values() if "error" not in v),
        "wallets_failed": sum(1 for v in per_wallet_diag.values() if "error" in v),
        "labeled_signals": int(len(df)),
        "unique_wallets_with_signals": int(df["wallet"].nunique()) if not df.empty else 0,
        "primary_fill_rate": float(df["y_filled"].mean()) if not df.empty and "y_filled" in df else None,
        "positive_copy_rate_filled": float(df.loc[df["y_filled"] == 1, "y_win"].mean()) if not df.empty and "y_filled" in df and (df["y_filled"] == 1).any() else None,
        "mean_pnl_per_signal_usd": float(df["y_pnl_usd"].mean()) if not df.empty else None,
        "mean_pnl_per_filled_copy_usd": float(df.loc[df["y_filled"] == 1, "y_pnl_usd"].mean()) if not df.empty and "y_filled" in df and (df["y_filled"] == 1).any() else None,
        "api_stats": dict(client.stats),
        "per_wallet": per_wallet_diag,
    }
    return df, summary
