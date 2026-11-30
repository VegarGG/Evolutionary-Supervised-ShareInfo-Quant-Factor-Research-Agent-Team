"""SQLite-backed ShareInfo Evolutionary Archive (Stage A + Stage B Playbook Hook).

Stores the immutable factor lineage DAG, MAP-Elites behavioral niches, dead-end mutation
lessons, critic reviews, and released enum-only evaluator feedback so parallel workers
share structured knowledge across generations without prose/hash copying errors.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from qfr_core.metrics.fingerprint import Fingerprint, behavioral_similarity
from qfr_core.metrics.matrix import row_spearman

from qfh_evo.bounded_workbench import deserialize_fingerprint
from qfh_evo.eventlog import EventLog, get_event_log
from qfh_evo.ipc import (
    CANDIDATE_ID_PATTERN,
    INVALID_MANIFEST_TIER,
    OUTBOX_MANIFEST_SCHEMA,
    ManifestCriticReview,
    ManifestError,
    ManifestRationale,
    OutboxManifest,
    atomic_write_bytes,
    candidate_id_from_filename,
    decode_released_report,
    encode_manifest,
    is_candidate_id,
    read_regular_file,
    sha256_hex,
)
from qfh_evo.protocol_card import load_screening_config
from qfh_evo.systems import load_systems_config

EconomicFamily = Literal[
    "momentum_trend",
    "mean_reversion",
    "volatility_risk",
    "liquidity_volume_flow",
    "price_range_microstructure",
    "relative_value_cross",
]
VariationOp = Literal["explore", "llm_mutation", "crossover", "repair", "simplify"]

ALL_FAMILIES: tuple[EconomicFamily, ...] = (
    "momentum_trend",
    "mean_reversion",
    "volatility_risk",
    "liquidity_volume_flow",
    "price_range_microstructure",
    "relative_value_cross",
)


def turnover_bucket(turnover: float | None) -> str:
    if turnover is None or turnover <= 0.25:
        return "low_turn"
    if turnover <= 0.50:
        return "mid_turn"
    return "high_turn"


def horizon_bucket(horizon_days: int) -> str:
    return "short_h" if horizon_days <= 5 else "med_h"


def _signed_similarity(
    a: Fingerprint, b: Fingerprint, orientation: int, minimum: int, date_share: float
) -> float | None:
    if a.dates != b.dates:
        return None
    names = sorted(set(a.instruments).intersection(b.instruments))
    if len(names) < minimum:
        return None
    correlations = row_spearman(a.aligned(names), b.aligned(names), minimum)
    observed = correlations[np.isfinite(correlations)]
    if observed.size == 0 or observed.size < len(a.dates) * date_share:
        return None
    return float(orientation * observed.mean())


class CandidateSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    expression: str = Field(min_length=1, max_length=1000)
    expected_sign: Literal[1, -1]
    horizon_days: Literal[1, 5, 10, 20] = 5
    economic_family: EconomicFamily
    variation_op: VariationOp
    parent_ids: list[str] = Field(default_factory=list, max_length=2)
    hypothesis: str = Field(min_length=10, max_length=2000)
    mechanism: str = Field(min_length=10, max_length=2000)
    falsification: str = Field(min_length=10, max_length=1000)
    change_summary: str | None = Field(default=None, max_length=1000)


class DeadEndSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    parent_id: str | None = None
    attempted_expression: str = Field(min_length=1, max_length=1000)
    failure_mode: str = Field(min_length=3, max_length=200)
    lesson: str = Field(min_length=10, max_length=600)


class CriticDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    candidate_id: str = Field(pattern=CANDIDATE_ID_PATTERN)
    verdict: Literal["approve", "reject"]
    economic_plausibility: Literal["strong", "acceptable", "weak"]
    parsimony_assessment: Literal["parsimonious", "acceptable", "bloated_overfit"]
    critique_summary: str = Field(min_length=10, max_length=1500)


def _finite_or_none(value: Any) -> Any:
    """Replace non-finite floats with None so a manifest is always valid JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _finite_or_none(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite_or_none(v) for v in value]
    return value


_APPEND_ONLY_TABLES = ("critic_reviews", "publications", "sessions", "generation_attempts")
GenerationStatus = Literal["running", "completed", "incomplete", "failed"]


class ShareInfoArchive:
    """Persistent multi-generation evolutionary factor archive."""

    def __init__(
        self,
        db_path: Path,
        outbox_dir: Path,
        feedback_dir: Path,
        *,
        max_feedback_bytes: int | None = None,
        log: EventLog | None = None,
    ) -> None:
        self.db_path = db_path
        self.outbox_dir = outbox_dir
        self.feedback_dir = feedback_dir
        self.max_feedback_bytes = (
            int(max_feedback_bytes)
            if max_feedback_bytes is not None
            else load_systems_config().evaluator.max_feedback_bytes
        )
        self._log = log or get_event_log("qfh-evo-archive", "research")
        self._feedback_warned: set[tuple[str, str, str]] = set()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.feedback_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._init_plumbing_tables()
        # A crash between the publication commit and the outbox rename leaves a committed
        # manifest without its file. Every start puts those files back.
        self.reconcile_outbox()

    def _init_plumbing_tables(self) -> None:
        """Append-only review, publication, session and generation-attempt records."""
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS critic_reviews ("
                "review_id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "candidate_id TEXT NOT NULL, "
                "reviewed_at TEXT NOT NULL, "
                "reviewer_session_id TEXT NOT NULL, "
                "reviewer_actor TEXT NOT NULL, "
                "reviewer_role TEXT NOT NULL, "
                "verdict TEXT NOT NULL, "
                "review_json TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_critic_reviews_candidate "
                "ON critic_reviews(candidate_id, review_id)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS publications ("
                "candidate_id TEXT PRIMARY KEY, "
                "published_at TEXT NOT NULL, "
                "publish_generation INTEGER NOT NULL, "
                "publisher_session_id TEXT NOT NULL, "
                "publisher_actor TEXT NOT NULL, "
                "protocol_id TEXT NOT NULL, "
                "protocol_version TEXT NOT NULL, "
                "research_snapshot_id TEXT NOT NULL, "
                "ast_hash TEXT NOT NULL, "
                "review_id INTEGER NOT NULL, "
                "manifest_sha256 TEXT NOT NULL, "
                "manifest_json TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS sessions ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "session_id TEXT UNIQUE NOT NULL, "
                "registered_at TEXT NOT NULL, "
                "role TEXT NOT NULL, "
                "actor TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "parent_session_id TEXT, "
                "origin TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS generation_attempts ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "at TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "attempt INTEGER NOT NULL, "
                "session_id TEXT NOT NULL, "
                "event TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "detail_json TEXT NOT NULL, "
                "UNIQUE(generation, attempt, event))"
            )
            for table in _APPEND_ONLY_TABLES:
                for verb in ("UPDATE", "DELETE"):
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} "
                        f"BEFORE {verb} ON {table} "
                        f"BEGIN SELECT RAISE(ABORT, '{table} is append-only'); END"
                    )

    def _init_db(self) -> None:
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS candidates ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
                "candidate_id TEXT UNIQUE NOT NULL, "
                "created_at TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "worker_id TEXT NOT NULL, "
                "canonical_expression TEXT NOT NULL, "
                "ast_hash TEXT UNIQUE NOT NULL, "
                "expected_sign INTEGER NOT NULL, "
                "horizon_days INTEGER NOT NULL, "
                "economic_family TEXT NOT NULL, "
                "variation_op TEXT NOT NULL, "
                "parent_ids_json TEXT NOT NULL, "
                "hypothesis TEXT NOT NULL, "
                "mechanism TEXT NOT NULL, "
                "falsification TEXT NOT NULL, "
                "change_summary TEXT, "
                "explanation TEXT NOT NULL, "
                "complexity_json TEXT NOT NULL, "
                "fingerprint_json TEXT NOT NULL, "
                "w0_diagnostics_json TEXT NOT NULL, "
                "w0_fitness REAL NOT NULL, "
                "niche_key TEXT NOT NULL, "
                "critic_status TEXT NOT NULL DEFAULT 'pending', "
                "critic_review_json TEXT, "
                "published_at TEXT, "
                "eval_tier TEXT NOT NULL DEFAULT 'not_published', "
                "eval_reason_codes_json TEXT NOT NULL DEFAULT '[]', "
                "eval_flags_json TEXT NOT NULL DEFAULT '[]', "
                "playbook_version TEXT NOT NULL DEFAULT 'stage_a_static_v1')"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS dead_ends ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "created_at TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "worker_id TEXT NOT NULL, "
                "parent_id TEXT, "
                "attempted_expression TEXT NOT NULL, "
                "failure_mode TEXT NOT NULL, "
                "lesson TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS generations ("
                "generation INTEGER PRIMARY KEY, "
                "started_at TEXT NOT NULL, "
                "completed_at TEXT, "
                "plan_note TEXT NOT NULL, "
                "status TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO generations "
                "(generation, started_at, plan_note, status) "
                "VALUES (1, ?, 'Initial generation', 'running')",
                (datetime.now(UTC).isoformat(),),
            )

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def ensure_generation(self, generation: int, plan_note: str = "") -> int:
        with self._db() as db:
            db.execute(
                "INSERT OR IGNORE INTO generations "
                "(generation, started_at, plan_note, status) VALUES (?,?,?,?)",
                (
                    generation,
                    datetime.now(UTC).isoformat(),
                    plan_note or f"Generation {generation}",
                    "running",
                ),
            )
            return generation

    def start_generation(self, plan_note: str, *, max_generation: int | None = None) -> int:
        """Reuse the running generation, or open the next one if the ceiling allows it."""
        with self._db() as db:
            row = db.execute(
                "SELECT generation, status FROM generations ORDER BY generation DESC LIMIT 1"
            ).fetchone()
            if row is not None and row["status"] == "running":
                gen = int(row["generation"])
                db.execute(
                    "UPDATE generations SET plan_note=? WHERE generation=?",
                    (plan_note, gen),
                )
                return gen
            gen = (int(row["generation"]) + 1) if row is not None else 1
            if max_generation is not None and gen > max_generation:
                raise ValueError(
                    f"generation cap reached: generation {gen} is above the ceiling of "
                    f"{max_generation} for this campaign turn"
                )
            db.execute(
                "INSERT INTO generations "
                "(generation, started_at, plan_note, status) VALUES (?,?,?,?)",
                (gen, datetime.now(UTC).isoformat(), plan_note, "running"),
            )
            return gen

    def current_generation(self) -> int:
        with self._db() as db:
            row = db.execute("SELECT COALESCE(MAX(generation), 1) AS g FROM generations").fetchone()
            return max(1, int(row["g"]))

    def complete_generation(self, generation: int) -> None:
        with self._db() as db:
            db.execute(
                "UPDATE generations SET completed_at=?, status='completed' "
                "WHERE generation=? AND status != 'completed'",
                (datetime.now(UTC).isoformat(), generation),
            )

    def generation_status(self, generation: int) -> str | None:
        with self._db() as db:
            row = db.execute(
                "SELECT status FROM generations WHERE generation=?", (generation,)
            ).fetchone()
            return str(row["status"]) if row else None

    def begin_generation_attempt(self, generation: int, session_prefix: str) -> dict[str, Any]:
        """Open one runner attempt at a generation and give it a session id of its own.

        Attempts left open by a crashed process are first closed as failed. A generation that
        ended incomplete or failed is reopened, and a completed one is refused. Attempt 1 uses
        `session_prefix`; later attempts append `-a<attempt>`, so a retry never reuses an id.
        """
        now = datetime.now(UTC).isoformat()
        with self._db() as db:
            dangling = db.execute(
                "SELECT s.generation, s.attempt, s.session_id FROM generation_attempts s "
                "WHERE s.event='started' AND NOT EXISTS ("
                "SELECT 1 FROM generation_attempts f WHERE f.event='finished' "
                "AND f.generation=s.generation AND f.attempt=s.attempt) ORDER BY s.seq"
            ).fetchall()
            for row in dangling:
                db.execute(
                    "INSERT INTO generation_attempts "
                    "(at, generation, attempt, session_id, event, status, detail_json) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        now,
                        row["generation"],
                        row["attempt"],
                        row["session_id"],
                        "finished",
                        "failed",
                        json.dumps({"reason": "interrupted_before_finish"}, sort_keys=True),
                    ),
                )
                db.execute(
                    "UPDATE generations SET status='failed' "
                    "WHERE generation=? AND status='running'",
                    (row["generation"],),
                )
            db.execute(
                "INSERT OR IGNORE INTO generations "
                "(generation, started_at, plan_note, status) VALUES (?,?,?,?)",
                (generation, now, f"Generation {generation} campaign turn", "running"),
            )
            status = db.execute(
                "SELECT status FROM generations WHERE generation=?", (generation,)
            ).fetchone()["status"]
            if status == "completed":
                raise ValueError(f"generation {generation} is already completed")
            if status in ("incomplete", "failed"):
                db.execute(
                    "UPDATE generations SET status='running', completed_at=NULL WHERE generation=?",
                    (generation,),
                )
            attempt = (
                int(
                    db.execute(
                        "SELECT COALESCE(MAX(attempt), 0) FROM generation_attempts "
                        "WHERE generation=?",
                        (generation,),
                    ).fetchone()[0]
                )
                + 1
            )
            session_id = session_prefix if attempt == 1 else f"{session_prefix}-a{attempt}"
            db.execute(
                "INSERT INTO generation_attempts "
                "(at, generation, attempt, session_id, event, status, detail_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    now,
                    generation,
                    attempt,
                    session_id,
                    "started",
                    "running",
                    json.dumps({"reopened_from": status}, sort_keys=True)
                    if status in ("incomplete", "failed")
                    else "{}",
                ),
            )
        for row in dangling:
            self._log.warning(
                "generation_attempt_interrupted",
                generation_id=row["generation"],
                run_id=row["session_id"],
                outcome="failed",
                attempt=int(row["attempt"]),
            )
        return {
            "generation": generation,
            "attempt": attempt,
            "session_id": session_id,
            "interrupted_attempts": [dict(row) for row in dangling],
        }

    def finish_generation_attempt(
        self,
        generation: int,
        attempt: int,
        status: GenerationStatus,
        detail: dict[str, Any] | None = None,
    ) -> str:
        """Close an attempt and mark the generation. A completed generation stays completed."""
        if status == "running":
            raise ValueError("a finished attempt cannot be running")
        with self._db() as db:
            started = db.execute(
                "SELECT session_id FROM generation_attempts "
                "WHERE generation=? AND attempt=? AND event='started'",
                (generation, attempt),
            ).fetchone()
            if started is None:
                raise ValueError(f"generation {generation} attempt {attempt} was never started")
            db.execute(
                "INSERT INTO generation_attempts "
                "(at, generation, attempt, session_id, event, status, detail_json) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    datetime.now(UTC).isoformat(),
                    generation,
                    attempt,
                    started["session_id"],
                    "finished",
                    status,
                    json.dumps(detail or {}, sort_keys=True),
                ),
            )
            if status == "completed":
                db.execute(
                    "UPDATE generations SET completed_at=?, status='completed' "
                    "WHERE generation=? AND status != 'completed'",
                    (datetime.now(UTC).isoformat(), generation),
                )
            else:
                db.execute(
                    "UPDATE generations SET status=? WHERE generation=? AND status='running'",
                    (status, generation),
                )
            row = db.execute(
                "SELECT status FROM generations WHERE generation=?", (generation,)
            ).fetchone()
            return str(row["status"]) if row else status

    def generation_attempts(self, generation: int | None = None) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute(
                "SELECT at, generation, attempt, session_id, event, status, detail_json "
                "FROM generation_attempts "
                + ("WHERE generation=? " if generation is not None else "")
                + "ORDER BY seq",
                (generation,) if generation is not None else (),
            ).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]

    def register_session(
        self,
        *,
        session_id: str,
        role: str,
        actor: str,
        generation: int,
        origin: Literal["root_registered", "root_claimed", "subagent"],
        parent_session_id: str | None = None,
        max_subagents_per_generation: int | None = None,
        max_subagents_total: int | None = None,
    ) -> dict[str, Any]:
        """Record a session in the append-only registry, enforcing the subagent caps.

        The cap check and the insert share one transaction, so parallel spawns cannot both
        take the last slot. A root session id may register again after a restart; any other
        repeated id is refused.
        """
        if not session_id or len(session_id) > 200:
            raise ValueError("session id must be 1 to 200 characters")
        with self._db() as db:
            existing = db.execute(
                "SELECT session_id, role, actor, generation, origin FROM sessions "
                "WHERE session_id=?",
                (session_id,),
            ).fetchone()
            if existing is not None:
                if origin != "subagent" and existing["role"] == role == "orchestrator":
                    return {**dict(existing), "already_registered": True}
                raise ValueError(f"session id {session_id} is already registered")
            if origin == "subagent":
                in_gen = int(
                    db.execute(
                        "SELECT COUNT(*) FROM sessions WHERE origin='subagent' AND generation=?",
                        (generation,),
                    ).fetchone()[0]
                )
                total = int(
                    db.execute("SELECT COUNT(*) FROM sessions WHERE origin='subagent'").fetchone()[
                        0
                    ]
                )
                if (
                    max_subagents_per_generation is not None
                    and in_gen >= max_subagents_per_generation
                ):
                    raise ValueError(
                        f"subagent cap reached: generation {generation} already has "
                        f"{in_gen} of {max_subagents_per_generation} subagents"
                    )
                if max_subagents_total is not None and total >= max_subagents_total:
                    raise ValueError(
                        f"subagent cap reached: the campaign already has {total} of "
                        f"{max_subagents_total} subagents"
                    )
            db.execute(
                "INSERT INTO sessions "
                "(session_id, registered_at, role, actor, generation, parent_session_id, origin) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    session_id,
                    datetime.now(UTC).isoformat(),
                    role,
                    actor,
                    generation,
                    parent_session_id,
                    origin,
                ),
            )
        return {
            "session_id": session_id,
            "role": role,
            "actor": actor,
            "generation": generation,
            "origin": origin,
            "already_registered": False,
        }

    def session_counts(self, generation: int) -> dict[str, int]:
        with self._db() as db:
            in_gen = db.execute(
                "SELECT COUNT(*) FROM sessions WHERE origin='subagent' AND generation=?",
                (generation,),
            ).fetchone()[0]
            total = db.execute("SELECT COUNT(*) FROM sessions WHERE origin='subagent'").fetchone()[
                0
            ]
            claims = db.execute(
                "SELECT COUNT(*) FROM sessions WHERE origin='root_claimed'"
            ).fetchone()[0]
        return {
            "subagents_in_generation": int(in_gen),
            "subagents_total": int(total),
            "root_claims_total": int(claims),
        }

    def all_expressions(self) -> dict[str, str]:
        with self._db() as db:
            rows = db.execute(
                "SELECT candidate_id, canonical_expression FROM candidates"
            ).fetchall()
            return {r["candidate_id"]: r["canonical_expression"] for r in rows}

    def all_fingerprints(self) -> dict[str, dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT candidate_id, fingerprint_json FROM candidates").fetchall()
            return {r["candidate_id"]: json.loads(r["fingerprint_json"]) for r in rows}

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM candidates WHERE candidate_id=?", (candidate_id,)
            ).fetchone()
            return self._unpack_candidate(dict(row)) if row else None

    @staticmethod
    def _unpack_candidate(d: dict[str, Any]) -> dict[str, Any]:
        return {
            "candidate_id": d["candidate_id"],
            "generation": d["generation"],
            "worker_id": d["worker_id"],
            "canonical_expression": d["canonical_expression"],
            "ast_hash": d["ast_hash"],
            "expected_sign": d["expected_sign"],
            "horizon_days": d["horizon_days"],
            "economic_family": d["economic_family"],
            "variation_op": d["variation_op"],
            "parent_ids": json.loads(d["parent_ids_json"]),
            "hypothesis": d["hypothesis"],
            "mechanism": d["mechanism"],
            "falsification": d["falsification"],
            "change_summary": d["change_summary"],
            "explanation": d["explanation"],
            "complexity": json.loads(d["complexity_json"]),
            "w0_diagnostics": json.loads(d["w0_diagnostics_json"]),
            "w0_fitness": d["w0_fitness"],
            "niche_key": d["niche_key"],
            "critic_status": d["critic_status"],
            "critic_review": json.loads(d["critic_review_json"])
            if d["critic_review_json"]
            else None,
            "eval_tier": d["eval_tier"],
            "eval_reason_codes": json.loads(d["eval_reason_codes_json"]),
            "eval_flags": json.loads(d["eval_flags_json"]),
        }

    def add_candidate(
        self,
        *,
        generation: int,
        worker_id: str,
        submission: CandidateSubmission,
        w0_result: dict[str, Any],
        fingerprint: dict[str, Any],
        near_duplicate_min: float | None = None,
    ) -> dict[str, Any]:
        """Validate lineage & dedup invariants, then insert an immutable candidate node.

        Parent arity, parent provenance and exact-AST uniqueness are always checked inside
        the insert transaction. When the caller supplies the protocol's `near_duplicate_min`
        (the research daemon always does), behavioural similarity is also re-checked there
        against every committed row, so two workers that evaluated near-identical factors
        before either submitted cannot both get in.
        """
        if near_duplicate_min is not None and not 0.0 < float(near_duplicate_min) <= 1.0:
            raise ValueError("near_duplicate_min must be in (0, 1]")
        if any(not is_candidate_id(pid) for pid in submission.parent_ids):
            raise ValueError("parent_ids must be candidate ids such as cand_0001")
        if submission.parent_ids and not (submission.change_summary or "").strip():
            raise ValueError("change_summary is required when mutating or crossing parent_ids")
        if submission.variation_op == "explore" and submission.parent_ids:
            raise ValueError(
                "explore takes no parent_ids; use llm_mutation, repair, simplify or crossover "
                "for a candidate derived from a parent"
            )
        if (
            submission.variation_op in ("llm_mutation", "repair", "simplify")
            and len(submission.parent_ids) != 1
        ):
            raise ValueError(f"{submission.variation_op} requires exactly 1 parent_id")
        if submission.variation_op == "crossover" and (
            len(submission.parent_ids) != 2 or len(set(submission.parent_ids)) != 2
        ):
            raise ValueError("crossover requires 2 distinct parent_ids")
        # The W0 result records the lineage it was evaluated against. Older results carry
        # only the single parent of their parent_delta.
        evaluated_parents = w0_result.get("parent_ids")
        if evaluated_parents is None:
            delta_parent = (w0_result.get("parent_delta") or {}).get("parent_id")
            evaluated_parents = [delta_parent] if delta_parent else []
        if list(evaluated_parents) != list(submission.parent_ids):
            raise ValueError(
                "the W0 evaluation of this candidate declared parents "
                f"{list(evaluated_parents)}; submit the same parent_ids in the same order"
            )
        if w0_result.get("orthogonality", {}).get("is_near_duplicate"):
            nearest = w0_result["orthogonality"].get("nearest_fingerprint_id")
            raise ValueError(
                f"Candidate is behaviorally near-duplicate of {nearest}; mutate further."
            )

        turn = w0_result["execution_banded"].get("turnover")
        h_bkt = horizon_bucket(submission.horizon_days)
        t_bkt = turnover_bucket(turn)
        niche = f"{submission.economic_family}|{h_bkt}|{t_bkt}"

        with self._db() as db:
            for pid in submission.parent_ids:
                prow = db.execute(
                    "SELECT ast_hash FROM candidates WHERE candidate_id=?", (pid,)
                ).fetchone()
                if prow is None:
                    raise ValueError(f"unknown parent_id {pid}")
                if prow["ast_hash"] == w0_result["ast_hash"]:
                    raise ValueError("child AST is identical to parent AST")

            dup = db.execute(
                "SELECT candidate_id FROM candidates WHERE ast_hash=?", (w0_result["ast_hash"],)
            ).fetchone()
            if dup is not None:
                raise ValueError(f"exact AST already exists as {dup['candidate_id']}")

            # The evaluation-time flag above is stale by now: re-check against every row that
            # is committed at this moment, under the same write lock as the insert.
            if near_duplicate_min is not None:
                self._require_behaviourally_new(db, fingerprint, float(near_duplicate_min))

            next_num = (
                int(db.execute("SELECT COALESCE(MAX(seq), 0) FROM candidates").fetchone()[0]) + 1
            )
            cid = f"cand_{next_num:04d}"
            w0_clean = {
                k: v for k, v in w0_result.items() if not k.startswith("_") and k != "quota"
            }
            db.execute(
                "INSERT INTO candidates ("
                "candidate_id, created_at, generation, worker_id, canonical_expression, ast_hash, "
                "expected_sign, horizon_days, economic_family, variation_op, parent_ids_json, "
                "hypothesis, mechanism, falsification, change_summary, explanation, "
                "complexity_json, fingerprint_json, w0_diagnostics_json, w0_fitness, niche_key"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    datetime.now(UTC).isoformat(),
                    generation,
                    worker_id,
                    w0_result["canonical_expression"],
                    w0_result["ast_hash"],
                    submission.expected_sign,
                    submission.horizon_days,
                    submission.economic_family,
                    submission.variation_op,
                    json.dumps(submission.parent_ids),
                    submission.hypothesis,
                    submission.mechanism,
                    submission.falsification,
                    submission.change_summary,
                    w0_result["explanation"],
                    json.dumps(w0_result["complexity"], sort_keys=True),
                    json.dumps(fingerprint),
                    json.dumps(w0_clean, sort_keys=True),
                    float(w0_result["w0_fitness"]),
                    niche,
                ),
            )
        return self.get_candidate(cid)  # type: ignore[return-value]

    def _require_behaviourally_new(
        self, db: sqlite3.Connection, fingerprint: dict[str, Any], near_duplicate_min: float
    ) -> None:
        """Refuse a fingerprint within `near_duplicate_min` of any committed candidate.

        A comparison that cannot be made is a refusal too: uniqueness must be shown, not
        assumed.
        """
        try:
            new_fp = deserialize_fingerprint(fingerprint)
        except Exception as exc:
            raise ValueError("candidate fingerprint is malformed") from exc
        for other in db.execute(
            "SELECT candidate_id, fingerprint_json FROM candidates ORDER BY seq"
        ).fetchall():
            try:
                similarity = behavioral_similarity(
                    new_fp, deserialize_fingerprint(json.loads(other["fingerprint_json"]))
                )
            except Exception as exc:
                self._log.warning(
                    "archive_fingerprint_compare_failed",
                    candidate_id=other["candidate_id"],
                    outcome="failed",
                    exc_info=True,
                )
                raise ValueError(
                    f"cannot verify behavioural uniqueness against {other['candidate_id']}"
                ) from exc
            if (
                similarity is not None
                and math.isfinite(similarity)
                and similarity >= near_duplicate_min
            ):
                raise ValueError(
                    f"Candidate is behaviorally near-duplicate (similarity "
                    f"{similarity:.3f} >= {near_duplicate_min:.2f}) of "
                    f"{other['candidate_id']}; mutate further."
                )

    def record_dead_end(
        self, generation: int, worker_id: str, item: DeadEndSubmission
    ) -> dict[str, Any]:
        with self._db() as db:
            cur = db.execute(
                "INSERT INTO dead_ends (created_at, generation, worker_id, parent_id, "
                "attempted_expression, failure_mode, lesson) VALUES (?,?,?,?,?,?,?)",
                (
                    datetime.now(UTC).isoformat(),
                    generation,
                    worker_id,
                    item.parent_id,
                    item.attempted_expression,
                    item.failure_mode,
                    item.lesson,
                ),
            )
            return {"dead_end_id": cur.lastrowid, "status": "recorded"}

    def record_critic_review(
        self,
        decision: CriticDecision,
        *,
        reviewer_session_id: str,
        reviewer_actor: str,
        reviewer_role: str,
    ) -> dict[str, Any]:
        """Append one attributed review. The candidate row carries the latest verdict.

        Reviews are never edited: each call adds a row to the append-only `critic_reviews`
        table. Once a candidate is published its review can no longer change, and a session
        cannot review a candidate it submitted.
        """
        if not reviewer_session_id or not reviewer_actor or not reviewer_role:
            raise ValueError("a review needs the reviewer's session id, actor and role")
        if not is_candidate_id(decision.candidate_id):
            raise ValueError("candidate_id must be a candidate id such as cand_0001")
        status = "approved" if decision.verdict == "approve" else "rejected"
        now = datetime.now(UTC).isoformat()
        with self._db() as db:
            row = db.execute(
                "SELECT critic_status, worker_id, published_at FROM candidates "
                "WHERE candidate_id=?",
                (decision.candidate_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown candidate_id {decision.candidate_id}")
            if row["published_at"] is not None:
                raise ValueError(
                    f"{decision.candidate_id} is already published; its review cannot change"
                )
            if row["worker_id"] == reviewer_actor:
                raise ValueError("a session cannot review a candidate it submitted")
            cur = db.execute(
                "INSERT INTO critic_reviews (candidate_id, reviewed_at, reviewer_session_id, "
                "reviewer_actor, reviewer_role, verdict, review_json) VALUES (?,?,?,?,?,?,?)",
                (
                    decision.candidate_id,
                    now,
                    reviewer_session_id,
                    reviewer_actor,
                    reviewer_role,
                    decision.verdict,
                    json.dumps(decision.model_dump(mode="json"), sort_keys=True),
                ),
            )
            assert cur.lastrowid is not None
            review_id = int(cur.lastrowid)
            # Agents read this copy through inspect_candidate, so it names the reviewing actor
            # but not the reviewer's session id.
            latest = {
                **decision.model_dump(mode="json"),
                "review_id": review_id,
                "reviewed_at": now,
                "reviewer_actor": reviewer_actor,
                "reviewer_role": reviewer_role,
            }
            db.execute(
                "UPDATE candidates SET critic_status=?, critic_review_json=? WHERE candidate_id=?",
                (status, json.dumps(latest, sort_keys=True), decision.candidate_id),
            )
        return {
            "candidate_id": decision.candidate_id,
            "critic_status": status,
            "review_id": review_id,
        }

    def critic_reviews(self, candidate_id: str) -> list[dict[str, Any]]:
        """Every review of a candidate, oldest first, with the reviewer's identity."""
        with self._db() as db:
            rows = db.execute(
                "SELECT review_id, candidate_id, reviewed_at, reviewer_session_id, "
                "reviewer_actor, reviewer_role, verdict, review_json FROM critic_reviews "
                "WHERE candidate_id=? ORDER BY review_id",
                (candidate_id,),
            ).fetchall()
        return [{**dict(r), "review": json.loads(r["review_json"])} for r in rows]

    def pending_publications(self) -> list[str]:
        """Published candidates that still wait for released feedback."""
        with self._db() as db:
            rows = db.execute(
                "SELECT candidate_id FROM candidates WHERE eval_tier='pending' ORDER BY seq"
            ).fetchall()
        return [str(r["candidate_id"]) for r in rows]

    def publication_counts(self, publish_generation: int) -> dict[str, int]:
        with self._db() as db:
            in_gen = db.execute(
                "SELECT COUNT(*) FROM publications WHERE publish_generation=?",
                (publish_generation,),
            ).fetchone()[0]
            total = db.execute("SELECT COUNT(*) FROM publications").fetchone()[0]
        return {"published_in_generation": int(in_gen), "published_total": int(total)}

    def publish_approved(
        self,
        candidate_ids: list[str],
        snapshot_id: str,
        protocol_id: str,
        *,
        protocol_version: str,
        publisher_session_id: str,
        publisher_actor: str,
        publish_generation: int | None = None,
        max_per_generation: int | None = None,
        max_total: int | None = None,
    ) -> list[dict[str, Any]]:
        """Publish Critic-approved candidates to the Evaluator Outbox in two phases.

        Phase 1 is one SQLite transaction: every id, every approval and both publish caps are
        checked first, then the exact manifest bytes and their hash are committed together
        with the candidate updates. One bad id publishes nothing. Phase 2 writes each outbox
        file through a temp file and an atomic rename. If the process dies between the two
        phases, `reconcile_outbox` restores the missing files on the next start or publish.
        """
        if not publisher_session_id or not publisher_actor:
            raise ValueError("a publication needs the publisher's session id and actor")
        ordered = list(dict.fromkeys(str(cid) for cid in candidate_ids))
        bad = [cid for cid in ordered if not is_candidate_id(cid)]
        if bad:
            raise ValueError(f"not a candidate id: {bad[0]!r}")
        self.reconcile_outbox()
        now = datetime.now(UTC).isoformat()
        staged: list[tuple[str, bytes]] = []
        with self._db() as db:
            rows: dict[str, sqlite3.Row] = {}
            for cid in ordered:
                row = db.execute("SELECT * FROM candidates WHERE candidate_id=?", (cid,)).fetchone()
                if row is None:
                    raise ValueError(f"unknown candidate_id {cid}")
                if row["critic_status"] != "approved":
                    raise ValueError(
                        f"{cid} is not critic-approved (status={row['critic_status']})"
                    )
                rows[cid] = row
            fresh = [cid for cid in ordered if rows[cid]["published_at"] is None]
            if publish_generation is not None:
                generation = int(publish_generation)
            else:
                latest = db.execute(
                    "SELECT COALESCE(MAX(generation), 1) FROM generations"
                ).fetchone()
                generation = max(1, int(latest[0]))
            in_generation = int(
                db.execute(
                    "SELECT COUNT(*) FROM publications WHERE publish_generation=?", (generation,)
                ).fetchone()[0]
            )
            total = int(db.execute("SELECT COUNT(*) FROM publications").fetchone()[0])
            if max_per_generation is not None and in_generation + len(fresh) > max_per_generation:
                raise ValueError(
                    f"publish cap reached: generation {generation} has {in_generation} published "
                    f"candidates and {len(fresh)} more would exceed the cap of "
                    f"{max_per_generation}; nothing was published"
                )
            if max_total is not None and total + len(fresh) > max_total:
                raise ValueError(
                    f"publish cap reached: the campaign has {total} published candidates and "
                    f"{len(fresh)} more would exceed the cap of {max_total}; nothing was published"
                )
            for cid in fresh:
                row = rows[cid]
                review = db.execute(
                    "SELECT review_id, reviewed_at, reviewer_session_id, reviewer_actor, "
                    "reviewer_role, verdict, review_json FROM critic_reviews "
                    "WHERE candidate_id=? ORDER BY review_id DESC LIMIT 1",
                    (cid,),
                ).fetchone()
                if review is None or review["verdict"] != "approve":
                    raise ValueError(f"{cid} has no attributed approving review on record")
                decision = json.loads(review["review_json"])
                try:
                    manifest = OutboxManifest(
                        schema=OUTBOX_MANIFEST_SCHEMA,
                        candidate_id=cid,
                        published_at=now,
                        generation=int(row["generation"]),
                        publish_generation=generation,
                        protocol_id=protocol_id,
                        protocol_version=protocol_version,
                        research_snapshot_id=snapshot_id,
                        canonical_expression=row["canonical_expression"],
                        ast_hash=row["ast_hash"],
                        expected_sign=int(row["expected_sign"]),
                        horizon_days=int(row["horizon_days"]),
                        economic_family=row["economic_family"],
                        variation_op=row["variation_op"],
                        parent_ids=json.loads(row["parent_ids_json"]),
                        rationale=ManifestRationale(
                            hypothesis=row["hypothesis"],
                            mechanism=row["mechanism"],
                            falsification=row["falsification"],
                            change_summary=row["change_summary"],
                        ),
                        w0_self_assessment=_finite_or_none(json.loads(row["w0_diagnostics_json"])),
                        critic_review=ManifestCriticReview(
                            review_id=int(review["review_id"]),
                            candidate_id=cid,
                            verdict="approve",
                            economic_plausibility=decision["economic_plausibility"],
                            parsimony_assessment=decision["parsimony_assessment"],
                            critique_summary=decision["critique_summary"],
                            reviewed_at=review["reviewed_at"],
                            reviewer_session_id=review["reviewer_session_id"],
                            reviewer_actor=review["reviewer_actor"],
                            reviewer_role=review["reviewer_role"],
                        ),
                    )
                except (ValidationError, KeyError) as exc:
                    raise ValueError(
                        f"{cid} cannot be published: its manifest does not satisfy the outbox "
                        f"contract ({type(exc).__name__})"
                    ) from exc
                payload = encode_manifest(manifest)
                db.execute(
                    "INSERT INTO publications (candidate_id, published_at, publish_generation, "
                    "publisher_session_id, publisher_actor, protocol_id, protocol_version, "
                    "research_snapshot_id, ast_hash, review_id, manifest_sha256, manifest_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cid,
                        now,
                        generation,
                        publisher_session_id,
                        publisher_actor,
                        protocol_id,
                        protocol_version,
                        snapshot_id,
                        row["ast_hash"],
                        int(review["review_id"]),
                        sha256_hex(payload),
                        payload.decode("utf-8"),
                    ),
                )
                db.execute(
                    "UPDATE candidates SET published_at=?, eval_tier='pending' "
                    "WHERE candidate_id=? AND published_at IS NULL",
                    (now, cid),
                )
                staged.append((cid, payload))

        published: list[dict[str, Any]] = []
        for cid, payload in staged:
            atomic_write_bytes(self.outbox_dir / f"{cid}.json", payload)
            published.append({"candidate_id": cid, "outbox_file": f"{cid}.json"})
            self._log.info(
                "candidate_published",
                candidate_id=cid,
                outcome="ok",
                manifest_sha256=sha256_hex(payload),
            )
        return published

    def reconcile_outbox(self) -> list[dict[str, Any]]:
        """Restore the outbox file of every committed publication still awaiting feedback.

        The committed manifest bytes in SQLite are the record. A missing file, or one whose
        bytes differ from the record, is rewritten atomically and logged.
        """
        with self._db() as db:
            rows = db.execute(
                "SELECT p.candidate_id, p.manifest_json, p.manifest_sha256 FROM publications p "
                "JOIN candidates c ON c.candidate_id = p.candidate_id "
                "WHERE c.eval_tier='pending' ORDER BY p.candidate_id"
            ).fetchall()
        restored: list[dict[str, Any]] = []
        for row in rows:
            cid = str(row["candidate_id"])
            name = f"{cid}.json"
            if os.path.lexists(self.feedback_dir / name):
                continue  # The evaluator has answered; sync_released_feedback decides.
            payload = str(row["manifest_json"]).encode("utf-8")
            path = self.outbox_dir / name
            previous = "missing"
            if os.path.lexists(path):
                try:
                    current = read_regular_file(self.outbox_dir, name, len(payload) + 1)
                except (ManifestError, FileNotFoundError):
                    current = None
                if current is not None and sha256_hex(current) == row["manifest_sha256"]:
                    continue
                previous = "differed"
            try:
                atomic_write_bytes(path, payload)
            except OSError:
                self._log.error(
                    "outbox_manifest_restore_failed",
                    candidate_id=cid,
                    outcome="failed",
                    exc_info=True,
                )
                continue
            self._log.warning(
                "outbox_manifest_restored",
                candidate_id=cid,
                outcome="ok",
                previous=previous,
                manifest_sha256=row["manifest_sha256"],
            )
            restored.append({"candidate_id": cid, "previous": previous})
        return restored

    def _ignore_feedback(self, name: str, digest: str, reason: str, **fields: Any) -> None:
        # One line per file content and reason: the runner polls, and a bad file stays put.
        key = (name, digest, reason)
        if key in self._feedback_warned:
            return
        self._feedback_warned.add(key)
        self._log.warning(
            "feedback_ignored", outcome="skipped", feedback_file=name, reason=reason, **fields
        )

    def sync_released_feedback(self) -> list[dict[str, Any]]:
        """Read GET-only enum feedback files released by the Independent Evaluator.

        A report updates a candidate only when the file name is a candidate id, the body
        passes the strict released-report schema, the candidate has a committed publication,
        and the report's candidate id, AST hash and protocol id and version match that
        publication. An `invalid_manifest` verdict needs only the candidate id and the
        publication. Anything else is logged once and left alone.
        """
        updated: list[dict[str, Any]] = []
        try:
            names = sorted(entry.name for entry in os.scandir(self.feedback_dir))
        except FileNotFoundError:
            return updated
        for name in names:
            if name.startswith("."):
                continue  # In-flight temp file of an atomic write.
            cid = candidate_id_from_filename(name)
            if cid is None:
                self._ignore_feedback(name, "", "filename_invalid")
                continue
            try:
                raw = read_regular_file(self.feedback_dir, name, self.max_feedback_bytes)
            except FileNotFoundError:
                continue
            except ManifestError as exc:
                self._ignore_feedback(name, "", exc.rejection.value.lower(), candidate_id=cid)
                continue
            digest = sha256_hex(raw)
            try:
                report, document = decode_released_report(raw)
            except (ValueError, ValidationError) as exc:
                self._ignore_feedback(
                    name, digest, "schema_invalid", candidate_id=cid, error_type=type(exc).__name__
                )
                continue
            if report.candidate_id != cid:
                self._ignore_feedback(name, digest, "candidate_id_mismatch", candidate_id=cid)
                continue
            with self._db() as db:
                row = db.execute(
                    "SELECT c.eval_tier, p.ast_hash, p.protocol_id, p.protocol_version "
                    "FROM candidates c LEFT JOIN publications p ON p.candidate_id = c.candidate_id "
                    "WHERE c.candidate_id=?",
                    (cid,),
                ).fetchone()
                if row is None:
                    self._ignore_feedback(name, digest, "unknown_candidate", candidate_id=cid)
                    continue
                if row["eval_tier"] != "pending":
                    continue  # Not published, or already settled by an earlier report.
                if row["ast_hash"] is None:
                    self._ignore_feedback(name, digest, "no_publication_record", candidate_id=cid)
                    continue
                # An `invalid_manifest` verdict means the evaluator refused the manifest itself,
                # possibly because its protocol differs from the evaluator's. That verdict
                # carries the evaluator's protocol and no AST hash, and it only ever closes a
                # candidate, so it is accepted without the protocol match.
                refused = report.tier == INVALID_MANIFEST_TIER
                hash_ok = report.ast_hash == row["ast_hash"] or (
                    refused and report.ast_hash is None
                )
                protocol_ok = refused or (
                    report.protocol_id == row["protocol_id"]
                    and report.protocol_version == row["protocol_version"]
                )
                if not hash_ok or not protocol_ok:
                    self._ignore_feedback(name, digest, "binding_mismatch", candidate_id=cid)
                    continue
                db.execute(
                    "UPDATE candidates SET eval_tier=?, eval_reason_codes_json=?, "
                    "eval_flags_json=? WHERE candidate_id=? AND eval_tier='pending'",
                    (
                        report.tier,
                        json.dumps(report.reason_codes),
                        json.dumps(report.diagnostic_flags),
                        cid,
                    ),
                )
                updated.append(document)
        return updated

    def frontier_summary(self) -> dict[str, Any]:
        """Compact ShareInfo view for the Orchestrator, Workers, and Critic."""
        self.sync_released_feedback()
        with self._db() as db:
            records = db.execute("SELECT * FROM candidates ORDER BY seq").fetchall()
            rows = [self._unpack_candidate(dict(r)) for r in records]
            lessons = [
                dict(r)
                for r in db.execute(
                    "SELECT generation, parent_id, attempted_expression, failure_mode, lesson "
                    "FROM dead_ends ORDER BY id DESC LIMIT 10"
                )
            ]

        # Fixed first-member anchors keep niche identities stable as better elites arrive.
        policy = load_screening_config()["frontier"]
        anchors: dict[str, tuple[Fingerprint, int]] = {}
        membership: dict[str, str] = {}
        occupancy: dict[str, int] = {}
        niches: dict[str, dict[str, Any]] = {}
        for c, record in zip(rows, records, strict=True):
            fp = deserialize_fingerprint(json.loads(record["fingerprint_json"]))
            best = float(policy["signed_rank_similarity_min"])
            nk = ""
            for key, (anchor, sign) in anchors.items():
                sim = _signed_similarity(
                    fp,
                    anchor,
                    c["expected_sign"] * sign,
                    policy["min_common_instruments"],
                    policy["min_common_date_share"],
                )
                if sim is not None and sim >= best and (not nk or sim > best):
                    nk, best = key, sim
            if not nk:
                nk = f"behavior:{c['candidate_id']}"
                anchors[nk] = (fp, c["expected_sign"])
            membership[c["candidate_id"]] = nk
            occupancy[nk] = occupancy.get(nk, 0) + 1
            if nk not in niches or c["w0_fitness"] > niches[nk]["w0_fitness"]:
                niches[nk] = {
                    "candidate_id": c["candidate_id"],
                    "generation": c["generation"],
                    "variation_op": c["variation_op"],
                    "parent_ids": c["parent_ids"],
                    "canonical_expression": c["canonical_expression"],
                    "expected_sign": c["expected_sign"],
                    "horizon_days": c["horizon_days"],
                    "w0_fitness": c["w0_fitness"],
                    "signed_rankic": c["w0_diagnostics"]["signal"]["signed_rankic_mean"],
                    "turnover": c["w0_diagnostics"]["execution_banded"]["turnover"],
                    "net_sharpe_band": c["w0_diagnostics"]["execution_banded"]["net_sharpe_band"],
                    "w0_flags": c["w0_diagnostics"]["diagnostic_flags"],
                    "critic_status": c["critic_status"],
                    "critic_note": (c["critic_review"] or {}).get("critique_summary", "")[:280],
                    "eval_tier": c["eval_tier"],
                    "eval_flags": c["eval_flags"],
                }

        covered_families = {c["economic_family"] for c in rows}
        unexplored_families = [f for f in ALL_FAMILIES if f not in covered_families]

        # Give each behavior one opportunity before spending another slot on a relative.
        for key, elite in niches.items():
            elite["niche_size"] = occupancy[key]
        ranked_elites = sorted(
            niches.values(),
            key=lambda e: (-e["w0_fitness"], e["niche_size"], e["candidate_id"]),
        )
        mutation_targets = [
            {**c, "niche_key": membership[c["candidate_id"]]}
            for c in ranked_elites[: policy["mutation_target_limit"]]
        ]

        pending_critic = [
            {
                "candidate_id": c["candidate_id"],
                "generation": c["generation"],
                "canonical_expression": c["canonical_expression"],
                "explanation": c["explanation"],
                "expected_sign": c["expected_sign"],
                "horizon_days": c["horizon_days"],
                "economic_family": c["economic_family"],
                "variation_op": c["variation_op"],
                "parent_ids": c["parent_ids"],
                "hypothesis": c["hypothesis"],
                "mechanism": c["mechanism"],
                "falsification": c["falsification"],
                "change_summary": c["change_summary"],
                "complexity": c["complexity"],
                "w0_diagnostics": c["w0_diagnostics"],
                "w0_fitness": c["w0_fitness"],
            }
            for c in rows
            if c["critic_status"] == "pending"
            and c["w0_diagnostics"].get("precritic_screen", {}).get("passed") is True
        ]

        approved_unpublished = [
            c["candidate_id"]
            for c in rows
            if c["critic_status"] == "approved"
            and c["eval_tier"] == "not_published"
            and c["w0_diagnostics"].get("precritic_screen", {}).get("passed") is True
        ]

        return {
            "current_generation": self.current_generation(),
            "total_candidates": len(rows),
            "tier_counts": {
                tier: sum(c["eval_tier"] == tier for c in rows)
                for tier in (
                    "w2_pass",
                    "w1_pass",
                    "rejected",
                    INVALID_MANIFEST_TIER,
                    "pending",
                    "not_published",
                )
            },
            "niche_elites": niches,
            "candidate_niches": membership,
            "unexplored_families": unexplored_families,
            "top_mutation_targets": mutation_targets,
            "pending_critic_candidates": pending_critic,
            "approved_unpublished_ids": approved_unpublished,
            "recent_dead_end_lessons": lessons,
        }
