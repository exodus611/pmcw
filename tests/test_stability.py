import datetime as dt

from scanner import stabilize_watchlist

NOW = int(dt.datetime(2026, 12, 5, tzinfo=dt.timezone.utc).timestamp())
CONFIG = {"max_watchlist": 5, "watchlist_policy": {"grace_days": 10, "replacement_min_score_gain": 5, "replacement_min_relative_gain_pct": 10, "max_new_per_run": 2}}


def wallet(address, score, passed=True):
    return {"address": address, "name": address, "score": score, "passed": passed, "failed_reasons": [] if passed else ["month pnl"]}


def previous(*rows):
    return {"wallets": list(rows)}


def test_healthy_current_wallet_is_not_replaced():
    rows = stabilize_watchlist([wallet("old", 75), wallet("new", 99)], previous(wallet("old", 80)), CONFIG, NOW)
    assert {r["address"] for r in rows} == {"old", "new"}


def full_with(*rows):
    return previous(*rows, *[wallet(f"filler{i}", 95) for i in range(5 - len(rows))])


def test_grace_period_delays_replacement():
    old = wallet("old", 70, False)
    rows = stabilize_watchlist([old, wallet("new", 99)], full_with(wallet("old", 70)), CONFIG, NOW)
    assert "old" in {r["address"] for r in rows}
    assert "new" not in {r["address"] for r in rows}
    assert next(r for r in rows if r["address"] == "old")["watchlist_state"] == "GRACE"
    # После 10 дней можно заменить, но не более двух новых адресов за прогон.
    rows = stabilize_watchlist([wallet("old", 70, False), wallet("new", 99)], previous(*rows), CONFIG, NOW + 11 * 86400)
    assert "new" in {r["address"] for r in rows}
    assert "old" not in {r["address"] for r in rows}


def test_replacement_requires_absolute_and_relative_advantage():
    old = wallet("old", 80, False)
    old["grace_since"] = "2026-11-01T00:00:00Z"
    rows = stabilize_watchlist([wallet("old", 80, False), wallet("new", 84)], full_with(old), CONFIG, NOW)
    assert "old" in {r["address"] for r in rows}
    assert "new" not in {r["address"] for r in rows}
    rows = stabilize_watchlist([wallet("old", 80, False), wallet("new", 88)], full_with(old), CONFIG, NOW)
    assert "new" in {r["address"] for r in rows}
    assert "old" not in {r["address"] for r in rows}


def test_missing_observation_is_not_a_failure():
    old = wallet("old", 70)
    rows = stabilize_watchlist([wallet("new", 99)], previous(old), CONFIG, NOW + 365 * 86400)
    assert {r["address"] for r in rows} == {"old", "new"}
    assert "watchlist_state" not in next(r for r in rows if r["address"] == "old")


def test_new_wallets_are_rate_limited():
    rows = stabilize_watchlist([wallet(str(i), 90 - i) for i in range(5)], previous(), CONFIG, NOW)
    assert len(rows) == 2


def test_structural_filter_removes_wallet_without_grace():
    old = wallet("old", 90)
    fresh = wallet("old", 89, False)
    fresh["failed_reasons"] = ["too_many_open_positions"]
    config = {"max_watchlist": 5, "watchlist_policy": {"hard_filter_codes": ["too_many_open_positions"]}}
    rows = stabilize_watchlist([fresh, wallet("new", 80)], {"wallets": [old]}, config, NOW)
    assert "old" not in {r["address"] for r in rows}
    assert "new" in {r["address"] for r in rows}


def test_open_position_metrics_ignore_expired():
    from scanner import fetch_open_position_metrics
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()
    past = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat()

    class Client:
        def api(self, endpoint, params):
            assert endpoint == "positions"
            return {"data": [
                {"end_date": future, "current_value": 100},
                {"end_date": past, "current_value": 50},
            ], "next_cursor": None}

    metrics = fetch_open_position_metrics(Client(), "0xabc")
    assert metrics["open_positions_api"] == 2
    assert metrics["open_positions_live"] == 1
    assert metrics["open_positions_expired"] == 1
    assert metrics["open_positions_value_usd"] == 100
    assert 47 < metrics["max_open_horizon_hours"] < 49
