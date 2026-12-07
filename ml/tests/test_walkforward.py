import numpy as np
import pandas as pd

from pmcw_ml.book_logger import check_execution_rails
from pmcw_ml.config import PipelineConfig
from pmcw_ml.features import FEATURE_COLUMNS
from pmcw_ml.polymarket_api import summarize_book
from pmcw_ml.train import (
    CopyEVModel,
    decide_promotion,
    purged_walk_forward_splits,
    select_portfolio,
)

DAY = 86400


def _synth_df(n=600, start=10 * DAY):
    rng = np.random.default_rng(7)
    ts = start + np.arange(n) * 3600
    # Make one boundary-straddling trade whose outcome is only known inside test window.
    known = ts + 1800
    known[0] = start + 21 * DAY + 500
    rows = []
    for i in range(n):
        r = {c: 0.0 for c in FEATURE_COLUMNS}
        r.update(
            {
                "signal_id": f"s{i}",
                "wallet": f"0xw{i % 17}",
                "event_id": f"ev{i // 3}",
                "category": "sports" if i % 2 else "esports",
                "signal_ts": int(ts[i]),
                "decision_ts": int(ts[i] + 60),
                "resolved_at": int(known[i]),
                "outcome_known_ts": int(known[i]),
                "src_price": float(rng.uniform(0.2, 0.8)),
                "y_copy_px": 0.52,
                "w_n_closed": 20.0,
                "w_wr_bayes": 0.5,
            }
        )
        # Signal: lower src_price slightly higher true prob in synth world.
        p = 0.75 - 0.4 * r["src_price"]
        won = rng.random() < p
        r["final_price"] = float(won)
        r["y_ret"] = (1.0 / r["y_copy_px"] - 1.0) if won else -0.25
        r["y_pnl_usd"] = 10.0 * r["y_ret"]
        r["y_win"] = int(won)
        r["ret_hold_s2"] = r["y_ret"]
        rows.append(r)
    return pd.DataFrame(rows)


def test_purged_walk_forward_excludes_unresolved_boundary_labels():
    df = _synth_df()
    # Place first row right before first test_start so only purge can exclude it.
    test_start = int(df["signal_ts"].min()) + 21 * DAY
    df.loc[0, "signal_ts"] = test_start - 60
    df.loc[0, "outcome_known_ts"] = test_start + 3600
    df = df.sort_values("signal_ts").reset_index(drop=True)
    splits = list(purged_walk_forward_splits(df, PipelineConfig(min_train_rows=100)))
    assert splits
    tr_idx, te_idx, meta = splits[0]
    tr = df.iloc[tr_idx]
    assert (tr["outcome_known_ts"] < meta["test_start"]).all()
    assert (tr["signal_ts"] < meta["test_start"]).all()


def test_portfolio_respects_one_leg_per_event_and_daily_cap():
    cfg = PipelineConfig(top_k_per_day=2, max_legs_per_event=1, min_ev_per_trade=-1.0)
    ts = 50 * DAY
    df = pd.DataFrame(
        [
            {"wallet": "0x1", "event_id": "evA", "decision_ts": ts + 10, "resolved_at": ts + 3600,
             "ml_ev": 0.10, "w_roundtrip_med_min_log": np.log1p(120), "y_ret": 0.5, "y_pnl_usd": 5.0, "category": "sports"},
            {"wallet": "0x2", "event_id": "evA", "decision_ts": ts + 20, "resolved_at": ts + 3600,
             "ml_ev": 0.09, "w_roundtrip_med_min_log": np.log1p(120), "y_ret": -1.0, "y_pnl_usd": -10.0, "category": "sports"},
            {"wallet": "0x3", "event_id": "evB", "decision_ts": ts + 30, "resolved_at": ts + 3600,
             "ml_ev": 0.08, "w_roundtrip_med_min_log": np.log1p(120), "y_ret": 0.5, "y_pnl_usd": 5.0, "category": "sports"},
            {"wallet": "0x4", "event_id": "evC", "decision_ts": ts + 40, "resolved_at": ts + 3600,
             "ml_ev": 0.07, "w_roundtrip_med_min_log": np.log1p(120), "y_ret": 0.5, "y_pnl_usd": 5.0, "category": "sports"},
        ]
    )
    sel = select_portfolio(df, "ml_ev", cfg)
    assert set(sel["wallet"]) == {"0x1", "0x3"}


def test_model_fit_predict_and_gate_rejects_tiny_sample():
    cfg = PipelineConfig(min_oos_trades=60)
    df = _synth_df()
    model = CopyEVModel(cfg).fit(df)
    preds = model.predict(df.iloc[:10])
    assert np.isfinite(preds["ml_ev"]).all()
    assert len(model.explain_row(df.iloc[0])) > 0
    decision = decide_promotion(
        {"status": "ok", "ml_challenger": {"n_selected": 5, "mean_pnl_usd": 2.0, "mean_ret": 0.2, "ci95_mean_pnl": [0.5, 3.0]},
         "rules_baseline": {"n_selected": 0, "mean_ret": 0.0}},
        None,
        cfg,
    )
    assert not decision["promote"]
    assert decision["decision"] == "SHADOW_ONLY"


def test_book_parsing_ignores_level_order_and_rails_catch_sweeps():
    book = {
        "timestamp": "1796580000000",
        "bids": [{"price": "0.40", "size": "100"}, {"price": "0.48", "size": "200"}],
        "asks": [{"price": "0.52", "size": "150"}, {"price": "0.50", "size": "300"}],
        "tick_size": "0.01",
    }
    bs = summarize_book(book)
    assert bs["best_bid"] == 0.48
    assert bs["best_ask"] == 0.50
    assert abs(bs["spread_c"] - 2.0) < 1e-9
    cfg = PipelineConfig()
    ok, reasons = check_execution_rails(bs, src_price=0.48, src_fill_usd=5000.0, cfg=cfg)
    assert not ok
    assert any("source_sweep" in r for r in reasons)
