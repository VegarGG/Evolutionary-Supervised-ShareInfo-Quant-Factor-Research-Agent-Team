"""Fail-closed research-daemon sessions, role separation, campaign caps and W0 claim plumbing.

Offline only: a synthetic snapshot, a real BoundedWorkbench and the loopback daemon server.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import httpx
import pytest
from evo_fixtures import CapturedLog, add_candidate, make_archive, review
from test_qfh_evo import _make_fixture_world

import qfh_evo.bounded_workbench as workbench_module
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import (
    KNOWN_OPERATIONS,
    ROLE_OPERATIONS,
    SUBAGENT_ROLES,
    DaemonAccessError,
    ResearchDaemonServer,
    ResearchDaemonState,
)
from qfh_evo.ipc import decode_manifest
from qfh_evo.systems import load_systems_config

GOOD_EXPRESSION = "Rank(EMA(Pct($close, 5), 5))"
SUBMISSION = {
    "expression": GOOD_EXPRESSION,
    "expected_sign": 1,
    "horizon_days": 5,
    "economic_family": "momentum_trend",
    "variation_op": "explore",
    "parent_ids": [],
    "hypothesis": "Smoothed 5-day sector momentum captures persistent industry drift.",
    "mechanism": "Gradual sector rotation creates multi-day return autocorrelation.",
    "falsification": "Sharp macro policy reversals cause momentum crashes.",
}
REVIEW = {
    "verdict": "approve",
    "economic_plausibility": "strong",
    "parsimony_assessment": "parsimonious",
    "critique_summary": "Smoothed momentum with low turnover and stable folds.",
}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory):
    built, _epoch, protocol, card, _data, _source = _make_fixture_world(
        tmp_path_factory.mktemp("rbac_world")
    )
    return built, protocol, card


def _limits(**changes: Any):
    return load_systems_config().campaign.model_copy(update=changes)


def _state(tmp_path: Path, world, *, log: CapturedLog | None = None, workbench_options=None, **kw):
    built, protocol, card = world
    workbench = BoundedWorkbench(
        built.snapshots["research"].path,
        card,
        tmp_path / "research/w0.sqlite3",
        **(workbench_options or {}),
    )
    return ResearchDaemonState(
        workbench=workbench,
        archive=make_archive(tmp_path),
        protocol_id=protocol["protocol_id"],
        dataset_label="fixture",
        log=log.log if log else None,
        **kw,
    )


def _session_rows(state: ResearchDaemonState) -> list[tuple]:
    conn = sqlite3.connect(state.archive.db_path)
    try:
        return conn.execute(
            "SELECT session_id, role, origin, parent_session_id FROM sessions ORDER BY seq"
        ).fetchall()
    finally:
        conn.close()


# --- Session registration -----------------------------------------------------------------


def test_unknown_session_is_refused_for_every_operation(tmp_path: Path, world) -> None:
    captured = CapturedLog()
    state = _state(tmp_path, world, log=captured)
    for op in sorted(KNOWN_OPERATIONS):
        with pytest.raises(DaemonAccessError, match="unknown session id"):
            state.handle(op, "qfh-evo-not-registered", {})
    assert _session_rows(state) == []  # A refused id is never registered as a side effect.
    refused = captured.events("daemon_unknown_session_refused")
    assert len(refused) == len(KNOWN_OPERATIONS)
    assert refused[0]["payload"]["session_id"] == "qfh-evo-not-registered"

    state.register_root_session("root-1")
    with pytest.raises(ValueError, match="unknown daemon operation: owner_unlock"):
        state.handle("owner_unlock", "root-1", {})
    with pytest.raises(ValueError, match="operation arguments must be a JSON object"):
        state.handle("archive_status", "root-1", ["not", "an", "object"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unsupported session role: owner"):
        state.register_session("s-owner", "owner", "owner")
    assert state.handle("archive_status", "root-1", {})["member"]["role"] == "orchestrator"


def test_web_ui_root_claims_are_bounded_and_recorded(tmp_path: Path, world) -> None:
    captured = CapturedLog()
    state = _state(tmp_path, world, log=captured, root_session_claims=1)
    # DSH names the first root chat itself. Exactly one unknown id may become the root.
    status = state.handle("archive_status", "dsh-chat-1", {})
    assert "public_protocol" not in status
    card = state.handle("archive_status", "dsh-chat-1", {"include_protocol": True})[
        "public_protocol"
    ]
    assert card == state.workbench.protocol
    assert set(card["gates"]) == {"w1_factor", "w1_strategy"}
    assert status["member"] == {
        "session_id": "dsh-chat-1",
        "role": "orchestrator",
        "actor": "orchestrator",
        "generation": 1,
    }
    with pytest.raises(DaemonAccessError, match="unknown session id"):
        state.handle("archive_status", "dsh-chat-2", {})
    assert _session_rows(state) == [("dsh-chat-1", "orchestrator", "root_claimed", None)]
    assert state.archive.session_counts(1)["root_claims_total"] == 1
    (claimed,) = captured.events("daemon_root_session_claimed")
    assert claimed["payload"]["session_id"] == "dsh-chat-1"
    assert claimed["payload"]["claims_left"] == 0

    # The claimed root works as a root: it can spawn, and the child gets a worker role only.
    child = state.handle("begin_subagent", "dsh-chat-1", {"role": "factor_worker"})
    assert _session_rows(state)[1] == (child["child_id"], "factor_worker", "subagent", "dsh-chat-1")
    with pytest.raises(
        DaemonAccessError, match="factor_worker sessions may not call begin_subagent"
    ):
        state.handle("begin_subagent", child["child_id"], {"role": "critic"})


# --- Role separation ----------------------------------------------------------------------


def test_concurrent_first_reads_share_one_web_root_claim(tmp_path, world, monkeypatch):
    state = _state(tmp_path, world, root_session_claims=1)
    registering, second_started, release = threading.Event(), threading.Event(), threading.Event()
    register = state.archive.register_session

    def delayed_registration(**kwargs):
        registering.set()
        assert release.wait(5)
        register(**kwargs)

    def second_read():
        second_started.set()
        return state.session_of("browser-chat")

    monkeypatch.setattr(state.archive, "register_session", delayed_registration)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(state.session_of, "browser-chat")
        try:
            assert registering.wait(2)
            second = pool.submit(second_read)
            assert second_started.wait(2)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.1)
        finally:
            release.set()
        assert first.result() == second.result()
    assert _session_rows(state) == [("browser-chat", "orchestrator", "root_claimed", None)]


def test_role_tables_keep_submit_review_and_publish_apart() -> None:
    assert set(ROLE_OPERATIONS) == {"orchestrator", "factor_worker", "critic", "strategist"}
    assert set(SUBAGENT_ROLES) == {"factor_worker", "critic", "strategist"}
    for role, allowed in ROLE_OPERATIONS.items():
        # No role may both create a candidate and judge one, and only one role publishes.
        assert not {"submit_candidate", "submit_critic_review"} <= allowed, role
        assert ("publish_generation_survivors" in allowed) == (role == "orchestrator")
        assert ("begin_subagent" in allowed) == (role == "orchestrator")
        assert ("start_generation" in allowed) == (role == "orchestrator")
    orchestrator = ROLE_OPERATIONS["orchestrator"]
    assert not orchestrator & {
        "evaluate_w0_bounded",
        "submit_candidate",
        "record_dead_end",
        "submit_critic_review",
    }
    assert "submit_critic_review" not in ROLE_OPERATIONS["factor_worker"]
    assert not ROLE_OPERATIONS["critic"] & {"evaluate_w0_bounded", "submit_candidate"}
    assert ROLE_OPERATIONS["strategist"] == {"archive_status", "inspect_candidate", "validate_dsl"}
    # No operation reaches the evaluator, the holdout or the owner's unlock.
    assert not any(
        "unlock" in op or "holdout" in op or "evaluator" in op for op in KNOWN_OPERATIONS
    )


def test_every_operation_outside_a_role_is_denied_before_it_runs(tmp_path: Path, world) -> None:
    captured = CapturedLog()
    state = _state(tmp_path, world, log=captured)
    state.register_root_session("root-1")
    sessions = {"orchestrator": "root-1"}
    for role in SUBAGENT_ROLES:
        sessions[role] = f"session-{role}"
        state.register_session(sessions[role], role, f"{role}-g1-test", parent_session_id="root-1")

    denied = 0
    for role, session_id in sessions.items():
        for op in sorted(KNOWN_OPERATIONS - ROLE_OPERATIONS[role]):
            # Empty arguments: a denial must come before any argument is read or used.
            with pytest.raises(DaemonAccessError, match=f"{role} sessions may not call {op}"):
                state.handle(op, session_id, {})
            denied += 1
    assert denied == sum(len(KNOWN_OPERATIONS - allowed) for allowed in ROLE_OPERATIONS.values())
    lines = captured.events("daemon_operation_denied")
    assert len(lines) == denied
    assert {(e["payload"]["role"], e["payload"]["operation"]) for e in lines} >= {
        ("orchestrator", "submit_candidate"),
        ("orchestrator", "evaluate_w0_bounded"),
        ("orchestrator", "submit_critic_review"),
        ("critic", "submit_candidate"),
        ("factor_worker", "submit_critic_review"),
        ("factor_worker", "publish_generation_survivors"),
        ("strategist", "publish_generation_survivors"),
    }
    # Nothing was created by any denied call.
    assert state.archive.frontier_summary()["total_candidates"] == 0
    assert state.workbench.quota_status("orchestrator", 1)["campaign_used"] == 0


def test_review_and_publication_carry_the_acting_sessions(tmp_path: Path, world) -> None:
    state = _state(tmp_path, world)
    state.register_root_session("root-1")
    worker = state.handle("begin_subagent", "root-1", {"role": "factor_worker"})
    args = {"expression": GOOD_EXPRESSION, "expected_sign": 1, "horizon_days": 5}
    assert state.handle("evaluate_w0_bounded", worker["child_id"], args)["ok"] is True
    cid = state.handle("submit_candidate", worker["child_id"], SUBMISSION)["candidate_id"]
    assert state.archive.get_candidate(cid)["worker_id"] == worker["actor"]

    # A critic session that carries the submitting actor's name cannot review that candidate.
    state.register_session("critic-imposter", "critic", worker["actor"], parent_session_id="root-1")
    with pytest.raises(ValueError, match="cannot review a candidate it submitted"):
        state.handle("submit_critic_review", "critic-imposter", {"candidate_id": cid, **REVIEW})
    assert state.archive.critic_reviews(cid) == []

    critic = state.handle("begin_subagent", "root-1", {"role": "critic"})
    reviewed = state.handle(
        "submit_critic_review", critic["child_id"], {"candidate_id": cid, **REVIEW}
    )
    assert reviewed["critic_status"] == "approved"
    (record,) = state.archive.critic_reviews(cid)
    assert (record["reviewer_session_id"], record["reviewer_actor"], record["reviewer_role"]) == (
        critic["child_id"],
        critic["actor"],
        "critic",
    )

    published = state.handle("publish_generation_survivors", "root-1", {"candidate_ids": [cid]})
    assert published["published"] == [{"candidate_id": cid, "outbox_file": f"{cid}.json"}]
    manifest = decode_manifest((state.archive.outbox_dir / f"{cid}.json").read_bytes())
    assert manifest.critic_review.reviewer_session_id == critic["child_id"]
    assert manifest.critic_review.review_id == reviewed["review_id"]
    conn = sqlite3.connect(state.archive.db_path)
    try:
        assert conn.execute(
            "SELECT publisher_session_id, publisher_actor, publish_generation FROM publications"
        ).fetchall() == [("root-1", "orchestrator", 1)]
    finally:
        conn.close()
    # The review is frozen once the candidate is published.
    with pytest.raises(ValueError, match="already published; its review cannot change"):
        state.handle(
            "submit_critic_review",
            critic["child_id"],
            {"candidate_id": cid, **REVIEW, "verdict": "reject"},
        )


# --- Campaign caps ------------------------------------------------------------------------


def test_subagent_caps_apply_to_begin_subagent(tmp_path: Path, world) -> None:
    state = _state(
        tmp_path,
        world,
        limits=_limits(max_subagents_per_generation=2, max_subagents_total=3, max_generations=3),
    )
    state.register_root_session("root-1")
    spawn = {"role": "factor_worker"}
    state.handle("begin_subagent", "root-1", spawn)
    state.handle("begin_subagent", "root-1", {"role": "strategist"})
    with pytest.raises(ValueError, match="subagent cap reached: generation 1 already has 2 of 2"):
        state.handle("begin_subagent", "root-1", spawn)
    limits = state.handle("archive_status", "root-1", {})["campaign_limits"]
    assert (limits["subagents_in_generation"], limits["max_subagents_per_generation"]) == (2, 2)

    state.handle("publish_generation_survivors", "root-1", {"candidate_ids": []})
    assert state.handle("start_generation", "root-1", {"plan_note": "second"})["generation"] == 2
    state.handle("begin_subagent", "root-1", spawn)
    with pytest.raises(ValueError, match="subagent cap reached: the campaign already has 3 of 3"):
        state.handle("begin_subagent", "root-1", spawn)
    with pytest.raises(ValueError, match="unsupported subagent role: orchestrator"):
        state.handle("begin_subagent", "root-1", {"role": "orchestrator"})
    assert len(_session_rows(state)) == 4  # The root and three subagents, no more.


def test_generation_ceiling_stops_new_generations(tmp_path: Path, world) -> None:
    state = _state(tmp_path, world, limits=_limits(max_generations=3), max_generation=1)
    state.register_root_session("root-1")
    assert state.handle("start_generation", "root-1", {"plan_note": "first"})["generation"] == 1
    assert state.handle("start_generation", "root-1", {})["generation"] == 1  # Still running.
    state.handle("publish_generation_survivors", "root-1", {"candidate_ids": []})
    assert state.archive.generation_status(1) == "completed"
    with pytest.raises(
        ValueError, match="generation cap reached: generation 2 is above the ceiling"
    ):
        state.handle("start_generation", "root-1", {"plan_note": "one too many"})
    assert state.archive.current_generation() == 1

    state.set_generation_ceiling(2)  # The runner raises the ceiling one generation at a time.
    assert state.handle("start_generation", "root-1", {"plan_note": "second"})["generation"] == 2
    state.set_generation_ceiling(99)  # Never above the campaign cap in systems.yaml.
    assert state.max_generation == 3


def test_published_survivor_caps_apply_through_the_daemon(tmp_path: Path, world) -> None:
    state = _state(
        tmp_path, world, limits=_limits(max_published_per_generation=1, max_published_total=2)
    )
    state.register_root_session("root-1")
    ids = []
    for index in range(3):
        cid = add_candidate(state.archive, f"Rank(Pct($close,{index + 2}))", seed=index)[
            "candidate_id"
        ]
        review(state.archive, cid)
        ids.append(cid)

    with pytest.raises(
        ValueError, match="publish cap reached: generation 1 .* nothing was published"
    ):
        state.handle("publish_generation_survivors", "root-1", {"candidate_ids": ids[:2]})
    assert state.archive.pending_publications() == []
    assert state.archive.generation_status(1) == "running"  # A refused publish closes nothing.

    state.handle("publish_generation_survivors", "root-1", {"candidate_ids": ids[:1]})
    state.handle("start_generation", "root-1", {"plan_note": "second"})
    state.handle("publish_generation_survivors", "root-1", {"candidate_ids": ids[1:2]})
    state.handle("start_generation", "root-1", {"plan_note": "third"})
    with pytest.raises(ValueError, match="publish cap reached: the campaign has 2 published"):
        state.handle("publish_generation_survivors", "root-1", {"candidate_ids": ids[2:]})
    assert state.archive.pending_publications() == ids[:2]
    with pytest.raises(ValueError, match="candidate_ids must be a list"):
        state.handle("publish_generation_survivors", "root-1", {"candidate_ids": "cand_0003"})

    unscreened = add_candidate(state.archive, "Rank($volume)", seed=40)["candidate_id"]
    conn = sqlite3.connect(state.archive.db_path)
    try:
        conn.execute(
            "UPDATE candidates SET w0_diagnostics_json=? WHERE candidate_id=?",
            (json.dumps({"precritic_screen": {"passed": False}}), unscreened),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match=f"{unscreened} did not pass the host W0 screen"):
        state.handle("publish_generation_survivors", "root-1", {"candidate_ids": [unscreened]})


def test_validate_dsl_is_rate_limited_per_worker_and_generation(tmp_path: Path, world) -> None:
    state = _state(
        tmp_path,
        world,
        workbench_options={"max_validates_per_worker": 2, "max_validates_per_generation": 3},
    )
    state.register_root_session("root-1")
    first = state.handle("begin_subagent", "root-1", {"role": "factor_worker"})["child_id"]
    second = state.handle("begin_subagent", "root-1", {"role": "factor_worker"})["child_id"]
    args = {"expression": "Rank(Pct($close, 5))"}

    one = state.handle("validate_dsl", first, args)
    assert one["valid"] is True and one["validate_quota"]["worker_used"] == 1
    assert state.handle("validate_dsl", first, args)["validate_quota"]["worker_used"] == 2
    for _ in range(3):  # A refused call is not counted, so the limit cannot be worn down.
        refused = state.handle("validate_dsl", first, args)
        assert refused["valid"] is False
        assert refused["reason_code"] == "VALIDATE_WORKER_LIMIT_EXHAUSTED"
        assert refused["validate_quota"] == {
            "worker_used": 2,
            "worker_max": 2,
            "generation_used": 2,
            "generation_max": 3,
        }
        assert "canonical_expression" not in refused  # The expression was not run.

    assert state.handle("validate_dsl", second, args)["valid"] is True
    exhausted = state.handle("validate_dsl", second, args)
    assert exhausted["reason_code"] == "VALIDATE_GENERATION_LIMIT_EXHAUSTED"
    assert state.handle("validate_dsl", "root-1", args)["reason_code"] == (
        "VALIDATE_GENERATION_LIMIT_EXHAUSTED"
    )
    # Free checks never spend W0 evaluation quota.
    assert state.workbench.quota_status("anyone", 1)["campaign_used"] == 0

    state.handle("publish_generation_survivors", "root-1", {"candidate_ids": []})
    state.handle("start_generation", "root-1", {"plan_note": "second"})
    assert state.handle("validate_dsl", "root-1", args)["valid"] is True  # A new generation.


# --- W0 claim deduplication and recovery ---------------------------------------------------


def _ledger(workbench: BoundedWorkbench, sql: str, *args: object) -> list[tuple]:
    conn = sqlite3.connect(workbench.ledger_db_path)
    try:
        rows = conn.execute(sql, args).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def _workbench(tmp_path: Path, world, **options: Any) -> BoundedWorkbench:
    built, _protocol, card = world
    return BoundedWorkbench(
        built.snapshots["research"].path, card, tmp_path / "w0.sqlite3", **options
    )


def _hold_first_evaluation(monkeypatch: pytest.MonkeyPatch):
    """Make the first W0 computation wait until the test releases it."""
    real = workbench_module.evaluate_factor
    started, release, calls = threading.Event(), threading.Event(), []

    def slow(*args: Any, **kwargs: Any):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            started.set()
            assert release.wait(timeout=60), "the test never released the first evaluation"
        return real(*args, **kwargs)

    monkeypatch.setattr(workbench_module, "evaluate_factor", slow)
    return started, release, calls


def test_identical_concurrent_w0_claims_are_computed_once(
    tmp_path: Path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    bwb = _workbench(tmp_path, world)
    started, release, calls = _hold_first_evaluation(monkeypatch)
    waiting = threading.Event()
    real_wait = bwb._wait_for_claim

    def observed_wait(trial_id: int, deadline: float) -> bool:
        waiting.set()
        return real_wait(trial_id, deadline)

    monkeypatch.setattr(bwb, "_wait_for_claim", observed_wait)
    results: dict[str, dict] = {}

    def evaluate(name: str) -> None:
        results[name] = bwb.evaluate_w0_bounded(
            worker_id="worker-a", generation=1, expression=GOOD_EXPRESSION, horizon_days=5
        )

    first = threading.Thread(target=evaluate, args=("first",), name="first")
    second = threading.Thread(target=evaluate, args=("second",), name="second")
    first.start()
    assert started.wait(timeout=60)
    second.start()
    assert waiting.wait(timeout=60)  # The second request found the live claim and waits.
    assert _ledger(bwb, "SELECT state, claim_key IS NOT NULL FROM w0_trial_ledger") == [
        ("pending", 1)
    ]
    release.set()
    first.join(timeout=120)
    second.join(timeout=120)

    assert calls == ["first"]  # One computation for two identical requests.
    assert results["first"]["ok"] is True and "quota_reused" not in results["first"]
    assert results["second"]["ok"] is True and results["second"]["quota_reused"] is True
    assert results["second"]["w0_fitness"] == results["first"]["w0_fitness"]
    assert _ledger(bwb, "SELECT state, claim_key FROM w0_trial_ledger") == [("completed", None)]
    assert bwb.quota_status("worker-a", 1)["worker_used"] == 1


def test_identical_claim_times_out_instead_of_computing_twice(
    tmp_path: Path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = CapturedLog()
    bwb = _workbench(tmp_path, world, pending_wait_seconds=0.2, log=captured.log)
    started, release, calls = _hold_first_evaluation(monkeypatch)
    results: dict[str, dict] = {}

    def evaluate() -> None:
        results["first"] = bwb.evaluate_w0_bounded(
            worker_id="worker-a", generation=1, expression=GOOD_EXPRESSION
        )

    first = threading.Thread(target=evaluate, name="first")
    first.start()
    assert started.wait(timeout=60)
    try:
        blocked = bwb.evaluate_w0_bounded(
            worker_id="worker-a", generation=1, expression=GOOD_EXPRESSION
        )
        assert blocked == {
            "ok": False,
            "quota_charged": False,
            "reason_code": "W0_EVALUATION_IN_PROGRESS",
            "error": blocked["error"],
        }
        # Another worker asking for the same factor is a different claim and is not blocked.
        other = bwb.evaluate_w0_bounded(
            worker_id="worker-b", generation=1, expression=GOOD_EXPRESSION
        )
        assert other["ok"] is True
    finally:
        release.set()
        first.join(timeout=120)
    assert results["first"]["ok"] is True
    assert calls == ["first", "MainThread"]
    (timeout,) = captured.events("w0_pending_claim_wait_timeout")
    assert timeout["payload"]["worker_id"] == "worker-a" and timeout["outcome"] == "failed"
    assert _ledger(bwb, "SELECT worker_id, state FROM w0_trial_ledger ORDER BY id") == [
        ("worker-a", "completed"),
        ("worker-b", "completed"),
    ]


def _dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=30)
    return proc.pid


def _insert_pending(
    bwb: BoundedWorkbench,
    *,
    worker: str,
    cache_key: str,
    ast_hash: str,
    result: dict | None,
    age_seconds: float = 0.0,
    generation: int = 1,
) -> int:
    at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).isoformat()
    conn = sqlite3.connect(bwb.ledger_db_path)
    try:
        cur = conn.execute(
            "INSERT INTO w0_trial_ledger (at, generation, worker_id, ast_hash, "
            "canonical_expression, expected_sign, horizon_days, cache_key, state, result_json, "
            "claim_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                at,
                generation,
                worker,
                ast_hash,
                "Rank(Pct($close,5))",
                1,
                5,
                cache_key,
                "pending",
                json.dumps(result) if result is not None else "{}",
                f"{worker}|{generation}|{cache_key}" if result else None,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def test_w0_ledger_from_before_the_claim_columns_is_upgraded_in_place(
    tmp_path: Path, world
) -> None:
    conn = sqlite3.connect(tmp_path / "w0.sqlite3")
    conn.execute(
        "CREATE TABLE w0_trial_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, "
        "generation INTEGER NOT NULL, worker_id TEXT NOT NULL, ast_hash TEXT NOT NULL, "
        "canonical_expression TEXT NOT NULL, expected_sign INTEGER NOT NULL, "
        "horizon_days INTEGER NOT NULL, cache_key TEXT NOT NULL, result_json TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO w0_trial_ledger (at, generation, worker_id, ast_hash, canonical_expression, "
        "expected_sign, horizon_days, cache_key, result_json) VALUES (?,?,?,?,?,?,?,?,?)",
        ("2026-11-26T00:00:00+00:00", 1, "w-old", "a" * 64, "Rank($close)", 1, 5, "k", "{}"),
    )
    conn.commit()
    conn.close()

    upgraded = _workbench(tmp_path, world)
    assert _ledger(upgraded, "SELECT worker_id, state, claim_key FROM w0_trial_ledger") == [
        ("w-old", "completed", None)
    ]
    # Opening the upgraded ledger again adds nothing, and no database error is swallowed to
    # make that so: the columns are looked up before they are added.
    again = _workbench(tmp_path, world)
    columns = [row[1] for row in _ledger(again, "PRAGMA table_info(w0_trial_ledger)")]
    assert columns.count("state") == 1 and columns.count("claim_key") == 1
    source = Path(workbench_module.__file__).read_text(encoding="utf-8")
    assert "except sqlite3.OperationalError" not in source


def test_stale_pending_w0_rows_are_swept_on_start(tmp_path: Path, world) -> None:
    bwb = _workbench(tmp_path, world)
    checked = bwb.validate_dsl("Rank(Pct($close, 5))")
    ast_hash, snapshot = checked["ast_hash"], bwb.wb.snapshot.snapshot_id
    key = f"{ast_hash}:s1:h5"

    def claim(pid: int) -> dict:
        return {"snapshot_id": snapshot, "_context": "c", "_claim": {"owner": "gone", "pid": pid}}

    dead = _insert_pending(
        bwb, worker="w-dead", cache_key=key, ast_hash=ast_hash, result=claim(_dead_pid())
    )
    old = _insert_pending(
        bwb,
        worker="w-old",
        cache_key=key,
        ast_hash=ast_hash,
        result=claim(os.getpid()),
        age_seconds=3600.0,
    )
    live = _insert_pending(
        bwb, worker="w-live", cache_key=key, ast_hash=ast_hash, result=claim(os.getpid())
    )
    legacy = _insert_pending(bwb, worker="w-legacy", cache_key=key, ast_hash=ast_hash, result=None)

    captured = CapturedLog()
    restarted = _workbench(tmp_path, world, stale_pending_seconds=900.0, log=captured.log)
    states = dict(_ledger(restarted, "SELECT id, state FROM w0_trial_ledger"))
    assert states == {dead: "abandoned", old: "abandoned", live: "pending", legacy: "pending"}
    swept = captured.events("w0_pending_claim_abandoned")
    assert sorted(e["payload"]["trial_id"] for e in swept) == [dead, old]
    assert {e["payload"]["worker_id"] for e in swept} == {"w-dead", "w-old"}
    assert all(e["generation_id"] == "1" and e["outcome"] == "failed" for e in swept)
    (kept,) = captured.events("w0_legacy_pending_reservations_kept")
    assert kept["payload"]["count"] == 1

    # An abandoned claim keeps its snapshot id and keeps counting toward the quotas: the look
    # may have happened. Only its claim key is released.
    ((raw, claim_key),) = _ledger(
        restarted, "SELECT result_json, claim_key FROM w0_trial_ledger WHERE id=?", dead
    )
    document = json.loads(raw)
    assert document["snapshot_id"] == snapshot
    assert document["_abandoned"]["reason"] == "stale_pending_claim" and claim_key is None
    assert restarted.quota_status("w-dead", 1)["worker_used"] == 1
    assert restarted.quota_status("w-dead", 1)["campaign_used"] == 1
    # The legacy reservation row is byte-for-byte what it was.
    assert _ledger(restarted, "SELECT result_json FROM w0_trial_ledger WHERE id=?", legacy) == [
        ("{}",)
    ]
    assert restarted.sweep_stale_pending() == []  # A second sweep finds nothing new.

    # The worker whose claim was abandoned can ask again and gets a fresh computation.
    again = restarted.evaluate_w0_bounded(
        worker_id="w-dead", generation=1, expression="Rank(Pct($close, 5))"
    )
    assert again["ok"] is True and "quota_reused" not in again
    assert again["quota"]["worker_used"] == 1  # Same trial, still one look on the quota.


def test_stale_claim_found_during_a_request_is_replaced(tmp_path: Path, world) -> None:
    captured = CapturedLog()
    bwb = _workbench(tmp_path, world, log=captured.log)
    checked = bwb.validate_dsl("Rank(Pct($close, 5))")
    key = f"{checked['ast_hash']}:s1:h5"
    stale = _insert_pending(
        bwb,
        worker="worker-a",
        cache_key=key,
        ast_hash=checked["ast_hash"],
        result={
            "snapshot_id": bwb.wb.snapshot.snapshot_id,
            "_context": "c",
            "_claim": {"owner": "gone", "pid": _dead_pid()},
        },
    )
    result = bwb.evaluate_w0_bounded(
        worker_id="worker-a", generation=1, expression="Rank(Pct($close, 5))"
    )
    assert result["ok"] is True
    assert _ledger(bwb, "SELECT id, state FROM w0_trial_ledger ORDER BY id") == [
        (stale, "abandoned"),
        (stale + 1, "completed"),
    ]
    (line,) = captured.events("w0_pending_claim_abandoned")
    assert line["payload"]["trial_id"] == stale


# --- Exceptions are logged with entity ids, not swallowed -----------------------------------


def test_workbench_exception_paths_log_the_entities_involved(
    tmp_path: Path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = CapturedLog()
    bwb = _workbench(tmp_path, world, log=captured.log)
    foreign_fingerprint = {
        "dates": ["2019-01-02"],
        "instruments": ["a", "b"],
        "ranks": [[1.0, 2.0]],
    }
    parent = {
        "candidate_id": "cand_0005",
        "canonical_expression": "ThisDoesNotCompile(",
        "w0_diagnostics": {},
        "w0_fitness": 0.0,
    }
    result = bwb.evaluate_w0_bounded(
        worker_id="worker-a",
        generation=1,
        expression=GOOD_EXPRESSION,
        parent_record=parent,
        archive_expressions={"cand_0007": "NotAnOperator($close)"},
        archive_fingerprints={"cand_0008": foreign_fingerprint},
    )
    assert result["ok"] is True
    # The gaps are named in the result the worker and the Critic read.
    assert result["orthogonality"]["uncomputed_archive_ids"] == ["cand_0007"]
    assert result["orthogonality"]["unverified_fingerprint_ids"] == ["cand_0008"]
    assert result["parent_delta"]["ast_diff"] is None

    (uncomputable,) = captured.events("w0_archive_factor_uncomputable")
    assert uncomputable["candidate_id"] == "cand_0007" and uncomputable["level"] == "WARNING"
    assert uncomputable["payload"]["worker_id"] == "worker-a" and uncomputable["stack"]
    (compare,) = captured.events("w0_fingerprint_compare_failed")  # Logged once, not per call.
    assert compare["candidate_id"] == "cand_0008" and compare["error_type"] == "ValueError"
    (diff,) = captured.events("w0_parent_ast_diff_failed")
    assert diff["candidate_id"] == "cand_0005" and diff["generation_id"] == "1"

    def explode(*_args: Any, **_kwargs: Any):
        raise RuntimeError("scripted evaluation failure")

    monkeypatch.setattr(workbench_module, "evaluate_factor", explode)
    with pytest.raises(RuntimeError, match="scripted evaluation failure"):
        bwb.evaluate_w0_bounded(worker_id="worker-b", generation=1, expression="Rank($close)")
    (failed,) = captured.events("w0_evaluation_failed")
    assert failed["level"] == "ERROR" and failed["error_type"] == "RuntimeError"
    assert failed["payload"]["worker_id"] == "worker-b" and failed["payload"]["trial_id"] == 2
    assert "scripted evaluation failure" in failed["stack"]
    # The failed claim is closed, so it cannot block the next identical request.
    assert _ledger(bwb, "SELECT state, claim_key FROM w0_trial_ledger WHERE id=2") == [
        ("failed", None)
    ]


# --- The loopback HTTP boundary ----------------------------------------------------------------


def test_daemon_http_boundary_is_token_gated_and_fail_closed(
    tmp_path: Path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = CapturedLog()
    state = _state(tmp_path, world, log=captured)
    state.register_root_session("root-1")
    limit = load_systems_config().daemon.max_request_bytes

    with ResearchDaemonServer(state) as server, httpx.Client(trust_env=False, timeout=30) as http:

        def rpc(body: Any, token: str | None = state.token, path: str = "/rpc") -> httpx.Response:
            headers = {"x-qfh-daemon-token": token} if token is not None else {}
            content = body if isinstance(body, bytes) else json.dumps(body).encode()
            return http.post(server.url.replace("/rpc", path), content=content, headers=headers)

        call = {"op": "archive_status", "session_id": "root-1", "args": {}}
        ok = rpc(call).json()
        assert ok["ok"] is True and ok["result"]["member"]["role"] == "orchestrator"

        # Exercise fresh connections with bodies larger than the handler's header buffer.
        padded_call = json.dumps(call).encode().ljust(limit)
        for _ in range(20):
            for token in (None, "qfh-daemon-" + "0" * 32):
                refused = rpc(padded_call, token=token)
                assert refused.status_code == 401
                assert refused.headers["Content-Length"] == "0"
                assert refused.content == b""
            assert rpc(padded_call, path="/owner").status_code == 404

        # httpx validates Content-Length locally. Use the standard client to check the
        # server's response when it can't determine a safe number of bytes to discard.
        conn = HTTPConnection("127.0.0.1", server.server.server_port, timeout=5)
        try:
            conn.request(
                "POST",
                "/rpc",
                headers={"Content-Length": "invalid", "x-qfh-daemon-token": state.token},
            )
            assert conn.getresponse().status == 400
        finally:
            conn.close()
        assert rpc(b"").status_code == 413
        assert rpc(b"x" * (limit + 1)).status_code == 413

        unknown = rpc({**call, "session_id": "stranger"}).json()
        assert unknown == {
            "ok": False,
            "error": "unknown session id: this research daemon serves registered sessions only",
        }
        denied = rpc({**call, "op": "submit_candidate"}).json()
        assert denied == {
            "ok": False,
            "error": "orchestrator sessions may not call submit_candidate",
        }
        assert rpc({**call, "op": "poll_evaluator"}).json()["error"] == (
            "unknown daemon operation: poll_evaluator"
        )
        assert rpc(b"[1, 2]").json() == {"ok": False, "error": "request body must be a JSON object"}
        assert rpc(b"{not json").json()["ok"] is False
        assert rpc({"op": "archive_status"}).json()["ok"] is False  # No session id at all.

        def explode(*_args: Any, **_kwargs: Any):
            raise RuntimeError("scripted daemon failure")

        monkeypatch.setattr(state, "handle", explode)
        crashed = rpc(call).json()
        assert crashed == {"ok": False, "error": "scripted daemon failure"}
        (line,) = captured.events("daemon_operation_failed")
        assert line["level"] == "ERROR" and line["error_type"] == "RuntimeError"
        assert line["payload"] == {"operation": "archive_status", "session_id": "root-1"}
        monkeypatch.undo()
        assert rpc(call).json()["ok"] is True  # The server keeps serving after a failure.
