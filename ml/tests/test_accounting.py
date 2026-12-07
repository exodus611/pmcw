from pmcw_ml.accounting import fetch_true_position_stats, summarize_positions


def _row(cid, tid, bucket, total_pnl, price=0.0, realized=0.0, ts=1796500000):
    return {
        "condition_id": cid,
        "token_id": tid,
        "_bucket": bucket,
        "total_pnl": total_pnl,
        "current_price": price,
        "realized_pnl": realized,
        "last_event_at": ts,
    }


def test_hidden_unredeemed_losers_crush_naive_win_rate():
    rows = [
        _row("0x01", "t1", "CLOSED", 100.0, price=0.0),
        _row("0x02", "t2", "CLOSED", 100.0, price=0.0),
        _row("0x03", "t3", "REDEEMABLE_LOST", -150.0, price=0.0),
        _row("0x04", "t4", "REDEEMABLE_LOST", -150.0, price=0.0),
    ]
    closed_only = summarize_positions(rows[:2])
    assert closed_only.win_rate == 1.0
    full = summarize_positions(rows)
    assert full.n_total == 4
    assert full.win_rate == 0.5
    assert abs(full.profit_factor - (200.0 / 300.0)) < 1e-9
    assert full.net_pnl == -100.0


def test_redeemable_and_lost_overlap_deduplicated():
    lost = _row("0x03", "t3", "REDEEMABLE_LOST", -150.0)
    dup = _row("0x03", "t3", "REDEEMABLE", -150.0)
    stats = summarize_positions([lost, dup])
    assert stats.n_total == 1
    assert stats.duplicates_removed == 1
    assert stats.net_pnl == -150.0


def test_partial_sell_then_settle_prefers_settled_total_row():
    closed_part = _row("0x05", "t5", "CLOSED", -45.0, realized=-45.0)
    settled_full = _row("0x05", "t5", "REDEEMABLE_LOST", -1571.0, realized=-45.0)
    stats = summarize_positions([closed_part, settled_full])
    assert stats.n_total == 1
    assert stats.net_pnl == -1571.0


def test_fetch_passes_explicit_timestamp_sort_for_closed():
    calls = []

    class FakeClient:
        def paginate_positions(self, user, status, sort_by, limit_cap):
            calls.append((status, sort_by))
            return [], False

    fetch_true_position_stats(FakeClient(), "0xabc")
    assert ("CLOSED", "TIMESTAMP") in calls
    assert ("REDEEMABLE_LOST", "TIMESTAMP") in calls
