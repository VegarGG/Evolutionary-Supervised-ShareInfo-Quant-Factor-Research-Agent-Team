"""Offline placebo and planted-signal gate calibration on a verified research snapshot."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
from qfr_core.data.snapshot import check_research_snapshot, read_snapshot
from qfr_core.eligibility import Eligibility
from qfr_core.metrics.factor import MetricSettings, evaluate_factor
from qfr_core.metrics.matrix import Market, forward_label, zscore_rows
from qfr_core.metrics.stats import (
    confirmation_cohort,
    nonoverlapping_net_returns,
    selection_statistics,
)

from qfh_evo.evaluator import _acceptance_gate, _w1_factor_gate, _w2_factor_gate
from qfh_evo.protocol_card import load_full_protocol


def calibrate_gates(
    research_snapshot: Path,
    protocol: dict,
    *,
    repetitions: int,
    seed: int,
    signal_loading: float,
    persistence: float,
    horizon: int,
    trial_count: int,
    cohort_size: int,
) -> dict:
    """Run a multi-candidate placebo search and a positive control on two W0 folds.

    Synthetic factors preserve the market's observed labels and eligibility. Planted
    loadings mix each day's standardized future returns into a persistent noise
    factor, solely as an explicitly nontradable positive control. Sampling power
    refers to this effect and this panel. Select the strongest development-pass
    null by development net Sharpe, before inspecting confirmation. Only peers
    that pass development enter CSCV, in registration order up to the cohort
    cap. DSR counts every searched hypothesis. Insufficient multi-peer cohorts
    are reported separately and never counted as multi-peer successes.
    """
    if (
        repetitions < 1
        or not 0 < signal_loading <= 1
        or not 0 <= persistence < 1
        or horizon not in protocol["label"]["horizons"]
        or not 4 <= cohort_size <= trial_count
    ):
        raise ValueError("invalid calibration parameters")
    if read_snapshot(research_snapshot, verify=False).manifest.zone != "research":
        raise ValueError("calibration requires a research snapshot")
    snapshot = read_snapshot(research_snapshot, verify=True)
    check_research_snapshot(snapshot)
    w0 = snapshot.manifest.research_window
    assert w0 is not None
    market = Market.from_panel(
        snapshot.panel(),
        Eligibility.from_protocol(protocol["universe"], protocol["eligibility"]),
        snapshot.calendar(),
    )
    first, last = market.window(w0.start, w0.end)
    midpoint = (first + last + 1) // 2
    folds = ((first, midpoint - 1), (midpoint, last))
    settings = MetricSettings.from_protocol(protocol).model_copy(
        update={"primary_horizon": horizon}
    )
    gates = protocol["gates"]
    acceptance = gates["acceptance"]
    rng = np.random.default_rng(seed)
    hits = {"placebo": 0, "planted": 0}
    development_passes = {"placebo": 0, "planted": 0}
    cohort_sizes: dict[str, list[int]] = {"placebo": [], "planted": []}
    short_cohorts = {"placebo": 0, "planted": 0}
    cohort_counts = [
        len(nonoverlapping_net_returns(np.empty(end - start + 1), horizon)) for start, end in folds
    ]
    labels = np.zeros(market.shape)
    for start, end in folds:
        section = slice(start, end + 1)
        raw = forward_label(market.close, horizon, end)[section]
        labels[section] = np.nan_to_num(
            zscore_rows(np.where(market.eligible[section], raw, np.nan))
        )

    def noise() -> np.ndarray:
        values = rng.normal(size=market.shape)
        weight = np.sqrt(1.0 - persistence**2)
        for day in range(first + 1, last + 1):
            values[day] = persistence * values[day - 1] + weight * values[day]
        return values

    def evaluate(factor: np.ndarray, fold: tuple[int, int]):
        start, end = fold
        return evaluate_factor(factor, market, market.dates[start], market.dates[end], 1, settings)

    def development_pass(evaluation):
        return _w1_factor_gate(
            evaluation.metrics, gates["w1_factor"], protocol["screening"]["coverage_min"]
        )

    for _ in range(repetitions):
        # The positive control replaces a prespecified noise column. Its noise
        # component is independent of the development winner selection.
        base = noise()
        planted = np.sqrt(1.0 - signal_loading**2) * base + signal_loading * labels
        finalists = {}
        for i in range(trial_count):
            factor = noise() if i else base
            first_eval = evaluate(factor, folds[0])
            if development_pass(first_eval):
                finalists[i] = (factor, first_eval)
        winner = max(
            finalists,
            key=lambda i: (
                finalists[i][1].metrics.ls_net_sharpe
                if finalists[i][1].metrics.ls_net_sharpe is not None
                else -np.inf
            ),
            default=None,
        )
        samples = {}
        for name, replaced, candidate in (
            ("placebo", winner, finalists.get(winner)),
            ("planted", 0, (planted, evaluate(planted, folds[0]))),
        ):
            if candidate is None or not development_pass(candidate[1]):
                continue
            development_passes[name] += 1
            peer_ids = [i for i in finalists if i != replaced][: cohort_size - 1]
            if len(peer_ids) < 3:
                short_cohorts[name] += 1
                continue
            cohort_sizes[name].append(len(peer_ids) + 1)
            for i in peer_ids:
                if i not in samples:
                    f, first_peer = finalists[i]
                    samples[i], _ = confirmation_cohort(
                        first_peer.series, evaluate(f, folds[1]).series, horizon
                    )
            factor, first_eval = candidate
            second_eval = evaluate(factor, folds[1])
            candidate_sample, _ = confirmation_cohort(
                first_eval.series, second_eval.series, horizon
            )
            stats = selection_statistics(
                candidate_sample,
                [samples[i] for i in peer_ids],
                trial_count,
                acceptance["pbo_blocks"],
                fold_boundary=cohort_counts[0],
            )
            stats["trial_history_complete"] = True
            if _w2_factor_gate(second_eval.metrics, gates["w2_factor"]) and _acceptance_gate(
                stats, acceptance, None, True
            ):
                hits[name] += 1
    return {
        "research_snapshot_id": snapshot.snapshot_id,
        "protocol_id": protocol["protocol_id"],
        "seed": seed,
        "repetitions": repetitions,
        "horizon_days": horizon,
        "trial_count": trial_count,
        "cohort_size": cohort_size,
        "aligned_cohort_sizes": cohort_sizes,
        "insufficient_peer_repetitions": short_cohorts,
        "nonoverlapping_sessions_per_fold": cohort_counts,
        "placebo_development_passes": development_passes["placebo"],
        "planted_development_passes": development_passes["planted"],
        "signal_loading": signal_loading,
        "persistence": persistence,
        "folds": [(str(market.dates[start]), str(market.dates[end])) for start, end in folds],
        "placebo_passes": hits["placebo"],
        "planted_passes": hits["planted"],
        "false_positive_rate": hits["placebo"] / repetitions,
        "power": hits["planted"] / repetitions,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-snapshot", type=Path, required=True)
    parser.add_argument("--protocol", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=100)
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--signal-loading", type=float, required=True)
    parser.add_argument("--persistence", type=float, default=0.9)
    parser.add_argument("--horizon", type=int, required=True)
    parser.add_argument("--cohort-size", type=int, required=True)
    parser.add_argument("--trial-count", type=int, required=True)
    args = vars(parser.parse_args())
    args["protocol"] = load_full_protocol(args["protocol"])
    print(json.dumps(calibrate_gates(**args), indent=2))


if __name__ == "__main__":
    main()
