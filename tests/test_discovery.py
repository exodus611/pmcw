"""Discovery трейдеров из коротких рынков не зависит от leaderboard."""

import scanner


class FakeClient:
    def __init__(self):
        self.market_calls = []
        self.trade_calls = []

    def get(self, url, params):
        self.market_calls.append((url, params))
        return [
            {"conditionId": "0xc1", "endDate": "2026-12-07T00:00:00Z"},
            {"conditionId": "0xc2", "endDate": "2026-12-08T00:00:00Z"},
        ]

    def api(self, path, params):
        assert path == "trades"
        self.trade_calls.append(params)
        if params["condition"] == "0xc1":
            return {"data": [
                {"proxy_wallet": "0xaaa", "side": "BUY", "size": 100, "price": 0.5, "name": "A"},
                {"proxy_wallet": "0xbbb", "side": "BUY", "size": 100, "price": 0.5, "name": "B"},
                {"proxy_wallet": "0xccc", "side": "SELL", "size": 100, "price": 0.5, "name": "C"},
            ]}
        return {"data": [
            {"proxy_wallet": "0xaaa", "side": "BUY", "size": 100, "price": 0.5, "name": "A"},
            {"proxy_wallet": "0xccc", "side": "SELL", "size": 100, "price": 0.5, "name": "C"},
        ]}


def test_short_horizon_discovery_requires_repeated_buys_across_markets():
    client = FakeClient()
    config = {
        "gamma_base": "https://gamma.example",
        "short_horizon_discovery": {
            "enabled": True,
            "pages": 1,
            "markets_limit": 300,
            "horizon_days": 7,
            "trades_per_market": 100,
            "min_buys": 2,
            "min_markets": 2,
            "min_volume_usdc": 100,
            "max_candidates": 10,
        },
    }

    rows = scanner.discover_short_horizon_traders(client, config)

    assert [row["address"] for row in rows] == ["0xaaa"]
    assert rows[0]["discovery_source"] == "short_horizon_markets"
    assert rows[0]["discovery_buys"] == 2
    assert rows[0]["discovery_markets"] == 2
    assert rows[0]["discovery_win_sum"] == 100.0
    assert client.market_calls[0][0] == "https://gamma.example/markets"
    assert client.market_calls[0][1]["closed"] == "false"
    assert len(client.trade_calls) == 2


def test_closed_position_metrics_measure_trade_quality():
    rows = [
        {"realized_pnl": 100},
        {"realized_pnl": -50},
        {"total_pnl": 25},
        {"realized_pnl": -25},
        {"realized_pnl": None},
    ]
    metrics = scanner.closed_position_metrics(rows)
    assert metrics["closed_sample_size"] == 4
    assert metrics["closed_win_rate"] == 0.5
    assert metrics["avg_closed_pnl_usd"] == 12.5
    assert metrics["median_closed_pnl_usd"] == 0.0
    assert metrics["profit_factor"] == 1.67
    assert metrics["gross_win_usd"] == 125.0
    assert metrics["gross_loss_usd"] == 75.0


def test_blocked_wallet_is_rejected_without_api_calls():
    class NoCalls:
        def api(self, *args, **kwargs):
            raise AssertionError("blocked wallet must not be scanned")

    address = "0x" + "d" * 40
    result = scanner.evaluate_candidate(
        NoCalls(),
        {"address": address, "names": ["bad"]},
        {
            "filters": {},
            "blocked_addresses": {address: "poor paper copy results"},
        },
    )
    assert result["passed"] is False
    assert result["failed_reasons"] == ["blocked_address"]
    assert result["blocked_reason"] == "poor paper copy results"


def test_copy_performance_feedback_blocks_only_sustained_losers(monkeypatch):
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "pmcw": {
                    "wallets": [
                        {"address": "0x" + "a" * 40, "bot_closed_count": 5, "bot_pnl_usd": -6.0},
                        {"address": "0x" + "b" * 40, "bot_closed_count": 1, "bot_pnl_usd": -6.0},
                        {"address": "0x" + "c" * 40, "bot_closed_count": 8, "bot_pnl_usd": 2.0},
                    ],
                    "retired_wallets": [
                        {"address": "0x" + "d" * 40, "bot_closed_count": 5, "bot_pnl_usd": -26.29},
                    ],
                }
            }

    monkeypatch.setattr(scanner.requests, "get", lambda *args, **kwargs: Response())
    blocked, error = scanner.fetch_copy_performance_blocks(
        {
            "copy_performance_feedback": {
                "enabled": True,
                "state_url": "https://example.invalid/state",
                "min_closed_copies": 5,
                "clip_usd": 10.0,
                "max_return_pct": -0.10,
            }
        }
    )
    assert error is None
    assert set(blocked) == {"0x" + "a" * 40, "0x" + "d" * 40}
    assert "return -12.0%" in blocked["0x" + "a" * 40]
