"""Shared offline fixtures for the Stage A systems-plumbing tests (no network, no model)."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
from typing import Any

import numpy as np

from qfh_evo.archive import CandidateSubmission, CriticDecision, ShareInfoArchive
from qfh_evo.eventlog import EventLog
from qfh_evo.ipc import RELEASED_REPORT_SCHEMA, RELEASED_VISIBILITY

SNAPSHOT_ID = "5" * 64
FULL_SNAPSHOT_ID = "6" * 64
PROTOCOL_ID = "fixture_protocol_v1"
PROTOCOL_VERSION = "1"
EVALUATOR_VERSION = "qfh-evo-evaluator/2/fixture+000000000000"
STAMP = "2026-01-05T00:00:00+00:00"


class CapturedLog:
    """An EventLog that keeps its lines in memory so a test can read them back."""

    def __init__(self, service: str = "qfh-evo-test", zone: str = "research") -> None:
        self._stream = io.StringIO()
        self.log = EventLog(service, zone, stream=self._stream)  # type: ignore[arg-type]

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self._stream.getvalue().splitlines() if line]

    def events(self, name: str | None = None) -> list[dict[str, Any]]:
        return [line for line in self.lines() if name is None or line["event"] == name]


def fingerprint(seed: int, *, dates: tuple[str, ...] | None = None) -> dict[str, Any]:
    """A deterministic behavioural fingerprint. Different seeds are far from each other."""
    rng = np.random.default_rng(seed)
    days = dates or ("2022-01-03", "2022-01-04", "2022-01-05", "2022-01-06")
    return {
        "dates": list(days),
        "instruments": list("abcdefghij"),
        "ranks": [[float(v) for v in rng.permutation(10) + 1] for _ in days],
    }


def w0_result(
    expression: str, *, parents: list[str] | None = None, fitness: float = 1.0
) -> dict[str, Any]:
    """The W0 result a worker would hold for `expression` (already host-screened)."""
    out: dict[str, Any] = {
        "ast_hash": hashlib.sha256(expression.encode()).hexdigest(),
        "canonical_expression": expression,
        "explanation": expression,
        "complexity": {},
        "w0_fitness": fitness,
        "diagnostic_flags": [],
        "execution_banded": {"turnover": 0.1, "net_sharpe_band": "0.0..0.5"},
        "signal": {"signed_rankic_mean": 0.05},
        "precritic_screen": {"passed": True, "failed_bars": []},
    }
    if parents is not None:
        out["parent_ids"] = list(parents)
    return out


def submission(
    expression: str,
    *,
    op: str = "explore",
    parents: tuple[str, ...] | list[str] = (),
    change_summary: str | None = None,
) -> CandidateSubmission:
    return CandidateSubmission(
        expression=expression,
        expected_sign=1,
        economic_family="momentum_trend",
        variation_op=op,  # type: ignore[arg-type]
        parent_ids=list(parents),
        hypothesis="Fixture hypothesis.",
        mechanism="Fixture mechanism.",
        falsification="Fixture falsification.",
        change_summary=change_summary,
    )


def make_archive(root: Path, **kwargs: Any) -> ShareInfoArchive:
    return ShareInfoArchive(
        root / "research/archive.sqlite3", root / "ipc/outbox", root / "ipc/feedback", **kwargs
    )


def add_candidate(
    archive: ShareInfoArchive,
    expression: str,
    seed: int,
    *,
    worker_id: str = "worker-a",
    generation: int = 1,
    op: str = "explore",
    parents: tuple[str, ...] | list[str] = (),
    near_duplicate_min: float | None = 0.95,
) -> dict[str, Any]:
    """Insert one candidate the way the research daemon does (with the in-transaction dedup)."""
    return archive.add_candidate(
        generation=generation,
        worker_id=worker_id,
        submission=submission(
            expression,
            op=op,
            parents=parents,
            change_summary="Fixture change." if parents else None,
        ),
        w0_result=w0_result(expression, parents=list(parents)),
        fingerprint=fingerprint(seed),
        near_duplicate_min=near_duplicate_min,
    )


def decision(candidate_id: str, verdict: str = "approve") -> CriticDecision:
    return CriticDecision(
        candidate_id=candidate_id,
        verdict=verdict,  # type: ignore[arg-type]
        economic_plausibility="acceptable",
        parsimony_assessment="acceptable",
        critique_summary="Fixture review for the plumbing tests.",
    )


def review(
    archive: ShareInfoArchive,
    candidate_id: str,
    verdict: str = "approve",
    *,
    session_id: str = "critic-session-1",
    actor: str = "critic-g1-aaaa",
) -> dict[str, Any]:
    return archive.record_critic_review(
        decision(candidate_id, verdict),
        reviewer_session_id=session_id,
        reviewer_actor=actor,
        reviewer_role="critic",
    )


def publish(archive: ShareInfoArchive, candidate_ids: list[str], **kwargs: Any) -> list[dict]:
    options: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "publisher_session_id": "orch-session-1",
        "publisher_actor": "orchestrator",
    }
    options.update(kwargs)
    return archive.publish_approved(candidate_ids, SNAPSHOT_ID, PROTOCOL_ID, **options)


def released_report(candidate_id: str, ast_hash: str | None, **over: Any) -> dict[str, Any]:
    """A released report as the evaluator writes it (enum fields only)."""
    doc: dict[str, Any] = {
        "schema": RELEASED_REPORT_SCHEMA,
        "visibility": RELEASED_VISIBILITY,
        "candidate_id": candidate_id,
        "ast_hash": ast_hash,
        "protocol_id": PROTOCOL_ID,
        "protocol_version": PROTOCOL_VERSION,
        "evaluator_code_version": EVALUATOR_VERSION,
        "full_snapshot_id": FULL_SNAPSHOT_ID,
        "evaluated_at": STAMP,
        "tier": "w1_pass",
        "reason_codes": [],
        "diagnostic_flags": [],
    }
    doc.update(over)
    return doc


def write_feedback(archive: ShareInfoArchive, name: str, doc: Any) -> Path:
    path = archive.feedback_dir / name
    payload = doc if isinstance(doc, bytes) else json.dumps(doc).encode("utf-8")
    path.write_bytes(payload)
    return path


def outbox_manifest(
    evaluator: Any,
    research_snapshot_id: str,
    candidate_id: str = "cand_0001",
    expression: str = "Rank($close)",
    **over: Any,
) -> dict[str, Any]:
    """A contract-complete outbox manifest for `expression`, bound to `evaluator`'s protocol."""
    from qfr_core.dsl import compile_expression

    compiled = compile_expression(expression, evaluator.limits)
    doc: dict[str, Any] = {
        "schema": "qfh_evo.outbox_manifest.v2",
        "candidate_id": candidate_id,
        "published_at": STAMP,
        "generation": 1,
        "publish_generation": 1,
        "protocol_id": evaluator.protocol["protocol_id"],
        "protocol_version": evaluator.protocol_version,
        "research_snapshot_id": research_snapshot_id,
        "canonical_expression": compiled.analysis.canonical,
        "ast_hash": compiled.analysis.canonical_hash,
        "expected_sign": 1,
        "horizon_days": 1,
        "economic_family": "momentum_trend",
        "variation_op": "explore",
        "parent_ids": [],
        "rationale": {"hypothesis": "Fixture.", "mechanism": "Fixture.", "falsification": "Fix."},
        "w0_self_assessment": {},
        "critic_review": {
            "review_id": 1,
            "candidate_id": candidate_id,
            "verdict": "approve",
            "economic_plausibility": "acceptable",
            "parsimony_assessment": "acceptable",
            "critique_summary": "Fixture approval for evaluator tests.",
            "reviewed_at": STAMP,
            "reviewer_session_id": "critic-fixture",
            "reviewer_actor": "critic",
            "reviewer_role": "critic",
        },
    }
    doc.update(over)
    return doc


def write_manifest(evaluator: Any, doc: Any, name: str | None = None) -> Path:
    """Put a manifest (a document, or raw bytes) into the evaluator's outbox."""
    evaluator.outbox_dir.mkdir(parents=True, exist_ok=True)
    payload = doc if isinstance(doc, bytes) else json.dumps(doc).encode("utf-8")
    path = evaluator.outbox_dir / (name or f"{doc['candidate_id']}.json")
    path.write_bytes(payload)
    return path


def ledger_rows(path: Path, sql: str, *args: object) -> list[tuple]:
    import sqlite3

    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def child_env() -> dict[str, str]:
    """Environment for a harness subprocess started from a test."""
    import os

    repo = Path(__file__).resolve().parents[2]
    roots = ("harness/src", "packages/qfr_core/src", "packages/qfr_eval/src")
    return {**os.environ, "PYTHONPATH": os.pathsep.join(str(repo / root) for root in roots)}
