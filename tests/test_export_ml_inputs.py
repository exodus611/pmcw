"""Tests for scanner -> pmcw-ml input export bridge."""

from export_ml_inputs import build_candidates, extract_paper_copies


def test_build_candidates_unions_watchlist_and_retired():
    current = {"wallets": [{"address": "0xAAA", "name": "alice"}]}
    previous = {"wallets": [{"address": "0xaaa", "name": "alice_old"}], "retired_wallets": [{"address": "0xBBB", "name": "bob"}]}
    pmcw_state = {
        "wallets": [{"address": "0xccc", "name": "carol"}],
        "retired_wallets": [{"address": "0xddd", "name": "dave"}],
    }
    cands = build_candidates(current, previous, pmcw_state)
    addrs = {c["address"] for c in cands}
    assert addrs == {"0xaaa", "0xbbb", "0xccc", "0xddd"}


def test_extract_paper_copies_maps_short_source_ref_and_skips_other_sleeves():
    fg = "0x13d95965cda650390fce572d53da417368b49d81"
    primm = "0xd38b71f3e8ed1af71983e5c309eac3dfa9b35029"
    state = {
        "pmcw": {
            "wallets": [{"address": primm}],
            "retired_wallets": [{"address": fg}],
        },
        "closed_positions": [
            {"sleeve": "PMCW", "source_ref": f"copy:fg:{fg[:8]}", "cost_usd": 10.0, "realized_pnl_usd": -7.65, "closed_at": 20},
            {"sleeve": "PMCW", "source_ref": f"copy:pr:{primm[:8]}", "cost_usd": 10.0, "realized_pnl_usd": 4.35, "closed_at": 10},
            {"sleeve": "WHALE", "source_ref": f"copy:pr:{primm[:8]}", "cost_usd": 10.0, "realized_pnl_usd": 99.0, "closed_at": 30},
            {"sleeve": "PMCW", "source_ref": "copy:unknown:0x99999999", "cost_usd": 10.0, "realized_pnl_usd": -1.0, "closed_at": 40},
        ],
    }
    copies = extract_paper_copies(state)
    assert len(copies) == 2
    assert copies[0]["wallet"] == primm
    assert abs(copies[0]["ret_pct"] - 0.435) < 1e-9
    assert copies[1]["wallet"] == fg
    assert abs(copies[1]["ret_pct"] - (-0.765)) < 1e-9
