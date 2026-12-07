"""Tests for Railway-aligned maker/taker entry, TP45/SL75 exits, PIT drift, and v2 cursor safety."""

from __future__ import annotations

import math
import time

from pmcw_ml.backfill import PriceSeries, _simulate_copy_labels
from pmcw_ml.config import PipelineConfig
from pmcw_ml.polymarket_api import PolymarketClient
from pmcw_ml.score import _reconstruct_open_episodes


def _ps(points: list[tuple[int, float]]) -> PriceSeries:
    return PriceSeries([{"timestamp": t, "price": p, "resolution_seconds": 1} for t, p in points])


def test_walk_exit_tp_sl_order_and_mirror():
    ps = _ps([(0, 0.50), (200, 0.80), (300, 0.10), (36100, 1.0)])
    tp = 0.50 * 1.45  # 0.725
    sl = 0.50 * 0.25  # 0.125
    ex_px, exit_ts, reason = ps.walk_exit(
        fill_t=100, hard_end_t=36100, entry_px=0.50, tp_px=tp, sl_px=sl,
        time_stop_t=100 + 9 * 3600, mirror_sell_t=250, exit_slip=0.01,
    )
    assert reason == "take_profit"
    assert exit_ts == 200
    assert abs(ex_px / 0.50 - 1.0 - 0.45) < 1e-9

    ps_loss = _ps([(0, 0.50), (150, 0.12), (400, 1.0)])
    ex_px2, _, reason2 = ps_loss.walk_exit(
        fill_t=100, hard_end_t=36100, entry_px=0.50, tp_px=tp, sl_px=sl,
        time_stop_t=100 + 9 * 3600, mirror_sell_t=None, exit_slip=0.01,
    )
    assert reason2 == "stop_loss"
    assert abs(ex_px2 / 0.50 - 1.0 - (0.11 / 0.50 - 1.0)) < 1e-9


def test_simulate_copy_labels_maker_vs_taker_and_no_leak_drift():
    cfg = PipelineConfig(slippage_stress_cents=(1, 2, 3))
    # Decision at 1012. Last known price <= 1012 is 0.50 at t=1010.
    # Next bar at 1200 jumps to 0.55 (future!) then 0.60; settles at 1.0.
    ps_up = _ps([(1000, 0.50), (1010, 0.50), (1200, 0.55), (1300, 0.60), (30000, 1.0)])
    labels = _simulate_copy_labels(
        series=ps_up, t=1000, decision_ts=1012, src_price=0.50, final_price=1.0,
        resolved_at=36100, end_ref_ts=36100, source_full_sell_ts=None, cfg=cfg,
    )
    assert labels is not None
    # Feature drift must NOT see the future 0.55 bar at t=1200.
    assert abs(labels["drift_delay_c"] - 0.0) < 1e-9
    assert abs(labels["meta_exec_ref_price"] - 0.55) < 1e-9
    assert labels["maker_filled"] == 0
    assert math.isnan(labels.get("ret__maker__railway", float("nan")))
    assert math.isnan(labels.get("ret__taker_s1__railway", float("nan")))  # +5c > 1.8c slippage cap

    # Dip through maker limit (0.50 - 0.5c = 0.495) at t=1020 -> maker fills at 0.50, then TP at 0.80.
    ps_dip = _ps([(1000, 0.50), (1012, 0.50), (1020, 0.48), (1500, 0.80), (30000, 1.0)])
    labels_b = _simulate_copy_labels(
        series=ps_dip, t=1000, decision_ts=1012, src_price=0.50, final_price=1.0,
        resolved_at=36100, end_ref_ts=36100, source_full_sell_ts=None, cfg=cfg,
    )
    assert labels_b["maker_filled"] == 1
    assert abs(labels_b["ret__maker__railway"] - 0.45) < 1e-9
    assert abs(labels_b["ret__taker_s1__railway"] - 0.45) < 1e-9
    assert math.isnan(labels_b.get("ret__taker_s2__railway", float("nan")))  # +2c exceeds 1.8c taker cap


def test_v2_trades_pagination_restates_user_and_rejects_foreign_rows(tmp_path):
    client = PolymarketClient(cache_path=str(tmp_path / "cache.sqlite"))
    calls = []

    def fake_request(method, base, path, params=None, **kwargs):
        calls.append(dict(params))
        cur = (params or {}).get("cursor")
        if cur is None:
            return {
                "data": [
                    {"proxy_wallet": "0xabc", "timestamp": 200, "id": 1},
                    {"proxy_wallet": "0xabc", "timestamp": 199, "id": 2},
                ],
                "pagination": {"next_cursor": "page2"},
            }
        return {
            "data": [
                {"proxy_wallet": "0xevil", "timestamp": 198, "id": 3},
                {"proxy_wallet": "0xabc", "timestamp": 197, "id": 4},
            ],
            "pagination": {"next_cursor": None},
        }

    client._request_json = fake_request  # type: ignore[method-assign]
    rows = client.get_user_trades("0xABC", max_rows=10)
    assert len(calls) == 2
    assert calls[1]["user"].lower() == "0xabc"
    assert calls[1]["cursor"] == "page2"
    assert [r["id"] for r in rows] == [1, 2, 4]


def test_open_positions_exclude_expired_and_redeemable():
    now = int(time.time())
    rows = [
        {"token_id": "live", "current_size": 10, "avg_price": 0.5, "redeemable": False, "end_date": "2099-01-01", "condition_id": "c1", "event_id": 1, "last_event_at": now - 60},
        {"token_id": "expired", "current_size": 10, "avg_price": 0.5, "redeemable": False, "end_date": "2020-01-01", "condition_id": "c2", "event_id": 2},
        {"token_id": "redeem", "current_size": 10, "avg_price": 0.5, "redeemable": True, "end_date": "2099-01-01", "condition_id": "c3", "event_id": 3},
    ]

    class FakeClient:
        def paginate_positions(self, user, status, sort_by="TIMESTAMP", limit_cap=1000):
            assert status == "OPEN"
            return rows, False

    eps = _reconstruct_open_episodes(FakeClient(), "0xabc", [], {}, now_ts=now)
    assert [e.token_id for e in eps] == ["live"]
