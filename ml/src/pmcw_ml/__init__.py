"""PMCW ML: point-in-time copy-trading dataset builder, walk-forward trainer and scorer."""

__version__ = "0.2.0"
FEATURE_SCHEMA_VERSION = 2  # v2: PIT drift_delay_c (<=decision_ts) + swept live open_positions_n
