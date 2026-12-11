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


# --- Anti-churn replay (06-07.12: primm 4x/29m, quqqq 9m, ZZXZZ 2h58m) ---

def live_policy():
    import copy
    import json
    from pathlib import Path
    cfg = json.loads((Path(__file__).resolve().parents[1] / "config.json").read_text(encoding="utf-8"))
    return copy.deepcopy(cfg)


def test_open_positions_near_zero_dust_is_not_live_risk():
    from scanner import fetch_open_position_metrics
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).isoformat()

    class Client:
        def api(self, endpoint, params):
            return {"data": [
                {"end_date": future, "current_value": 35.0, "cur_price": 0.50, "token_id": "real", "redeemable": False},
                {"end_date": future, "current_value": 0.01, "cur_price": 0.001, "token_id": "dead1", "redeemable": False},
                {"end_date": future, "current_value": 0.30, "cur_price": 0.005, "token_id": "dead2", "redeemable": False},
            ], "next_cursor": None}

    m = fetch_open_position_metrics(Client(), "0xabc", {"min_live_position_value_usd": 1.0, "dust_price_ceiling": 0.02})
    assert m["open_positions_live"] == 1
    assert m["open_positions_dust"] == 2
    assert m["live_token_ids"] == ["real"]


def test_snapshot_open_count_codes_do_not_hard_evict_under_live_config():
    cfg = live_policy()
    for code in ("no_live_open_positions", "too_many_open_positions", "long_open_position"):
        old = wallet("0xzzxzz", 72)
        fresh = wallet("0xzzxzz", 72, False)
        fresh["failed_reasons"] = [code]
        rows = stabilize_watchlist([fresh], previous(old), cfg, NOW)
        assert "0xzzxzz" in {r["address"] for r in rows}, code
        rows2 = stabilize_watchlist([fresh], previous(*rows), cfg, NOW + 1800)
        assert "0xzzxzz" in {r["address"] for r in rows2}, code


def test_removed_wallet_cannot_reenter_within_cooldown():
    cfg = live_policy()
    prev = previous(wallet("0xother", 80))
    prev["recently_removed"] = {"0xprimm": dt.datetime.fromtimestamp(NOW - 7 * 60, dt.timezone.utc).isoformat()}
    rows = stabilize_watchlist([wallet("0xprimm", 95)], prev, cfg, NOW)
    assert "0xprimm" not in {r["address"] for r in rows}
    # After cooldown expires the same strong candidate may enter a vacant slot.
    prev2 = previous(wallet("0xother", 80))
    prev2["recently_removed"] = {"0xprimm": dt.datetime.fromtimestamp(NOW - 25 * 3600, dt.timezone.utc).isoformat()}
    rows2 = stabilize_watchlist([wallet("0xprimm", 95)], prev2, cfg, NOW)
    assert "0xprimm" in {r["address"] for r in rows2}


def test_daily_change_cap_blocks_eleven_flips():
    cfg = live_policy()
    recent = dt.datetime.fromtimestamp(NOW - 3600, dt.timezone.utc).isoformat()
    prev = previous(wallet("0xkeep", 80))
    prev["change_log"] = [
        {"ts": recent, "added": ["0xa"], "removed": ["0xb"]},
        {"ts": recent, "added": ["0xc"], "removed": ["0xd"]},
    ]
    rows = stabilize_watchlist([wallet("0xnew1", 99), wallet("0xnew2", 98)], prev, cfg, NOW)
    assert {r["address"] for r in rows} == {"0xkeep"}


def test_write_outputs_emits_single_line_change_summary_and_cooldown(tmp_path):
    import json
    from scanner import write_outputs
    cfg = live_policy()
    prev = {
        "generated_at": dt.datetime.fromtimestamp(NOW - 3600, dt.timezone.utc).isoformat(),
        "wallets": [{**wallet("0x" + "13" * 20, 70), "name": "fg383dgjdflk2", "stats": {}}],
    }
    new_row = wallet("0x" + "46" * 20, 86)
    new_row.update({"name": "HighConviction", "stats": {"median_closed_return_pct": 27.0, "conservative_net_ev_pct": 22.1}, "copyability": {}})
    old_fresh = wallet("0x" + "13" * 20, 70, False)
    old_fresh.update({"name": "fg383dgjdflk2", "failed_reasons": ["blocked_address"], "stats": {}, "copyability": {}})
    write_outputs(tmp_path, [new_row, old_fresh], {"evaluated": 2, "passed": 1}, cfg, previous=prev)
    out = json.loads((tmp_path / "watchlist.json").read_text(encoding="utf-8"))
    assert out["change_summary_ru"] and len(out["change_summary_ru"]) <= 1
    line = out["change_summary_ru"][0]
    assert "HighConviction" in line and "27.0%" in line and "\n" not in line
    assert "0x" + "13" * 20 in out["recently_removed"]
    assert len(out["change_log"]) == 1


def test_tracked_wallet_with_zero_live_snapshot_keeps_economics_and_prior_score(monkeypatch):
    import importlib.util
    from pathlib import Path
    import scanner as sc
    spec = importlib.util.spec_from_file_location("nrg_fixtures", Path(__file__).with_name("test_net_return_gate.py"))
    nrg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nrg)
    FakeClient, _base_config = nrg.FakeClient, nrg._base_config
    cfg = _base_config()
    client = FakeClient("meaningful", realized=36524.0, volume=159728.0)
    orig_api = client.api

    def api_no_live(path, params):
        if path == "positions" and params.get("status") == "OPEN":
            return {"data": [], "next_cursor": None}
        return orig_api(path, params)

    client.api = api_no_live
    cand = {"address": "0x" + "46" * 20, "names": ["HighConviction"], "discovery_source": "previous_watchlist", "previous_score": 81.5}
    res = sc.evaluate_candidate(client, cand, cfg)
    assert res["stats"].get("median_closed_return_pct") == 38.5
    assert "no_live_open_positions" in res["failed_reasons"]
    assert res["score"] >= 65.0

def test_qualified_wallet_fills_empty_slot_even_when_old_grace_expired():
    old=wallet('old',90,False)
    old['grace_since']='2026-11-01T00:00:00Z'
    rows=stabilize_watchlist([wallet('old',90,False),wallet('new',70)],previous(old),CONFIG,NOW)
    assert {r['address'] for r in rows}=={'old','new'}


def test_expired_grace_wallet_does_not_get_evicted_by_slot_truncation():
    cfg={'max_watchlist':2,'watchlist_policy':{'grace_days':10,'max_new_per_run':2,'max_changes_per_day':2}}
    old=wallet('old',90,False);old['grace_since']='2026-11-01T00:00:00Z'
    rows=stabilize_watchlist([wallet('old',90,False),wallet('new',70),wallet('new2',69)],previous(old),cfg,NOW)
    assert {r['address'] for r in rows}=={'old','new'}
