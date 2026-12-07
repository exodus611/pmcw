"""Purged walk-forward training, EV estimation and champion-challenger gate."""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from . import FEATURE_SCHEMA_VERSION, __version__
from .config import PipelineConfig
from .diagnostics import compute_diagnostics, entry_exit_matrix, render_diagnostics_markdown
from .features import CATEGORIES, FEATURE_COLUMNS

log = logging.getLogger(__name__)

try:
    import lightgbm as lgb

    HAS_LGBM = True
except ImportError:  # pragma: no cover
    HAS_LGBM = False

DAY = 86400


def purged_walk_forward_splits(
    df: pd.DataFrame, cfg: PipelineConfig
) -> Iterator[tuple[np.ndarray, np.ndarray, dict[str, int]]]:
    """Expanding/rolling chronological splits with label-availability purging.

    A training example is admitted into fold [test_start, test_end) only if
    BOTH signal_ts < test_start AND outcome_known_ts < test_start. Otherwise
    its label would not have been known when the test week began.
    """
    if df.empty:
        return
    ts = df["signal_ts"].to_numpy(dtype=np.int64)
    known = (
        df["outcome_known_ts"].fillna(df["resolved_at"]).to_numpy(dtype=np.int64)
        if "outcome_known_ts" in df.columns
        else df["resolved_at"].to_numpy(dtype=np.int64)
    )
    # Anchor on the first day whose forward wf_train_days window actually holds
    # >= min_train_rows purged samples; a 2-signal outlier week must not skew the
    # fold grid so that dense recent weeks land in a 2-day tail fold.
    raw_min = int(ts.min())
    anchor = raw_min
    for cand in range(raw_min, int(ts.max()), DAY):
        lo_c = cand
        hi_c = cand + cfg.wf_train_days * DAY
        if int(((ts >= lo_c) & (ts < hi_c) & (known < hi_c)).sum()) >= cfg.min_train_rows:
            anchor = cand
            break
    first_ts = anchor
    last_ts = int(ts.max())
    test_start = first_ts + cfg.wf_train_days * DAY
    fold = 0
    while test_start < last_ts:
        test_end = min(test_start + cfg.wf_test_days * DAY, last_ts + 1)
        train_lo = test_start - cfg.wf_train_days * DAY
        train_mask = (ts >= train_lo) & (ts < test_start) & (known < test_start)
        test_mask = (ts >= test_start) & (ts < test_end)
        if train_mask.sum() >= cfg.min_train_rows and test_mask.sum() > 0:
            yield (
                np.flatnonzero(train_mask),
                np.flatnonzero(test_mask),
                {
                    "fold": fold,
                    "train_start": train_lo,
                    "test_start": test_start,
                    "test_end": test_end,
                    "n_train": int(train_mask.sum()),
                    "n_test": int(test_mask.sum()),
                    "n_purged_at_boundary": int(((ts >= train_lo) & (ts < test_start) & (known >= test_start)).sum()),
                },
            )
            fold += 1
        test_start += cfg.wf_step_days * DAY


class CopyEVModel:
    """Estimates expected copy return E[r | X], not just win probability.

    Combines:
      1. Calibrated P(win) decomposed with category-conditional payoff means
         (avoids the 'buy 0.99 favorites' trap of optimizing accuracy alone).
      2. Direct Huber regression on unclipped copy returns.
      3. Empirical-Bayes shrinkage toward train-fold category prior EV when a
         wallet has little point-in-time history.
    """

    def __init__(self, cfg: PipelineConfig) -> None:
        self.cfg = cfg
        self.feature_columns = list(FEATURE_COLUMNS)
        self.global_win_ret = 0.5
        self.global_loss_mag = 0.5
        self.global_ev = 0.0
        self.cat_payoffs: dict[str, tuple[float, float, float]] = {}
        self.clf: Any = None
        self.reg: Any = None
        self.logreg: Any = None
        self.backend = "lightgbm" if HAS_LGBM else "sklearn_histgb"
        self.fitted_at: int = 0

    def fit(self, df: pd.DataFrame) -> "CopyEVModel":
        # Only actually filled copies carry a realizable return label.
        df = df[df["y_ret"].notna()].reset_index(drop=True)
        if len(df) < 30:
            raise ValueError(f"Need >=30 filled training rows, got {len(df)}")
        X = df[self.feature_columns].astype(float)
        self.feature_schema_version = FEATURE_SCHEMA_VERSION
        self.feature_medians = {k: float(v) for k, v in X.median().fillna(0.0).items()}
        y_win = (df["y_ret"].to_numpy(dtype=float) > 0).astype(int)
        y_ret = df["y_ret"].to_numpy(dtype=float)

        wins = y_ret[y_ret > 0]
        losses = -y_ret[y_ret < 0]
        self.global_win_ret = float(np.mean(wins)) if len(wins) else 0.5
        self.global_loss_mag = float(np.mean(losses)) if len(losses) else 0.5
        self.global_ev = float(np.mean(y_ret))

        self.cat_payoffs = {}
        cats = df["category"].to_numpy() if "category" in df.columns else np.array(["other"] * len(df))
        for cat in CATEGORIES:
            m = cats == cat
            r_c = y_ret[m]
            if len(r_c) == 0:
                self.cat_payoffs[cat] = (self.global_win_ret, self.global_loss_mag, self.global_ev)
                continue
            w_c = r_c[r_c > 0]
            l_c = -r_c[r_c < 0]
            k = 40.0
            win_mu = (w_c.sum() + k * self.global_win_ret) / (len(w_c) + k)
            loss_mu = (l_c.sum() + k * self.global_loss_mag) / (len(l_c) + k)
            ev_mu = (r_c.sum() + k * self.global_ev) / (len(r_c) + k)
            self.cat_payoffs[cat] = (float(win_mu), float(loss_mu), float(ev_mu))

        # Chronological calibration slice (last 20% of train, purged boundary).
        n = len(df)
        cal_start_idx = int(n * 0.8)
        cal_ts = int(df["signal_ts"].iloc[min(cal_start_idx, n - 1)])
        known = df["outcome_known_ts"].to_numpy(dtype=np.int64)
        core_mask = (df["signal_ts"].to_numpy(dtype=np.int64) < cal_ts) & (known < cal_ts)
        use_cal = bool(core_mask.sum() >= 100 and (n - core_mask.sum()) >= 50 and len(np.unique(y_win[core_mask])) == 2)

        if HAS_LGBM:
            base_clf = lgb.LGBMClassifier(
                n_estimators=220,
                learning_rate=0.04,
                num_leaves=15,
                min_child_samples=25,
                subsample=0.85,
                colsample_bytree=0.85,
                reg_lambda=2.0,
                random_state=42,
                n_jobs=2,
                verbosity=-1,
            )
            self.reg = lgb.LGBMRegressor(
                objective="huber",
                alpha=1.0,
                n_estimators=220,
                learning_rate=0.04,
                num_leaves=15,
                min_child_samples=25,
                subsample=0.85,
                colsample_bytree=0.85,
                reg_lambda=2.0,
                random_state=42,
                n_jobs=2,
                verbosity=-1,
            )
        else:  # pragma: no cover
            from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

            base_clf = HistGradientBoostingClassifier(
                max_iter=200, learning_rate=0.05, max_leaf_nodes=15, min_samples_leaf=25, random_state=42
            )
            self.reg = HistGradientBoostingRegressor(
                loss="squared_error",
                max_iter=200,
                learning_rate=0.05,
                max_leaf_nodes=15,
                min_samples_leaf=25,
                random_state=42,
            )

        if use_cal:
            X_core, y_core = X[core_mask], y_win[core_mask]
            X_cal, y_cal = X[~core_mask], y_win[~core_mask]
            base_clf.fit(X_core, y_core)
            try:
                from sklearn.frozen import FrozenEstimator

                self.clf = CalibratedClassifierCV(FrozenEstimator(base_clf), method="sigmoid")
            except ImportError:  # pragma: no cover
                self.clf = CalibratedClassifierCV(base_clf, cv="prefit", method="sigmoid")
            if len(np.unique(y_cal)) == 2:
                self.clf.fit(X_cal, y_cal)
            else:
                base_clf.fit(X, y_win)
                self.clf = base_clf
            self.reg.fit(X, y_ret)
        else:
            base_clf.fit(X, y_win)
            self.clf = base_clf
            self.reg.fit(X, y_ret)

        self.logreg = Pipeline(
            [
                ("impute", SimpleImputer(strategy="median")),
                ("scale", StandardScaler()),
                ("clf", LogisticRegression(C=0.2, max_iter=1000, random_state=42)),
            ]
        )
        if len(np.unique(y_win)) == 2:
            self.logreg.fit(X, y_win)
        self.fitted_at = int(time.time())
        return self

    def predict(self, df: pd.DataFrame) -> pd.DataFrame:
        X = df[self.feature_columns].astype(float)
        p_win = self.clf.predict_proba(X)[:, 1]
        ev_reg = np.clip(self.reg.predict(X), -1.0, 5.0)
        cats = df["category"].to_numpy() if "category" in df.columns else np.array(["other"] * len(df))
        win_mu = np.array([self.cat_payoffs.get(c, (self.global_win_ret, self.global_loss_mag, self.global_ev))[0] for c in cats])
        loss_mu = np.array([self.cat_payoffs.get(c, (self.global_win_ret, self.global_loss_mag, self.global_ev))[1] for c in cats])
        prior_ev = np.array([self.cat_payoffs.get(c, (self.global_win_ret, self.global_loss_mag, self.global_ev))[2] for c in cats])

        # Sanity: a winning hold-to-settlement trade pays at most (1/px - 1).
        if "y_copy_px" in df.columns:
            max_win = np.maximum(0.01, 1.0 / df["y_copy_px"].to_numpy(dtype=float) - 1.0)
            win_mu = np.minimum(win_mu, np.maximum(max_win, 0.02))
        elif "src_price" in df.columns:
            est_px = np.minimum(0.995, df["src_price"].to_numpy(dtype=float) + self.cfg.primary_slippage_cents / 100.0)
            max_win = np.maximum(0.01, 1.0 / est_px - 1.0)
            win_mu = np.minimum(win_mu, np.maximum(max_win, 0.02))

        ev_decomp = p_win * win_mu - (1.0 - p_win) * loss_mu
        ev_raw = 0.5 * ev_decomp + 0.5 * ev_reg

        n_closed = df["w_n_closed"].to_numpy(dtype=float) if "w_n_closed" in df.columns else np.zeros(len(df))
        reliability = n_closed / (n_closed + self.cfg.bayes_kappa)
        ev_shrunk = reliability * ev_raw + (1.0 - reliability) * prior_ev

        p_lr = self.logreg.predict_proba(X)[:, 1] if self.logreg is not None else np.full(len(df), np.nan)
        return pd.DataFrame(
            {
                "p_win": p_win,
                "p_win_logreg": p_lr,
                "ev_decomp": ev_decomp,
                "ev_reg": ev_reg,
                "ev_raw": ev_raw,
                "ml_ev": ev_shrunk,
                "ml_score": 100.0 * (1.0 / (1.0 + np.exp(-8.0 * ev_shrunk))),
            },
            index=df.index,
        )

    def explain_row(self, row: pd.Series, top_k: int = 4) -> list[dict[str, Any]]:
        if self.reg is None:
            return []
        x = row[self.feature_columns].astype(float).to_numpy().reshape(1, -1)
        booster = getattr(self.reg, "booster_", None) if HAS_LGBM else None
        if booster is not None:
            contrib = booster.predict(x, pred_contrib=True)[0][:-1]
        else:
            # Model-agnostic fallback: delta vs replacing feature with train median.
            meds = getattr(self, "feature_medians", {})
            base_pred = float(self.reg.predict(x)[0])
            contrib = np.zeros(len(self.feature_columns))
            for i, col in enumerate(self.feature_columns):
                med = float(meds.get(col, 0.0))
                if abs(float(x[0, i]) - med) < 1e-12:
                    continue
                x_alt = x.copy()
                x_alt[0, i] = med
                contrib[i] = base_pred - float(self.reg.predict(x_alt)[0])
        order = np.argsort(-np.abs(contrib))[:top_k]
        return [
            {"feature": self.feature_columns[i], "delta_ev": round(float(contrib[i]), 4)}
            for i in order
            if abs(contrib[i]) > 1e-5
        ]


def rules_baseline_mask(df: pd.DataFrame, cfg: PipelineConfig) -> np.ndarray:
    """Point-in-time approximation of the current rigid wallet filter."""
    age_days = np.expm1(df["w_days_since_first_log"].to_numpy(dtype=float))
    hist_complete = df["w_history_complete"].to_numpy(dtype=float) > 0.5
    # If history was truncated at lookback+warmup >= 45d, age is a lower bound >= window.
    window_days = cfg.lookback_days + cfg.warmup_days
    age_ok = (age_days >= 45.0) | ((~hist_complete) & (age_days >= min(45.0, float(window_days) - 1.0)))
    rt_min = np.expm1(df["w_roundtrip_med_min_log"].to_numpy(dtype=float))
    end_h = np.expm1(df["time_to_end_h_log"].to_numpy(dtype=float))
    return (
        age_ok
        & (df["w_n_closed"].to_numpy() >= 10)
        & (df["w_wr_raw"].to_numpy() >= 0.55)
        & (df["w_pf_capped"].to_numpy() >= 1.2)
        & (df["w_med_ret"].to_numpy() >= 0.0)
        & (df["w_top1_win_share"].to_numpy() <= 0.60)
        & (df["open_positions_n"].to_numpy() <= 4)
        & (end_h <= 7 * 24.0)
        & (rt_min >= cfg.min_roundtrip_minutes_for_buy_only)
    )


def select_portfolio(
    df: pd.DataFrame,
    score_col: str,
    cfg: PipelineConfig,
    min_score_ev: float | None = None,
) -> pd.DataFrame:
    """Chronological portfolio selection enforcing hard rails + daily caps."""
    if df.empty:
        return df.iloc[0:0].copy()
    work = df.copy()
    work["_day"] = (work["decision_ts"] // DAY).astype(int)
    threshold = cfg.min_ev_per_trade if min_score_ev is None else min_score_ev
    if "horizon_rail_ok" in work.columns:
        work = work[work["horizon_rail_ok"] == 1]
    if score_col == "ml_ev":
        work = work[work["ml_ev"] >= threshold]
    work = work.sort_values(["decision_ts", score_col], ascending=[True, False])

    picked_idx: list[int] = []
    day_counts: dict[int, int] = {}
    day_wallets: dict[int, set[str]] = {}
    # Track event exposure among still-open copies at each candidate decision time.
    open_copies: list[tuple[int, str, str]] = []  # (exit_ts, event_id, wallet)
    rt_min = np.expm1(work["w_roundtrip_med_min_log"].to_numpy(dtype=float))
    work["_rt_min"] = rt_min

    for idx, row in work.iterrows():
        ts = int(row["decision_ts"])
        day = int(row["_day"])
        if day_counts.get(day, 0) >= cfg.top_k_per_day:
            continue
        wallet = str(row["wallet"])
        if wallet in day_wallets.get(day, set()):
            continue
        if not cfg.copy_source_sells and row["_rt_min"] < cfg.min_roundtrip_minutes_for_buy_only:
            continue
        open_copies = [c for c in open_copies if c[0] > ts]
        ev_id = str(row.get("event_id") or "")
        if ev_id:
            legs = sum(1 for _, eid, _ in open_copies if eid == ev_id)
            if legs >= cfg.max_legs_per_event:
                continue
        filled = bool(row.get("y_filled", 1) == 1)
        if filled:
            exit_ts = int(row.get("y_exit_ts") or row.get("resolved_at") or (ts + 6 * 3600))
        else:
            # Unfilled resting maker order only occupies a pending slot until TTL.
            exit_ts = ts + int(getattr(cfg, "maker_fill_ttl_s", 900))
        open_copies.append((exit_ts, ev_id, wallet))
        day_counts[day] = day_counts.get(day, 0) + 1
        day_wallets.setdefault(day, set()).add(wallet)
        picked_idx.append(idx)

    return work.loc[picked_idx].drop(columns=["_day", "_rt_min"]).copy()


def bootstrap_ci_mean(values: np.ndarray, n_boot: int = 1000, seed: int = 42) -> tuple[float, float]:
    if len(values) == 0:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(values), size=(n_boot, len(values)))
    means = values[idx].mean(axis=1)
    return (float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5)))


def evaluate_selection(selected: pd.DataFrame, cfg: PipelineConfig) -> dict[str, Any]:
    n_queued = int(len(selected))
    filled = selected[selected["y_ret"].notna()] if not selected.empty else selected
    n_fill = int(len(filled))
    total_pnl_all = float(selected["y_pnl_usd"].sum()) if n_queued else 0.0
    if n_fill == 0:
        return {
            "n_queued": n_queued,
            "n_selected": 0,
            "fill_rate": 0.0,
            "mean_ret": 0.0,
            "mean_pnl_usd": 0.0,
            "pnl_per_queued_usd": round(total_pnl_all / n_queued, 4) if n_queued else 0.0,
            "total_pnl_usd": round(total_pnl_all, 3),
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "max_drawdown_usd": 0.0,
            "ci95_mean_pnl": [0.0, 0.0],
            "by_category": {},
        }
    pnl = filled["y_pnl_usd"].to_numpy(dtype=float)
    ret = filled["y_ret"].to_numpy(dtype=float)
    exit_col = "y_exit_ts" if "y_exit_ts" in filled.columns else "resolved_at"
    order = np.argsort(filled[exit_col].to_numpy(dtype=np.int64))
    equity = np.cumsum(pnl[order])
    peak = np.maximum.accumulate(np.concatenate([[0.0], equity]))[1:]
    max_dd = float(np.max(peak - equity)) if len(equity) else 0.0
    gw = float(pnl[pnl > 0].sum())
    gl = float(-pnl[pnl < 0].sum())
    lo, hi = bootstrap_ci_mean(pnl)
    by_cat: dict[str, Any] = {}
    for cat, grp in filled.groupby("category"):
        by_cat[str(cat)] = {
            "n": int(len(grp)),
            "total_pnl_usd": round(float(grp["y_pnl_usd"].sum()), 3),
            "mean_ret": round(float(grp["y_ret"].mean()), 4),
            "win_rate": round(float((grp["y_ret"] > 0).mean()), 4),
        }
    return {
        "n_queued": n_queued,
        "n_selected": n_fill,
        "fill_rate": round(n_fill / n_queued, 4) if n_queued else 0.0,
        "mean_ret": round(float(ret.mean()), 5),
        "mean_pnl_usd": round(float(pnl.mean()), 4),
        "pnl_per_queued_usd": round(total_pnl_all / n_queued, 4),
        "total_pnl_usd": round(total_pnl_all, 3),
        "win_rate": round(float((ret > 0).mean()), 4),
        "profit_factor": round(gw / gl, 3) if gl > 0 else (999.0 if gw > 0 else 0.0),
        "max_drawdown_usd": round(max_dd, 3),
        "deployed_capital_usd": round(float(n_fill * cfg.clip_usd), 2),
        "ci95_mean_pnl": [round(lo, 4), round(hi, 4)],
        "by_category": by_cat,
    }


def run_walk_forward(df: pd.DataFrame, cfg: PipelineConfig) -> tuple[pd.DataFrame, dict[str, Any]]:
    oos_parts: list[pd.DataFrame] = []
    folds_meta: list[dict[str, int]] = []
    for tr_idx, te_idx, meta in purged_walk_forward_splits(df, cfg):
        tr = df.iloc[tr_idx]
        te = df.iloc[te_idx]
        if tr["y_win"].nunique() < 2:
            continue
        model = CopyEVModel(cfg).fit(tr)
        preds = model.predict(te)
        out = pd.concat([te.copy(), preds], axis=1)
        out["fold"] = meta["fold"]
        out["rules_pass"] = rules_baseline_mask(te, cfg)
        oos_parts.append(out)
        folds_meta.append(meta)

    if not oos_parts:
        return pd.DataFrame(), {
            "status": "insufficient_data_for_walk_forward",
            "folds": folds_meta,
            "hint": "Increase lookback_days or add more wallets; need wf_train_days history + min_train_rows purged rows.",
        }

    oos = pd.concat(oos_parts, axis=0).sort_values("decision_ts").reset_index(drop=True)
    ml_sel = select_portfolio(oos, "ml_ev", cfg)
    rules_pool = oos[oos["rules_pass"]].copy()
    rules_pool["rules_rank"] = (
        rules_pool["w_wr_bayes"] * 40.0 + np.minimum(rules_pool["w_pf_capped"], 3.0) * 20.0
    )
    rules_sel = select_portfolio(rules_pool, "rules_rank", cfg)
    all_signals_metrics = {
        "n_oos_signals": int(len(oos)),
        "all_buy_everything_pnl_usd": round(float(oos["y_pnl_usd"].sum()), 3),
        "all_buy_everything_mean_ret_filled": round(float(oos["y_ret"].dropna().mean()), 5),
        "all_buy_everything_fill_rate": round(float(oos["y_ret"].notna().mean()), 4),
    }
    ml_sel_ids = set(ml_sel["signal_id"]) if not ml_sel.empty else set()
    oos_ml_mask = oos["signal_id"].isin(ml_sel_ids)

    def cost_stress(sel: pd.DataFrame) -> dict[str, Any]:
        """Same filled copies, but entry price worsened by +1/+2/+3 cents."""
        f = sel[sel["y_ret"].notna()] if not sel.empty else sel
        out_stress: dict[str, Any] = {}
        for c in (1, 2, 3):
            if f.empty or "y_copy_px" not in f.columns:
                out_stress[f"plus_{c}c"] = None
                continue
            ex_px = f["y_copy_px"].to_numpy(dtype=float) * (1.0 + f["y_ret"].to_numpy(dtype=float))
            new_px = np.minimum(0.999, f["y_copy_px"].to_numpy(dtype=float) + c / 100.0)
            s_ret = ex_px / new_px - 1.0
            out_stress[f"plus_{c}c"] = {
                "mean_ret": round(float(s_ret.mean()), 4),
                "total_pnl_usd": round(float((s_ret * cfg.clip_usd).sum()), 2),
            }
        return out_stress

    report = {
        "status": "ok",
        "folds": folds_meta,
        "oos_window": [int(oos["signal_ts"].min()), int(oos["signal_ts"].max())],
        "signals": all_signals_metrics,
        "ml_challenger": evaluate_selection(ml_sel, cfg),
        "rules_baseline": evaluate_selection(rules_sel, cfg),
        "stress_cost_ml": cost_stress(ml_sel),
        "stress_cost_rules": cost_stress(rules_sel),
        "oos_matrix_ml_selected": entry_exit_matrix(oos, cfg, oos_ml_mask) if ml_sel_ids else [],
        "oos_matrix_all": entry_exit_matrix(oos, cfg),
    }
    return oos, report


def _fmt_metrics_block(title: str, m: dict[str, Any]) -> str:
    if m.get("n_selected", 0) == 0:
        return f"### {title}\n\nНет сделок, прошедших отбор.\n"
    lines = [
        f"### {title}",
        "",
        f"- Выбрано копий: **{m['n_selected']}** (капитал ${m.get('deployed_capital_usd', 0):.2f})",
        f"- Средний PnL на копию ($10): **${m['mean_pnl_usd']:.3f}** (95% CI [{m['ci95_mean_pnl'][0]:.3f}, {m['ci95_mean_pnl'][1]:.3f}])",
        f"- Совокупный PnL: **${m['total_pnl_usd']:.2f}**",
        f"- Средний return: **{m['mean_ret'] * 100:.2f}%**, win rate: **{m['win_rate'] * 100:.1f}%**, PF: **{m['profit_factor']}**",
        f"- Макс. просадка кривой PnL: **${m['max_drawdown_usd']:.2f}**",
        "",
        "| Категория | Копий | PnL | Средний ret | WR |",
        "|---|---:|---:|---:|---:|",
    ]
    for cat, cm in m.get("by_category", {}).items():
        lines.append(f"| {cat} | {cm['n']} | ${cm['total_pnl_usd']:.2f} | {cm['mean_ret']*100:.2f}% | {cm['win_rate']*100:.1f}% |")
    return "\n".join(lines) + "\n"


def render_report_markdown(
    report: dict[str, Any],
    decision: dict[str, Any],
    cfg: PipelineConfig,
    diag_md: str = "",
) -> str:
    head = [
        "# PMCW ML — Walk-forward отчёт",
        "",
        f"Сгенерировано: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}",
        f"Клип: ${cfg.clip_usd:.0f} | задержка: {cfg.entry_delay_s}s | цена: {cfg.min_copy_price:.2f}–{cfg.max_copy_price:.2f} | rail горизонта ≤{cfg.max_signal_horizon_hours:.0f}ч",
        f"Основной режим: вход `{cfg.primary_entry_mode}` + выход `{cfg.primary_exit}` | 1 нога на событие | ≤{cfg.top_k_per_day} копий/день",
        "",
    ]
    if diag_md:
        head += [diag_md, "\n---\n"]
    if report.get("status") != "ok":
        head += [
            f"**Статус:** `{report['status']}`",
            "",
            report.get("hint", ""),
            "",
            "Модель **не** активируется — текущий champion остаётся без изменений.",
        ]
        return "\n".join(head)

    from .diagnostics import _render_matrix

    sig = report["signals"]
    head += [
        "## Статус промоута (Champion–Challenger)",
        "",
        f"- Решение: **{decision['decision']}** — {decision['reason']}",
        f"- OOS сигналов: {sig['n_oos_signals']}, фолдов: {len(report['folds'])} (purge на границах применён)",
        f"- Копировать ВСЁ подряд (основной режим): {sig['all_buy_everything_mean_ret_filled']*100:.2f}% на исполненную копию, итого ${sig['all_buy_everything_pnl_usd']:.2f}",
        "",
        _fmt_metrics_block("ML Challenger (E[copy return] + safety rails)", report["ml_challenger"]),
        _fmt_metrics_block("Текущие жёсткие правила (baseline на тех же датах)", report["rules_baseline"]),
    ]
    head += [
        "### Стресс ухудшения цены входа (+1¢ / +2¢ / +3¢ на тех же исполненных копиях)",
        "",
        "| Портфель | База ret | +1¢ ret ($) | +2¢ ret ($) | +3¢ ret ($) |",
        "|---|---:|---:|---:|---:|",
    ]
    for label, m_key, s_key in (
        ("ML Challenger", "ml_challenger", "stress_cost_ml"),
        ("Правила (baseline)", "rules_baseline", "stress_cost_rules"),
    ):
        base_r = report[m_key]["mean_ret"]
        st = report.get(s_key) or {}
        cells = []
        for c in (1, 2, 3):
            item = st.get(f"plus_{c}c")
            cells.append(f"{item['mean_ret']*100:.2f}% (${item['total_pnl_usd']:+.2f})" if item else "n/a")
        head.append(f"| {label} | {base_r*100:.2f}% | " + " | ".join(cells) + " |")
    head.append("")
    if report.get("oos_matrix_ml_selected"):
        head += _render_matrix("OOS матрица «вход × выход» на сигналах, выбранных ML", report["oos_matrix_ml_selected"], cfg)
    head += _render_matrix("OOS матрица «вход × выход» — все OOS сигналы", report.get("oos_matrix_all") or [], cfg)
    return "\n".join(head) + "\n"


def decide_promotion(
    report: dict[str, Any],
    champion_meta: dict[str, Any] | None,
    cfg: PipelineConfig,
) -> dict[str, Any]:
    if report.get("status") != "ok":
        return {"promote": False, "decision": "KEEP_CHAMPION", "reason": report.get("status", "no_oos")}
    ml = report["ml_challenger"]
    base = report["rules_baseline"]
    if ml["n_selected"] < cfg.min_oos_trades:
        return {
            "promote": False,
            "decision": "SHADOW_ONLY",
            "reason": f"OOS selected {ml['n_selected']} < min_oos_trades {cfg.min_oos_trades}; accumulate history first",
        }
    if ml["mean_pnl_usd"] <= 0:
        return {"promote": False, "decision": "REJECT_CHALLENGER", "reason": "non-positive OOS mean PnL after slippage"}
    if ml["ci95_mean_pnl"][0] <= 0:
        return {
            "promote": False,
            "decision": "SHADOW_ONLY",
            "reason": f"95% CI lower bound {ml['ci95_mean_pnl'][0]} <= 0 (not statistically separated from 0 yet)",
        }
    stress2 = (report.get("stress_cost_ml") or {}).get("plus_2c")
    if not stress2 or stress2.get("mean_ret", 0.0) <= 0:
        return {
            "promote": False,
            "decision": "REJECT_CHALLENGER",
            "reason": f"non-positive OOS expectancy under +2c entry stress ({stress2})",
        }
    blind_ret = float(report.get("signals", {}).get("all_buy_everything_mean_ret_filled") or 0.0)
    if ml["mean_ret"] <= blind_ret:
        return {
            "promote": False,
            "decision": "REJECT_CHALLENGER",
            "reason": f"ML mean_ret {ml['mean_ret']:.4f} <= blind copy-all {blind_ret:.4f}",
        }
    if base["n_selected"] >= 20 and ml["mean_ret"] <= base["mean_ret"]:
        return {
            "promote": False,
            "decision": "REJECT_CHALLENGER",
            "reason": f"ML mean_ret {ml['mean_ret']:.4f} <= rules baseline {base['mean_ret']:.4f}",
        }
    if champion_meta and champion_meta.get("oos_metrics"):
        prev = champion_meta["oos_metrics"].get("mean_ret", -1.0)
        if ml["mean_ret"] < prev * 0.90:
            return {
                "promote": False,
                "decision": "KEEP_CHAMPION",
                "reason": f"new OOS mean_ret {ml['mean_ret']:.4f} degraded >10% vs champion {prev:.4f}",
            }
    return {
        "promote": True,
        "decision": "PROMOTE_CHALLENGER",
        "reason": "positive OOS expectancy, 95% CI > 0, beats rules baseline",
    }


def train_and_gate(
    df: pd.DataFrame,
    cfg: PipelineConfig,
    out_dir: str | Path = "ml_data",
) -> dict[str, Any]:
    out = Path(out_dir)
    challenger_dir = out / "challenger"
    champion_dir = out / "champion"
    challenger_dir.mkdir(parents=True, exist_ok=True)
    champion_dir.mkdir(parents=True, exist_ok=True)

    oos, report = run_walk_forward(df, cfg)
    if not oos.empty:
        oos.to_parquet(challenger_dir / "oos_predictions.parquet", index=False)

    champ_meta_path = champion_dir / "metadata.json"
    champ_meta = json.loads(champ_meta_path.read_text()) if champ_meta_path.exists() else None
    if champ_meta and champ_meta.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
        log.info("Ignoring champion metrics from older feature schema v%s", champ_meta.get("feature_schema_version"))
        champ_meta = None
    decision = decide_promotion(report, champ_meta, cfg)

    final_model: CopyEVModel | None = None
    # Refit on all rows whose labels are already resolved; keep artifact in challenger always.
    usable = df[df["outcome_known_ts"] <= int(time.time())] if "outcome_known_ts" in df.columns else df
    usable_filled = usable[usable["y_ret"].notna()].reset_index(drop=True)
    if len(usable_filled) >= 60 and usable_filled["y_win"].nunique() == 2:
        final_model = CopyEVModel(cfg).fit(usable_filled)
        joblib.dump(final_model, challenger_dir / "model.joblib")

    diag = compute_diagnostics(df, cfg)
    summary = {
        "version": __version__,
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "trained_at": int(time.time()),
        "config": cfg.to_dict(),
        "diagnostics": diag,
        "walk_forward": report,
        "promotion": decision,
    }
    (challenger_dir / "report.json").write_text(json.dumps(summary, indent=2, default=str))
    md = render_report_markdown(report, decision, cfg, diag_md=render_diagnostics_markdown(diag, cfg))
    (challenger_dir / "REPORT.md").write_text(md, encoding="utf-8")
    (out / "LATEST_REPORT.md").write_text(md, encoding="utf-8")

    if decision["promote"] and final_model is not None:
        joblib.dump(final_model, champion_dir / "model.joblib")
        champ_record = {
            "version": __version__,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "promoted_at": int(time.time()),
            "backend": final_model.backend,
            "oos_metrics": report["ml_challenger"],
            "oos_window": report["oos_window"],
            "config": cfg.to_dict(),
        }
        champ_meta_path.write_text(json.dumps(champ_record, indent=2))
        log.info("Promoted challenger to champion: %s", decision["reason"])
    else:
        log.info("Champion unchanged: %s", decision["reason"])
    return summary
