"""Research-window calibration, sealed window access and trial-statistic integration."""

import hashlib
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from qfr_core.data.snapshot import ZoneDirs
from qfr_core.dsl import compile_expression
from qfr_core.metrics.stats import selection_statistics
from qfr_eval.ingest.zones import build_zones
from test_qfh_evo import _make_fixture_world

import qfh_evo.evaluator as evaluator_module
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
    """A contract-complete outbox manifest (qfh_evo.ipc.OutboxManifest) for one expression."""
    compiled = compile_expression(expr, ev.limits)
    stamp = "2026-01-05T00:00:00+00:00"
    return dict(
        schema="qfh_evo.outbox_manifest.v2",
        candidate_id=cid,
        published_at=stamp,
        generation=1,
        publish_generation=1,
        protocol_id=ev.protocol["protocol_id"],
        protocol_version=ev.protocol_version,
        research_snapshot_id=snapshot.snapshot_id,
        expected_sign=1,
        horizon_days=1,
        ast_hash=compiled.analysis.canonical_hash,
        canonical_expression=compiled.analysis.canonical,
        economic_family="momentum_trend",
        variation_op="explore",
        parent_ids=[],
        rationale=dict(hypothesis="Fixture.", mechanism="Fixture.", falsification="Fixture."),
        w0_self_assessment={},
        critic_review=dict(
            review_id=1,
            candidate_id=cid,
            verdict="approve",
            economic_plausibility="acceptable",
            parsimony_assessment="acceptable",
            critique_summary="Fixture approval for evaluator tests.",
            reviewed_at=stamp,
            reviewer_session_id="critic-fixture",
            reviewer_actor="critic",
            reviewer_role="critic",
        ),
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


@pytest.mark.parametrize(
    "tier,acceptance",
    [("rejected", False), ("w1_pass", False), ("w1_pass", True), ("w2_pass", True)],
)
def test_strict_window_access_and_owner_unlock(tmp_path, world, monkeypatch, tier, acceptance):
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
        if (
            window == epoch.W1
            and tier == "rejected"
            or (window == epoch.W2 and tier == "w1_pass" and acceptance)
        ):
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

    def selection(_manifest, returns, dates):
        assert windows == [epoch.W1, epoch.W2]
        assert len(returns) == len(dates) and dates == sorted(set(dates))
        assert dates[0] < epoch.W1.end.isoformat() < epoch.W2.start.isoformat() < dates[-1]
        return dict(
            trial_history_complete=True,
            complete_share=1.0,
            dsr=float(acceptance),
            pbo_status="single_strategy",
            net_t_nw=5.0,
        )

    monkeypatch.setattr(ev, "_selection_evidence", selection)
    trial = manifest(ev, built.snapshots["research"])
    ev.outbox_dir.mkdir(parents=True)
    (ev.outbox_dir / "cand_0001.json").write_text(json.dumps(trial))
    owner_in_control = False
    (report,) = ev.poll_once()
    evidence = json.loads(owner_evidence(ev, trial["candidate_id"]))
    assert evidence["tier"] == tier
    assert report["tier"] == ("rejected" if tier == "rejected" else "w1_pass")
    assert json.loads((ev.feedback_dir / "cand_0001.json").read_text()) == report
    assert "selection_statistics" not in evidence["windows"]["W1"]
    assert "w2" not in json.dumps(report).lower()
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


@pytest.mark.parametrize(
    "existing_file,stored_release", [(False, True), (True, True), (True, False)]
)
def test_replayed_legacy_feedback_seals_confirmation(
    tmp_path, world, existing_file, stored_release
):
    _, options = world
    ev = setup_evaluator(tmp_path, options)
    cid = "cand_0001"
    report = {
        "candidate_id": cid,
        "evaluator_code_version": "qfh-evo-evaluator/1/legacy",
        "tier": "w2_pass",
        "diagnostic_flags": ["WEAK_SIGNAL"],
    }
    raw = json.dumps(report)
    with ev._db() as db:
        db.execute(
            "INSERT INTO trial_ledger(evaluated_at,candidate_id,ast_hash,canonical_expression,"
            "tier,reason_codes_json,diagnostic_flags_json,owner_evidence_sha256,released_report_json)"
            " VALUES('',?,'','','w2_pass','[]','[]','',?)",
            (cid, raw if stored_release else ""),
        )
    path = ev.feedback_dir / f"{cid}.json"
    if existing_file:
        path.write_text(raw)
    public = {**report, "tier": "w1_pass", "diagnostic_flags": []}
    assert ev.poll_once() == [public]
    assert json.loads(path.read_text()) == public and ev.poll_once() == []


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


def test_program_trial_counts_pbo_library_and_undefined_sharpe(tmp_path, world, monkeypatch):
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
    monkeypatch.setattr("qfh_evo.evaluator._w1_factor_gate", lambda *_: True)
    a._evaluate_one(first, trial_number=12345)
    b._evaluate_one(second, trial_number=1)
    evidence = json.loads(owner_evidence(b, second["candidate_id"]))["windows"]["W2"]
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
    sample = np.asarray(evidence["net_return_sample"], dtype=float)
    history = b._selection_evidence(second, sample, evidence["cohort_dates"])
    assert history["trial_history_complete"] and history["w0_trials"] == stats["w0_trials"] + 1
    with sqlite3.connect(peer_path) as db:
        db.execute("INSERT INTO w0_trial_ledger VALUES('damaged',1,5,'completed','')")
    damaged = b._selection_evidence(second, sample, evidence["cohort_dates"])
    assert not damaged["trial_history_complete"]
    shared.write_text(json.dumps({"protocol_id": "other", "protocol_version": "1", "factors": {}}))
    with pytest.raises(ValueError, match="incompatible"):
        b._library_expressions()


@pytest.mark.parametrize("same_kernel", [True, False])
def test_official_peer_compatibility_across_wrapper_and_kernel_versions(
    tmp_path, world, monkeypatch, same_kernel
):
    built, opts = world
    w0_path = tmp_path / "research/w0_trials.sqlite3"
    initial = setup_evaluator(tmp_path, opts, w0_trial_ledger=w0_path)
    first = manifest(initial, built.snapshots["research"])
    second = manifest(initial, built.snapshots["research"], cid="cand_0002", expr="Rank($volume)")
    make_w0_source(
        w0_path,
        [(trial["ast_hash"], 1, 1, trial["research_snapshot_id"]) for trial in (first, second)],
    )
    monkeypatch.setattr(evaluator_module, "_w1_factor_gate", lambda *_: True)
    initial._evaluate_one(first, trial_number=1)
    prior_doc = json.loads(owner_evidence(initial, first["candidate_id"]))
    assert prior_doc["metric_kernel_version"] == initial.metric_kernel_version

    # Restart on the same append-only ledger. Scorer formatting and unrelated
    # IPC code affect the audit digest; reversing the scoring matrix also changes the kernel.
    changed_wrapper = tmp_path / "evaluator.py"
    source = Path(evaluator_module.__file__).read_text(encoding="utf-8")
    matrix = "mat" if same_kernel else "-mat"
    changed = source.replace(
        "factor = evaluate_factor(mat,", f"factor = evaluate_factor(  {matrix},"
    )
    assert changed != source
    changed_wrapper.write_text(changed + "\n# IPC change\n", encoding="utf-8")
    monkeypatch.setattr(evaluator_module, "__file__", str(changed_wrapper))
    current = setup_evaluator(tmp_path, opts, w0_trial_ledger=w0_path)
    assert current.evaluator_code_version != initial.evaluator_code_version
    assert (current.metric_kernel_version == initial.metric_kernel_version) == same_kernel
    current._evaluate_one(second, trial_number=2)
    stats = json.loads(owner_evidence(current, second["candidate_id"]))["windows"]["W2"][
        "selection_statistics"
    ]
    assert stats["trial_history_complete"]
    assert (stats["official_trials"], stats["w0_trials"], stats["trials"]) == (2, 2, 4)
    assert stats["cohort_size"] == (2 if same_kernel else 1)
    assert stats["prior_kernel_official_trials"] == (0 if same_kernel else 1)

    if same_kernel:
        w2 = prior_doc["windows"]["W2"]
        sample = np.asarray(w2["net_return_sample"], dtype=float)
        dates = [*w2["cohort_dates"][1:], "2099-01-01"]
        shifted = current._selection_evidence(second, sample, dates)
        assert shifted["cohort_size"] == 1 and not shifted["trial_history_complete"]


def test_missing_w0_provenance_and_pbo_degeneracy_fail_closed(tmp_path, world, monkeypatch):
    built, opts = world
    ev = setup_evaluator(tmp_path, opts)
    trial = manifest(ev, built.snapshots["research"])
    monkeypatch.setattr("qfh_evo.evaluator._w1_factor_gate", lambda *_: True)
    assert ev._evaluate_one(trial, trial_number=1)["tier"] == "w1_pass"
    windows = json.loads(owner_evidence(ev, trial["candidate_id"]))["windows"]
    assert set(windows) == {"W1", "W2"}
    assert not windows["W2"]["selection_statistics"]["trial_history_complete"]
    rng = np.random.default_rng(5)
    returns = rng.normal(0.12, 1.0, 100)
    singleton = selection_statistics(returns, [], 1, 8)
    many = selection_statistics(returns, [], 100, 8)
    assert 0 <= many["dsr"] < singleton["dsr"] == singleton["psr"]
    insufficient = selection_statistics(returns[:5], [returns[5:10]], 2, 8)
    assert insufficient["pbo"] is None and insufficient["pbo_status"] == "insufficient_returns"
    undefined_peer = selection_statistics(returns, [np.zeros_like(returns)], 2, 8)
    assert undefined_peer["pbo"] is None and undefined_peer["pbo_status"] == "undefined_fold_sharpe"
    for rows, expected_blocks in [(8, 4), (15, 6), (16, 8), (18, 8)]:
        adapted = selection_statistics(returns[:rows], [returns[-rows:]], 72, 8)
        assert adapted["pbo_blocks_used"] == expected_blocks
        assert adapted["common_observations"] == rows and adapted["pbo_status"] == "estimated"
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


@pytest.mark.parametrize("horizon,observations", [(1, 193), (5, 37), (10, 18), (20, 8)])
def test_w0_calibration_placebo_and_planted_controls(tmp_path, horizon, observations):
    built, epoch, protocol, *_ = _make_fixture_world(tmp_path, w0_days=392)
    args = dict(
        protocol=protocol,
        repetitions=12,
        seed=409,
        signal_loading=0.35,
        persistence=0.997,
        horizon=horizon,
        trial_count=72,
        cohort_size=10,
    )
    with pytest.raises(ValueError, match="research"):
        calibrate_gates(built.snapshots["full"].path, **args)
    result = calibrate_gates(built.snapshots["research"].path, **args)
    assert result["folds"][0][0] == epoch.W0.start.isoformat()
    assert result["folds"][1][-1] == epoch.W0.end.isoformat()
    assert result["nonoverlapping_sessions_per_fold"] == [observations, observations]
    assert result["insufficient_peer_repetitions"] == {"placebo": 0, "planted": 0}
    assert result["placebo_development_passes"] == args["repetitions"]
    assert all(min(sizes) >= 4 for sizes in result["aligned_cohort_sizes"].values())
    assert result["placebo_passes"] <= 1
    assert result["planted_passes"] >= 4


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
    dates = [day.isoformat() for day in evaluators[0].snapshot.calendar()["date"][:40]]
    for ev, trial in zip(evaluators, trials, strict=True):
        stats = ev._selection_evidence(trial, sample, dates)
        assert stats["trial_history_complete"]
        assert (stats["w0_trials"], stats["official_trials"], stats["pending_official_looks"]) == (
            1,
            1,
            1,
        )
        assert stats["trials"] == 3
    evaluators[0].require_binding()
    evaluators[0]._evaluate_one(trials[0], trial_number=1)
    stats = evaluators[1]._selection_evidence(trials[1], sample, dates)
    assert (stats["trials"], stats["official_trials"], stats["pending_official_looks"]) == (3, 2, 0)
    (evaluators[0].outbox_dir / "cand_0002.json").write_text("{}")
    assert not evaluators[1]._selection_evidence(trials[1], sample, dates)["trial_history_complete"]

    # Quarantine ends this publication. An archive recovering the same filename must
    # not turn it back into a pending numerical look in another campaign's statistics.
    peer, current = evaluators
    peer.poll_once()
    refused = json.loads((peer.feedback_dir / "cand_0002.json").read_text())
    assert refused["tier"] == "invalid_manifest"
    peer_trial = manifest(peer, built.snapshots["research"], cid="cand_0002")
    (peer.outbox_dir / "cand_0002.json").write_text(json.dumps(peer_trial))
    stats = current._selection_evidence(trials[1], sample, dates)
    assert stats["trial_history_complete"] and stats["pending_official_looks"] == 0

    # The peer scan uses the same file-size bound as primary manifest admission.
    oversized = manifest(peer, built.snapshots["research"], cid="cand_0003")
    (peer.outbox_dir / "cand_0003.json").write_text(
        json.dumps(oversized) + " " * current.settings.max_manifest_bytes
    )
    stats = current._selection_evidence(trials[1], sample, dates)
    assert not stats["trial_history_complete"] and stats["pending_official_looks"] == 0
