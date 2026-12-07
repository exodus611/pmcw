from pmcw_ml.backfill import PriceSeries
from pmcw_ml.bayesian import BetaPrior
from pmcw_ml.features import (
    MarketInfo,
    attach_point_in_time_wallet_features,
    reconstruct_episodes,
)


def _mi(tid, cid, final_price, resolved_at):
    return MarketInfo(
        token_id=tid, condition_id=cid, event_id="ev1", title="Test",
        outcome="Yes", category="esports", final_price=final_price,
        resolved_at=resolved_at, event_start_ts=900,
        event_end_ts=(resolved_at + 3600) if resolved_at is not None else None,
    )


def _trade(tid, side, size, price, ts):
    return {"token_id": tid, "side": side, "size": size, "price": price, "timestamp": ts}


def test_averaging_down_and_unredeemed_settlement_loss():
    trades = [
        _trade("tokA", "SELL", 300.0, 0.02, 1300),  # newest first (as API returns)
        _trade("tokA", "BUY", 100.0, 0.25, 1200),
        _trade("tokA", "BUY", 100.0, 0.38, 1100),
        _trade("tokA", "BUY", 100.0, 0.52, 1000),
    ]
    markets = {"tokA": _mi("tokA", "0x0a", None, None)}
    closed, meta = reconstruct_episodes("0xw", trades, markets)
    assert len(closed) == 1
    ep = closed[0]
    assert ep.adds == 2
    assert ep.avgdown_adds == 2
    assert ep.close_reason == "sold"
    # Spent 52+38+25 = 115, sold all 300 shares at 0.02 = 6.00
    assert abs(ep.pnl_usdc - (6.00 - 115.0)) < 1e-9

    # If held to settlement at 0.0 without ever redeeming -> still counted as a loss!
    trades_hold = [t for t in trades if t["side"] == "BUY"]
    markets_res = {"tokA": _mi("tokA", "0x0a", 0.0, 2000)}
    closed2, _ = reconstruct_episodes("0xw", trades_hold, markets_res)
    assert len(closed2) == 1
    assert closed2[0].close_reason == "settled"
    assert closed2[0].pnl_usdc == -115.0
    assert closed2[0].known_ts == 2000


def test_point_in_time_stats_exclude_future_and_tie_outcomes():
    trades = [
        _trade("tokC", "BUY", 100.0, 0.20, 3000),   # future big win (+800), settles at 5000
        _trade("tokB", "BUY", 100.0, 0.50, 2000),   # current signal token
        _trade("tokA", "BUY", 100.0, 0.50, 1000),   # past loss (-50), settles at 1500
    ]
    markets = {
        "tokA": _mi("tokA", "0x0a", 0.0, 1500),
        "tokB": _mi("tokB", "0x0b", 1.0, 2500),
        "tokC": _mi("tokC", "0x0c", 1.0, 5000),
    }
    closed, meta = reconstruct_episodes("0xw", trades, markets)
    rows = [
        {"signal_ts": 1500, "name": "exact_tie_must_exclude"},
        {"signal_ts": 2000, "name": "after_loss_before_win"},
        {"signal_ts": 5000, "name": "tie_with_big_win"},
        {"signal_ts": 5001, "name": "after_big_win"},
    ]
    attach_point_in_time_wallet_features(
        "0xw", closed, rows, meta["first_trade_ts"], 1, BetaPrior()
    )
    by_name = {r["name"]: r for r in rows}
    assert by_name["exact_tie_must_exclude"]["w_n_closed"] == 0
    assert by_name["after_loss_before_win"]["w_n_closed"] == 1
    assert by_name["after_loss_before_win"]["w_wr_raw"] == 0.0
    assert by_name["after_loss_before_win"]["w_pf_capped"] == 0.0
    assert by_name["tie_with_big_win"]["w_n_closed"] == 2
    assert by_name["after_big_win"]["w_n_closed"] == 3
    assert by_name["after_big_win"]["w_wr_raw"] > 0.5


def test_price_series_stop_gap_and_no_future_momentum():
    pts = [
        {"timestamp": 1000, "price": 0.50, "resolution_seconds": 300},
        {"timestamp": 1300, "price": 0.52, "resolution_seconds": 300},
        {"timestamp": 1600, "price": 0.30, "resolution_seconds": 300},
        {"timestamp": 1900, "price": 0.10, "resolution_seconds": 300},
    ]
    ps = PriceSeries(pts)
    assert ps.at_or_before(1200) == 0.50
    assert ps.at_or_after(1201) == 0.52
    assert ps.at_or_before(1100, max_age_s=50) is None
    # Entry 0.52 with 25% stop -> stop_px = 0.39; first hit at 0.30 fills at 0.30 (gap-aware).
    hit = ps.first_stop_hit(after_t=1300, before_t=2000, stop_px=0.39)
    assert hit == 0.30
