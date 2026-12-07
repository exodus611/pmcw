import pytest

from pmcw_ml.bayesian import (
    BetaPrior,
    should_retire_wallet,
    shrunk_win_rate,
    win_rate_lower_bound,
)


def test_shrinkage_pulls_small_samples_to_prior():
    prior = BetaPrior(base_rate=0.45, strength=20.0)
    assert shrunk_win_rate(0, 0, prior) == pytest.approx(0.45)
    one_win = shrunk_win_rate(1, 0, prior)
    assert 0.45 < one_win < 0.55  # not treated as 100% WR!
    big = shrunk_win_rate(180, 20, prior)
    assert big == pytest.approx((9.0 + 180) / 220.0)


def test_lower_bound_is_conservative():
    prior = BetaPrior(base_rate=0.45, strength=20.0)
    lb = win_rate_lower_bound(8, 2, prior, quantile=0.10)
    mean = shrunk_win_rate(8, 2, prior)
    assert 0.0 < lb < mean


def test_early_retirement_on_negative_edge():
    # One lucky win must not retire, nor prove edge.
    retire, reason, _ = should_retire_wallet([1.5], min_copies=2)
    assert not retire
    # Repeated stop-outs / losses retire well before 5 full trades if edge is clearly negative.
    retire, reason, p_ev = should_retire_wallet([-0.25, -0.25, -1.0, -0.25], min_copies=2)
    assert retire
    assert p_ev < 0.20


def test_hard_loss_streak_backstop():
    retire, reason, _ = should_retire_wallet([2.0, 2.0, -0.15, -0.20, -0.30, -0.10])
    assert retire
    assert "consecutive" in reason
