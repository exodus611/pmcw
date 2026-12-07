"""Regression tests for Data API v2 pagination, hidden losers and early copy blocks."""

import datetime as dt

import scanner


def test_extract_next_cursor_supports_v2_envelope_and_legacy():
    assert scanner.extract_next_cursor({"pagination": {"next_cursor": "abc"}}) == "abc"
    assert scanner.extract_next_cursor({"next_cursor": "legacy"}) == "legacy"
    assert scanner.extract_next_cursor({"pagination": {"next_cursor": None}}) is None


def test_settled_positions_include_unredeemed_losers_and_dedupe():
    calls = []

    class Client:
        def api(self, path, params):
            assert path == "positions"
            calls.append(params["status"])
            if params["status"] == "CLOSED":
                return {
                    "data": [
                        {"condition_id": "c1", "token_id": "t1", "realized_pnl": 100.0, "total_pnl": 100.0, "last_event_at": 300},
                        {"condition_id": "c2", "token_id": "t2", "realized_pnl": 100.0, "total_pnl": 100.0, "last_event_at": 200},
                    ],
                    "pagination": {"next_cursor": None},
                }
            assert params["status"] == "REDEEMABLE_LOST"
            assert params["sort_by"] == "TIMESTAMP"
            return {
                "data": [
                    # realized_pnl ~0 (never redeemed for $0); true loss is in total_pnl
                    {"condition_id": "c3", "token_id": "t3", "realized_pnl": 0.0, "total_pnl": -150.0, "last_event_at": 400},
                    {"condition_id": "c4", "token_id": "t4", "realized_pnl": -5.0, "total_pnl": -150.0, "last_event_at": 100},
                    # duplicate of partially-sold closed row c1 must not double count
                    {"condition_id": "c1", "token_id": "t1", "realized_pnl": 90.0, "total_pnl": 100.0, "last_event_at": 300},
                ],
                "pagination": {"next_cursor": None},
            }

    merged, diag = scanner.fetch_settled_closed_positions(Client(), "0xabc", 100)
    metrics = scanner.closed_position_metrics(merged)
    assert calls == ["CLOSED", "REDEEMABLE_LOST"]
    assert len(merged) == 4
    assert metrics["closed_sample_size"] == 4
    assert metrics["closed_win_rate"] == 0.5
    assert metrics["profit_factor"] == 0.67
    assert diag["exited_only_win_rate"] == 1.0
    assert diag["unredeemed_lost_count"] == 2
    assert diag["unredeemed_lost_pnl_usd"] == -200.0


def test_early_bayes_blocks_loss_streak_before_five_closed(monkeypatch):
    addr = "0x13d95965cda650390fce572d53da417368b49d81"

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "pmcw": {
                    "wallets": [{"address": addr, "bot_closed_count": 3, "bot_pnl_usd": -22.8}],
                    "retired_wallets": [],
                },
                "closed_positions": [
                    {"sleeve": "PMCW", "source_ref": f"fg ({addr[:8]})", "cost_usd": 10.0, "realized_pnl_usd": -7.6, "closed_at": 30},
                    {"sleeve": "PMCW", "source_ref": f"fg ({addr[:8]})", "cost_usd": 10.0, "realized_pnl_usd": -7.5, "closed_at": 20},
                    {"sleeve": "PMCW", "source_ref": f"fg ({addr[:8]})", "cost_usd": 10.0, "realized_pnl_usd": -7.7, "closed_at": 10},
                ],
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
                "early_bayes": {"enabled": True, "min_closed_copies": 2, "max_prob_positive_ev": 0.15, "max_consecutive_losses": 3},
            }
        }
    )
    assert error is None
    assert addr in blocked
    assert "consecutive losses" in blocked[addr]


def test_open_positions_skip_redeemable_and_count_same_event_legs():
    future = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)).isoformat()

    class Client:
        def api(self, endpoint, params):
            return {
                "data": [
                    {"end_date": future, "current_value": 10, "token_id": "t1", "event_id": 7, "redeemable": False},
                    {"end_date": future, "current_value": 10, "token_id": "t2", "event_id": 7, "redeemable": False},
                    {"end_date": future, "current_value": 0, "token_id": "t3", "event_id": 8, "redeemable": True},
                ],
                "pagination": {"next_cursor": None},
            }

    m = scanner.fetch_open_position_metrics(Client(), "0xabc")
    assert m["open_positions_live"] == 2
    assert m["open_positions_expired"] == 1
    assert m["same_event_live_legs_max"] == 2
    assert m["live_token_ids"] == ["t1", "t2"]
