#!/usr/bin/env python3
"""Unified PMCW movement & rotation ledger + self-contained Russian HTML dashboard.

Stdlib-only (plus optional live /api/state fetch via `requests` when available).
Idempotent: every event has a deterministic `event_id`, so re-running a scan never
duplicates entries. Designed to fit in pmcw-private (<900 KB) and Actions cache.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

UTC = dt.timezone.utc
MAX_EVENTS = 1500
MAX_HISTORY_BYTES = 750_000

KIND_META: dict[str, tuple[str, str]] = {
    "WALLET_ADDED": ("Ротация", "good"),
    "WALLET_REMOVED": ("Ротация", "bad"),
    "WALLET_GRACE": ("Ротация", "warn"),
    "WALLET_SCORE_JUMP": ("Ротация", "info"),
    "WALLET_BLOCKED_PAPER": ("Ротация", "bad"),
    "BOT_RETIRED": ("Ротация", "warn"),
    "ACCOUNTING_ALERT": ("Алерты", "warn"),
    "PAPER_ORDER": ("Заявки", "info"),
    "PAPER_ORDER_EXPIRED": ("Заявки", "muted"),
    "PAPER_OPENED": ("Копии", "info"),
    "PAPER_WIN": ("Копии", "good"),
    "PAPER_LOSS": ("Копии", "bad"),
    "ML_GATE": ("ML", "info"),
    "ML_RETIRE": ("ML", "bad"),
    "ML_SHADOW": ("ML", "info"),
    "CI_RUN": ("CI", "info"),
    "BOT_LOG": ("Логи бота", "muted"),
}

SCANNER_REASONS_RU = {
    "too_many_open_positions": "слишком много живых позиций",
    "long_open_position": "горизонт открытой позиции > 7 дней",
    "no_live_open_positions": "нет живых незавершённых позиций",
    "expired_open_positions": "позиции уже завершились",
    "low_closed_win_rate": "низкий честный WR закрытых позиций",
    "closed_win_rate": "честный WR закрытых позиций ниже порога",
    "low_profit_factor": "profit factor ниже порога",
    "profit_factor": "profit factor ниже порога",
    "wide_spread": "широкий спред стакана",
    "median_spread": "медианный спред выше порога",
    "thin_orderbook": "недостаточная глубина стакана",
    "min_depth_2c_usdc": "глубина ±2¢ ниже порога",
    "min_age_days": "возраст кошелька ниже порога",
    "min_realized_pnl_usdc": "реальный PnL ниже порога",
    "min_volume_usdc": "оборот ниже порога",
    "min_markets": "мало рынков",
    "min_trade_count": "мало сделок",
    "max_top1_share": "слишком высокая доля одного крупного выигрыша",
    "max_maker_share": "высокая доля maker-рейбейтов",
    "max_short_market_share": "слишком короткие рынки",
    "max_fills_per_hour": "слишком высокая частота сделок (скальпинг)",
    "min_median_hold_hours": "слишком короткое удержание позиции",
    "blocked_address": "адрес в ручном чёрном списке",
    "copy_performance_feedback": "убыток наших бумажных копий",
    # Exact scanner.py failed_reason codes (snake_case and space variants)
    "long_open_position": "горизонт живой позиции выше лимита",
    "too_many_open_positions": "слишком много живых позиций",
    "no_live_open_positions": "нет живых позиций (только уже завершённые)",
    "high_drawdown": "слишком большая просадка",
    "top1_too_large": "слишком большая доля одного выигрыша (top-1)",
    "depends_on_best_trade": "результат держится на лучшей сделке",
    "rebate_dependent": "зависим от maker-рейбейтов",
    "low_pnl": "недостаточный реализованный PnL",
    "month_not_positive": "месячный PnL не положительный",
    "too_young": "слишком молодой кошелёк",
    "orderbook_unavailable": "стакан недоступен / рынок закрыт",
    "depth_too_low": "недостаточная глубина стакана",
    "too_many_both_outcome_markets": "торгует обе стороны одного рынка",
    "too_many_short_markets": "слишком короткие рынки",
    "few_markets": "мало закрытых рынков в выборке",
    "spread_too_wide": "слишком широкий спред",
    "stale_wallet": "давно не торговал",
    "closed_sample_too_small": "малая выборка закрытых позиций",
    "few_fills": "мало сделок в выборке",
    "market_maker_like": "профиль похож на маркетмейкера",
    "low_volume": "недостаточный оборот",
    "holding_period_too_short": "слишком короткое удержание позиции",
    "too_high_frequency": "слишком высокая частота сделок",
    "non_positive_median_trade": "неположительная медианная сделка",
    "low_avg_closed_pnl": "низкий средний PnL закрытой позиции",
    "same_event_multi_leg": "держит несколько ног одного события",
    "open_positions_api_error": "ошибка API открытых позиций",
}


def ru_reason(code: str) -> str:
    if not code:
        return ""
    s = str(code)
    if s in SCANNER_REASONS_RU:
        return SCANNER_REASONS_RU[s]
    m = re.match(r"^horizon_([\d.]+)h>max_([\d.]+)h$", s)
    if m:
        return f"горизонт {float(m.group(1)):.0f}ч > лимита {float(m.group(2)):.0f}ч"
    m = re.match(r"^price_chased_([\d.]+)c>([\d.]+)c$", s)
    if m:
        return f"цена ушла на {m.group(1)}¢ (лимит догона {m.group(2)}¢)"
    m = re.match(r"^spread_([\d.]+)c>([\d.]+)c$", s)
    if m:
        return f"спред {m.group(1)}¢ > {m.group(2)}¢"
    m = re.match(r"^depth_2c_\$?([\d.]+)<\$?([\d.]+)$", s)
    if m:
        return f"глубина ±2¢ ${m.group(1)} < ${m.group(2)}"
    m = re.match(r"^source_sweep_ratio_([\d.]+)x>([\d.]+)x$", s)
    if m:
        return f"сделка источника в {m.group(1)}× больше стакана (лимит {m.group(2)}×)"
    m = re.match(r"^scalper_roundtrip_(.+)$", s)
    if m:
        return f"скальпер: медианный круг {m.group(1)}"
    if s == "already_holds_same_event_leg":
        return "уже держит ногу этого же события"
    snake = s.strip().lower().replace(" ", "_")
    if snake in SCANNER_REASONS_RU:
        return SCANNER_REASONS_RU[snake]
    if s == "inside_time_stop_window":
        return "осталось < 1ч до экспирации (временной стоп)"
    if s == "empty_or_crossed_book":
        return "пустой или перекрытый стакан"
    if s.startswith("paper_feedback_retire:"):
        return "байесовский ретайр по нашим бумажным копиям"
    return s.replace("_", " ")


def ru_reasons(codes: list[Any]) -> str:
    out = [ru_reason(str(c)) for c in codes if c]
    return "; ".join(dict.fromkeys(out))


def _load(path: Path, default: Any = None) -> Any:
    if not path or not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _f(v: Any, default: float | None = None) -> float | None:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _ts_from_iso(v: Any) -> int:
    if not v:
        return 0
    if isinstance(v, (int, float)):
        return int(v)
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return int(d.timestamp())
    except (TypeError, ValueError):
        return 0


def _eid(kind: str, *parts: Any) -> str:
    raw = "|".join([kind] + [str(p) for p in parts])
    return kind.lower() + "_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:14]


def build_rotation(
    history: dict[str, Any] | None,
    watchlist: dict[str, Any],
    previous_watchlist: dict[str, Any],
    scan_stats: dict[str, Any],
    ml_scores: dict[str, Any] | None,
    challenger_report: dict[str, Any] | None,
    run_status: dict[str, Any] | None,
    railway_state: dict[str, Any] | None,
) -> dict[str, Any]:
    events: dict[str, dict[str, Any]] = {
        e["event_id"]: e for e in (history or {}).get("events", []) if isinstance(e, dict) and e.get("event_id")
    }
    wallets: dict[str, dict[str, Any]] = dict((history or {}).get("wallets") or {})
    scan_ts = _ts_from_iso(watchlist.get("generated_at") or scan_stats.get("generated_at")) or int(dt.datetime.now(UTC).timestamp())
    scan_iso = dt.datetime.fromtimestamp(scan_ts, UTC).strftime("%Y-%m-%d %H:%M UTC")

    def add(kind: str, ts: int, title: str, detail: str = "", wallet: str = "", wallet_name: str = "", key_parts: tuple = (), extra: dict | None = None) -> None:
        eid = _eid(kind, *key_parts)
        if eid in events:
            return
        ev = {
            "event_id": eid,
            "kind": kind,
            "ts": int(ts or scan_ts),
            "title": title,
            "detail": detail,
            "wallet": wallet.lower(),
            "wallet_name": wallet_name or (wallet[:10] if wallet else ""),
        }
        if extra:
            ev.update(extra)
        events[eid] = ev

    cur_w = {str(w.get("address") or "").lower(): w for w in watchlist.get("wallets") or [] if w.get("address")}
    prev_w = {str(w.get("address") or "").lower(): w for w in previous_watchlist.get("wallets") or [] if w.get("address")}
    rejected = {str(r.get("address") or "").lower(): r for r in scan_stats.get("rejected") or [] if r.get("address")}
    near = {str(r.get("address") or "").lower(): r for r in scan_stats.get("near_misses") or [] if r.get("address")}
    all_cands = {**rejected, **near}
    added = sorted(set(cur_w) - set(prev_w))
    removed = sorted(set(prev_w) - set(cur_w))

    # Paper-copy blocks from scanner stats
    cp_feedback = (scan_stats.get("stats") or {}).get("copy_performance_feedback") or {}
    blocks = cp_feedback.get("blocked") or cp_feedback.get("blocked_wallets") or {}
    if isinstance(blocks, list):
        blocks = {str(a).lower(): "динамический блок по нашим бумажным копиям" for a in blocks}
    for a in cp_feedback.get("dynamic_blocked_addresses") or []:
        blocks.setdefault(str(a).lower(), "динамический блок по нашим бумажным копиям (сканер)")
    for addr, reason in (blocks.items() if isinstance(blocks, dict) else []):
        nm = (all_cands.get(addr) or {}).get("name") or addr[:10]
        add("WALLET_BLOCKED_PAPER", scan_ts, f"{nm}: блок по бумажным копиям", str(reason), addr, nm, ("paper_block", scan_iso, addr, str(reason)[:60]))

    for addr in added:
        w = cur_w[addr]
        nm = w.get("name") or addr[:10]
        replacement_hint = f"; место освободил {prev_w[removed[0]].get('name', removed[0][:10])}" if len(removed) == 1 else ""
        add(
            "WALLET_ADDED", scan_ts,
            f"{nm} → в watchlist (score {(_f(w.get('score'), 0) or 0):.1f})",
            f"Состояние: {w.get('watchlist_state', 'ACTIVE')}{replacement_hint}.",
            addr, nm, ("add", scan_iso, addr), {"score": w.get("score")},
        )
    for addr in removed:
        w = prev_w[addr]
        nm = w.get("name") or addr[:10]
        cand = all_cands.get(addr) or {}
        reasons = cand.get("failed_reasons") or w.get("failed_reasons") or []
        block_r = blocks.get(addr) if isinstance(blocks, dict) else None
        why = str(block_r) if block_r else (ru_reasons(reasons) if reasons else "не попал в итоговый топ / вытеснен кандидатом выше")
        repl = f" На место зашли: {', '.join(cur_w[a].get('name', a[:10]) for a in added)}." if added else ""
        add(
            "WALLET_REMOVED", scan_ts, f"{nm} ← снят с watchlist",
            f"Причина: {why}.{repl}",
            addr, nm, ("remove", scan_iso, addr, why[:60]), {"score_before": w.get("score")},
        )

    for addr, w in cur_w.items():
        nm = w.get("name") or addr[:10]
        state = w.get("watchlist_state") or "ACTIVE"
        if state != "ACTIVE" or int(w.get("consecutive_failed_scans") or 0) > 0:
            add(
                "WALLET_GRACE", scan_ts, f"{nm}: удержан grace-периодом ({state})",
                f"Неудачных сканов подряд: {w.get('consecutive_failed_scans') or 0}. Причины: {ru_reasons(w.get('failed_reasons') or []) or 'см. метрики'}.",
                addr, nm, ("grace", scan_iso, addr, state, w.get("consecutive_failed_scans")),
            )
        old_score = _f((prev_w.get(addr) or {}).get("score"))
        new_score = _f(w.get("score"))
        if addr in prev_w and old_score is not None and new_score is not None and abs(new_score - old_score) >= 12.0:
            add(
                "WALLET_SCORE_JUMP", scan_ts, f"{nm}: score {old_score:.1f} → {new_score:.1f}",
                "Заметное изменение оценки кошелька между сканами.",
                addr, nm, ("score", scan_iso, addr, round(old_score, 1), round(new_score, 1)),
            )

    # Update wallet snapshots from scanner results (honest vs exited-only WR)
    for addr, w in {**all_cands, **cur_w}.items():
        st = w.get("stats") or {}
        cp = w.get("copyability") or {}
        prev_snap = wallets.get(addr) or {}
        nm = w.get("name") or prev_snap.get("name") or addr[:10]
        true_wr = _f(st.get("closed_win_rate"))
        ex_wr = _f(st.get("exited_only_win_rate"))
        lost_n = int(_f(st.get("unredeemed_lost_count"), 0) or 0)
        lost_usd = _f(st.get("unredeemed_lost_pnl_usd"), 0.0) or 0.0
        if true_wr is not None and ex_wr is not None and (ex_wr - true_wr >= 0.20) and lost_n >= 5:
            add(
                "ACCOUNTING_ALERT", scan_ts,
                f"{nm}: старый CLOSED-учёт завышал WR {ex_wr*100:.0f}% → честный {true_wr*100:.0f}%",
                f"Непогашенных проигрышей (REDEEMABLE_LOST): {lost_n} на ${lost_usd:,.0f}. PF: {st.get('profit_factor')}.",
                addr, nm, ("acct", scan_iso, addr, round(ex_wr, 2), round(true_wr, 2)),
            )
        in_watch = addr in cur_w
        is_near = addr in near
        has_history = addr in prev_snap and any(prev_snap.get(k) is not None for k in ("first_in_watchlist", "bot_status", "ml_true_wr_30d", "paper_n"))
        has_events = any(e.get("wallet") == addr for e in events.values())
        # Compact record for bulk-rejected candidates that never entered watchlist/bot/ML.
        if not in_watch and not is_near and not has_history and not has_events:
            wallets[addr] = {
                "address": addr,
                "name": nm,
                "profile_url": w.get("profile_url") or f"https://polymarket.com/profile/{addr}",
                "in_watchlist": False,
                "watchlist_state": "REJECTED",
                "score": _f(w.get("score")),
                "failed_reasons_ru": ru_reasons(w.get("failed_reasons") or []),
                "_priority": 3,
            }
            continue
        snap = {
            **prev_snap,
            "address": addr,
            "name": nm,
            "profile_url": w.get("profile_url") or f"https://polymarket.com/profile/{addr}",
            "in_watchlist": in_watch,
            "watchlist_state": (cur_w.get(addr) or {}).get("watchlist_state") if in_watch else ("REMOVED" if addr in prev_w else prev_snap.get("watchlist_state", "CANDIDATE")),
            "last_seen_scan": scan_iso,
            "score": _f(w.get("score"), prev_snap.get("score")),
            "failed_reasons": w.get("failed_reasons") or [],
            "failed_reasons_ru": ru_reasons(w.get("failed_reasons") or []),
            "paper_block": blocks.get(addr) if isinstance(blocks, dict) else prev_snap.get("paper_block"),
            "true_wr": true_wr if true_wr is not None else prev_snap.get("true_wr"),
            "exited_only_wr": ex_wr if ex_wr is not None else prev_snap.get("exited_only_wr"),
            "profit_factor": _f(st.get("profit_factor"), prev_snap.get("profit_factor")),
            "median_ret_pct": _f(st.get("median_closed_return_pct"), prev_snap.get("median_ret_pct")),
            "net_ev_pct": _f(st.get("conservative_net_ev_pct"), prev_snap.get("net_ev_pct")),
            "pnl_vol_pct": _f(st.get("all_time_pnl_to_volume_pct"), prev_snap.get("pnl_vol_pct")),
            "closed_n": st.get("closed_sample_size", prev_snap.get("closed_n")),
            "unredeemed_lost_count": lost_n or prev_snap.get("unredeemed_lost_count") or 0,
            "unredeemed_lost_usd": lost_usd or prev_snap.get("unredeemed_lost_usd") or 0.0,
            "open_live": cp.get("open_positions_live", prev_snap.get("open_live")),
            "same_event_legs_max": cp.get("same_event_live_legs_max", prev_snap.get("same_event_legs_max")),
            "max_horizon_h": cp.get("max_open_horizon_hours", prev_snap.get("max_horizon_h")),
            "spread_c": ((_f(cp.get("median_spread")) or 0) * 100.0) if cp.get("median_spread") is not None else prev_snap.get("spread_c"),
            "depth_2c_usd": _f(cp.get("min_depth_2c_usdc"), prev_snap.get("depth_2c_usd")),
            "first_in_watchlist": prev_snap.get("first_in_watchlist") or (scan_iso if in_watch else None),
            "_priority": 0 if in_watch else (1 if (is_near or has_events or has_history) else 2),
        }
        wallets[addr] = snap

    # ML scores: live open signals + Bayesian retire flags + honest 30d audit
    ml_wallets = (ml_scores or {}).get("wallets") or []
    total_live_sigs = 0
    total_would = 0
    skip_counter: Counter[str] = Counter()
    live_signals_view: list[dict[str, Any]] = []
    for mw in ml_wallets:
        addr = str(mw.get("address") or "").lower()
        if not addr:
            continue
        nm = mw.get("name") or addr[:10]
        snap = dict(wallets.get(addr) or {"address": addr, "name": nm})
        snap["address"] = addr
        snap["name"] = nm
        snap["profile_url"] = snap.get("profile_url") or f"https://polymarket.com/profile/{addr}"
        snap["in_watchlist"] = bool(snap.get("in_watchlist") or addr in cur_w)
        snap["watchlist_state"] = snap.get("watchlist_state") or ("REMOVED" if addr in prev_w else "ML_TRACKED")
        snap["_priority"] = min(int(snap.get("_priority", 2)), 0 if addr in cur_w else 1)
        wallets[addr] = snap
        if mw.get("error"):
            snap["ml_error"] = mw["error"]
            continue
        acc = mw.get("true_accounting_30d") or {}
        snap["ml_true_wr_30d"] = acc.get("true_win_rate")
        snap["ml_true_pf_30d"] = acc.get("true_profit_factor")
        snap["ml_unredeemed_lost_30d"] = acc.get("n_unredeemed_lost")
        pf = mw.get("paper_copy_feedback") or {}
        snap["paper_n"] = pf.get("n_closed_copies")
        snap["paper_p_ev"] = pf.get("posterior_p_positive_ev")
        snap["ml_retire"] = bool(pf.get("retire"))
        snap["ml_retire_reason"] = pf.get("reason")
        snap["ml_max_ev"] = mw.get("wallet_ml_ev_max")
        snap["ml_model_source"] = ml_scores.get("model_source")
        if pf.get("retire"):
            add(
                "ML_RETIRE", int(ml_scores.get("generated_at") or scan_ts),
                f"{nm}: ML флаг ретайра (P(EV>0)={(_f(pf.get('posterior_p_positive_ev'), 0) or 0)*100:.1f}%)",
                f"Закрытых бумажных копий: {pf.get('n_closed_copies')}. Причина: {pf.get('reason')}",
                addr, nm, ("ml_retire", addr, pf.get("n_closed_copies"), pf.get("reason")),
            )
        for s in mw.get("open_signals") or []:
            total_live_sigs += 1
            would = s.get("shadow_action") == "would_copy"
            if would:
                total_would += 1
            reasons_ru = [ru_reason(r) for r in (s.get("rail_reasons") or [])]
            for r in reasons_ru:
                skip_counter[r] += 1
            live_signals_view.append({
                "wallet": addr, "wallet_name": nm, "title": s.get("title"), "outcome": s.get("outcome"),
                "category": s.get("category"), "hours_to_end": s.get("hours_to_end"),
                "src_price": s.get("source_entry_price"), "ml_ev": s.get("ml_ev"), "p_win": s.get("p_win"),
                "action": s.get("shadow_action"), "reasons_ru": reasons_ru,
                "book": s.get("book") or {}, "top_factors": (s.get("top_factors") or [])[:3],
            })
    if ml_scores:
        top_skips = ", ".join(f"{r} ({n})" for r, n in skip_counter.most_common(3))
        add(
            "ML_SHADOW", int(ml_scores.get("generated_at") or scan_ts),
            f"Shadow-скоринг: {total_live_sigs} живых сигналов, would_copy={total_would}",
            f"Модель: {ml_scores.get('model_source')}. Топ-причины пропуска: {top_skips or 'нет'}",
            key_parts=("shadow", ml_scores.get("generated_at"), total_live_sigs, total_would),
        )

    # ML walk-forward gate summary
    wf = (challenger_report or {}).get("walk_forward") or {}
    promo = (challenger_report or {}).get("promotion") or {}
    ml_gate_view: dict[str, Any] = {}
    if promo:
        mlc = wf.get("ml_challenger") or {}
        stress = wf.get("stress_cost_ml") or {}
        ml_gate_view = {
            "decision": promo.get("decision"), "reason": promo.get("reason"),
            "n_selected": mlc.get("n_selected"), "mean_ret": mlc.get("mean_ret"),
            "total_pnl_usd": mlc.get("total_pnl_usd"), "ci95": mlc.get("ci95_mean_pnl"),
            "folds": len(wf.get("folds") or []), "oos_signals": (wf.get("signals") or {}).get("n_oos_signals"),
            "blind_ret": (wf.get("signals") or {}).get("all_buy_everything_mean_ret_filled"),
            "stress": stress,
        }
        st2 = (stress.get("plus_2c") or {}).get("mean_ret")
        add(
            "ML_GATE", int(challenger_report.get("trained_at") or scan_ts),
            f"ML гейт: {promo.get('decision')} (OOS копий {mlc.get('n_selected', 0)}, ret {(_f(mlc.get('mean_ret'), 0) or 0)*100:+.2f}%)",
            f"{promo.get('reason')}. Стресс +2¢: {st2*100:+.2f}%" if st2 is not None else str(promo.get("reason")),
            key_parts=("gate", promo.get("decision"), mlc.get("n_selected"), challenger_report.get("trained_at")),
        )

    if run_status:
        ok = run_status.get("job_status") == "success"
        add(
            "CI_RUN", _ts_from_iso(run_status.get("ts")) or scan_ts,
            f"GitHub Actions #{run_status.get('run_id')}: {'OK' if ok else run_status.get('job_status')}",
            f"SHA {str(run_status.get('sha') or '')[:8]}, событие {run_status.get('event')}. Упавшие шаги: {', '.join(run_status.get('failed_steps') or []) or '—'}",
            key_parts=("ci", run_status.get("run_id"), run_status.get("run_attempt")),
        )

    # Railway live state: paper tape, pending orders, bot retirement & logs
    paper_closed_view: list[dict[str, Any]] = []
    paper_open_view: list[dict[str, Any]] = []
    orders_view: list[dict[str, Any]] = []
    execution_mode = None
    rail_pmcw_pnl = None
    rail_w_l = ""
    if railway_state:
        execution_mode = (railway_state.get("settings") or {}).get("execution_mode")
        pmcw = railway_state.get("pmcw") or {}
        rail_pmcw_pnl = _f(pmcw.get("bot_closed_pnl_usd"), _f(pmcw.get("bot_pnl_usd")))
        rail_w_l = f"{pmcw.get('bot_win_count', 0)}W / {pmcw.get('bot_loss_count', 0)}L"
        bot_rows = list(pmcw.get("wallets") or []) + list(pmcw.get("retired_wallets") or [])
        prefix_map = {
            str(r.get("address") or "").lower()[:8]: (str(r.get("address") or "").lower(), r.get("name") or "", r)
            for r in bot_rows if str(r.get("address") or "").startswith("0x")
        }
        retired_addrs = {str(r.get("address") or "").lower() for r in pmcw.get("retired_wallets") or []}
        for addr, r in ((str(r.get("address") or "").lower(), r) for r in bot_rows):
            if not addr.startswith("0x"):
                continue
            snap = dict(wallets.get(addr) or {"address": addr, "name": r.get("name") or addr[:10]})
            snap["address"] = addr
            snap["name"] = r.get("name") or snap.get("name") or addr[:10]
            snap["profile_url"] = snap.get("profile_url") or f"https://polymarket.com/profile/{addr}"
            snap["in_watchlist"] = bool(snap.get("in_watchlist") or addr in cur_w)
            snap["bot_status"] = "RETIRED" if addr in retired_addrs else "IN_BOT"
            if snap["bot_status"] == "RETIRED" and not snap["in_watchlist"]:
                snap["watchlist_state"] = "RETIRED"
            else:
                snap["watchlist_state"] = snap.get("watchlist_state") or ("REMOVED" if addr in prev_w else "CANDIDATE")
            snap["_priority"] = min(int(snap.get("_priority", 2)), 0 if addr in cur_w else 1)
            snap["bot_closed_n"] = r.get("bot_closed_count")
            snap["bot_pnl_usd"] = r.get("bot_pnl_usd")
            for fk in ("retire_reason", "reason", "disabled_reason", "status_reason"):
                if r.get(fk):
                    snap["bot_reason"] = r.get(fk)
            prior_snap = wallets.get(addr) or {}
            already_reported = prior_snap.get("bot_status") == "RETIRED" or any(
                e.get("kind") == "BOT_RETIRED" and e.get("wallet") == addr for e in events.values()
            )
            if addr in retired_addrs and not already_reported:
                # Только переход в RETIRED: изменение PnL у уже снятого адреса
                # обновляет карточку выше, но не плодит новые стены BOT_RETIRED.
                add(
                    "BOT_RETIRED", _ts_from_iso(pmcw.get("updated_at")) or scan_ts,
                    f"{snap['name']}: в retired_wallets на Railway",
                    f"Закрыто копий: {r.get('bot_closed_count')}, PnL ${(_f(r.get('bot_pnl_usd'), 0) or 0):+.2f}. {snap.get('bot_reason') or ''}".strip(),
                    addr, snap["name"], ("bot_retired", addr),
                )
            wallets[addr] = snap

        def resolve_ref(ref: str) -> tuple[str, str]:
            rl = (ref or "").lower()
            for p8, (a, n, _) in prefix_map.items():
                if p8 in rl:
                    return a, n or a[:10]
            m = re.match(r"^(.+?)\s*\((0x[0-9a-f]{6})", ref or "")
            return ("", m.group(1)) if m else ("", ref or "")

        for o in railway_state.get("pending_orders") or []:
            if str(o.get("sleeve") or "").upper() != "PMCW":
                continue
            addr, nm = resolve_ref(str(o.get("source_ref") or ""))
            status = str(o.get("status") or "")
            kind = "PAPER_ORDER_EXPIRED" if status == "EXPIRED" else "PAPER_ORDER"
            title = f"{nm}: заявка {status} @ {(_f(o.get('limit_price'), 0) or 0)*100:.1f}¢"
            detail = f"{o.get('market_title')} ({o.get('outcome')}) — {o.get('status_note') or ''}"
            add(kind, int(_f(o.get("created_at"), scan_ts) or scan_ts), title, detail, addr, nm, ("order", o.get("id"), status))
            orders_view.append({
                "ts": o.get("created_at"), "wallet_name": nm, "title": o.get("market_title"), "outcome": o.get("outcome"),
                "limit_price": o.get("limit_price"), "budget_usd": o.get("budget_usd"),
                "status": status, "note": o.get("status_note"),
            })

        for p in railway_state.get("open_positions") or []:
            if str(p.get("sleeve") or "").upper() != "PMCW":
                continue
            addr, nm = resolve_ref(str(p.get("source_ref") or ""))
            add(
                "PAPER_OPENED", int(_f(p.get("opened_at"), scan_ts) or scan_ts),
                f"{nm}: открыта копия @ {(_f(p.get('entry_fill_price'), 0) or 0)*100:.1f}¢ (${(_f(p.get('cost_usd'), 0) or 0):.0f})",
                f"{p.get('market_title')} ({p.get('outcome')}). План выхода: {p.get('exit_plan_ru') or '—'}",
                addr, nm, ("open", p.get("id")),
            )
            paper_open_view.append({
                "opened_at": p.get("opened_at"), "wallet_name": nm, "title": p.get("market_title"),
                "outcome": p.get("outcome"), "entry_px": p.get("entry_fill_price"), "mark_px": p.get("mark_price"),
                "cost_usd": p.get("cost_usd"), "upnl": p.get("unrealized_pnl_usd"),
                "hours_left": p.get("hours_left"), "plan": p.get("exit_plan_ru"),
            })

        for p in railway_state.get("closed_positions") or []:
            if str(p.get("sleeve") or "").upper() != "PMCW":
                continue
            addr, nm = resolve_ref(str(p.get("source_ref") or ""))
            cost = _f(p.get("cost_usd"), 0.0) or 0.0
            pnl = _f(p.get("realized_pnl_usd"), 0.0) or 0.0
            ret = pnl / cost if cost > 0 else 0.0
            hold_min = ((int(_f(p.get("closed_at"), 0) or 0) - int(_f(p.get("opened_at"), 0) or 0)) / 60.0)
            kind = "PAPER_WIN" if pnl > 0 else "PAPER_LOSS"
            add(
                kind, int(_f(p.get("closed_at"), scan_ts) or scan_ts),
                f"{'WIN' if pnl > 0 else 'LOSS'} {nm}: ${pnl:+.2f} ({ret*100:+.1f}%) — {p.get('close_reason') or 'закрыто'}",
                f"{p.get('market_title')} ({p.get('outcome')}), вход {(_f(p.get('entry_fill_price'), 0) or 0)*100:.1f}¢, удержание {hold_min:.0f} мин.",
                addr, nm, ("closed", p.get("id")), {"pnl_usd": pnl, "ret_pct": ret},
            )
            paper_closed_view.append({
                "id": p.get("id"), "closed_at": p.get("closed_at"), "wallet_name": nm, "title": p.get("market_title"),
                "outcome": p.get("outcome"), "entry_px": p.get("entry_fill_price"), "mark_px": p.get("mark_price"),
                "cost_usd": cost, "pnl_usd": pnl, "ret_pct": ret, "reason": p.get("close_reason"), "hold_min": round(hold_min, 1),
            })

        for lg in railway_state.get("logs") or []:
            mod = str(lg.get("module") or "").upper()
            if "PMCW" not in mod and "ROTATION" not in mod:
                continue
            msg = str(lg.get("message") or "")
            add(
                "BOT_LOG", int(_f(lg.get("ts"), scan_ts) or scan_ts),
                f"[{mod}] {msg[:140]}",
                "" if len(msg) <= 140 else msg,
                key_parts=("log", lg.get("id")),
            )

    ev_list = sorted(events.values(), key=lambda e: (int(e.get("ts") or 0), e["event_id"]), reverse=True)
    ev_list = ev_list[:MAX_EVENTS]
    paper_closed_view.sort(key=lambda x: int(x.get("closed_at") or 0), reverse=True)
    orders_view.sort(key=lambda x: int(x.get("ts") or 0), reverse=True)

    order_rank = {"ACTIVE": 0, "GRACE": 1}
    event_addrs = {e.get("wallet") for e in ev_list if e.get("wallet")}
    for w in wallets.values():
        if w.get("address") in event_addrs:
            w["_priority"] = min(int(w.get("_priority", 3)), 1)
    wallet_list = sorted(
        wallets.values(),
        key=lambda w: (
            int(w.get("_priority", 3)),
            order_rank.get(str(w.get("watchlist_state")), 2),
            -(_f(w.get("score"), 0.0) or 0.0),
        ),
    )
    max_wl = ((watchlist.get("stats") or {}).get("max_watchlist")) or 5

    out: dict[str, Any] = {
        "schema_version": 1,
        "updated_at": dt.datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "scan_generated_at": watchlist.get("generated_at"),
        "execution_mode": execution_mode or "PAPER_L2",
        "kpis": {
            "watchlist_n": len(cur_w),
            "watchlist_max": max_wl,
            "rail_paper_pnl_usd": rail_pmcw_pnl,
            "rail_w_l": rail_w_l,
            "live_signals_n": total_live_sigs,
            "would_copy_n": total_would,
            "ci_status": (run_status or {}).get("job_status"),
            "ml_decision": ml_gate_view.get("decision"),
        },
        "ml_gate": ml_gate_view,
        "diagnostics_overall": ((challenger_report or {}).get("diagnostics") or {}).get("matrix_prematch_7d") or [],
        "paper_closed": paper_closed_view[:60],
        "paper_open": paper_open_view[:30],
        "orders": orders_view[:50],
        "live_signals": live_signals_view[:80],
        "wallets": {w["address"]: w for w in wallet_list},
        "events": ev_list,
    }
    # Hard size guard for private-repo publishing: trim oldest events if needed.
    while len(json.dumps(out, default=str)) > MAX_HISTORY_BYTES and len(out["events"]) > 200:
        out["events"] = out["events"][: int(len(out["events"]) * 0.85)]
    return out


def _fmt_usd(v: Any, signed: bool = True) -> str:
    f = _f(v)
    if f is None:
        return "—"
    return f"${f:+,.2f}" if signed else f"${f:,.2f}"


def _fmt_pct(v: Any, signed: bool = False) -> str:
    f = _f(v)
    if f is None:
        return "—"
    return f"{f*100:+.1f}%" if signed else f"{f*100:.1f}%"


def _fmt_ts(ts: Any) -> str:
    t = int(_f(ts, 0) or 0)
    return dt.datetime.fromtimestamp(t, UTC).strftime("%d.%m %H:%M") if t > 0 else "—"


_HTML_TEMPLATE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PMCW — движение, ротация и ML</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--panel2:#1c232d;--line:#2b333e;--txt:#e6edf3;--mut:#8b949e;--good:#3fb950;--bad:#f85149;--warn:#d29922;--info:#58a6ff;--chip:#212936}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif}
header{position:sticky;top:0;z-index:10;background:rgba(13,17,23,.96);border-bottom:1px solid var(--line);padding:12px 20px;backdrop-filter:blur(6px)}
.hrow{display:flex;flex-wrap:wrap;align-items:center;gap:10px;max-width:1440px;margin:0 auto}
h1{font-size:18px;margin:0 12px 0 0}.sub{color:var(--mut);font-size:12px;margin-left:auto}
main{max-width:1440px;margin:0 auto;padding:18px 20px 60px}
.badge{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11px;font-weight:700;letter-spacing:.02em;border:1px solid transparent;white-space:nowrap}
.good{background:rgba(63,185,80,.14);color:var(--good);border-color:rgba(63,185,80,.35)}
.bad{background:rgba(248,81,73,.14);color:var(--bad);border-color:rgba(248,81,73,.35)}
.warn{background:rgba(210,153,34,.15);color:var(--warn);border-color:rgba(210,153,34,.35)}
.info{background:rgba(88,166,255,.14);color:var(--info);border-color:rgba(88,166,255,.35)}
.muted{background:var(--chip);color:var(--mut);border-color:var(--line)}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px}
.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px}
.klabel{color:var(--mut);font-size:12px}.kval{font-size:22px;font-weight:700;margin-top:4px}.ksub{font-size:12px;color:var(--mut);margin-top:3px}
h2{font-size:16px;margin:22px 0 10px;display:flex;align-items:center;gap:8px}
.tblwrap{overflow-x:auto;border:1px solid var(--line);border-radius:12px;background:var(--panel)}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.04em;background:var(--panel2);position:sticky;top:0}
tr:last-child td{border-bottom:none}.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
a{color:var(--info);text-decoration:none}a:hover{text-decoration:underline}
.reason{color:var(--mut);font-size:12px;max-width:360px}.chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:4px}
.chip{font-size:11px;background:var(--chip);border:1px solid var(--line);border-radius:6px;padding:1px 6px;color:#c9d1d9}
.chip.pos{color:var(--good)}.chip.neg{color:var(--bad)}
.controls{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:8px 0 12px}
button,input,select{background:var(--panel2);color:var(--txt);border:1px solid var(--line);border-radius:8px;padding:6px 10px;font-size:12px}
button{cursor:pointer}button.active{border-color:var(--info);color:#fff;background:rgba(88,166,255,.18)}
input{min-width:220px;flex:1;max-width:340px}
.feed{display:flex;flex-direction:column;gap:8px}
.ev{display:grid;grid-template-columns:86px 92px 1fr;gap:10px;padding:10px 12px;background:var(--panel);border:1px solid var(--line);border-radius:10px;align-items:start}
.ev .time{color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}.ev .ttl{font-weight:600}.ev .det{color:var(--mut);font-size:12px;margin-top:3px;white-space:pre-wrap}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}@media(max-width:980px){.grid2{grid-template-columns:1fr}.ev{grid-template-columns:74px 1fr}.ev .kb{display:none}}
.notice{padding:10px 12px;border-left:3px solid var(--info);background:rgba(88,166,255,.07);border-radius:8px;color:#c9d1d9;font-size:12px;margin-bottom:14px}
</style>
</head>
<body>
<header><div class="hrow">
  <h1>PMCW · движение и ротация</h1>
  <span id="modeBadge" class="badge info">PAPER_L2</span>
  <span id="ciBadge" class="badge muted">CI —</span>
  <span id="mlBadge" class="badge muted">ML —</span>
  <span class="sub" id="updated"></span>
</div></header>
<main>
  <div class="notice">Бумажный контур: реальные ордера не отправляются. «Честный WR» включает непогашенные проигрыши <code>REDEEMABLE_LOST</code>; «exited WR» — то, что видел старый фильтр только по <code>CLOSED</code>. Shadow-решения ML не меняют allowlist до прохождения гейта.</div>
  <section class="kpis" id="kpis"></section>

  <h2>Кошельки: состав, честный учёт и причины статуса</h2>
  <div class="controls">
    <input id="wq" type="search" placeholder="Поиск по имени, адресу или причине…">
    <button id="wAllBtn">Показать всех кандидатов</button>
  </div>
  <div class="tblwrap"><table><thead><tr>
    <th>Кошелёк</th><th>Статус</th><th class="num">Score</th><th class="num">WR честный / exited</th><th class="num">PF</th>
    <th class="num">Скрытые лузеры</th><th class="num">Живые / ноги соб.</th><th class="num">Бумага: n · PnL · P(EV&gt;0)</th><th>Причина / примечание</th>
  </tr></thead><tbody id="walletRows"></tbody></table></div>

  <div class="grid2">
    <section>
      <h2>Бумажные копии Railway (закрытые)</h2>
      <div class="tblwrap"><table><thead><tr><th>Закрыта</th><th>Кошелёк / рынок</th><th class="num">Вход</th><th class="num">PnL</th><th>Причина выхода</th></tr></thead><tbody id="closedRows"></tbody></table></div>
      <h2>Открытые бумажные копии</h2>
      <div class="tblwrap"><table><thead><tr><th>Кошелёк / рынок</th><th class="num">Вход → марк</th><th class="num">uPnL</th><th>План выхода</th></tr></thead><tbody id="openRows"></tbody></table></div>
    </section>
    <section>
      <h2>Живые сигналы: ML EV и рейлы исполнения</h2>
      <div class="tblwrap"><table><thead><tr><th>Рынок / кошелёк</th><th class="num">До конца</th><th class="num">ML EV</th><th>Shadow-решение и почему</th></tr></thead><tbody id="sigRows"></tbody></table></div>
      <h2>Последние заявки Railway (в т.ч. EXPIRED)</h2>
      <div class="tblwrap"><table><thead><tr><th>Время</th><th>Кошелёк / рынок</th><th class="num">Лимит</th><th>Статус</th></tr></thead><tbody id="orderRows"></tbody></table></div>
    </section>
  </div>

  <h2>ML walk-forward и матрица «вход × выход» (pre-match ≤7д)</h2>
  <div class="grid2">
    <div class="panel" id="gateBox"></div>
    <div class="tblwrap"><table><thead><tr><th>Политика выхода</th><th class="num">Maker fill</th><th class="num">Maker ret/fill</th><th class="num">Maker $/сигн.</th><th class="num">Taker+1¢ ret/fill</th><th class="num">Taker+1¢ $/сигн.</th></tr></thead><tbody id="matrixRows"></tbody></table></div>
  </div>

  <h2>Лента всех событий <span class="badge muted" id="feedCount"></span></h2>
  <div class="controls" id="kindBtns"></div>
  <div class="controls">
    <input id="q" type="search" placeholder="Поиск по кошельку, рынку, причине…">
    <select id="walletFilter"><option value="">Все кошельки</option></select>
    <button id="resetBtn">Сбросить</button>
  </div>
  <section class="feed" id="feed"></section>
  <div class="controls" style="justify-content:center;margin-top:12px"><button id="moreBtn">Показать ещё</button></div>
</main>
<script id="pmcw-data" type="application/json">__DATA_JSON__</script>
<script>
const D = JSON.parse(document.getElementById('pmcw-data').textContent);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const usd = (v, sign=true) => (v===null||v===undefined||Number.isNaN(Number(v))) ? '—' : (sign&&Number(v)>0?'+':'') + '$' + Number(v).toLocaleString('ru-RU',{minimumFractionDigits:2,maximumFractionDigits:2});
const pct = (v, sign=false, d=1) => (v===null||v===undefined) ? '—' : (sign&&Number(v)>0?'+':'') + (Number(v)*100).toFixed(d) + '%';
const clsSign = v => Number(v)>0 ? 'good' : (Number(v)<0 ? 'bad' : 'muted');
const fmtTs = t => { if(!t) return '—'; const d=new Date(Number(t)*1000); return d.toLocaleString('ru-RU',{day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit',timeZone:'UTC'}); };

const k = D.kpis || {};
document.getElementById('modeBadge').textContent = D.execution_mode || 'PAPER_L2';
const ciOk = k.ci_status === 'success';
const ciB = document.getElementById('ciBadge');
ciB.textContent = 'CI: ' + (k.ci_status || 'ожидание');
ciB.className = 'badge ' + (ciOk ? 'good' : (k.ci_status ? 'bad' : 'muted'));
const mlB = document.getElementById('mlBadge');
mlB.textContent = 'ML: ' + (k.ml_decision || 'нет данных');
mlB.className = 'badge ' + (k.ml_decision === 'PROMOTE_CHALLENGER' ? 'good' : 'info');
document.getElementById('updated').textContent = 'Обновлено: ' + (D.updated_at || '—') + ' · время в ленте UTC';

const g = D.ml_gate || {};
const st2 = g.stress && g.stress.plus_2c ? g.stress.plus_2c.mean_ret : null;
document.getElementById('kpis').innerHTML = [
  ['Watchlist', `${k.watchlist_n ?? 0} / ${k.watchlist_max ?? 5}`, 'активных и grace-кошельков', 'info'],
  ['Бумажный PnL PMCW', usd(k.rail_paper_pnl_usd), k.rail_w_l || '—', clsSign(k.rail_paper_pnl_usd)],
  ['Живые сигналы', String(k.live_signals_n ?? 0), `would_copy: ${k.would_copy_n ?? 0}`, 'info'],
  ['ML OOS return/fill', pct(g.mean_ret, true), `${g.n_selected ?? 0} копий · ${g.folds ?? 0} фолда`, clsSign(g.mean_ret)],
  ['ML при +2¢ стрессе', pct(st2, true), `+1¢: ${pct(g.stress?.plus_1c?.mean_ret,true)} · +3¢: ${pct(g.stress?.plus_3c?.mean_ret,true)}`, clsSign(st2)],
  ['Слепое копирование OOS', pct(g.blind_ret, true), `${g.oos_signals ?? 0} OOS-сигналов`, clsSign(g.blind_ret)],
].map(([l,v,s,c]) => `<div class="card"><div class="klabel">${esc(l)}</div><div class="kval ${c}">${esc(v)}</div><div class="ksub">${esc(s)}</div></div>`).join('');

const walletNames = {}, walletList = Object.values(D.wallets || {});
walletList.forEach(w => { walletNames[w.address] = w.name; });
let showAllWallets = false;
const wqEl = document.getElementById('wq'), wAllBtn = document.getElementById('wAllBtn');
const extraCount = walletList.filter(w => Number(w._priority ?? 3) >= 2).length;
wAllBtn.textContent = `Показать всех кандидатов (+${extraCount})`;
wAllBtn.onclick = () => { showAllWallets = !showAllWallets; wAllBtn.classList.toggle('active', showAllWallets); wAllBtn.textContent = showAllWallets ? 'Скрыть отклонённых кандидатов' : `Показать всех кандидатов (+${extraCount})`; renderWallets(); };
wqEl.oninput = renderWallets;
function renderWallets() {
  const q = wqEl.value.trim().toLowerCase();
  const rows = walletList.filter(w => {
    if (q) return `${w.name} ${w.address} ${w.failed_reasons_ru || ''} ${w.watchlist_state || ''}`.toLowerCase().includes(q);
    return showAllWallets || Number(w._priority ?? 3) <= 1;
  });
  document.getElementById('walletRows').innerHTML = rows.map(w => {
    const stCls = w.in_watchlist ? (w.watchlist_state === 'ACTIVE' ? 'good' : 'warn') : (w.bot_status === 'RETIRED' || w.ml_retire ? 'bad' : 'muted');
    const stTxt = w.in_watchlist ? (w.watchlist_state || 'ACTIVE') : (w.watchlist_state || w.bot_status || 'CANDIDATE');
    const gap = (w.exited_only_wr !== null && w.exited_only_wr !== undefined && w.true_wr !== null && w.true_wr !== undefined) ? (w.exited_only_wr - w.true_wr) : 0;
    const wrCell = `${esc(pct(w.true_wr))} / <span class="${gap>=0.2?'bad':''}">${esc(w.exited_only_wr!=null ? pct(w.exited_only_wr) : '—')}</span>` + (gap>=0.2 ? '<div class="ksub bad">завышение старого учёта</div>' : '');
    const pev = w.paper_p_ev;
    const note = w.paper_block || (w.ml_retire ? 'ML ретайр: ' + (w.ml_retire_reason || '') : '') || w.failed_reasons_ru || w.bot_reason || (w.in_watchlist ? 'проходит фильтры' : '—');
    return `<tr>
      <td><a href="${esc(w.profile_url)}" target="_blank" rel="noopener">${esc(w.name)}</a><div class="ksub">${esc((w.address||'').slice(0,10))}…</div></td>
      <td><span class="badge ${stCls}">${esc(stTxt)}</span>${w.bot_status ? `<div class="ksub">Railway: ${esc(w.bot_status)}</div>` : ''}</td>
      <td class="num">${w.score!=null ? Number(w.score).toFixed(1) : '—'}</td>
      <td class="num">${wrCell}</td>
      <td class="num">${w.profit_factor!=null ? esc(w.profit_factor) : '—'}</td>
      <td class="num ${Number(w.unredeemed_lost_usd)<0?'bad':''}">${w.unredeemed_lost_count ? `${esc(w.unredeemed_lost_count)} · ${esc(usd(-Math.abs(w.unredeemed_lost_usd||0)))}` : '0'}</td>
      <td class="num">${esc(w.open_live ?? '—')} / ${esc(w.same_event_legs_max ?? '—')}</td>
      <td class="num">${esc(w.bot_closed_n ?? w.paper_n ?? '—')} · <span class="${clsSign(w.bot_pnl_usd)}">${esc(w.bot_pnl_usd!=null?usd(w.bot_pnl_usd):'—')}</span> · <span class="${pev!=null&&pev<0.15?'bad':''}">${esc(pev!=null?pct(pev):'—')}</span></td>
      <td class="reason">${esc(note)}</td>
    </tr>`;
  }).join('') || '<tr><td colspan="9">Нет кошельков по фильтру</td></tr>';
}
renderWallets();

document.getElementById('closedRows').innerHTML = (D.paper_closed || []).map(p => `<tr>
  <td class="num">${esc(fmtTs(p.closed_at))}</td>
  <td><b>${esc(p.wallet_name)}</b><div class="ksub">${esc(p.title)} · ${esc(p.outcome)} · ${esc(p.hold_min)} мин</div></td>
  <td class="num">${p.entry_px!=null?(p.entry_px*100).toFixed(1)+'¢':'—'}</td>
  <td class="num"><span class="badge ${p.pnl_usd>0?'good':'bad'}">${p.pnl_usd>0?'W':'L'} ${esc(usd(p.pnl_usd))}</span><div class="ksub">${esc(pct(p.ret_pct,true))}</div></td>
  <td class="reason">${esc(p.reason || '—')}</td></tr>`).join('') || '<tr><td colspan="5">Пока нет закрытых копий</td></tr>';

document.getElementById('openRows').innerHTML = (D.paper_open || []).map(p => `<tr>
  <td><b>${esc(p.wallet_name)}</b><div class="ksub">${esc(p.title)} · ${esc(p.outcome)}</div></td>
  <td class="num">${(p.entry_px*100).toFixed(1)}¢ → ${(p.mark_px*100).toFixed(1)}¢</td>
  <td class="num ${clsSign(p.upnl)}">${esc(usd(p.upnl))}</td>
  <td class="reason">${esc(p.plan || '—')}${p.hours_left!=null?` <span class="ksub">(осталось ${Number(p.hours_left).toFixed(1)}ч)</span>`:''}</td></tr>`).join('') || '<tr><td colspan="4">Нет открытых бумажных копий</td></tr>';

document.getElementById('sigRows').innerHTML = (D.live_signals || []).map(s => {
  const ok = s.action === 'would_copy';
  const chips = (s.reasons_ru || []).map(r => `<span class="chip neg">${esc(r)}</span>`).join('') || '<span class="chip">рейлы пройдены</span>';
  const fac = (s.top_factors || []).map(f => `<span class="chip ${f.delta_ev>=0?'pos':'neg'}">${esc(f.feature)} ${f.delta_ev>=0?'+':''}${Number(f.delta_ev).toFixed(3)}</span>`).join('');
  return `<tr><td><b>${esc(s.wallet_name)}</b><div class="ksub">${esc(s.title)} · ${esc(s.outcome)} · ${esc(s.category)}</div></td>
  <td class="num">${s.hours_to_end!=null?Number(s.hours_to_end).toFixed(1)+'ч':'—'}</td>
  <td class="num ${clsSign(s.ml_ev)}">${esc(pct(s.ml_ev,true,2))}</td>
  <td><span class="badge ${ok?'good':'muted'}">${ok?'WOULD COPY':'SKIP'}</span><div class="chips">${chips}</div>${fac?`<div class="chips">${fac}</div>`:''}</td></tr>`;
}).join('') || '<tr><td colspan="4">Нет живых сигналов в этом срезе</td></tr>';

document.getElementById('orderRows').innerHTML = (D.orders || []).slice(0,25).map(o => {
  const c = o.status === 'FILLED' ? 'good' : (o.status === 'EXPIRED' ? 'muted' : 'warn');
  return `<tr><td class="num">${esc(fmtTs(o.ts))}</td><td><b>${esc(o.wallet_name)}</b><div class="ksub">${esc(o.title)} · ${esc(o.outcome)}</div></td>
  <td class="num">${o.limit_price!=null?(o.limit_price*100).toFixed(1)+'¢':'—'}</td><td><span class="badge ${c}">${esc(o.status)}</span><div class="ksub">${esc(o.note || '')}</div></td></tr>`;
}).join('') || '<tr><td colspan="4">Нет заявок</td></tr>';

document.getElementById('gateBox').innerHTML = `
  <div style="display:flex;gap:8px;align-items:center;margin-bottom:8px"><span class="badge info">${esc(g.decision || '—')}</span><b>Почему allowlist пока не переключается</b></div>
  <div class="ksub" style="color:#c9d1d9;margin-bottom:8px">${esc(g.reason || '—')}</div>
  <div class="ksub">OOS: ${esc(g.folds ?? 0)} фолда · ${esc(g.oos_signals ?? 0)} сигналов · выбрано ${esc(g.n_selected ?? 0)} · PnL ${esc(usd(g.total_pnl_usd))} · 95% CI ${g.ci95 ? '['+usd(g.ci95[0])+', '+usd(g.ci95[1])+']' : '—'}</div>
  <div class="ksub" style="margin-top:6px">Гейт требует: ≥60 OOS-копий, нижняя граница 95% CI &gt; 0, плюс при +2¢ стрессе, лучше blind и правил, деградация ≤10% к чемпиону.</div>`;

document.getElementById('matrixRows').innerHTML = (D.diagnostics_overall || []).map(r => `<tr>
  <td><code>${esc(r.policy)}</code></td><td class="num">${r.maker_fill_pct!=null?r.maker_fill_pct+'%':'—'}</td>
  <td class="num ${clsSign(r.maker_ret_fill)}">${esc(pct(r.maker_ret_fill,true,2))}</td>
  <td class="num ${clsSign(r.maker_pnl_sig)}">${esc(usd(r.maker_pnl_sig))}</td>
  <td class="num ${clsSign(r['taker+1c_ret_fill'])}">${esc(pct(r['taker+1c_ret_fill'],true,2))}</td>
  <td class="num ${clsSign(r['taker+1c_pnl_sig'])}">${esc(usd(r['taker+1c_pnl_sig']))}</td></tr>`).join('') || '<tr><td colspan="6">Отчёт появится после первого train</td></tr>';

const KINDS = __KINDS_JSON__;
let activeKind = '', shown = 80;
const qEl = document.getElementById('q'), wfEl = document.getElementById('walletFilter');
const allAddrs = Array.from(new Set([...Object.keys(D.wallets||{}), ...(D.events||[]).map(e=>e.wallet).filter(Boolean)]));
wfEl.innerHTML = '<option value="">Все кошельки</option>' + allAddrs.map(a => `<option value="${esc(a)}">${esc(walletNames[a] || a.slice(0,10))}</option>`).join('');
const groups = [['', 'Все'], ['Ротация', 'Ротация'], ['Копии', 'Копии'], ['Заявки', 'Заявки'], ['ML', 'ML'], ['CI', 'CI'], ['Алерты', 'Алерты'], ['Логи бота', 'Логи бота']];
document.getElementById('kindBtns').innerHTML = groups.map(([g,l]) => `<button data-g="${g}" class="${g===''?'active':''}">${l}</button>`).join('');
document.querySelectorAll('#kindBtns button').forEach(b => b.onclick = () => {
  activeKind = b.dataset.g; shown = 80;
  document.querySelectorAll('#kindBtns button').forEach(x => x.classList.toggle('active', x === b));
  renderFeed();
});
qEl.oninput = () => { shown = 80; renderFeed(); };
wfEl.onchange = () => { shown = 80; renderFeed(); };
document.getElementById('resetBtn').onclick = () => { qEl.value=''; wfEl.value=''; activeKind=''; shown=80; document.querySelectorAll('#kindBtns button').forEach(x=>x.classList.toggle('active', x.dataset.g==='')); renderFeed(); };
document.getElementById('moreBtn').onclick = () => { shown += 100; renderFeed(); };

function renderFeed() {
  const q = qEl.value.trim().toLowerCase(), wa = wfEl.value;
  const filtered = (D.events || []).filter(e => {
    const [label, tone] = KINDS[e.kind] || [e.kind, 'muted'];
    if (activeKind && label !== activeKind) return false;
    if (wa && e.wallet !== wa) return false;
    if (q && !(`${e.title} ${e.detail} ${e.wallet_name} ${e.wallet}`.toLowerCase().includes(q))) return false;
    return true;
  });
  document.getElementById('feedCount').textContent = `${Math.min(shown, filtered.length)} из ${filtered.length}`;
  document.getElementById('feed').innerHTML = filtered.slice(0, shown).map(e => {
    const [label, tone] = KINDS[e.kind] || [e.kind, 'muted'];
    return `<div class="ev"><div class="time">${esc(fmtTs(e.ts))}</div><div class="kb"><span class="badge ${tone}">${esc(label)}</span></div>
      <div><div class="ttl"><span class="badge ${tone}" style="margin-right:6px">${esc(label)}</span>${esc(e.title)}</div>${e.detail?`<div class="det">${esc(e.detail)}</div>`:''}</div></div>`;
  }).join('') || '<div class="panel">Событий по фильтру нет</div>';
  document.getElementById('moreBtn').style.display = filtered.length > shown ? '' : 'none';
}
renderFeed();
</script>
</body>
</html>
"""


def render_html(data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).replace("</", "<\\/")
    kinds = json.dumps(KIND_META, ensure_ascii=False, separators=(",", ":"))
    return _HTML_TEMPLATE.replace("__DATA_JSON__", payload).replace("__KINDS_JSON__", kinds)


def render_markdown(data: dict[str, Any]) -> str:
    k = data.get("kpis") or {}
    g = data.get("ml_gate") or {}
    lines = [
        "# PMCW — движение и ротация",
        "",
        f"Обновлено: **{data.get('updated_at')}** | Режим: `{data.get('execution_mode')}` | CI: **{k.get('ci_status') or '—'}**",
        f"Watchlist: **{k.get('watchlist_n')}/{k.get('watchlist_max')}** | Бумажный PnL PMCW: **{_fmt_usd(k.get('rail_paper_pnl_usd'))}** ({k.get('rail_w_l') or '—'}) | ML гейт: **{g.get('decision') or '—'}**",
        "",
        "## Кошельки",
        "",
        "| Кошелёк | Статус | Score | WR честный / exited | PF | Скрытые лузеры | Бумага PnL | P(EV>0) | Причина |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    all_w = list((data.get("wallets") or {}).values())
    main_w = [w for w in all_w if int(w.get("_priority", 3)) <= 1]
    if len(all_w) > len(main_w):
        lines.append(f"\n_Ниже — watchlist, кошельки бота/ML/near-misses и кошельки с событиями ({len(main_w)}); ещё {len(all_w)-len(main_w)} отклонённых кандидатов есть в `rotation.json` и `DASHBOARD.html` (кнопка «Показать всех кандидатов»)._\n")
    for w in main_w:
        st = w.get("watchlist_state") if w.get("in_watchlist") else (w.get("watchlist_state") or w.get("bot_status") or "CANDIDATE")
        note = w.get("paper_block") or (f"ML ретайр: {w.get('ml_retire_reason')}" if w.get("ml_retire") else "") or w.get("failed_reasons_ru") or w.get("bot_reason") or ""
        lines.append(
            f"| {w.get('name')} | {st} | {w.get('score') if w.get('score') is not None else '—'} | "
            f"{_fmt_pct(w.get('true_wr'))} / {_fmt_pct(w.get('exited_only_wr'))} | {w.get('profit_factor') if w.get('profit_factor') is not None else '—'} | "
            f"{w.get('unredeemed_lost_count') or 0} ({_fmt_usd(-abs(w.get('unredeemed_lost_usd') or 0)) if w.get('unredeemed_lost_count') else '$0'}) | "
            f"{_fmt_usd(w.get('bot_pnl_usd'))} | {_fmt_pct(w.get('paper_p_ev'))} | {note[:90]} |"
        )
    lines += ["", "## Последние 25 событий", ""]
    for e in (data.get("events") or [])[:25]:
        label = KIND_META.get(e["kind"], (e["kind"], ""))[0]
        lines.append(f"- `{_fmt_ts(e.get('ts'))} UTC` **[{label}]** {e['title']}" + (f" — {e['detail']}" if e.get("detail") else ""))
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan-dir", default=".scan-output")
    ap.add_argument("--ml-dir", default=".ml-output")
    ap.add_argument("--state-dir", default=".ml-state/data")
    ap.add_argument("--scores-file", default=None, help="Override scores JSON (e.g. fresh signals_hourly.json)")
    ap.add_argument("--history-in", default=None, help="Previous rotation.json (downloaded from private repo)")
    ap.add_argument("--history-out", default=".ml-output/rotation.json")
    ap.add_argument("--html-out", default=".ml-output/DASHBOARD.html")
    ap.add_argument("--md-out", default=".ml-output/DASHBOARD.md")
    ap.add_argument("--state-url", default="https://polyquant-autopilot-production.up.railway.app/api/state")
    ap.add_argument("--offline", action="store_true", help="Do not fetch Railway /api/state")
    args = ap.parse_args()

    scan_dir, ml_dir, state_dir = Path(args.scan_dir), Path(args.ml_dir), Path(args.state_dir)
    hist = None
    if args.history_in:
        hist = _load(Path(args.history_in), None)
    if hist is None:
        hist = _load(Path(args.history_out), None)

    railway = None
    if not args.offline and args.state_url:
        try:
            import requests

            r = requests.get(args.state_url, timeout=15)
            r.raise_for_status()
            railway = r.json()
        except Exception as exc:
            print(f"[rotation] WARNING: /api/state unavailable: {exc}")

    data = build_rotation(
        history=hist,
        watchlist=_load(scan_dir / "watchlist.json", {}) or {},
        previous_watchlist=_load(scan_dir / "previous-watchlist.json", {}) or {},
        scan_stats=_load(scan_dir / "scan_stats.json", {}) or {},
        ml_scores=(
            _load(Path(args.scores_file), None)
            if args.scores_file
            else (_load(ml_dir / "ml_scores.json", None) or _load(ml_dir / "signals_hourly.json", None))
        ),
        challenger_report=_load(state_dir / "challenger" / "report.json", None),
        run_status=_load(ml_dir / "run_status.json", None),
        railway_state=railway,
    )
    for out_p in (Path(args.history_out), Path(args.html_out), Path(args.md_out)):
        out_p.parent.mkdir(parents=True, exist_ok=True)
    Path(args.history_out).write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    Path(args.html_out).write_text(render_html(data), encoding="utf-8")
    Path(args.md_out).write_text(render_markdown(data), encoding="utf-8")
    print(f"[rotation] wallets={len(data['wallets'])} events={len(data['events'])} -> {args.html_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
