"""Tests for scanner -> pmcw-ml input export bridge."""

import argparse
import json

import pandas as pd

from export_ml_inputs import build_backfill_wallets, build_candidates, extract_paper_copies
from pmcw_ml import cli as ml_cli


def test_build_backfill_wallets_prioritizes_roster_and_caps_rejected():
    cands = [{"address": "0xaaa", "name": "alice"}]
    stats = {
        "near_misses": [{"address": "0xbbb", "name": "near_bob", "score": 70}],
        "rejected": [
            {"address": "0xccc", "name": "top_c", "score": 69},
            {"address": "0xddd", "name": "blocked_d", "score": 99, "failed_reasons": ["blocked_address"]},
            {"address": "0xeee", "name": "next_e", "score": 60},
            {"address": "0xAAA", "name": "dupe", "score": 1},
        ],
    }
    w = build_backfill_wallets(cands, stats, {"extra": "0xFFF"}, max_wallets=4)
    assert w == {"0xaaa": "alice", "0xbbb": "near_bob", "0xccc": "top_c", "0xfff": "extra"}
    assert "0xddd" not in w


def test_cli_backfill_keeps_existing_dataset_on_empty_batch_and_merges_schema(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    prev = pd.DataFrame([
        {"signal_id": "s1", "signal_ts": 10, "y_ret": 0.1, "old_only": 1.5},
        {"signal_id": "s2", "signal_ts": 20, "y_ret": -0.2, "old_only": 2.5},
    ])
    prev.to_parquet(data_dir / "dataset.parquet", index=False)

    # Empty new batch with --append keeps prior dataset and exits 0.
    monkeypatch.setattr(ml_cli, "build_dataset", lambda *a, **k: (pd.DataFrame(), {"labeled_signals": 0}))
    monkeypatch.setattr(ml_cli, "_make_client", lambda cfg: object())
    args = argparse.Namespace(config=str(tmp_path / "missing.json"), lookback_days=None, limit_wallets=None,
                              wallets_file=None, wallets=None, workers=1, append=True)
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps({"data_dir": str(data_dir), "cache_db": str(tmp_path / "c.sqlite")}))
    args.config = str(cfg_path)
    assert ml_cli.cmd_backfill(args) == 0
    kept = pd.read_parquet(data_dir / "dataset.parquet")
    assert len(kept) == 2

    # Non-empty batch with a new column merges cleanly and dedupes by signal_id.
    new_df = pd.DataFrame([{"signal_id": "s2", "signal_ts": 20, "y_ret": 0.3, "new_only": "x"}])
    monkeypatch.setattr(ml_cli, "build_dataset", lambda *a, **k: (new_df, {"labeled_signals": 1}))
    assert ml_cli.cmd_backfill(args) == 0
    merged = pd.read_parquet(data_dir / "dataset.parquet")
    assert list(merged["signal_id"]) == ["s1", "s2"]
    assert float(merged.loc[merged["signal_id"] == "s2", "y_ret"].iloc[0]) == 0.3
    assert "old_only" in merged.columns and "new_only" in merged.columns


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
