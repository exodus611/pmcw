"""Empirical copy-trading diagnostics + Entry x Exit policy matrix."""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from .backfill import EXIT_POLICIES
from .config import PipelineConfig


def primary_col_name(cfg: PipelineConfig) -> str:
    if cfg.primary_entry_mode == "maker":
        return f"ret__maker__{cfg.primary_exit}"
    return f"ret__taker_s{cfg.primary_slippage_cents}__{cfg.primary_exit}"


def hold_col_name(cfg: PipelineConfig, taker_slip: int | None = None) -> str:
    if cfg.primary_entry_mode == "maker" and taker_slip is None:
        return "ret__maker__hold"
    slip = cfg.primary_slippage_cents if taker_slip is None else taker_slip
    return f"ret__taker_s{slip}__hold"


def entry_exit_matrix(df: pd.DataFrame, cfg: PipelineConfig, mask: pd.Series | None = None) -> list[dict[str, Any]]:
    """Compare entry modes x exit policies on the EXACT same signal set."""
    sub = df if mask is None else df[mask]
    n_sig = len(sub)
    if n_sig == 0:
        return []
    entry_cols: list[tuple[str, str]] = [("maker", "ret__maker__")]
    for c in cfg.slippage_stress_cents:
        entry_cols.append((f"taker+{c}c", f"ret__taker_s{c}__"))
    rows: list[dict[str, Any]] = []
    for pol in EXIT_POLICIES:
        row: dict[str, Any] = {"policy": pol, "n_signals": int(n_sig)}
        for label, prefix in entry_cols:
            col = f"{prefix}{pol}"
            if col not in sub.columns:
                continue
            vals = sub[col].dropna()
            n_fill = int(len(vals))
            tot_pnl = float(vals.sum() * cfg.clip_usd)
            row[f"{label}_fill_pct"] = round(100.0 * n_fill / n_sig, 1)
            row[f"{label}_ret_fill"] = round(float(vals.mean()), 4) if n_fill else None
            row[f"{label}_pnl_sig"] = round(tot_pnl / n_sig, 4)
            row[f"{label}_tot_pnl"] = round(tot_pnl, 2)
        rows.append(row)
    return rows


def _bucket_table(df: pd.DataFrame, col: str, cfg: PipelineConfig) -> list[dict[str, Any]]:
    prim_col = primary_col_name(cfg)
    hold_m = "ret__maker__hold"
    hold_t = hold_col_name(cfg, taker_slip=max(1, cfg.primary_slippage_cents - 1))
    rows: list[dict[str, Any]] = []
    for key, g in df.groupby(col, observed=True):
        filled = g[g["y_filled"] == 1] if "y_filled" in g else g[g["y_ret"].notna()]
        rows.append(
            {
                "bucket": str(key),
                "n": int(len(g)),
                "fill_pct": round(100.0 * len(filled) / max(1, len(g)), 1),
                "primary_ret": round(float(filled[prim_col].mean()), 4) if len(filled) and prim_col in filled else None,
                "hold_maker_ret": round(float(g[hold_m].dropna().mean()), 4) if hold_m in g and g[hold_m].notna().any() else None,
                "hold_taker_ret": round(float(g[hold_t].dropna().mean()), 4) if hold_t in g and g[hold_t].notna().any() else None,
                "settle_wr": round(float(g["final_price"].mean()), 4),
            }
        )
    return rows


def compute_diagnostics(df: pd.DataFrame, cfg: PipelineConfig) -> dict[str, Any]:
    if df.empty:
        return {}
    work = df.copy()
    work["inplay_label"] = np.where(work["is_in_play"] == 1, "in_play", "pre_match")
    work["px_bucket"] = pd.cut(
        work["src_price"],
        [0.0, 0.40, 0.50, 0.60, 0.75, 1.01],
        labels=["<=0.40", "0.40-0.50", "0.50-0.60", "0.60-0.75", "0.75-0.90+"],
    )
    exec_drift = (
        (work["meta_exec_ref_price"] - work["src_price"]) * 100.0
        if "meta_exec_ref_price" in work.columns
        else work["drift_delay_c"]
    )
    work["drift_bucket"] = pd.cut(
        exec_drift,
        [-1000.0, -2.0, 0.0, 2.0, 1000.0],
        labels=["drop_>2c", "-2c..0c", "0c..+2c", "rise_>2c"],
    )
    work["entry_type"] = np.where(work["is_add"] == 1, "add_to_position", "first_entry")
    work["horizon_label"] = np.where(work.get("horizon_rail_ok", 1) == 1, "<=7d", ">7d")

    prim_col = primary_col_name(cfg)
    filled = work[work["y_filled"] == 1] if "y_filled" in work else work[work["y_ret"].notna()]
    maker_hold = work["ret__maker__hold"].dropna() if "ret__maker__hold" in work else pd.Series(dtype=float)
    overall = {
        "n": int(len(work)),
        "primary_col": prim_col,
        "primary_fill_pct": round(100.0 * len(filled) / len(work), 1),
        "primary_ret_per_fill": round(float(filled[prim_col].mean()), 4) if len(filled) and prim_col in filled else None,
        "primary_pnl_per_signal": round(float(work["y_pnl_usd"].mean()), 4),
        "maker_hold_ret_per_fill": round(float(maker_hold.mean()), 4) if len(maker_hold) else None,
    }
    pre = work["is_in_play"] == 0
    pre_7d = pre & (work.get("horizon_rail_ok", pd.Series(1, index=work.index)) == 1)
    return {
        "overall": overall,
        "matrix_all": entry_exit_matrix(work, cfg),
        "matrix_prematch": entry_exit_matrix(work, cfg, pre),
        "matrix_prematch_7d": entry_exit_matrix(work, cfg, pre_7d),
        "by_inplay": _bucket_table(work, "inplay_label", cfg),
        "by_horizon": _bucket_table(work, "horizon_label", cfg),
        "by_entry_type": _bucket_table(work, "entry_type", cfg),
        "by_price": _bucket_table(work, "px_bucket", cfg),
        "by_drift": _bucket_table(work, "drift_bucket", cfg),
        "by_category": _bucket_table(work, "category", cfg),
    }


def _render_matrix(title: str, rows: list[dict[str, Any]], cfg: PipelineConfig) -> list[str]:
    if not rows:
        return []
    taker_labels = [f"taker+{c}c" for c in cfg.slippage_stress_cents]
    hdr = "| Выход \\ Вход | Maker: fill % | Maker: ret/fill | Maker: $/сигнал |"
    sep = "|---|---:|---:|---:|"
    for tl in taker_labels:
        hdr += f" {tl}: fill % | {tl}: ret/fill | {tl}: $/сигнал |"
        sep += "---:|---:|---:|"
    out = [f"### {title}", "", hdr, sep]
    for r in rows:
        line = f"| `{r['policy']}` | {r.get('maker_fill_pct', 0):.1f}% | "
        mr = r.get("maker_ret_fill")
        line += (f"{mr*100:.2f}%" if mr is not None else "n/a") + f" | ${r.get('maker_pnl_sig', 0):+.3f} |"
        for tl in taker_labels:
            tr = r.get(f"{tl}_ret_fill")
            line += f" {r.get(f'{tl}_fill_pct', 0):.1f}% | " + (f"{tr*100:.2f}%" if tr is not None else "n/a")
            line += f" | ${r.get(f'{tl}_pnl_sig', 0):+.3f} |"
        out.append(line)
    out.append("")
    return out


def render_diagnostics_markdown(diag: dict[str, Any], cfg: PipelineConfig) -> str:
    if not diag:
        return ""
    ov = diag["overall"]
    pr = f"{ov['primary_ret_per_fill']*100:.2f}%" if ov["primary_ret_per_fill"] is not None else "n/a"
    mh = f"{ov['maker_hold_ret_per_fill']*100:.2f}%" if ov["maker_hold_ret_per_fill"] is not None else "n/a"
    lines = [
        "## Эмпирическая диагностика копирования (одинаковый набор сигналов)",
        "",
        f"- Сигналов в ценовой полосе {cfg.min_copy_price:.2f}–{cfg.max_copy_price:.2f}: **{ov['n']}**",
        f"- Основной режим (`{cfg.primary_entry_mode}` + `{cfg.primary_exit}`): fill **{ov['primary_fill_pct']:.1f}%**, "
        f"return на исполненную копию **{pr}**, PnL на сигнал (с учётом EXPIRED) **${ov['primary_pnl_per_signal']:+.3f}**",
        f"- Maker + hold до расчёта (return/fill): **{mh}**",
        "",
        "> `$/сигнал` = полный PnL всех исполненных копий, делённый на ВСЕ сигналы среза "
        "(неисполненные maker-заявки дают $0). Это честная метрика сравнения maker против taker.",
        "",
    ]
    lines += _render_matrix("Матрица «вход × выход» — ВСЕ сигналы", diag["matrix_all"], cfg)
    lines += _render_matrix("Матрица «вход × выход» — только PRE-MATCH", diag["matrix_prematch"], cfg)
    lines += _render_matrix("Матрица «вход × выход» — PRE-MATCH и горизонт ≤7 дней", diag["matrix_prematch_7d"], cfg)

    def table(title: str, rows: list[dict[str, Any]], note: str = "") -> list[str]:
        t1 = max(1, cfg.primary_slippage_cents - 1)
        out = [
            f"### {title}",
            "",
            f"| Срез | Сигналов | Maker fill % | Primary ret/fill | Maker hold ret/fill | Taker+{t1}c hold ret/fill | WR расчёта |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
        for r in rows:
            fmt = lambda v: f"{v*100:.2f}%" if v is not None else "n/a"
            out.append(
                f"| {r['bucket']} | {r['n']} | {r['fill_pct']:.1f}% | {fmt(r['primary_ret'])} | "
                f"{fmt(r['hold_maker_ret'])} | {fmt(r['hold_taker_ret'])} | {r['settle_wr']*100:.1f}% |"
            )
        if note:
            out += ["", note]
        return out + [""]

    lines += table("Pre-match против Live (in-play)", diag["by_inplay"])
    lines += table("Горизонт рынка (лимит сканера 7 дней против 180 дней в Railway)", diag["by_horizon"])
    lines += table("Первый вход против докупки (add)", diag["by_entry_type"])
    lines += table("Цена входа источника", diag["by_price"])
    lines += table(
        "Дрейф цены за окно задержки после сделки источника",
        diag["by_drift"],
        "> **Adverse selection maker-лимитки:** bid по цене источника исполняется при возврате цены вниз "
        "и не исполняется при продолжении роста. Смотрите `Maker fill %` по строкам дрейфа.",
    )
    lines += table("Категория рынка", diag["by_category"])
    return "\n".join(lines)
