"""Owner gate: meaningful net % per trade after costs, not WR / raw $ median.

Grounded in live Data API v2 rows for TuotuoGood (2026-12-07):
  avg_price=0.9551, total_size=2786.47, total_pnl=+22.4518 -> +0.8435%
  avg_price=0.9742, total_size=4590.58, total_pnl=+80.5135 -> +1.8002%
Note: `total_cost_usdc` on an already CLOSED row is ~fees only (current_size=0),
so episode cost basis is `total_size * avg_price`, never `total_cost_usdc`.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import scanner

REPO = Path(__file__).resolve().parents[1]
NOW = scanner.now_ts()
FUTURE = scanner.iso_utc(NOW + 48 * 3600)


def _base_config() -> dict:
    cfg = json.loads((REPO / "config.json").read_text(encoding="utf-8"))
    cfg = copy.deepcopy(cfg)
    cfg["filters"]["min_median_hold_hours"] = 0.0
    return cfg


def _closed_rows(kind: str) -> tuple[list[dict], list[dict]]:
    closed: list[dict] = []
    lost: list[dict] = []
    if kind == "tuotuo_like":
        # 55 tiny wins (+$1.20 on $95 = +1.26%) + 5 losses (-$95): WR 91.7%, PF ~2.5+
        for i in range(55):
            closed.append({
                "condition_id": f"c{i}", "token_id": f"t{i}",
                "avg_price": 0.95, "total_size": 100.0, "current_size": 0.0,
                "total_cost_usdc": 0.0004, "realized_pnl": 1.20, "total_pnl": 1.20,
                "percent_realized_pnl": 1.2632,
                "first_entry_at": NOW - (i + 2) * 7200, "last_event_at": NOW - (i + 2) * 7200 + 3600,
            })
        for i in range(5):
            lost.append({
                "condition_id": f"l{i}", "token_id": f"lt{i}", "_pos_status": "REDEEMABLE_LOST",
                "avg_price": 0.95, "total_size": 20.0, "current_size": 20.0,
                "realized_pnl": 0.0, "total_pnl": -19.0,
                "first_entry_at": NOW - (i + 2) * 7200, "last_event_at": NOW - (i + 2) * 3600,
            })
    else:
        # 54 wins +$23.10 on $60 (+38.5%) + 6 settled losers -$60 (-100%).
        for i in range(54):
            closed.append({
                "condition_id": f"c{i}", "token_id": f"t{i}",
                "avg_price": 0.50, "total_size": 120.0, "current_size": 0.0,
                "total_cost_usdc": 0.0, "realized_pnl": 23.10, "total_pnl": 23.10,
                "percent_realized_pnl": 38.5,
                "first_entry_at": NOW - (i + 2) * 7200, "last_event_at": NOW - (i + 2) * 7200 + 3600,
            })
        for i in range(6):
            lost.append({
                "condition_id": f"l{i}", "token_id": f"lt{i}",
                "avg_price": 0.50, "total_size": 120.0, "current_size": 120.0,
                "realized_pnl": 0.0, "total_pnl": -60.0,
                "first_entry_at": NOW - (i + 2) * 7200, "last_event_at": NOW - (i + 2) * 3600,
            })
    return closed, lost


class FakeClient:
    def __init__(self, kind: str, realized: float, volume: float, costless: bool = False):
        self.closed, self.lost = _closed_rows(kind)
        if costless:
            for r in self.closed + self.lost:
                r.pop("avg_price", None)
                r.pop("total_size", None)
                r.pop("percent_realized_pnl", None)
        self.realized = realized
        self.volume = volume
        self.request_count = 0
        ts0 = NOW - 30 * 3600
        self.trades = [
            {
                "transaction_hash": f"0x{i:064x}", "condition_id": f"mc{i % 20}", "token_id": f"mt{i % 20}",
                "outcome_index": 0, "title": f"Team {i % 20} vs Rival", "side": "BUY",
                "size": 100.0, "price": 0.50, "timestamp": ts0 + i * 1800,
            }
            for i in range(60)
        ]

    def api(self, path: str, params: dict) -> dict:
        self.request_count += 1
        if path == "positions":
            st = params["status"]
            if st == "OPEN":
                return {"data": [
                    {"end_date": FUTURE, "current_value": 60.0, "token_id": "live1", "event_id": 1, "redeemable": False},
                    {"end_date": FUTURE, "current_value": 40.0, "token_id": "live2", "event_id": 2, "redeemable": False},
                ], "next_cursor": None}
            if st == "CLOSED":
                return {"data": copy.deepcopy(self.closed), "next_cursor": None}
            return {"data": copy.deepcopy(self.lost), "next_cursor": None}
        if path == "user-stats":
            return {"data": {
                "all_time_pnl": {
                    "realized_pnl": self.realized, "volume_usdc": self.volume, "trade_count": 450,
                    "biggest_win": min(500.0, self.realized * 0.1), "wallet_income": 0.0,
                },
                "trades": 90, "join_date": NOW - 200 * 86400,
            }}
        if path == "leaderboard":
            p = params.get("time_period")
            return {"data": {"rank_pnl": 10 if p == "all" else None, "pnl": self.realized * (0.4 if p == "month" else 0.15)}}
        if path == "user-pnl":
            return {"data": {"points": [
                {"realized_pnl": self.realized * k / 10.0, "unrealized_pnl": 0.0} for k in range(11)
            ]}}
        if path == "trades":
            return {"data": copy.deepcopy(self.trades), "next_cursor": None}
        raise AssertionError(f"unexpected api path {path}")

    def book(self, token_id: str) -> dict:
        return {"bids": [{"price": "0.49", "size": "500"}], "asks": [{"price": "0.50", "size": "500"}]}


def test_v2_episode_cost_basis_matches_percent_realized_pnl():
    rows = [
        {"avg_price": 0.9551, "total_size": 2786.47, "current_size": 0.0, "total_cost_usdc": 0.000431,
         "realized_pnl": 22.4518, "total_pnl": 22.4518, "percent_realized_pnl": 0.8435},
        {"avg_price": 0.9742, "total_size": 4590.58, "current_size": 0.0, "total_cost_usdc": 0.613598,
         "realized_pnl": 80.5135, "total_pnl": 80.5135, "percent_realized_pnl": 1.8002},
    ]
    r0 = scanner.position_return(rows[0])
    r1 = scanner.position_return(rows[1])
    assert r0 is not None and abs(r0 * 100.0 - 0.8435) < 0.01
    assert r1 is not None and abs(r1 * 100.0 - 1.8002) < 0.01
    m = scanner.closed_position_metrics(rows)
    assert m["return_sample_size"] == 2
    assert m["return_coverage"] == 1.0
    assert 1.2 < m["median_closed_return_pct"] < 1.5
    assert m["tiny_gain_share"] == 1.0
    assert m["median_payoff_multiple"] < 1.1


def test_high_wr_low_return_scalper_is_rejected():
    cfg = _base_config()
    client = FakeClient("tuotuo_like", realized=11057.82, volume=1199389.11)
    res = scanner.evaluate_candidate(client, {"address": "0x" + "52" * 20, "names": ["TuotuoGood"]}, cfg)
    s = res["stats"]
    assert s["all_time_pnl_to_volume_pct"] == 0.92
    assert s["closed_win_rate"] >= 0.90
    assert s["median_closed_return_pct"] < 2.0
    assert res["passed"] is False
    assert {"low_return_per_trade", "scalp_tiny_gains", "low_pnl_to_volume", "non_positive_stress_ev"} <= set(res["failed_reasons"])


def test_meaningful_return_wallet_passes_after_plus_2c_stress():
    cfg = _base_config()
    client = FakeClient("meaningful", realized=36524.0, volume=159728.0)
    res = scanner.evaluate_candidate(client, {"address": "0x" + "46" * 20, "names": ["HighConviction"]}, cfg)
    s = res["stats"]
    assert s["all_time_pnl_to_volume_pct"] == 22.87
    assert s["median_closed_return_pct"] == 38.5
    assert s["conservative_net_ev_pct"] > 0.0
    assert res["passed"] is True, res["failed_reasons"]
    assert s["conservative_net_ev_pct"] is not None


def test_missing_cost_basis_fails_closed_instead_of_dollar_only_pass():
    cfg = _base_config()
    client = FakeClient("meaningful", realized=36524.0, volume=159728.0, costless=True)
    res = scanner.evaluate_candidate(client, {"address": "0x" + "77" * 20, "names": ["UnknownBasis"]}, cfg)
    assert res["passed"] is False
    assert set(res["failed_reasons"]) & {"return_sample_too_small", "return_history_incomplete"}
