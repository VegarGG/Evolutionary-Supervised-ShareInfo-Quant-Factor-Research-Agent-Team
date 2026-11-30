"""Research-window calibration, sealed window access and trial-statistic integration."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from qfr_core.data.snapshot import ZoneDirs
from qfr_core.dsl import compile_expression
from qfr_core.metrics.stats import selection_statistics
from qfr_eval.ingest.zones import build_zones
from test_qfh_evo import _make_fixture_world

from qfh_evo.calibration import calibrate_gates
from qfh_evo.evaluator import (
    IndependentEvaluator,
    _acceptance_gate,
    _eval_flags_for_window,
    _w2_factor_gate,
    build_campaign_evaluator,
)


@pytest.fixture
def world(tmp_path):
    built, epoch, proto, *_ = _make_fixture_world(tmp_path)
    base = dict(full_snapshot_path=built.snapshots["full"].path, epoch=epoch, protocol=proto)
    return built, base


def setup_evaluator(root, options, **kwargs):
    return IndependentEvaluator(
        **options,
        owner_private_dir=root / "eval_owner_private",
        outbox_dir=root / "ipc/outbox",
        feedback_dir=root / "ipc/feedback",
        **kwargs,
    )


def manifest(ev, snapshot, cid="cand_0001", expr="Rank($close)"):
    compiled = compile_expression(expr, ev.limits)
    return dict(
        candidate_id=cid,
        protocol_id=ev.protocol["protocol_id"],
        research_snapshot_id=snapshot.snapshot_id,
        expected_sign=1,
        horizon_days=1,
        ast_hash=compiled.analysis.canonical_hash,
        canonical_expression=compiled.analysis.canonical,
    )


def owner_evidence(ev, cid):
    return (ev.owner_private_dir / "owner_evidence" / f"{cid}.json").read_bytes()


def owner_record(ev, trial):
    path = ev.owner_private_dir / "owner_unlocks" / "unlock.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "action": "unlock_holdout",
                "candidate_id": trial["candidate_id"],
                "owner_evidence_sha256": hashlib.sha256(
                    owner_evidence(ev, trial["candidate_id"])
                ).hexdigest(),
            }
        )
    )
    return path


@pytest.mark.parametrize("tier", ["rejected", "w1_pass", "w2_pass"])
def test_strict_window_access_and_owner_unlock(tmp_path, world, monkeypatch, tier):
    built, opts = world
    ev = setup_evaluator(tmp_path, opts)
    epoch = ev.epoch
    windows = []
    original = ev._evaluate_window

    def score(window, expr, sign, horizon, library):
        windows.append(window)
        if window == epoch.W3:
            assert owner_in_control
            # Exercise owner-only persistence and replay without computing holdout numbers.
            empty = SimpleNamespace(model_dump=lambda **_: {})
            return SimpleNamespace(metrics=empty), empty
        result, bt = original(window, expr, sign, horizon, library)
        ic = 0.9
        if window == epoch.W1 and tier == "rejected" or window == epoch.W2 and tier == "w1_pass":
            ic = -0.9
        changes = dict(
            coverage=1.0,
            rankic_mean=ic,
            rankic_t_nw=5.0,
            rankic_ir=1.0,
            top_turnover=0.0,
            bottom_turnover=0.0,
            monotonicity=None,
            ls_net_sharpe=1.0,
            yearly_rankic={},
            ls_gross_on_net_dates=0.0,
            top_net_excess_ir=0.2,
        )
        return type(result)(
            result.metrics.model_copy(update=changes), result.series
        ), bt.model_copy(update={"max_drawdown": 0.0})

    monkeypatch.setattr(ev, "_evaluate_window", score)
    monkeypatch.setattr(
        ev,
        "_selection_evidence",
        lambda *args: dict(
            trial_history_complete=True,
            complete_share=1.0,
            dsr=1.0,
            pbo_status="single_strategy",
            net_t_nw=5.0,
        ),
    )
    trial = manifest(ev, built.snapshots["research"])
    ev.outbox_dir.mkdir(parents=True)
    (ev.outbox_dir / "cand_0001.json").write_text(json.dumps(trial))
    owner_in_control = False
    (report,) = ev.poll_once()
    assert report["tier"] == tier
    assert windows == ([epoch.W1] if tier == "rejected" else [epoch.W1, epoch.W2])
    assert report["diagnostic_flags"] == (["SIGN_MISMATCH"] if tier == "rejected" else [])
    record = owner_record(ev, trial)
    owner_in_control = True
    if tier == "w2_pass":
        assert ev._library_expressions() == {}
        release_before = (ev.feedback_dir / "cand_0001.json").read_bytes()
        artifact = ev.evaluate_owner_holdout(record)
        assert artifact.is_relative_to(ev.owner_private_dir)
        assert (ev.feedback_dir / "cand_0001.json").read_bytes() == release_before
        assert json.loads(artifact.read_text())["visibility"] == "owner_only"
        assert artifact == ev.evaluate_owner_holdout(record)
        assert windows.count(epoch.W3) == 1
        altered = json.loads(record.read_text()) | {"owner_evidence_sha256": "0" * 64}
        record.write_text(json.dumps(altered))
        with pytest.raises(ValueError, match="matching"):
            ev.evaluate_owner_holdout(record)
    else:
        with pytest.raises(ValueError, match="W2-confirmed"):
            ev.evaluate_owner_holdout(record)
        assert epoch.W3 not in windows


def make_w0_source(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE w0_trial_ledger(ast_hash,expected_sign,horizon_days,state,result_json)"
        )
        db.executemany(
            "INSERT INTO w0_trial_ledger VALUES(?,?,?,'completed',?)",
            [
                (key, sign, horizon, json.dumps({"snapshot_id": snap}))
                for key, sign, horizon, snap in rows
            ],
        )


def test_program_trial_counts_pbo_library_and_undefined_sharpe(tmp_path, world):
    built, opts = world
    campaigns = tmp_path / "campaigns"
    a = setup_evaluator(campaigns / "a", opts, campaigns_root=campaigns)
    b = setup_evaluator(campaigns / "b", opts, campaigns_root=campaigns)
    first = manifest(a, built.snapshots["research"])
    second = manifest(b, built.snapshots["research"], expr="Rank($volume)")
    snapshot_id = first["research_snapshot_id"]
    for campaign, trial in (("a", first), ("b", second)):
        key = trial["ast_hash"]
        make_w0_source(
            campaigns / campaign / "research/w0_trials.sqlite3",
            [
                (key, 1, 1, snapshot_id),
                (key, 1, 1, snapshot_id),
                (key, -1, 1, snapshot_id),
                (key, 1, 5, snapshot_id),
                (key, 1, 10, "other"),
            ],
        )
    # Repeated deterministic looks on the same frozen data consume campaign quota
    # in both places, but contribute one distinct W0 hypothesis to deflation.
    peer_path = campaigns / "b/research/w0_trials.sqlite3"
    with sqlite3.connect(peer_path) as db:
        db.executemany(
            "INSERT INTO w0_trial_ledger VALUES(?,?,?,?,?)",
            [
                (first["ast_hash"], 1, 1, "completed", json.dumps({"snapshot_id": snapshot_id})),
                (second["ast_hash"], -1, 5, "failed", json.dumps({"snapshot_id": snapshot_id})),
                (second["ast_hash"], -1, 10, "pending", json.dumps({"snapshot_id": snapshot_id})),
            ],
        )
    a._evaluate_one(first, trial_number=12345)
    b._evaluate_one(second, trial_number=1)
    evidence = json.loads(owner_evidence(b, second["candidate_id"]))["windows"]["W1"]
    stats = evidence["selection_statistics"]
    assert stats["trial_history_complete"] and stats["w0_trials"] == 8
    assert stats["official_trials"] == 2 and stats["trials"] == 10
    assert stats["w0_sum_across_campaigns"] == 9
    assert stats["cohort_size"] == 2 and stats["pbo_status"] == "estimated"
    assert 0 <= stats["dsr"] <= stats["psr"] <= 1
    assert 0 <= stats["pbo"] <= 1
    assert b._library_expressions() == {}
    shared = tmp_path / "promoted.json"
    shared.write_text(
        json.dumps(
            {
                "protocol_id": b.protocol["protocol_id"],
                "protocol_version": b.protocol_version,
                "factors": {"prior": first["canonical_expression"]},
            }
        )
    )
    for ev in (a, b):
        ev.promoted_library = shared
        result, _ = ev._evaluate_window(
            ev.epoch.W1, first["canonical_expression"], 1, 1, ev._library_expressions()
        )
        assert not result.metrics.library_correlation.vacuous
        assert result.metrics.library_correlation.max_abs == pytest.approx(1.0)
        assert result.metrics.library_correlation.argmax is not None
    gates = {"ls_net_sharpe_min": 0.0, "rankic_min": -1.0, "ir_min": -5.0}
    tiny = result.metrics.model_copy(
        update={"min_quantile_size": 6, "monotonicity": -0.8, "yearly_rankic": {"2022": -0.1}}
    )

    def diagnostic_flags(metrics):
        return _eval_flags_for_window(
            metrics, 0.0, b.protocol["gates"]["w1_factor"], 1, b.flags_cfg
        )

    assert not {"LOW_MONOTONICITY", "UNSTABLE_YEARLY"}.intersection(diagnostic_flags(tiny))
    eligible = tiny.model_copy(
        update={"min_quantile_size": 8, "yearly_rankic": {"2022": -0.1, "2023": 0.1}}
    )
    assert {"LOW_MONOTONICITY", "UNSTABLE_YEARLY"}.issubset(diagnostic_flags(eligible))
    flat = result.metrics.model_copy(update={"ls_net_sharpe": 0.0, "top_net_excess_ir": 0.0})
    assert _w2_factor_gate(flat, gates)
    assert not _w2_factor_gate(flat.model_copy(update={"top_net_excess_ir": -0.01}), gates)
    assert not _w2_factor_gate(result.metrics.model_copy(update={"ls_net_sharpe": None}), gates)
    with sqlite3.connect(peer_path) as db:
        db.execute("INSERT INTO w0_trial_ledger VALUES('old',1,5,'pending','')")
    history = b._selection_evidence(second, np.full(len(evidence["net_return_sample"]), 0.01))
    assert not history["trial_history_complete"]
    shared.write_text(json.dumps({"protocol_id": "other", "protocol_version": "1", "factors": {}}))
    with pytest.raises(ValueError, match="incompatible"):
        b._library_expressions()


def test_missing_w0_provenance_and_pbo_degeneracy_fail_closed(tmp_path, world):
    built, opts = world
    ev = setup_evaluator(tmp_path, opts)
    trial = manifest(ev, built.snapshots["research"])
    ev._evaluate_one(trial, trial_number=1)
    windows = json.loads(owner_evidence(ev, trial["candidate_id"]))["windows"]
    assert set(windows) == {"W1"}
    assert not windows["W1"]["selection_statistics"]["trial_history_complete"]
    rng = np.random.default_rng(5)
    returns = rng.normal(0.12, 1.0, 100)
    singleton = selection_statistics(returns, [], 1, 8)
    many = selection_statistics(returns, [], 100, 8)
    assert 0 <= many["dsr"] < singleton["dsr"] == singleton["psr"]
    insufficient = selection_statistics(returns[:5], [returns[5:10]], 2, 8)
    assert insufficient["pbo"] is None and insufficient["pbo_status"] == "insufficient_returns"
    undefined_peer = selection_statistics(returns, [np.zeros_like(returns)], 2, 8)
    assert undefined_peer["pbo"] is None
    gates = ev.protocol["gates"]["acceptance"]
    ok = {
        "trial_history_complete": True,
        "net_t_nw": gates["hlz_t_min"],
        "dsr": 1.0,
        "complete_share": 1.0,
        "pbo": 0.0,
        "pbo_status": "estimated",
    }
    assert _acceptance_gate(ok, gates, None, True)
    for failure in (
        {"dsr": None},
        {"dsr": 0.0},
        {"complete_share": 0.3},
        {"net_t_nw": 0.0},
        {"pbo": 1.0},
        {"pbo": None},
    ):
        assert not _acceptance_gate(ok | failure, gates, None, True)
    bad = manifest(ev, built.snapshots["research"], cid="cand_0002", expr="Rank($vwap)")
    report = ev._evaluate_one(bad, trial_number=2)
    assert report["reason_codes"] == ["FORBIDDEN_CONSTRUCT"]
    assert json.loads(owner_evidence(ev, bad["candidate_id"]))["windows"] == {}


def test_w0_calibration_placebo_and_planted_controls(world):
    built, opts = world
    args = dict(
        protocol=opts["protocol"],
        repetitions=100,
        seed=409,
        signal_loading=0.40,
        persistence=0.9,
        horizon=1,
        trial_count=20,
        cohort_size=10,
    )
    with pytest.raises(ValueError, match="research"):
        calibrate_gates(built.snapshots["full"].path, **args)
    result = calibrate_gates(built.snapshots["research"].path, **args)
    assert result["folds"][0][0] == opts["epoch"].W0.start.isoformat()
    assert result["folds"][1][-1] == opts["epoch"].W0.end.isoformat()
    assert result["false_positive_rate"] <= 0.05
    assert result["power"] >= 0.8


def test_versioned_campaign_binds_snapshot_epoch_and_research_parent(tmp_path):
    _, epoch, _, _, full, source = _make_fixture_world(tmp_path / "world")
    source = replace(
        source,
        source_details={**source.source_details, "epoch_config": epoch.model_dump(mode="json")},
    )
    zones = ZoneDirs.under(tmp_path / "datasets/cn_etf_e2/snapshots")
    built = build_zones(zones, full, source, epoch, ["full", "research"])
    ev = build_campaign_evaluator(
        private_dir=tmp_path, dataset_key="cn_etf_e2", campaign_id="offline"
    )
    assert ev.epoch == epoch
    assert ev.research_snapshot_id == built.snapshots["research"].snapshot_id
    wrong = manifest(ev, built.snapshots["full"])
    result = ev._evaluate_one(wrong, trial_number=1)
    assert result["reason_codes"] == ["DECLARATION_MISMATCH"]
    assert json.loads(owner_evidence(ev, wrong["candidate_id"]))["windows"] == {}


def test_concurrent_publications_enter_deflation_before_any_peer_finishes(tmp_path, world):
    built, opts = world
    root = tmp_path / "campaigns"
    evaluators = [setup_evaluator(root / name, opts, campaigns_root=root) for name in ("a", "b")]
    trials = [manifest(ev, built.snapshots["research"]) for ev in evaluators]
    for ev, trial in zip(evaluators, trials, strict=True):
        ev.outbox_dir.mkdir(parents=True)
        (ev.outbox_dir / "cand_0001.json").write_text(json.dumps(trial))
        make_w0_source(
            ev.owner_private_dir.parent / "research/w0_trials.sqlite3",
            [(trial["ast_hash"], 1, 1, trial["research_snapshot_id"])],
        )
    sample = np.arange(40, dtype=float)
    for ev, trial in zip(evaluators, trials, strict=True):
        stats = ev._selection_evidence(trial, sample)
        assert stats["trial_history_complete"]
        assert (stats["w0_trials"], stats["official_trials"], stats["pending_official_looks"]) == (
            1,
            1,
            1,
        )
        assert stats["trials"] == 3
    evaluators[0]._evaluate_one(trials[0], trial_number=1)
    stats = evaluators[1]._selection_evidence(trials[1], sample)
    assert (stats["trials"], stats["official_trials"], stats["pending_official_looks"]) == (3, 2, 0)
    (evaluators[0].outbox_dir / "cand_0002.json").write_text("{}")
    assert not evaluators[1]._selection_evidence(trials[1], sample)["trial_history_complete"]
