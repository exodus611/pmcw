"""Command-line entry points for local runs and GitHub Actions."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

import pandas as pd

from .backfill import build_dataset
from .book_logger import log_book_snapshots
from .config import PipelineConfig
from .polymarket_api import PolymarketClient
from .score import audit_wallet, score_candidates
from .train import train_and_gate


def _load_json(path: str | Path | None, default: Any = None) -> Any:
    if not path:
        return default
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _make_client(cfg: PipelineConfig) -> PolymarketClient:
    return PolymarketClient(cache_path=cfg.cache_db)


def cmd_backfill(args: argparse.Namespace) -> int:
    cfg = PipelineConfig.load(args.config)
    if args.lookback_days:
        cfg.lookback_days = args.lookback_days
    if args.limit_wallets:
        cfg.leaderboard_limit = args.limit_wallets
    client = _make_client(cfg)
    wallets = None
    if args.wallets_file:
        wallets = {k.lower(): v for k, v in _load_json(args.wallets_file, {}).items()}
    elif args.wallets:
        wallets = {w.strip().lower(): w.strip()[:10] for w in args.wallets.split(",") if w.strip()}
    out_dir = Path(cfg.data_dir)
    ckpt_dir = (out_dir / "partials") if args.append else None
    df, summary = build_dataset(
        client, cfg, wallets=wallets, max_workers=args.workers, checkpoint_dir=ckpt_dir
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "dataset.parquet"
    if out_path.exists() and args.append:
        prev = pd.read_parquet(out_path)
        if df.empty:
            df = prev.copy()
            summary["kept_existing_dataset"] = True
        elif not prev.empty:
            for col in set(prev.columns) - set(df.columns):
                try:
                    df[col] = pd.array([pd.NA] * len(df), dtype=prev[col].dtype)
                except (TypeError, ValueError):
                    df[col] = None
            for col in set(df.columns) - set(prev.columns):
                try:
                    prev[col] = pd.array([pd.NA] * len(prev), dtype=df[col].dtype)
                except (TypeError, ValueError):
                    prev[col] = None
            df = (
                pd.concat([prev, df], ignore_index=True)
                .drop_duplicates(subset=["signal_id"], keep="last")
                .sort_values("signal_ts")
                .reset_index(drop=True)
            )
    if df.empty:
        (out_dir / "backfill_summary.json").write_text(json.dumps(summary, indent=2, default=str))
        print(json.dumps({k: v for k, v in summary.items() if k != "per_wallet"}, indent=2))
        return 2
    df.to_parquet(out_path, index=False)
    summary["total_dataset_rows_after_merge"] = int(len(df))
    (out_dir / "backfill_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != "per_wallet"}, indent=2))
    return 0


def cmd_train(args: argparse.Namespace) -> int:
    cfg = PipelineConfig.load(args.config)
    data_path = Path(cfg.data_dir) / "dataset.parquet"
    if not data_path.exists():
        raise SystemExit(f"Dataset not found: {data_path}. Run backfill first.")
    df = pd.read_parquet(data_path)
    summary = train_and_gate(df, cfg, out_dir=cfg.data_dir)
    print(json.dumps(summary["promotion"], indent=2))
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    cfg = PipelineConfig.load(args.config)
    client = _make_client(cfg)
    raw = _load_json(args.candidates, None)
    if isinstance(raw, dict):
        candidates = raw.get("wallets") or raw.get("candidates") or []
    elif isinstance(raw, list):
        candidates = [{"address": c} if isinstance(c, str) else c for c in raw]
    else:
        candidates = [{"address": a, "name": n} for n, a in cfg.extra_wallets.items()]
    paper = _load_json(args.paper_copies, [])
    if isinstance(paper, dict):
        paper = paper.get("copies") or paper.get("closed") or []
    result = score_candidates(
        client,
        cfg,
        candidates,
        mode=args.mode,
        paper_copies=paper,
        log_books_path=args.log_books,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, default=str), encoding="utf-8")
    print(f"Wrote {out_path} (model={result['model_source']}, wallets={len(result['wallets'])})")
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    cfg = PipelineConfig.load(args.config)
    client = _make_client(cfg)
    wallets = _load_json(args.wallets_file, cfg.extra_wallets)
    reports = [
        audit_wallet(client, cfg, addr, name=name, max_rows=args.max_rows, since_days=args.since_days)
        for name, addr in wallets.items()
    ]
    df = pd.DataFrame(reports)
    cols = [
        "name", "n_closed_exited", "n_unredeemed_lost", "wins", "losses",
        "true_win_rate", "true_profit_factor", "net_pnl_usd", "top1_win_share",
    ]
    print(df[cols].to_string(index=False))
    if args.out:
        Path(args.out).write_text(json.dumps(reports, indent=2), encoding="utf-8")
    return 0


def cmd_log_books(args: argparse.Namespace) -> int:
    cfg = PipelineConfig.load(args.config)
    client = _make_client(cfg)
    signals = _load_json(args.signals, [])
    if isinstance(signals, dict):
        signals = signals.get("signals", [])
    out_path = args.out or str(Path(cfg.data_dir) / "book_snapshots.parquet")
    df = log_book_snapshots(client, signals, cfg, out_path)
    print(f"Logged {len(df)} book snapshots -> {out_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pmcw-ml", description="Polymarket copy-trading ML pipeline")
    p.add_argument("--config", default=None, help="Path to JSON config")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="command", required=True)

    b = sub.add_parser("backfill", help="Build counterfactual copy dataset from public history")
    b.add_argument("--wallets-file", help="JSON {name: 0xaddress}")
    b.add_argument("--wallets", help="Comma-separated 0x addresses")
    b.add_argument("--limit-wallets", type=int, default=None)
    b.add_argument("--lookback-days", type=int, default=None)
    b.add_argument("--workers", type=int, default=6)
    b.add_argument("--append", action="store_true", help="Merge with existing dataset.parquet by signal_id")
    b.set_defaults(func=cmd_backfill)

    t = sub.add_parser("train", help="Purged walk-forward evaluation + champion-challenger gate")
    t.set_defaults(func=cmd_train)

    s = sub.add_parser("score", help="Score scanner candidates in shadow/enforce mode")
    s.add_argument("--candidates", help="candidates.json from scanner")
    s.add_argument("--paper-copies", help="paper copy outcomes JSON for Bayesian retirement")
    s.add_argument("--mode", choices=["shadow", "enforce"], default="shadow")
    s.add_argument("--log-books", help="Optional parquet path to append live book snapshots")
    s.add_argument("--out", default="ml_data/ml_scores.json")
    s.set_defaults(func=cmd_score)

    a = sub.add_parser("audit", help="True wallet PnL/WR audit (CLOSED + REDEEMABLE_LOST)")
    a.add_argument("--wallets-file", help="JSON {name: 0xaddress}")
    a.add_argument("--max-rows", type=int, default=300)
    a.add_argument("--since-days", type=int, default=30)
    a.add_argument("--out", default=None)
    a.set_defaults(func=cmd_audit)

    lb = sub.add_parser("log-books", help="Snapshot CLOB books for signal token_ids")
    lb.add_argument("--signals", required=True, help="JSON list of {token_id, wallet, src_price, src_fill_usd}")
    lb.add_argument("--out", default=None)
    lb.set_defaults(func=cmd_log_books)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
