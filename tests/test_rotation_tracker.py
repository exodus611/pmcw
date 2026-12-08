"""Tests for idempotent rotation ledger, Russian reason rendering and self-contained HTML."""

import json

import rotation_tracker as rt


def _base_inputs():
    prev = {
        "generated_at": "2026-12-06T04:00:00Z",
        "wallets": [
            {"address": "0xaaa", "name": "alice", "score": 74.0, "watchlist_state": "ACTIVE"},
            {"address": "0xbbb", "name": "bob", "score": 71.0, "watchlist_state": "ACTIVE"},
        ],
    }
    cur = {
        "generated_at": "2026-12-07T04:00:00Z",
        "stats": {"max_watchlist": 5},
        "wallets": [
            {"address": "0xaaa", "name": "alice", "score": 78.0, "watchlist_state": "ACTIVE",
             "stats": {"closed_win_rate": 0.55, "exited_only_win_rate": 1.0, "profit_factor": 1.2, "closed_sample_size": 100, "unredeemed_lost_count": 45, "unredeemed_lost_pnl_usd": -28907.93},
             "copyability": {"open_positions_live": 2, "same_event_live_legs_max": 1}},
            {"address": "0xccc", "name": "carol", "score": 82.5, "watchlist_state": "ACTIVE", "stats": {}, "copyability": {}},
        ],
    }
    stats = {
        "generated_at": "2026-12-07T04:00:05Z",
        "rejected": [{"address": "0xbbb", "name": "bob", "score": 61.0, "failed_reasons": ["low_profit_factor", "long_open_position"]}],
        "near_misses": [],
        "stats": {"copy_performance_feedback": {"dynamic_blocked_count": 1, "dynamic_blocked_addresses": ["0xBBB"]}},
    }
    ml = {
        "generated_at": 1796600000,
        "model_source": "challenger_shadow_unpromoted",
        "wallets": [
            {
                "address": "0xbbb", "name": "bob",
                "true_accounting_30d": {"true_win_rate": 0.3, "true_profit_factor": 0.8, "n_unredeemed_lost": 50},
                "paper_copy_feedback": {"n_closed_copies": 5, "posterior_p_positive_ev": 0.106, "retire": True, "reason": "cumulative_copy_return_<=-50%"},
                "wallet_ml_ev_max": -0.2,
                "open_signals": [
                    {"title": "BTC $60k", "outcome": "Yes", "category": "crypto", "hours_to_end": 598.2, "source_entry_price": 0.5,
                     "ml_ev": -0.3, "p_win": 0.4, "shadow_action": "skip",
                     "rail_reasons": ["already_holds_same_event_leg", "horizon_598h>max_168h", "depth_2c_$1<$100"],
                     "top_factors": [{"feature": "w_pf_capped", "delta_ev": -0.2}]}
                ],
            }
        ],
    }
    rail = {
        "settings": {"execution_mode": "PAPER_L2"},
        "pmcw": {
            "bot_closed_pnl_usd": -24.46, "bot_win_count": 4, "bot_loss_count": 6,
            "wallets": [{"address": "0xaaa", "name": "alice", "bot_closed_count": 2, "bot_pnl_usd": 1.17}],
            "retired_wallets": [{"address": "0xbbb", "name": "bob", "bot_closed_count": 5, "bot_pnl_usd": -26.29}],
        },
        "pending_orders": [
            {"id": 11, "created_at": 1796591103, "sleeve": "PMCW", "source_ref": "bob (0xbbb000)", "market_title": "Bills -8.5",
             "outcome": "Yes", "limit_price": 0.51, "budget_usd": 10, "status": "EXPIRED", "status_note": "Не исполнено за TTL"},
            {"id": 11, "created_at": 1796591103, "sleeve": "PMCW", "source_ref": "bob (0xbbb000)", "market_title": "Bills -8.5",
             "outcome": "Yes", "limit_price": 0.51, "budget_usd": 10, "status": "EXPIRED", "status_note": "Не исполнено за TTL"},
        ],
        "open_positions": [],
        "closed_positions": [
            {"id": 186, "sleeve": "PMCW", "source_ref": "alice (0xaaa000)", "market_title": "Packers win", "outcome": "Yes",
             "opened_at": 1796539357, "closed_at": 1796620744, "entry_fill_price": 0.5494, "cost_usd": 10.0,
             "realized_pnl_usd": 4.35, "close_reason": "Авто-Тейк +45%"},
        ],
        "logs": [{"id": 5, "ts": 1796582813, "module": "PMCW", "message": "Исполнен ордер @45.00¢"}],
    }
    return prev, cur, stats, ml, rail


def test_rotation_events_and_idempotency():
    prev, cur, stats, ml, rail = _base_inputs()
    d1 = rt.build_rotation(None, cur, prev, stats, ml, {"promotion": {"decision": "SHADOW_ONLY", "reason": "n<60"}, "walk_forward": {}}, None, rail)
    d2 = rt.build_rotation(d1, cur, prev, stats, ml, {"promotion": {"decision": "SHADOW_ONLY", "reason": "n<60"}, "walk_forward": {}}, None, rail)
    assert len(d1["events"]) == len(d2["events"])
    kinds = {e["kind"] for e in d1["events"]}
    assert {"WALLET_ADDED", "WALLET_REMOVED", "ACCOUNTING_ALERT", "ML_RETIRE", "PAPER_ORDER_EXPIRED", "PAPER_WIN", "BOT_RETIRED", "ML_GATE"} <= kinds
    # Exactly one EXPIRED event for order id=11 despite duplicate input rows.
    assert sum(e["kind"] == "PAPER_ORDER_EXPIRED" for e in d1["events"]) == 1
    removed = next(e for e in d1["events"] if e["kind"] == "WALLET_REMOVED")
    assert "динамический блок по нашим бумажным копиям" in removed["detail"]
    assert "carol" in removed["detail"]  # replacement named
    bob = d1["wallets"]["0xbbb"]
    assert bob["watchlist_state"] == "RETIRED"
    assert bob["paper_block"]
    # Bulk-rejected candidates stay compact while near-misses / ML / bot stay full.
    stats["rejected"].append({"address": "0xddd", "name": "dave", "score": 40.0, "failed_reasons": ["too_young"]})
    d3 = rt.build_rotation(None, cur, prev, stats, None, None, None, None)
    assert d3["wallets"]["0xddd"]["_priority"] == 3
    assert d3["wallets"]["0xddd"]["failed_reasons_ru"] == "слишком молодой кошелёк"
    sig = d1["live_signals"][0]
    assert "горизонт 598ч > лимита 168ч" in sig["reasons_ru"]
    assert "глубина ±2¢ $1 < $100" in sig["reasons_ru"]


def test_html_is_self_contained_and_escapes_script_close():
    prev, cur, stats, ml, rail = _base_inputs()
    ml["wallets"][0]["open_signals"][0]["title"] = "</script><script>alert(1)</script>"
    d = rt.build_rotation(None, cur, prev, stats, ml, None, None, rail)
    doc = rt.render_html(d)
    assert "<script>alert(1)</script>" not in doc
    assert "https://" not in doc.replace("https://polymarket.com/profile/", "")
    md = rt.render_markdown(d)
    assert "Ротация" in md or "Копии" in md
    json.dumps(d)  # JSON-serializable


def test_history_size_guard_trims_oldest_events():
    prev, cur, stats, ml, rail = _base_inputs()
    big_hist = {
        "wallets": {},
        "events": [
            {"event_id": f"e{i}", "kind": "BOT_LOG", "ts": 1700000000 + i, "title": "x" * 900, "detail": "y" * 900, "wallet": "", "wallet_name": ""}
            for i in range(1500)
        ],
    }
    d = rt.build_rotation(big_hist, cur, prev, stats, ml, None, None, rail)
    assert len(json.dumps(d)) <= rt.MAX_HISTORY_BYTES + 50_000
    assert len(d["events"]) >= 200


def test_already_retired_wallet_pnl_change_does_not_emit_new_bot_retired():
    import copy
    prev, cur, stats, ml, rail = _base_inputs()
    rep = {"promotion": {"decision": "SHADOW_ONLY", "reason": "n<60"}, "walk_forward": {}}
    d1 = rt.build_rotation(None, cur, prev, stats, ml, rep, None, rail)
    n1 = sum(1 for e in d1["events"] if e["kind"] == "BOT_RETIRED" and e["wallet"] == "0xbbb")
    assert n1 == 1

    cur2 = copy.deepcopy(cur)
    cur2["generated_at"] = "2026-12-07T07:00:00Z"
    rail2 = copy.deepcopy(rail)
    rail2["pmcw"]["updated_at"] = "2026-12-07T07:00:00Z"
    rail2["pmcw"]["retired_wallets"][0]["bot_pnl_usd"] = -27.10
    d2 = rt.build_rotation(d1, cur2, cur, stats, ml, rep, None, rail2)
    n2 = sum(1 for e in d2["events"] if e["kind"] == "BOT_RETIRED" and e["wallet"] == "0xbbb")
    assert n2 == 1, [e["title"] for e in d2["events"] if e["kind"] == "BOT_RETIRED"]
    assert d2["wallets"]["0xbbb"]["bot_pnl_usd"] == -27.10
