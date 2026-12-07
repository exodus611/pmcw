"""Bayesian shrinkage for small-sample wallet and copy-trading statistics.

Raw win rate on 5-15 trades is noise. We shrink toward a base rate using a
Beta(alpha0, beta0) prior and make retirement decisions on the posterior
probability that a copy's expected return is positive, not after a fixed
count of 5 losing copies.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy.stats import beta as beta_dist


@dataclass(frozen=True)
class BetaPrior:
    base_rate: float = 0.45
    strength: float = 15.0  # equivalent prior sample size (kappa)

    def __post_init__(self) -> None:
        if not (0.0 < self.base_rate < 1.0):
            raise ValueError("base_rate must be in (0, 1)")
        if self.strength <= 0:
            raise ValueError("strength must be > 0")

    @property
    def alpha0(self) -> float:
        return self.base_rate * self.strength

    @property
    def beta0(self) -> float:
        return (1.0 - self.base_rate) * self.strength


def shrunk_win_rate(wins: int, losses: int, prior: BetaPrior = BetaPrior()) -> float:
    if wins < 0 or losses < 0:
        raise ValueError("wins/losses must be non-negative")
    a = prior.alpha0 + wins
    b = prior.beta0 + losses
    return float(a / (a + b))


def win_rate_lower_bound(
    wins: int,
    losses: int,
    prior: BetaPrior = BetaPrior(),
    quantile: float = 0.10,
) -> float:
    """Conservative lower credible bound of true win probability."""
    if not (0.0 < quantile < 0.5):
        raise ValueError("quantile must be in (0, 0.5)")
    a = prior.alpha0 + wins
    b = prior.beta0 + losses
    return float(beta_dist.ppf(quantile, a, b))


def shrunk_ev(
    sample_mean: float,
    n: int,
    prior_mean: float = 0.0,
    kappa: float = 20.0,
) -> float:
    """Empirical-Bayes shrinkage of expected return toward prior_mean."""
    if n < 0 or kappa <= 0:
        raise ValueError("n must be >= 0 and kappa > 0")
    if n == 0:
        return float(prior_mean)
    w = n / (n + kappa)
    return float(w * sample_mean + (1.0 - w) * prior_mean)


def prob_positive_ev_normal(
    returns: list[float] | np.ndarray,
    prior_mean: float = -0.02,
    prior_kappa: float = 10.0,
    prior_var: float = 0.25,
) -> float:
    """Posterior P(E[r] > 0) under a conjugate Normal-Normal model.

    Works for skewed copy returns as a fast analytical approximation; exact
    bootstrap on realized copy returns can be layered on top in reports.
    """
    arr = np.asarray([r for r in returns if np.isfinite(r)], dtype=float)
    n = len(arr)
    prec0 = prior_kappa / prior_var
    if n == 0:
        mean_n = prior_mean
        prec_n = prec0
    else:
        var_r = float(np.var(arr, ddof=1)) if n > 1 else prior_var
        var_r = max(var_r, 1e-4)
        sum_r = float(np.sum(arr))
        prec_n = prec0 + n / var_r
        mean_n = (prec0 * prior_mean + sum_r / var_r) / prec_n
    sd_n = float(np.sqrt(1.0 / prec_n))
    if sd_n <= 0:
        return float(mean_n > 0)
    from scipy.stats import norm

    return float(1.0 - norm.cdf(0.0, loc=mean_n, scale=sd_n))


def should_retire_wallet(
    copy_returns: list[float] | np.ndarray,
    min_copies: int = 2,
    max_prob_positive_ev: float = 0.20,
    hard_loss_streak: int = 4,
) -> tuple[bool, str, float]:
    """Early retirement rule evaluated after EVERY closed copy.

    Returns (retire, reason, posterior_prob_positive_ev).
    Keeps the legacy hard stop (5 closed copies <= -10% each or cumulative)
    as a backstop while catching negative edge much earlier.
    """
    arr = [float(r) for r in copy_returns if np.isfinite(r)]
    n = len(arr)
    p_ev = prob_positive_ev_normal(arr)
    if n >= hard_loss_streak and all(r <= -0.10 for r in arr[-hard_loss_streak:]):
        return True, f"{hard_loss_streak}_consecutive_losses_<=-10%", p_ev
    if n >= 5 and sum(arr) <= -0.50:
        return True, "cumulative_copy_return_<=-50%", p_ev
    if n >= min_copies and p_ev < max_prob_positive_ev:
        return True, f"posterior_P(EV>0)={p_ev:.3f}<{max_prob_positive_ev:.2f}", p_ev
    return False, "keep", p_ev
