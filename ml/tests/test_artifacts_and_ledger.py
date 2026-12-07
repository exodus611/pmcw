"""Regression tests: shadow challenger artifact with unfilled rows + parquet ledger typing."""

from __future__ import annotations

import time

import numpy as np
import pandas as pd

from pmcw_ml.book_logger import log_book_snapshots
from pmcw_ml.config import PipelineConfig
from pmcw_ml.features import FEATURE_COLUMNS
from pmcw_ml.score import load_model
from pmcw_ml.train import train_and_gate


def _synth_dataset(n: int = 240) -> pd.DataFrame:
    now = int(time.time())
    rng = np.random.default_rng(7)
    rows = []
    for i in range(n):
        # Every 5th signal is an unfilled resting maker order (y_win = -1).
        unfilled = i % 5 == 0
        ret = np.nan if unfilled else float(rng.choice([-0.76, 0.45, -0.25, 0.20], p=[0.3, 0.35, 0.2, 0.15]))
        sig_ts = now - (n - i) * 3600
        row = {c: float(rng.normal()) for c in FEATURE_COLUMNS}
        row.update(
            {
                "signal_id": f"s{i}",
                "wallet": f"0x{i % 6:040x}",
                "token_id": f"t{i}",
                "condition_id": f"c{i}",
                "event_id": f"e{i % 40}",
                "category": "sports" if i % 2 else "esports",
                "signal_ts": sig_ts,
                "decision_ts": sig_ts + 12,
                "resolved_at": sig_ts + 1800,
                "outcome_known_ts": sig_ts + 1800,
                "horizon_rail_ok": 1,
                "src_price": 0.55,
                "y_copy_px": 0.55,
                "y_ret": ret,
                "y_pnl_usd": 0.0 if unfilled else ret * 10.0,
                "y_win": -1 if unfilled else int(ret > 0),
                "y_filled": 0 if unfilled else 1,
                "y_exit_ts": sig_ts + 1800,
                "final_price": 1.0 if (not unfilled and ret > 0) else 0.0,
                "ret__maker__railway": ret,
                "ret__maker__hold": ret,
                "ret__taker_s1__railway": ret,
                "ret__taker_s1__hold": ret,
                "w_wr_bayes": 0.5,
                "w_pf_capped": 1.0,
            }
        )
        rows.append(row)
    return pd.DataFrame(rows)


def test_challenger_artifact_saved_with_unfilled_minus1_labels(tmp_path):
    cfg = PipelineConfig(
        data_dir=str(tmp_path / "ml_data"),
        min_train_rows=30,
        wf_train_days=2,
        wf_test_days=1,
        wf_step_days=1,
        min_oos_trades=60,
    )
    df = _synth_dataset(240)  # spans 10 days
    summary = train_and_gate(df, cfg, out_dir=cfg.data_dir)
    assert summary["promotion"]["promote"] is False
    assert (tmp_path / "ml_data" / "challenger" / "model.joblib").exists()
    model, source = load_model(cfg.data_dir, mode="shadow")
    assert model is not None
    assert source == "challenger_shadow_unpromoted"


def test_book_logger_handles_mixed_event_id_types_and_dedupes(tmp_path):
    out = tmp_path / "books.parquet"

    class FakeClient:
        def __init__(self, ev):
            self.ev = ev

        def get_books(self, tids):
            return {
                tids[0]: {
                    "timestamp": 1796500000000,
                    "tick_size": "0.01",
                    "bids": [{"price": "0.54", "size": "500"}],
                    "asks": [{"price": "0.55", "size": "500"}],
                }
            }

    ts = int(time.time())
    s1 = [{"token_id": "tok1", "wallet": "0xabc", "event_id": 1440905, "src_price": 0.54, "src_fill_usd": 100.0}]
    s2 = [{"token_id": "tok1", "wallet": "0xabc", "event_id": "1440905", "src_price": 0.54, "src_fill_usd": 100.0}]
    log_book_snapshots(FakeClient(1440905), s1, PipelineConfig(), out, now_ts=ts)
    log_book_snapshots(FakeClient("1440905"), s2, PipelineConfig(), out, now_ts=ts)
    df = pd.read_parquet(out)
    assert len(df) == 1
    assert df["event_id"].iloc[0] == "1440905"
