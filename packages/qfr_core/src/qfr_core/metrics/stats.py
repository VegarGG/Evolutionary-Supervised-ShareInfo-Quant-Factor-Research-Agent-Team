"""Newey-West t, PSR, DSR and PBO by CSCV (PLAN Sections 8.5 and 8.7)."""

import math
from itertools import combinations
from statistics import NormalDist
from typing import TYPE_CHECKING

import numpy as np

from qfr_core.metrics.matrix import Array

if TYPE_CHECKING:
    from qfr_core.metrics.factor import FactorSeries

EULER_GAMMA = 0.5772156649015329
_NORMAL = NormalDist()


def newey_west_lag(observations: int, horizon: int) -> int:
    """The larger of h and floor(4 (T / 100)^(2/9))."""
    return max(horizon, int(math.floor(4.0 * (observations / 100.0) ** (2.0 / 9.0))))


def newey_west_t(series: Array, lag: int) -> float | None:
    """Mean divided by its Newey-West standard error with Bartlett weights."""
    finite = np.isfinite(series)
    x = series[finite]
    count = x.size
    if count < 2:
        return None
    # Missing dates contribute no score. Keeping them on the calendar preserves
    # the actual separation of the observed date pairs in each autocovariance.
    dev = np.zeros_like(series, dtype=np.float64)
    dev[finite] = x - x.mean()
    variance = float(dev @ dev) / count
    lag = min(lag, len(series) - 1)
    for k in range(1, lag + 1):
        weight = 1.0 - k / (lag + 1.0)
        variance += 2.0 * weight * float(dev[k:] @ dev[:-k]) / count
    if not variance > 0:
        return None
    return float(x.mean() / math.sqrt(variance / count))


def moments(returns: Array) -> tuple[float, float, float, int]:
    """Per-period Sharpe (ddof 1), skewness and raw (Pearson) kurtosis, and T.

    Skewness and kurtosis are the population moment ratios used by Bailey and
    Lopez de Prado; kurtosis is 3 for a normal distribution.
    """
    x = returns[np.isfinite(returns)]
    count = x.size
    if count < 3:
        raise ValueError("at least three returns are needed")
    sd = float(x.std(ddof=1))
    if not sd > 0:
        raise ValueError("returns have no variance")
    dev = x - x.mean()
    m2 = float(np.mean(dev**2))
    skew = float(np.mean(dev**3)) / m2**1.5
    kurt = float(np.mean(dev**4)) / m2**2
    return float(x.mean()) / sd, skew, kurt, count


def psr(sharpe: float, benchmark: float, observations: int, skew: float, kurt: float) -> float:
    """PSR(SR*) = Phi((SR - SR*) sqrt(T - 1) / sqrt(1 - g3 SR + (g4 - 1) / 4 SR^2))."""
    spread = 1.0 - skew * sharpe + (kurt - 1.0) / 4.0 * sharpe**2
    if not spread > 0:
        raise ValueError("the PSR denominator is not positive for these moments")
    z = (sharpe - benchmark) * math.sqrt(observations - 1) / math.sqrt(spread)
    return _NORMAL.cdf(z)


def expected_max_sharpe(variance: float, trials: int) -> float:
    """SR0 = sqrt(V) ((1 - gamma) Phi^-1(1 - 1/N) + gamma Phi^-1(1 - 1/(N e)))."""
    if trials < 2:
        raise ValueError("the deflated Sharpe ratio needs at least two trials")
    if variance < 0:
        raise ValueError("the Sharpe variance must be non-negative")
    first = _NORMAL.inv_cdf(1.0 - 1.0 / trials)
    second = _NORMAL.inv_cdf(1.0 - 1.0 / (trials * math.e))
    return math.sqrt(variance) * ((1.0 - EULER_GAMMA) * first + EULER_GAMMA * second)


def dsr(
    sharpe: float, observations: int, skew: float, kurt: float, variance: float, trials: int
) -> float:
    """DSR = PSR(SR0) with SR0 from the trial count and the Sharpe variance."""
    return psr(sharpe, expected_max_sharpe(variance, trials), observations, skew, kurt)


def _sharpe_columns(block: Array) -> Array:
    with np.errstate(invalid="ignore", divide="ignore"):
        sd = block.std(axis=0, ddof=1)
        out = block.mean(axis=0) / sd
    out[~(sd > 0)] = np.nan
    return np.asarray(out, dtype=np.float64)


def _average_rank(values: Array, index: int) -> float:
    """1-based rank of values[index] among values, ties averaged."""
    target = values[index]
    below = float(np.sum(values < target))
    equal = float(np.sum(values == target))
    return below + (equal + 1.0) / 2.0


def pbo(returns: Array, blocks: int) -> tuple[float, list[float]]:
    """Probability of backtest overfitting by CSCV (Bailey, Borwein, Lopez de Prado, Zhu).

    returns is the T x N matrix of daily returns, one column per version. Rows split into
    S = blocks contiguous blocks (the protocol's pbo_blocks); for each choice of S/2
    in-sample blocks, the best in-sample column's out-of-sample relative rank
    w = rank / (N + 1) gives lambda = ln(w / (1 - w)).
    PBO is the share of lambda <= 0. Ties in in-sample Sharpe pick the first column.
    Returns PBO and the lambda values in combination order.
    """
    if returns.ndim != 2 or returns.shape[1] < 2:
        raise ValueError("PBO needs a T x N matrix with N >= 2")
    if blocks < 2 or blocks % 2:
        raise ValueError("the block count must be even and at least 2")
    if not np.isfinite(returns).all():
        raise ValueError("PBO needs complete returns; drop or fill missing days first")
    parts = np.array_split(np.arange(returns.shape[0]), blocks)
    if min(len(p) for p in parts) < 2:
        raise ValueError("each block needs at least two rows")
    columns = returns.shape[1]
    logits: list[float] = []
    for chosen in combinations(range(blocks), blocks // 2):
        inside = np.concatenate([parts[b] for b in chosen])
        outside = np.concatenate([parts[b] for b in range(blocks) if b not in chosen])
        in_sharpe = _sharpe_columns(returns[inside])
        out_sharpe = _sharpe_columns(returns[outside])
        if not (np.isfinite(in_sharpe).all() and np.isfinite(out_sharpe).all()):
            raise ValueError("CSCV requires defined Sharpe ratios for every strategy on both folds")
        best = int(np.argmax(in_sharpe))
        omega = _average_rank(out_sharpe, best) / (columns + 1.0)
        logits.append(math.log(omega / (1.0 - omega)))
    if not logits:
        raise ValueError("no combination had a defined in-sample Sharpe ratio")
    return float(np.mean(np.array(logits) <= 0.0)), logits


def nonoverlapping_cohort_slice(horizon: int) -> slice:
    """Decision sessions with prior same-horizon turnover and an in-window exit.

    At t=horizon the prior cohort at t=0 exists. Execution is at t+1 and
    liquidation at t+1+h. Missing realizations inside this calendar remain NaN.
    """
    if horizon < 1:
        raise ValueError("horizon must be positive")
    return slice(horizon, -(horizon + 1), horizon)


def nonoverlapping_net_returns(net_returns: Array, horizon: int) -> Array:
    return net_returns[nonoverlapping_cohort_slice(horizon)]


def confirmation_cohort(
    development: "FactorSeries", confirmation: "FactorSeries", horizon: int
) -> tuple[Array, list[str]]:
    """Align decision dates with realized, non-overlapping returns within each window."""
    stride = nonoverlapping_cohort_slice(horizon)
    returns = np.concatenate((development.ls_net[stride], confirmation.ls_net[stride]))
    dates = [
        day.isoformat() for window in (development, confirmation) for day in window.dates[stride]
    ]
    return returns, dates


def selection_statistics(
    returns: Array,
    peers: list[Array],
    trials: int,
    blocks: int,
    *,
    fold_boundary: int | None = None,
) -> dict[str, float | int | str | None]:
    """Compare aligned, non-overlapping net return observations at one horizon.

    DSR uses the cumulative number of looks. The variance floor is the null
    sampling variance of a per-period Sharpe; empirical dispersion across
    eligible official trials can increase it. CSCV requires at least two
    distinct strategies and two complete observations per temporal block. Use
    the largest even block count the common sample can support, capped at the
    protocol target. Require at least four blocks (six symmetric partitions).
    """
    if trials < 1:
        raise ValueError("trial count must be positive")
    if blocks < 4 or blocks % 2:
        raise ValueError("the CSCV block target must be even and at least four")
    matrix = np.column_stack([*peers, returns])
    common = np.isfinite(matrix).all(axis=1)
    common_count = int(common.sum())
    effective_blocks = min(blocks, 2 * (common_count // 4))
    observations = int(np.isfinite(returns).sum())
    lag = newey_west_lag(observations, 1)
    net = returns
    if fold_boundary is not None:
        if not 0 <= fold_boundary <= len(returns):
            raise ValueError("fold boundary must lie within the return series")
        # Both folds contribute to the pooled mean and observation count. The
        # embargo breaks lag products across folds for the HAC standard error.
        net = np.concatenate(
            (returns[:fold_boundary], np.full(lag, np.nan), returns[fold_boundary:])
        )
    report: dict[str, float | int | str | None] = {
        "complete_share": float(common.mean()) if common.size else 0.0,
        "trials": trials,
        "observations": observations,
        "net_t_nw": newey_west_t(net, lag),
        "cohort_size": len(peers) + 1,
        "common_observations": common_count,
        "pbo_blocks_target": blocks,
        "pbo_blocks_used": 0,
        "psr": None,
        "expected_max_sharpe": None,
        "dsr": None,
        "dsr_status": "insufficient_returns" if observations < 3 else "undefined_moments",
        "pbo": None,
        "pbo_status": "insufficient_returns",
    }
    if not peers:
        report["pbo_status"] = "single_strategy"
    elif effective_blocks >= 4:
        report["pbo_blocks_used"] = effective_blocks
        try:
            report["pbo"] = pbo(matrix[common], effective_blocks)[0]
            report["pbo_status"] = "estimated"
        except ValueError:
            report["pbo_status"] = "undefined_fold_sharpe"
    try:
        observed, skew, kurt, count = moments(returns)
    except ValueError:
        return report
    ratios = [observed]
    for other in peers:
        try:
            ratios.append(moments(other)[0])
        except ValueError:
            continue
    variance = 1.0 / (count - 1)
    if len(ratios) > 1:
        variance = max(variance, float(np.var(ratios, ddof=1)))
    report["sharpe_variance"] = variance
    try:
        report["psr"] = psr(observed, 0.0, count, skew, kurt)
        report["expected_max_sharpe"] = expected_max_sharpe(variance, trials) if trials > 1 else 0.0
        report["dsr"] = (
            dsr(observed, count, skew, kurt, variance, trials) if trials > 1 else report["psr"]
        )
        report["dsr_status"] = "estimated"
    except ValueError:
        report["dsr_status"] = "undefined_psr"
    return report
