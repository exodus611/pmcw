"""Point-in-time feature engineering from raw fills, resolutions and price series.

Anti-leakage invariants enforced here:
- Wallet quality stats at signal time `t` use ONLY episodes with `known_ts < t`.
- Momentum / activity use ONLY price buckets with `timestamp <= t`.
- Gamma lifetime `volume` / leaderboard PnL are NEVER used as features because
  they aggregate the future relative to historical signals.
- Labels and post-entry path stats are prefixed `y_` / `meta_` and are excluded
  from `FEATURE_COLUMNS`.
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from .bayesian import BetaPrior, shrunk_win_rate
from .polymarket_api import parse_iso_ts

EPS_SHARES = 1e-6

FEATURE_COLUMNS: list[str] = [
    # Wallet point-in-time history
    "w_n_closed",
    "w_history_complete",
    "w_wr_raw",
    "w_wr_bayes",
    "w_pf_capped",
    "w_med_ret",
    "w_mean_ret_clip",
    "w_top1_win_share",
    "w_days_since_first_log",
    "w_roundtrip_med_min_log",
    "w_scalp_share",
    "w_avgdown_share",
    "w_inplay_share",
    "w_multileg_share",
    # Signal / market state at decision time
    "src_price",
    "mkt_price_t",
    "drift_delay_c",
    "mom_15m_c",
    "mom_60m_c",
    "price_updates_1h",
    "time_to_end_h_log",
    "is_in_play",
    "src_fill_usd_log",
    "is_add",
    "adds_so_far",
    "open_positions_n",
    "same_event_open_legs",
    "hour_utc",
    # Category one-hot
    "cat_esports",
    "cat_sports",
    "cat_crypto",
    "cat_politics",
    "cat_other",
]

CATEGORIES = ("esports", "sports", "crypto", "politics", "other")

_ESPORTS_TAGS = {
    "esports", "counter-strike-2", "counter-strike", "dota-2", "dota2",
    "league-of-legends", "valorant", "cs2", "gaming",
}
_SPORTS_TAGS = {
    "sports", "nfl", "nba", "nhl", "mlb", "cfb", "ncaab", "soccer", "epl",
    "ucl", "tennis", "mma", "ufc", "f1", "golf", "nascar", "boxing", "cricket",
}
_CRYPTO_TAGS = {"crypto", "bitcoin", "ethereum", "solana", "defi", "prices"}
_POLITICS_TAGS = {"politics", "elections", "us-politics", "world-politics", "trump"}


def classify_event(event: dict[str, Any] | None, title: str = "") -> str:
    slugs = {str(t.get("slug") or "").lower() for t in (event or {}).get("tags") or []}
    if slugs & _ESPORTS_TAGS:
        return "esports"
    tl = title.lower()
    if tl.startswith(("counter-strike:", "dota 2:", "league of legends:", "valorant")):
        return "esports"
    if slugs & _SPORTS_TAGS:
        return "sports"
    if slugs & _CRYPTO_TAGS:
        return "crypto"
    if slugs & _POLITICS_TAGS:
        return "politics"
    return "other"


@dataclass
class MarketInfo:
    token_id: str
    condition_id: str
    event_id: str | None
    title: str
    outcome: str
    category: str
    final_price: float | None
    resolved_at: int | None
    event_start_ts: int | None
    event_end_ts: int | None
    was_disputed: bool = False
    module: str = ""


@dataclass
class Episode:
    wallet: str
    token_id: str
    condition_id: str
    event_id: str | None
    category: str
    start_ts: int
    first_price: float
    first_fill_usd: float
    is_in_play: bool
    buy_shares: float = 0.0
    buy_usdc: float = 0.0
    sell_shares: float = 0.0
    sell_usdc: float = 0.0
    realized_usdc: float = 0.0
    adds: int = 0
    avgdown_adds: int = 0
    first_sell_ts: int | None = None
    last_sell_ts: int | None = None
    open_positions_at_entry: int = 0
    same_event_open_legs: int = 0
    # Per-fill signals inside the episode (first entry + adds)
    entry_signals: list[dict[str, Any]] = field(default_factory=list)
    # Filled when episode closes / settles
    close_ts: int | None = None
    known_ts: int | None = None
    close_reason: str = "open"
    pnl_usdc: float | None = None
    ret_pct: float | None = None

    @property
    def vwap(self) -> float:
        return self.buy_usdc / self.buy_shares if self.buy_shares > EPS_SHARES else self.first_price

    @property
    def remaining_shares(self) -> float:
        return max(0.0, self.buy_shares - self.sell_shares)

    def roundtrip_minutes(self) -> float | None:
        if self.first_sell_ts is not None:
            return (self.first_sell_ts - self.start_ts) / 60.0
        if self.close_ts is not None:
            return (self.close_ts - self.start_ts) / 60.0
        return None


def build_market_info(
    token: dict[str, Any],
    resolution: dict[str, Any] | None,
    event: dict[str, Any] | None,
) -> MarketInfo:
    title = str(token.get("title") or (event or {}).get("title") or "")
    final_price: float | None = None
    if token.get("resolved") and token.get("final_price") is not None:
        final_price = float(token["final_price"])
    elif resolution and resolution.get("status") == "resolved" and resolution.get("payouts"):
        idx = token.get("outcome_index")
        payouts = resolution["payouts"]
        if idx is not None and 0 <= int(idx) < len(payouts):
            final_price = float(payouts[int(idx)]) / 1_000_000.0

    resolved_at = parse_iso_ts((resolution or {}).get("resolved_at"))
    if resolved_at is None and final_price is not None:
        resolved_at = parse_iso_ts((event or {}).get("closedTime"))

    # Prefer actual scheduled game start (`startTime`) over market creation (`startDate`).
    start_ts = parse_iso_ts((event or {}).get("startTime"))
    if start_ts is None:
        start_ts = parse_iso_ts((event or {}).get("eventStartTime"))
    end_ts = parse_iso_ts((event or {}).get("endDate"))

    return MarketInfo(
        token_id=str(token.get("token_id") or ""),
        condition_id=str(token.get("condition_id") or "").lower(),
        event_id=str(token.get("event_id")) if token.get("event_id") is not None else None,
        title=title,
        outcome=str(token.get("outcome") or ""),
        category=classify_event(event, title),
        final_price=final_price,
        resolved_at=resolved_at,
        event_start_ts=start_ts,
        event_end_ts=end_ts,
        was_disputed=bool((resolution or {}).get("was_disputed")),
        module=str(token.get("module") or ""),
    )


def reconstruct_episodes(
    wallet: str,
    trades: list[dict[str, Any]],
    markets: dict[str, MarketInfo],
    history_complete: bool = True,
) -> tuple[list[Episode], dict[str, Any]]:
    """Rebuild flat-to-flat position episodes per token in chronological order.

    `trades` may arrive newest-first from the API; ties on timestamp preserve
    on-chain ordering from the feed.
    """
    # Python's sort is stable: reversing a newest-first feed puts oldest first
    # and keeps on-chain sequence for fills sharing a block timestamp.
    ordered_trades = sorted(reversed(trades), key=lambda t: int(t.get("timestamp") or 0))

    open_by_token: dict[str, Episode] = {}
    closed: list[Episode] = []
    orphan_sells = 0
    skipped_unknown_market = 0
    first_trade_ts: int | None = None

    def settle_remaining(ep: Episode, info: MarketInfo) -> None:
        if ep.remaining_shares <= EPS_SHARES:
            return
        if info.final_price is not None and info.resolved_at is not None:
            settle_ts = max(info.resolved_at, ep.start_ts)
            payout = ep.remaining_shares * info.final_price
            ep.pnl_usdc = ep.sell_usdc + payout - ep.buy_usdc
            ep.ret_pct = ep.pnl_usdc / ep.buy_usdc if ep.buy_usdc > 0 else 0.0
            ep.close_ts = settle_ts
            ep.known_ts = max(settle_ts, ep.last_sell_ts or 0)
            ep.close_reason = "settled_partial" if ep.sell_shares > EPS_SHARES else "settled"
            closed.append(ep)
            open_by_token.pop(ep.token_id, None)

    def live_open_count(at_ts: int, exclude_tok: str = "", event_id: str | None = None) -> int:
        """Count positions with genuinely un-ended markets at `at_ts` (no future peek)."""
        n = 0
        for etok, e in open_by_token.items():
            if etok == exclude_tok or e.remaining_shares <= EPS_SHARES:
                continue
            if event_id is not None and e.event_id != event_id:
                continue
            mi = markets.get(etok)
            if mi is not None:
                if mi.resolved_at is not None and mi.resolved_at <= at_ts:
                    continue
                if mi.event_end_ts is not None and mi.event_end_ts <= at_ts:
                    continue
            n += 1
        return n

    for t in ordered_trades:
        tok = str(t.get("token_id") or "")
        info = markets.get(tok)
        if info is None:
            skipped_unknown_market += 1
            continue
        ts = int(t.get("timestamp") or 0)
        first_trade_ts = ts if first_trade_ts is None else min(first_trade_ts, ts)

        # Sweep ALL positions whose markets have settled by `ts` (not just tokens
        # traded again). `known_ts` remains >= resolved_at so PIT features stay causal.
        for etok, held in list(open_by_token.items()):
            mi = markets.get(etok)
            if mi is not None and mi.resolved_at is not None and mi.resolved_at <= ts:
                settle_remaining(held, mi)

        # If market settled before this fill (rare post-settlement dust), close prior ep first.
        prior = open_by_token.get(tok)
        if prior and info.resolved_at is not None and ts > info.resolved_at:
            settle_remaining(prior, info)
            prior = None

        side = str(t.get("side") or "").upper()
        size = float(t.get("size") or 0.0)
        price = float(t.get("price") or 0.0)
        if size <= 0 or price <= 0:
            continue

        if side == "BUY":
            ep = prior
            if ep is None or ep.remaining_shares <= EPS_SHARES:
                if ep is not None:
                    settle_remaining(ep, info)
                    open_by_token.pop(tok, None)
                open_positions = live_open_count(ts)
                same_event = live_open_count(ts, event_id=info.event_id) if info.event_id is not None else 0
                is_in_play = bool(info.event_start_ts is not None and ts >= info.event_start_ts)
                ep = Episode(
                    wallet=wallet,
                    token_id=tok,
                    condition_id=info.condition_id,
                    event_id=info.event_id,
                    category=info.category,
                    start_ts=ts,
                    first_price=price,
                    first_fill_usd=size * price,
                    is_in_play=is_in_play,
                    open_positions_at_entry=open_positions,
                    same_event_open_legs=same_event,
                )
                open_by_token[tok] = ep
            else:
                ep.adds += 1
                if price < ep.first_price - 0.005:
                    ep.avgdown_adds += 1
            vwap_before = ep.vwap
            ep.buy_shares += size
            ep.buy_usdc += size * price
            ep.entry_signals.append(
                {
                    "ts": ts,
                    "src_price": price,
                    "src_fill_usd": size * price,
                    "is_add": int(len(ep.entry_signals) > 0),
                    "adds_so_far": ep.adds,
                    "open_positions_n": ep.open_positions_at_entry if len(ep.entry_signals) == 0 else live_open_count(ts),
                    "same_event_open_legs": (
                        ep.same_event_open_legs
                        if len(ep.entry_signals) == 0
                        else (live_open_count(ts, exclude_tok=tok, event_id=info.event_id) if info.event_id is not None else 0)
                    ),
                    "vwap_before": vwap_before,
                }
            )
        elif side == "SELL":
            ep = open_by_token.get(tok)
            if ep is None or ep.remaining_shares <= EPS_SHARES:
                orphan_sells += 1
                continue
            sell_size = min(size, ep.remaining_shares)
            if ep.first_sell_ts is None:
                ep.first_sell_ts = ts
            ep.last_sell_ts = ts
            vwap = ep.vwap
            ep.realized_usdc += sell_size * (price - vwap)
            ep.sell_shares += sell_size
            ep.sell_usdc += sell_size * price
            if ep.remaining_shares <= EPS_SHARES:
                ep.pnl_usdc = ep.sell_usdc - ep.buy_usdc
                ep.ret_pct = ep.pnl_usdc / ep.buy_usdc if ep.buy_usdc > 0 else 0.0
                ep.close_ts = ts
                ep.known_ts = ts
                ep.close_reason = "sold"
                closed.append(ep)
                open_by_token.pop(tok, None)

    # End-of-history settlement for still-held tokens.
    for ep in list(open_by_token.values()):
        info = markets.get(ep.token_id)
        if info is not None:
            settle_remaining(ep, info)

    meta = {
        "history_complete": int(history_complete),
        "first_trade_ts": first_trade_ts,
        "orphan_sells": orphan_sells,
        "skipped_unknown_market": skipped_unknown_market,
    }
    return closed, meta


class _RunningWalletStats:
    """Incrementally absorbs closed episodes with known_ts < t."""

    def __init__(self, first_trade_ts: int | None, history_complete: int, prior: BetaPrior) -> None:
        self.first_trade_ts = first_trade_ts
        self.history_complete = history_complete
        self.prior = prior
        self.n = 0
        self.wins = 0
        self.losses = 0
        self.gross_win = 0.0
        self.gross_loss = 0.0
        self.max_win = 0.0
        self.rets: list[float] = []
        self.rts_min: list[float] = []
        self.scalps = 0
        self.avgdowns = 0
        self.inplays = 0
        self.multilegs = 0

    def add(self, ep: Episode) -> None:
        if ep.pnl_usdc is None or ep.ret_pct is None or ep.buy_usdc <= 0:
            return
        self.n += 1
        pnl = ep.pnl_usdc
        if pnl > 1e-6:
            self.wins += 1
            self.gross_win += pnl
            self.max_win = max(self.max_win, pnl)
        elif pnl < -1e-6:
            self.losses += 1
            self.gross_loss += -pnl
        bisect.insort(self.rets, float(ep.ret_pct))
        rt = ep.roundtrip_minutes()
        if rt is not None:
            bisect.insort(self.rts_min, float(rt))
            if rt < 30.0:
                self.scalps += 1
        if ep.avgdown_adds >= 2:
            self.avgdowns += 1
        if ep.is_in_play:
            self.inplays += 1
        if ep.same_event_open_legs > 0:
            self.multilegs += 1

    @staticmethod
    def _median(sorted_vals: list[float]) -> float:
        m = len(sorted_vals)
        if m == 0:
            return 0.0
        mid = m // 2
        if m % 2:
            return sorted_vals[mid]
        return 0.5 * (sorted_vals[mid - 1] + sorted_vals[mid])

    def snapshot(self, t: int) -> dict[str, float]:
        n = self.n
        decided = self.wins + self.losses
        wr_raw = self.wins / decided if decided else 0.0
        wr_bayes = shrunk_win_rate(self.wins, self.losses, self.prior)
        if self.gross_loss > 0:
            pf = min(5.0, self.gross_win / self.gross_loss)
        else:
            pf = 5.0 if self.gross_win > 0 else 0.0
        med_ret = self._median(self.rets) if n else 0.0
        mean_ret = float(np.mean(self.rets)) if n else 0.0
        top1 = (self.max_win / self.gross_win) if self.gross_win > 0 else 1.0
        days = max(0.0, (t - self.first_trade_ts) / 86400.0) if self.first_trade_ts else 0.0
        rt_med = self._median(self.rts_min) if self.rts_min else 7 * 1440.0
        return {
            "w_n_closed": float(n),
            "w_history_complete": float(self.history_complete),
            "w_wr_raw": float(wr_raw),
            "w_wr_bayes": float(wr_bayes),
            "w_pf_capped": float(pf),
            "w_med_ret": float(med_ret),
            "w_mean_ret_clip": float(max(-1.0, min(5.0, mean_ret))),
            "w_top1_win_share": float(min(1.0, top1)),
            "w_days_since_first_log": float(math.log1p(days)),
            "w_roundtrip_med_min_log": float(math.log1p(max(0.0, rt_med))),
            "w_scalp_share": float(self.scalps / n) if n else 0.0,
            "w_avgdown_share": float(self.avgdowns / n) if n else 0.0,
            "w_inplay_share": float(self.inplays / n) if n else 0.0,
            "w_multileg_share": float(self.multilegs / n) if n else 0.0,
        }


def attach_point_in_time_wallet_features(
    wallet: str,
    closed_episodes: list[Episode],
    signal_rows: list[dict[str, Any]],
    first_trade_ts: int | None,
    history_complete: int,
    prior: BetaPrior = BetaPrior(),
) -> None:
    """Mutates `signal_rows` in place, filling `w_*` columns strictly from known_ts < t."""
    closings = sorted(
        [e for e in closed_episodes if e.known_ts is not None],
        key=lambda e: (int(e.known_ts), e.start_ts),
    )
    stats = _RunningWalletStats(first_trade_ts, history_complete, prior)
    idx = 0
    for row in sorted(signal_rows, key=lambda r: r["signal_ts"]):
        t = int(row["signal_ts"])
        while idx < len(closings) and int(closings[idx].known_ts) < t:
            stats.add(closings[idx])
            idx += 1
        row.update(stats.snapshot(t))
        row["wallet"] = wallet
