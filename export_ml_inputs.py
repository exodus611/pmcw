#!/usr/bin/env python3
"""Bridge scanner outputs + Railway paper state -> pmcw-ml scoring inputs.

Writes (under --output-dir, default .ml-input):
  candidates.json   : [{address, name, status, source}] union of current watchlist,
                      previous watchlist and recently retired wallets (so shadow
                      scoring keeps auditing wallets after retirement).
  paper_copies.json : [{wallet, ret_pct, pnl_usd, cost_usd, closed_at, closed: True}]
                      reconstructed from Railway /api/state closed PMCW positions.

Public code only; all generated files stay out of git and are published to pmcw-private.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import requests


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[export-ml] skipping unreadable {path}: {exc}", file=sys.stderr)
        return None


def _fnum(v: Any) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def build_candidates(*docs: Any) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        for row in list(doc.get("wallets") or []) + list(doc.get("retired_wallets") or []):
            addr = str(row.get("address") or "").lower()
            if not addr.startswith("0x"):
                continue
            seen[addr] = {
                "address": addr,
                "name": row.get("name") or row.get("username") or addr[:10],
                "status": row.get("status") or ("watchlist" if "reason" not in row else "retired"),
            }
    return sorted(seen.values(), key=lambda x: x["address"])


def build_backfill_wallets(
    candidates: list[dict[str, Any]],
    scan_stats: dict[str, Any] | None,
    extra_wallets: dict[str, str] | None = None,
    max_wallets: int = 40,
) -> dict[str, str]:
    """Bounded backfill universe so cold Actions runs never walk 600+ rejected wallets.

    Priority 0: watchlist / previous watchlist / Railway retired & paper-tracked wallets,
                configured extra_wallets, and near-misses.
    Priority 1: highest-scored rejected candidates up to `max_wallets` total.
    Existing dataset.parquet rows are merged by cli backfill, so history is preserved.
    """
    out: dict[str, str] = {}
    for c in candidates:
        addr = str(c.get("address") or "").lower()
        if addr.startswith("0x"):
            out[addr] = c.get("name") or addr[:10]
    for name, addr in (extra_wallets or {}).items():
        a = str(addr or "").lower()
        if a.startswith("0x"):
            out.setdefault(a, name)
    ss = scan_stats or {}
    for row in ss.get("near_misses") or []:
        addr = str(row.get("address") or "").lower()
        if addr.startswith("0x"):
            out.setdefault(addr, row.get("name") or addr[:10])
    if max_wallets > 0 and len(out) < max_wallets:
        rejected = sorted(
            (r for r in ss.get("rejected") or [] if isinstance(r, dict)),
            key=lambda r: (_fnum(r.get("score")) or 0.0),
            reverse=True,
        )
        for row in rejected:
            if len(out) >= max_wallets:
                break
            addr = str(row.get("address") or "").lower()
            if not addr.startswith("0x") or addr in out:
                continue
            reasons = set(row.get("failed_reasons") or [])
            if "blocked_address" in reasons:
                continue
            out[addr] = row.get("name") or addr[:10]
    return dict(sorted(out.items()))


def extract_paper_copies(state: dict[str, Any]) -> list[dict[str, Any]]:
    pmcw = state.get("pmcw") or {}
    rows = list(pmcw.get("wallets") or []) + list(pmcw.get("retired_wallets") or [])
    # Map both full address and Railway's short ref prefix (first 8 hex chars).
    prefix_map: dict[str, str] = {}
    for r in rows:
        addr = str(r.get("address") or "").lower()
        if addr.startswith("0x"):
            prefix_map[addr[:8]] = addr

    copies: list[dict[str, Any]] = []
    for pos in state.get("closed_positions") or []:
        if str(pos.get("sleeve") or "").upper() != "PMCW":
            continue
        cost = _fnum(pos.get("cost_usd"))
        pnl = _fnum(pos.get("realized_pnl_usd"))
        if not cost or cost <= 0 or pnl is None:
            continue
        ref = str(pos.get("source_ref") or "").lower()
        addr = next((a for p, a in prefix_map.items() if p in ref), None)
        if not addr:
            continue
        copies.append(
            {
                "wallet": addr,
                "ret_pct": pnl / cost,
                "pnl_usd": round(pnl, 4),
                "cost_usd": round(cost, 4),
                "closed_at": int(_fnum(pos.get("closed_at")) or 0),
                "title": pos.get("title") or pos.get("question") or "",
                "closed": True,
            }
        )
    copies.sort(key=lambda x: x["closed_at"])
    return copies


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scan-dir", default=".scan-output")
    ap.add_argument("--output-dir", default=".ml-input")
    ap.add_argument(
        "--state-url",
        default="https://polyquant-autopilot-production.up.railway.app/api/state",
    )
    ap.add_argument("--timeout", type=float, default=15.0)
    ap.add_argument("--ml-config", default="ml-config.json")
    ap.add_argument("--backfill-max-wallets", type=int, default=40)
    args = ap.parse_args()

    scan_dir = Path(args.scan_dir)
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    current = _load_json(scan_dir / "watchlist.json") or {}
    previous = _load_json(scan_dir / "previous-watchlist.json") or {}
    scan_stats = _load_json(scan_dir / "scan_stats.json") or {}
    ml_cfg = _load_json(Path(args.ml_config)) or {}
    candidates = build_candidates(current, previous)
    (out_dir / "candidates.json").write_text(json.dumps(candidates, indent=2), encoding="utf-8")

    copies: list[dict[str, Any]] = []
    state = None
    try:
        resp = requests.get(args.state_url, timeout=args.timeout)
        resp.raise_for_status()
        state = resp.json()
        copies = extract_paper_copies(state)
        # Also add any PMCW wallet from Railway state (even if retired earlier).
        candidates = build_candidates(current, previous, state.get("pmcw") or {})
        (out_dir / "candidates.json").write_text(json.dumps(candidates, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"[export-ml] WARNING: could not fetch Railway state: {exc}", file=sys.stderr)

    (out_dir / "paper_copies.json").write_text(json.dumps(copies, indent=2), encoding="utf-8")
    if state is not None:
        # Compact public-safe copy of bot settings relevant to replay parity.
        settings = state.get("settings") or {}
        keep = {
            k: settings.get(k)
            for k in (
                "execution_mode",
                "simulated_copy_delay_sec",
                "copy_use_limit_orders",
                "copy_price_min",
                "copy_price_max",
                "max_slippage_cents",
                "auto_tp_roi_pct",
                "pmcw_min_horizon_hours",
                "pmcw_max_horizon_hours",
                "pmcw_clip_usd",
                "max_positions_pmcw",
            )
            if k in settings
        }
        (out_dir / "railway_execution_settings.json").write_text(
            json.dumps(keep, indent=2), encoding="utf-8"
        )
    bf_wallets = build_backfill_wallets(
        candidates, scan_stats, ml_cfg.get("extra_wallets") or {}, max_wallets=args.backfill_max_wallets
    )
    (out_dir / "backfill_wallets.json").write_text(json.dumps(bf_wallets, indent=2), encoding="utf-8")
    print(
        f"[export-ml] candidates={len(candidates)} backfill_wallets={len(bf_wallets)} "
        f"closed_paper_copies={len(copies)} -> {out_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
