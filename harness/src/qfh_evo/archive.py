"""SQLite-backed ShareInfo Evolutionary Archive (Stage A + Stage B Playbook Hook).

Stores the immutable factor lineage DAG, MAP-Elites behavioral niches, dead-end mutation
lessons, critic reviews, and released enum-only evaluator feedback so parallel workers
share structured knowledge across generations without prose/hash copying errors.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, ConfigDict, Field
from qfr_core.metrics.fingerprint import Fingerprint
from qfr_core.metrics.matrix import row_spearman

from qfh_evo.bounded_workbench import deserialize_fingerprint
from qfh_evo.protocol_card import load_screening_config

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
    candidate_id: str = Field(pattern=r"^cand_[0-9]{4}$")
    verdict: Literal["approve", "reject"]
    economic_plausibility: Literal["strong", "acceptable", "weak"]
    parsimony_assessment: Literal["parsimonious", "acceptable", "bloated_overfit"]
    critique_summary: str = Field(min_length=10, max_length=1500)


class ShareInfoArchive:
    """Persistent multi-generation evolutionary factor archive."""

    def __init__(self, db_path: Path, outbox_dir: Path, feedback_dir: Path) -> None:
        self.db_path = db_path
        self.outbox_dir = outbox_dir
        self.feedback_dir = feedback_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.feedback_dir.mkdir(parents=True, exist_ok=True)
        self._init_db()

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

    def start_generation(self, plan_note: str) -> int:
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
                "UPDATE generations SET completed_at=?, status='completed' WHERE generation=?",
                (datetime.now(UTC).isoformat(), generation),
            )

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
    ) -> dict[str, Any]:
        """Validate lineage & dedup invariants, then insert an immutable candidate node."""
        if submission.parent_ids and not (submission.change_summary or "").strip():
            raise ValueError("change_summary is required when mutating or crossing parent_ids")
        if (
            submission.variation_op in ("llm_mutation", "repair", "simplify")
            and len(submission.parent_ids) != 1
        ):
            raise ValueError(f"{submission.variation_op} requires exactly 1 parent_id")
        if submission.variation_op == "crossover" and len(submission.parent_ids) != 2:
            raise ValueError("crossover requires 2 distinct parent_ids")
        if w0_result.get("orthogonality", {}).get("is_near_duplicate"):
            nearest = w0_result["orthogonality"].get("nearest_fingerprint_id")
            raise ValueError(
                f"Candidate is behaviorally near-duplicate (>=0.95) of {nearest}; mutate further."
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

    def record_critic_review(self, decision: CriticDecision) -> dict[str, Any]:
        status = "approved" if decision.verdict == "approve" else "rejected"
        with self._db() as db:
            row = db.execute(
                "SELECT critic_status FROM candidates WHERE candidate_id=?",
                (decision.candidate_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"unknown candidate_id {decision.candidate_id}")
            db.execute(
                "UPDATE candidates SET critic_status=?, critic_review_json=? WHERE candidate_id=?",
                (status, decision.model_dump_json(), decision.candidate_id),
            )
        return {"candidate_id": decision.candidate_id, "critic_status": status}

    def publish_approved(
        self, candidate_ids: list[str], snapshot_id: str, protocol_id: str
    ) -> list[dict[str, Any]]:
        """Write Critic-approved candidates to the append-only Evaluator Outbox."""
        published: list[dict[str, Any]] = []
        now = datetime.now(UTC).isoformat()
        with self._db() as db:
            for cid in candidate_ids:
                row = db.execute("SELECT * FROM candidates WHERE candidate_id=?", (cid,)).fetchone()
                if row is None:
                    raise ValueError(f"unknown candidate_id {cid}")
                if row["critic_status"] != "approved":
                    raise ValueError(
                        f"{cid} is not critic-approved (status={row['critic_status']})"
                    )
                if row["published_at"] is not None:
                    continue
                db.execute(
                    "UPDATE candidates SET published_at=?, eval_tier='pending' "
                    "WHERE candidate_id=?",
                    (now, cid),
                )
                entry = {
                    "schema": "qfh_evo.outbox_manifest.v1",
                    "candidate_id": cid,
                    "published_at": now,
                    "generation": row["generation"],
                    "protocol_id": protocol_id,
                    "research_snapshot_id": snapshot_id,
                    "canonical_expression": row["canonical_expression"],
                    "ast_hash": row["ast_hash"],
                    "expected_sign": row["expected_sign"],
                    "horizon_days": row["horizon_days"],
                    "economic_family": row["economic_family"],
                    "variation_op": row["variation_op"],
                    "parent_ids": json.loads(row["parent_ids_json"]),
                    "rationale": {
                        "hypothesis": row["hypothesis"],
                        "mechanism": row["mechanism"],
                        "falsification": row["falsification"],
                        "change_summary": row["change_summary"],
                    },
                    "w0_self_assessment": json.loads(row["w0_diagnostics_json"]),
                    "critic_review": json.loads(row["critic_review_json"]),
                }
                out_file = self.outbox_dir / f"{cid}.json"
                out_file.write_text(
                    json.dumps(entry, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                )
                published.append({"candidate_id": cid, "outbox_file": out_file.name})
        return published

    def sync_released_feedback(self) -> list[dict[str, Any]]:
        """Read GET-only enum feedback files released by the Independent Evaluator."""
        updated: list[dict[str, Any]] = []
        with self._db() as db:
            for path in sorted(self.feedback_dir.glob("cand_*.json")):
                report = json.loads(path.read_text(encoding="utf-8"))
                cid = report["candidate_id"]
                row = db.execute(
                    "SELECT eval_tier FROM candidates WHERE candidate_id=?", (cid,)
                ).fetchone()
                if row and row["eval_tier"] in ("not_published", "pending"):
                    db.execute(
                        "UPDATE candidates SET eval_tier=?, eval_reason_codes_json=?, "
                        "eval_flags_json=? WHERE candidate_id=?",
                        (
                            report["tier"],
                            json.dumps(report.get("reason_codes", [])),
                            json.dumps(report.get("diagnostic_flags", [])),
                            cid,
                        ),
                    )
                    updated.append(report)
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
                for tier in ("w2_pass", "w1_pass", "rejected", "pending", "not_published")
            },
            "niche_elites": niches,
            "candidate_niches": membership,
            "unexplored_families": unexplored_families,
            "top_mutation_targets": mutation_targets,
            "pending_critic_candidates": pending_critic,
            "approved_unpublished_ids": approved_unpublished,
            "recent_dead_end_lessons": lessons,
        }
