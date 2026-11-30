"""Model-visible prompts, admission and oriented behavioral niches on offline fixtures."""

import hashlib
import json

import numpy as np
import pytest
from qfr_core.dsl import compile_expression
from test_qfh_evo import _make_fixture_world

from qfh_evo.archive import CandidateSubmission, CriticDecision, ShareInfoArchive
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonState, _precritic_screen
from qfh_evo.datasets import DATASET_SPECS
from qfh_evo.runner import CRITIC_PERSONA, ORCHESTRATOR_PERSONA, WORKER_PERSONA


@pytest.fixture
def state(tmp_path):
    built, _, protocol, card, _, _ = _make_fixture_world(tmp_path)
    daemon = ResearchDaemonState(
        workbench=BoundedWorkbench(built.snapshots["research"].path, card, tmp_path / "w0.db"),
        archive=ShareInfoArchive(tmp_path / "archive.db", tmp_path / "out", tmp_path / "feedback"),
        protocol_id=protocol["protocol_id"],
        dataset_label="fixture",
    )
    daemon.register_session("root", "orchestrator", "orchestrator")
    return daemon


def test_neutral_guide_and_personas(state):
    status = state.handle("archive_status", "root", {})
    guide = status["dsl_quick_guide"]
    assert "$amount" not in guide["fields"] and "$vwap" not in guide["fields"]
    assert guide["field_metadata"]["volume"]["unit"] != guide["field_metadata"]["adv20"]["unit"]
    assert "liquidity" in guide["field_metadata"]["adv20"]["convention"].lower()
    for example in guide["examples"]:
        compiled = compile_expression(example, state.workbench.wb.limits)
        if compiled.analysis.fields:
            matrix, _ = state.workbench.wb.values(example)
            finite = matrix[np.isfinite(matrix)]
            assert finite.size > 0 and np.all(finite == 0)
    for persona in [ORCHESTRATOR_PERSONA, WORKER_PERSONA, CRITIC_PERSONA]:
        assert "W1 development" in persona and "W2" not in persona
    assert all("Focus on" not in spec["market_note"] for spec in DATASET_SPECS.values())
    assert set(state.workbench.protocol["gates"]) == {"w1_factor", "w1_strategy"}


def test_prescreen_checks_raw_values_and_missing_fields(state):
    raw = dict(
        signed_rankic_mean=0.05,
        signed_rankic_ir=0.4,
        rankic_t_nw=2.0,
        coverage=1.0,
        fold_positive_share=1.0,
        horizon_top_net_excess_ir=0.2,
        w0_fitness=1.0,
        turnover=0.5,
    )
    assert _precritic_screen(state.workbench, {"_screening": raw})["passed"]
    for field, value in [
        ("rankic_t_nw", 1.999999),
        ("horizon_top_net_excess_ir", -1e-8),
        ("coverage", float("nan")),
        ("turnover", None),
    ]:
        denied = _precritic_screen(state.workbench, {"_screening": {**raw, field: value}})
        assert denied == {"passed": False, "failed_bars": [field]}
    assert not _precritic_screen(state.workbench, {})["passed"]


def test_weak_worker_submission_cannot_reach_critic_or_publication(state):
    wid = state.handle("begin_subagent", "root", {"role": "factor_worker"})["child_id"]
    args = {"expression": "Rank(EMA(Pct($close,5),5))", "expected_sign": -1, "horizon_days": 5}
    result = state.handle("evaluate_w0_bounded", wid, args)
    assert result["ok"] and "_screening" not in result
    numerical_screen = result["precritic_screen"]
    assert numerical_screen["passed"] is False and numerical_screen["failed_bars"]
    result = state.handle(
        "submit_candidate",
        wid,
        {
            **args,
            "variation_op": "explore",
            "economic_family": "momentum_trend",
            "parent_ids": [],
            "hypothesis": "Fixture sign is reversed.",
            "mechanism": "Persistent synthetic drift.",
            "falsification": "The declared orientation contradicts the planting.",
        },
    )
    cid = result["candidate_id"]
    assert result["precritic_screen"] == numerical_screen
    assert "_screening" not in state.archive.get_candidate(cid)["w0_diagnostics"]
    assert state.handle("begin_subagent", "root", {"role": "critic"})["ok"] is False
    review = dict(
        candidate_id=cid,
        verdict="approve",
        economic_plausibility="strong",
        parsimony_assessment="parsimonious",
        critique_summary="Attempted numeric override.",
    )
    state.register_session("reviewer", "critic", "critic-1")
    with pytest.raises(ValueError, match="host W0 screen"):
        state.handle("submit_critic_review", "reviewer", review)
    with pytest.raises(ValueError, match="host W0 screen"):
        state.handle("publish_generation_survivors", "root", {"candidate_ids": [cid]})


def test_worker_sees_same_three_of_four_admission_on_eval_cache_and_submission(state, monkeypatch):
    monkeypatch.setattr(
        "qfh_evo.bounded_workbench._fold_rankics", lambda *args: [-0.01, 0.03, 0.03, 0.03]
    )
    worker = state.handle("begin_subagent", "root", {"role": "factor_worker"})
    wid = worker["child_id"]
    args = {"expression": "Rank(EMA(Pct($close,5),5))", "expected_sign": 1, "horizon_days": 5}
    refused = state.handle("evaluate_w0_bounded", wid, {**args, "expression": "$unknown"})
    assert not refused["ok"] and "precritic_screen" not in refused
    fresh = state.handle("evaluate_w0_bounded", wid, args)
    cached = state.handle("evaluate_w0_bounded", wid, args)
    assert fresh["stability"]["subperiod_positive_blocks"] == "3/4"
    assert fresh["stability"]["split_consistent"] is False
    assert fresh["precritic_screen"] == {"passed": True, "failed_bars": []}
    assert cached["quota_reused"] and cached["precritic_screen"] == fresh["precritic_screen"]
    assert "_screening" not in fresh and "_screening" not in cached
    submitted = state.handle(
        "submit_candidate",
        wid,
        {
            **args,
            "variation_op": "explore",
            "economic_family": "momentum_trend",
            "hypothesis": "Persistent synthetic drift.",
            "mechanism": "The fixture plants a signal in the research period.",
            "falsification": "The held-out direction reverses.",
        },
    )
    assert submitted["precritic_screen"] == fresh["precritic_screen"]
    assert state.archive.get_candidate(submitted["candidate_id"])["critic_status"] == "pending"


def _archive_candidate(archive, family, ranks, sign, fitness, expression):
    sub = CandidateSubmission(
        expression=expression,
        expected_sign=sign,
        economic_family=family,
        variation_op="explore",
        hypothesis="Fixture hypothesis.",
        mechanism="Fixture mechanism.",
        falsification="Fixture falsification.",
    )
    return archive.add_candidate(
        generation=1,
        worker_id="worker",
        submission=sub,
        w0_result={
            "ast_hash": hashlib.sha256(expression.encode()).hexdigest(),
            "canonical_expression": expression,
            "explanation": expression,
            "complexity": {},
            "w0_fitness": fitness,
            "diagnostic_flags": [],
            "execution_banded": {"turnover": 0.1, "net_sharpe_band": "0.0..0.5"},
            "signal": {"signed_rankic_mean": 0.05},
        },
        fingerprint={"dates": ["2022-01-03"], "instruments": list("abcdef"), "ranks": [ranks]},
    )["candidate_id"]


def test_frontier_competes_across_labels_and_preserves_oriented_niches(state):
    a = _archive_candidate(state.archive, "momentum_trend", [1, 2, 3, 4, 5, 6], 1, 0.5, "A")
    b = _archive_candidate(state.archive, "mean_reversion", [6, 4, 5, 3, 2, 1], -1, 0.7, "B")
    c = _archive_candidate(state.archive, "momentum_trend", [1, 2, 3, 4, 5, 6], -1, 0.6, "C")
    frontier = state.archive.frontier_summary()
    cells = frontier["candidate_niches"]
    assert cells[a] == cells[b] != cells[c]
    assert frontier["niche_elites"][cells[a]]["niche_size"] == 2
    assert [r["candidate_id"] for r in frontier["top_mutation_targets"]] == [b, c]
    assert state.handle("inspect_candidate", "root", {"candidate_id": b})["niche_key"] == cells[b]


@pytest.mark.parametrize(
    ("version", "flags"),
    [
        ("qfh-evo-evaluator/2/fixture", ["HIGH_TURNOVER"]),
        ("qfh-evo-evaluator/legacy", []),
    ],
)
def test_model_tools_seal_confirmation_including_legacy_reports(state, version, flags):
    cid = _archive_candidate(state.archive, "momentum_trend", [1, 2, 3, 4, 5, 6], 1, 0.5, "A")
    # The archive ingests feedback only for a published candidate, and only when the report
    # is bound to that publication's AST hash and protocol version.
    state.archive.record_critic_review(
        CriticDecision(
            candidate_id=cid,
            verdict="approve",
            economic_plausibility="acceptable",
            parsimony_assessment="parsimonious",
            critique_summary="Fixture approval for the release projection.",
        ),
        reviewer_session_id="reviewer",
        reviewer_actor="critic-1",
        reviewer_role="critic",
    )
    state.archive.publish_approved(
        [cid],
        snapshot_id=state.workbench.wb.snapshot.snapshot_id,
        protocol_id=state.protocol_id,
        protocol_version="1",
        publisher_session_id="root",
        publisher_actor="orchestrator",
    )
    report = {
        "schema": "qfh_evo.released_report.v1",
        "visibility": "research_released_enums_only",
        "candidate_id": cid,
        "ast_hash": state.archive.get_candidate(cid)["ast_hash"],
        "protocol_id": state.protocol_id,
        "protocol_version": "1",
        "full_snapshot_id": "0" * 64,
        "evaluated_at": "2026-11-30T00:00:00+00:00",
        "tier": "w2_pass",
        "reason_codes": [],
        "diagnostic_flags": ["HIGH_TURNOVER"],
        "evaluator_code_version": version,
    }
    (state.archive.feedback_dir / f"{cid}.json").write_text(json.dumps(report))
    # A browser can ask about this candidate immediately after evaluator publication.
    first_read = state.handle("inspect_candidate", "root", {"candidate_id": cid})
    assert first_read["eval_tier"] == "w1_pass" and first_read["eval_flags"] == flags
    frontier = state.handle("archive_status", "root", {})["frontier"]
    assert frontier["tier_counts"]["w1_pass"] == 1 and "w2_pass" not in frontier["tier_counts"]
    for item in [
        *frontier["niche_elites"].values(),
        *frontier["top_mutation_targets"],
        state.handle("inspect_candidate", "root", {"candidate_id": cid}),
    ]:
        assert item["eval_tier"] == "w1_pass" and item["eval_flags"] == flags
        assert "eval_reason_codes" not in item

    for replacement in ("{", json.dumps({**report, "ast_hash": "f" * 64})):
        (state.archive.feedback_dir / f"{cid}.json").write_text(replacement)
        current = state.handle("inspect_candidate", "root", {"candidate_id": cid})
        assert current["eval_tier"] == "w1_pass" and current["eval_flags"] == []
        frontier = state.handle("archive_status", "root", {})["frontier"]
        assert frontier["top_mutation_targets"][0]["eval_flags"] == []
