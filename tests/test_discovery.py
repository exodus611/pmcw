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
