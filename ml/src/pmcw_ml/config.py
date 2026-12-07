"""Pipeline configuration (stdlib JSON/TOML friendly, no extra YAML dependency)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class PipelineConfig:
    # Universe / backfill
    leaderboard_limit: int = 150
    leaderboard_period: str = "MONTH"
    extra_wallets: dict[str, str] = field(default_factory=dict)
    max_trades_per_wallet: int = 3000
    min_source_fill_usd: float = 25.0
    lookback_days: int = 45
    warmup_days: int = 30  # extra history before train window for wallet stats

    # Copy simulation (MUST match paper bot behavior; defaults = Railway /api/state)
    clip_usd: float = 10.0
    entry_delay_s: int = 12
    price_bucket_s: int = 300  # use 60 for <=7d recent runs if finer entry needed
    slippage_stress_cents: tuple[int, ...] = (1, 2, 3)
    primary_slippage_cents: int = 2
    fee_bps: float = 0.0  # COPY_MAKER_0FEE = 0; set >0 for taker markets with fees
    min_copy_price: float = 0.30  # Railway settings.copy_price_min
    max_copy_price: float = 0.90  # Railway settings.copy_price_max
    max_signal_horizon_hours: float = 168.0  # scanner 7d (Railway had 4320h = 180d!)
    taker_max_slippage_c: float = 1.8  # Railway settings.max_slippage_cents
    maker_fill_ttl_s: int = 900  # resting maker TTL proxy for fill simulation
    maker_touch_buffer_c: float = 0.5  # require trade-through below limit for queue safety
    exit_slippage_c: float = 1.0  # market exits (stop / mirror / time-stop) penalty
    enforce_entry_price_band: bool = True  # only emit signals Railway would attempt

    # Exit policies (Railway: TP +45%, dead-bid ~ -75%, time-stop 1h before end, mirror sells)
    take_profit_pct: float | None = 0.45
    stop_loss_pct: float | None = 0.75
    time_stop_hours_before_end: float | None = 1.0
    mirror_source_exits: bool = True
    primary_entry_mode: str = "maker"  # "maker" (Railway COPY_MAKER_0FEE) or "taker"
    primary_exit: str = "railway"  # railway | railway_nomirror | tp45_sl35 | tp45_sl25 | mirror_only | hold
    max_add_signals_per_episode: int = 2

    # Safety rails (hard filters that ML does NOT override)
    max_spread_cents: float = 3.0
    min_depth_2c_usd: float = 100.0
    max_source_to_depth_ratio: float = 10.0
    max_legs_per_event: int = 1
    min_roundtrip_minutes_for_buy_only: float = 20.0
    copy_source_sells: bool = False

    # Walk-forward & promotion gate
    # Rolling 10d train / 3d OOS test while history accumulates; promotion gate
    # (min_oos_trades=60, CI>0, +2c stress>0) stays strict regardless of fold size.
    wf_train_days: int = 10
    wf_test_days: int = 3
    wf_step_days: int = 3
    min_train_rows: int = 400
    min_oos_trades: int = 60
    top_k_per_day: int = 2
    min_ev_per_trade: float = 0.01  # +1% expected return on clip after slippage
    max_daily_new_wallets: int = 2
    bayes_kappa: float = 15.0
    bayes_base_wr: float = 0.45

    # Paths
    data_dir: str = "ml_data"
    cache_db: str = "ml_cache/api_cache.sqlite"

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PipelineConfig":
        if path is None:
            return cls()
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if "slippage_stress_cents" in raw:
            raw["slippage_stress_cents"] = tuple(raw["slippage_stress_cents"])
        return cls(**raw)

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
