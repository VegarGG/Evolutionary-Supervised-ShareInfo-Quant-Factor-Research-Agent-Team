"""Trial accounting, release policy and horizon-aware W0 research diagnostics."""

import json
from pathlib import Path

import numpy as np
import polars as pl
import pytest
from qfr_core.data.panel import DATE, INSTRUMENT
from qfr_core.dsl import compile_expression
from qfr_core.metrics.factor import evaluate_factor
from test_qfh_evo import _make_fixture_world

import qfh_evo.bounded_workbench as module
from qfh_evo.bounded_workbench import BoundedWorkbench, compute_diagnostic_flags, compute_w0_fitness

EXPR = "Rank(Pct($close,5))"


@pytest.fixture
def bench(tmp_path: Path):
    built, _, _, card, _, _ = _make_fixture_world(tmp_path)
    return BoundedWorkbench(
        built.snapshots["research"].path,
        card,
        tmp_path / "research.sqlite3",
        max_evals_per_worker=3,
        max_evals_per_generation=3,
        max_evals_per_campaign=4,
    )


def test_tuple_identity_across_workers_generations_retries_and_campaign(bench):
    def run(worker="a", gen=1, sign=1, horizon=1):
        return bench.evaluate_w0_bounded(
            worker_id=worker,
            generation=gen,
            expression=EXPR,
            expected_sign=sign,
            horizon_days=horizon,
        )

    assert run()["quota"]["generation_used"] == 1
    assert run()["quota_reused"]
    assert run(worker="b")["quota"]["generation_used"] == 1
    assert run(sign=-1)["quota"]["generation_used"] == 2
    result = run(horizon=5)
    for key in ("worker_used", "generation_used", "cumulative_unique_w0_trials"):
        assert result["quota"][key] == 3
    assert run(horizon=10)["reason_code"] == "W0_WORKER_QUOTA_EXHAUSTED"
    assert run(worker="b", horizon=10)["reason_code"] == "W0_GENERATION_QUOTA_EXHAUSTED"
    assert run(gen=2)["quota"]["generation_used"] == 1
    assert run(worker="b", gen=2, horizon=10)["quota"]["cumulative_unique_w0_trials"] == 4
    assert run(worker="c", gen=3, horizon=10)["quota"]["campaign_remaining"] == 0
    assert (
        run(worker="c", gen=3, sign=-1, horizon=10)["reason_code"] == "W0_CAMPAIGN_QUOTA_EXHAUSTED"
    )
    assert run(worker="c", gen=3, horizon=20)["reason_code"] == "W0_CAMPAIGN_QUOTA_EXHAUSTED"


def test_lineage_excludes_only_declared_parents_and_rekeys_cached_scores(bench):
    # Both parents have identical ranks, but syntactically distinct canonical expressions.
    args = dict(
        worker_id="a",
        generation=1,
        expression=EXPR,
        archive_expressions={"p": "Pct($close,5)", "q": "Zscore(Pct($close,5))"},
    )
    standalone = bench.evaluate_w0_bounded(**args)
    one_parent = bench.evaluate_w0_bounded(parent_ids=("p",), **args)
    child = bench.evaluate_w0_bounded(parent_ids=("p", "q"), **args)
    assert standalone["orthogonality"]["max_archive_corr"] == 1.0
    assert one_parent["orthogonality"]["most_correlated_id"] == "q"
    assert child["orthogonality"]["max_archive_corr"] is None
    assert child["w0_fitness"] > one_parent["w0_fitness"]
    assert child["quota"]["worker_used"] == 1
    assert bench.evaluate_w0_bounded(parent_ids=("p", "q"), **args)["quota_reused"]


def test_unsuccessful_attempt_remains_a_single_attributable_trial_on_retry(bench, monkeypatch):
    args = dict(worker_id="a", generation=1, expression=EXPR)

    def interrupted(*args, **kwargs):
        # Read from a separate connection while the numerical evaluation is in flight.
        with bench._db() as db:
            state, raw = db.execute("SELECT state,result_json FROM w0_trial_ledger").fetchone()
        assert state == "pending"
        assert json.loads(raw)["snapshot_id"] == bench.wb.snapshot.snapshot_id
        raise RuntimeError("simulation interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(module, "evaluate_factor", interrupted)
        with pytest.raises(RuntimeError, match="interrupted"):
            bench.evaluate_w0_bounded(**args)
    with bench._db() as db:
        state, raw = db.execute("SELECT state,result_json FROM w0_trial_ledger").fetchone()
    assert state == "failed"
    assert json.loads(raw)["snapshot_id"] == bench.wb.snapshot.snapshot_id
    assert bench.quota_status("a", 1)["campaign_used"] == 1
    assert bench.evaluate_w0_bounded(**args)["quota"]["campaign_used"] == 1


def test_policy_grid_and_t_bucket_release_with_full_precision_host_screen(bench):
    bench.rounding.update(rankic=0.1, shares=0.25, fitness=0.2, ir=0.5)
    bench.t_buckets = [-1000, 1000]
    result = bench.evaluate_w0_bounded(worker_id="a", generation=1, expression=EXPR)
    assert "_screening" not in result
    host = bench.has_worker_evaluated("a", result["ast_hash"], 1, 5)["_screening"]
    assert host["rankic_t_nw"] != 0
    assert result["signal"]["rankic_t_bucket"] == "-1000_to_1000"
    assert "rankic_t_nw" not in result["signal"]
    for val, step in (
        (result["signal"]["signed_rankic_mean"], 0.1),
        (result["signal"]["signed_rankic_ir"], 0.5),
        (result["signal"]["hit_ratio"], 0.25),
        (result["execution_banded"]["turnover"], 0.25),
        (result["execution_banded"]["reference_information_ratio"], 0.5),
        (result["w0_fitness"], 0.2),
    ):
        assert val / step == pytest.approx(round(val / step))
    assert result["signal"]["signed_rankic_mean"] == pytest.approx(
        round(host["signed_rankic_mean"] / 0.1) * 0.1
    )


def test_probe_count_and_date_local_future_dependence(bench, monkeypatch):
    count = 4
    bench.protocol["screening"]["prefix_probe_dates"] = count
    cutoffs = []

    def observe(panel, tree, eligibility):
        if panel.height < bench.wb.panel.height:
            cutoffs.append(panel[DATE].max())
        return panel.get_column("close")

    tree = compile_expression("$close", bench.wb.limits).tree
    monkeypatch.setattr(module, "evaluate", observe)
    assert bench._prefix_no_lookahead_check(tree) == (True, None)
    assert len(set(cutoffs)) == count
    leaking_date = cutoffs[0]

    def one_day_leak(panel, tree, eligibility):
        # Future cross-sectional ranks of a derived field are insensitive to a
        # common affine shock to raw prices. True prefix truncation exposes them.
        return (
            panel.with_columns(pl.col("adv20").rank().over(DATE).alias("rank"))
            .select(
                pl.when(pl.col(DATE) == leaking_date)
                .then(pl.col("rank").shift(-1).over(INSTRUMENT))
                .otherwise(pl.col("rank"))
            )
            .to_series()
        )

    monkeypatch.setattr(module, "evaluate", one_day_leak)
    assert bench._prefix_no_lookahead_check(tree) == (False, "LOOKAHEAD_DETECTED")


def test_small_basket_and_single_year_flags_require_support(bench):
    mat, _ = bench.wb.values(EXPR)
    result = evaluate_factor(
        mat, bench.wb.market, bench.wb.window.start, bench.wb.window.end, 1, bench.wb.settings
    )
    gates = bench.protocol["gates"]["w1_factor"]
    thresholds = bench.screening["diagnostic_flags"]

    def flags(size, yearly):
        m = result.metrics.model_copy(
            update={"yearly_rankic": yearly, "monotonicity": -1, "min_quantile_size": size}
        )
        return compute_diagnostic_flags(m, 0.0, gates, 0.75, thresholds)

    unsupported = flags(6, {"2022": -0.2})
    assert "LOW_MONOTONICITY" not in unsupported
    assert "UNSTABLE_YEARLY" not in unsupported
    supported = flags(10, {"2022": -0.2, "2023": 0.1})
    assert "LOW_MONOTONICITY" in supported and "UNSTABLE_YEARLY" in supported


def test_purged_folds_hac_significance_and_realized_costs_affect_fitness(bench):
    # A profitable forward label crossing a fold boundary must not support either fold.
    series = np.full(60, -0.1)
    for stop in (20, 40, 60):
        series[stop - 6 : stop] = 100
    assert module._fold_rankics(series, 5, 3, 10, 2) == pytest.approx([-0.1] * 3)
    # Fourteen consecutive 20-day labels meet the raw count, but all overlap.
    assert module._fold_rankics(np.ones(35), 20, 1, 10, 2) == [None]
    inputs = dict(
        oriented_t=2,
        fold_positive_share=1,
        net_sharpe=1,
        daily_turnover=0.1,
        daily_cost_bps=1,
        max_corr=0,
        complexity=3,
        weights=bench.screening["fitness"],
    )
    initial = compute_w0_fitness(**inputs)
    for change in (
        {"oriented_t": 0.1},
        {"fold_positive_share": 0.5},
        {"daily_cost_bps": 4},
        {"net_sharpe": -1},
        {"daily_turnover": 0.5},
    ):
        assert compute_w0_fitness(**(inputs | change)) < initial
