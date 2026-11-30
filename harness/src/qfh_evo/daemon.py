"""Persistent Loopback HTTP Research Daemon for DSH Native Tools (<100ms latency).

Holds the W0 Research Snapshot and BoundedWorkbench warm in memory, coordinates the
ShareInfo Evolutionary Archive, enforces role-scoped tool access (orchestrator,
factor_worker, critic), and never holds evaluator credentials or full-zone paths.
"""

from __future__ import annotations

import json
import math
import secrets
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from pydantic import ValidationError

from qfh_evo.archive import (
    CandidateSubmission,
    CriticDecision,
    DeadEndSubmission,
    ShareInfoArchive,
)
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.protocol_card import allowed_factor_fields


def sanitize_lossless_json(value: Any) -> Any:
    """Normalize -0.0 and non-finite floats so DSH lossless JSON schemas never reject."""
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return 0.0 if value == 0.0 else value
    if isinstance(value, dict):
        return {str(k): sanitize_lossless_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_lossless_json(v) for v in value]
    return value


def _precritic_screen(workbench: BoundedWorkbench, evaluation: dict[str, Any]) -> dict[str, Any]:
    """Apply the locked W0 bars to host-cached, unrounded measurements."""
    values = evaluation.get("_screening", {})
    policy = workbench.screening["precritic"]
    gates = workbench.protocol["gates"]["w1_factor"]
    floors = {
        "signed_rankic_mean": gates["rankic_min"],
        "signed_rankic_ir": gates["ir_min"],
        "rankic_t_nw": max(gates["nw_t_min"], policy["nw_t_min"]),
        "coverage": workbench.protocol["screening"]["coverage_min"],
        "fold_positive_share": policy["fold_positive_share_min"],
        "horizon_top_net_excess_ir": max(
            gates.get("horizon_top_net_excess_ir_min", 0.0),
            policy["horizon_top_net_excess_ir_min"],
        ),
        "w0_fitness": policy["fitness_min"],
    }
    failed = []
    for name, floor in floors.items():
        value = values.get(name)
        if value is None or not math.isfinite(value) or value < floor:
            failed.append(name)
    turnover = values.get("turnover")
    if (
        turnover is None
        or not math.isfinite(turnover)
        or turnover > min(gates["turnover_max"], policy["turnover_max"])
    ):
        failed.append("turnover")
    return {"passed": not failed, "failed_bars": failed}


class ResearchDaemonState:
    """In-memory state backing the local research daemon."""

    def __init__(
        self,
        *,
        workbench: BoundedWorkbench,
        archive: ShareInfoArchive,
        protocol_id: str,
        dataset_label: str,
    ) -> None:
        self.workbench = workbench
        self.archive = archive
        self.protocol_id = protocol_id
        self.dataset_label = dataset_label
        self.token = "qfh-daemon-" + secrets.token_hex(16)
        self._lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}

    def register_session(
        self,
        session_id: str,
        role: str,
        actor: str,
        generation: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            gen = generation or self.archive.current_generation()
            info = {"session_id": session_id, "role": role, "actor": actor, "generation": gen}
            self.sessions[session_id] = info
            return info

    def session_of(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            if session_id not in self.sessions:
                # Root session registers lazily as orchestrator on first call.
                self.sessions[session_id] = {
                    "session_id": session_id,
                    "role": "orchestrator",
                    "actor": "orchestrator",
                    "generation": self.archive.current_generation(),
                }
            return dict(self.sessions[session_id])

    def _development_feedback(self, candidate: dict[str, Any]) -> None:
        if candidate.get("eval_tier") not in ("w1_pass", "w2_pass", "rejected"):
            return
        if candidate["eval_tier"] == "w2_pass":
            candidate["eval_tier"] = "w1_pass"
        # Older campaign reports combined development and confirmation flags.
        path = self.archive.feedback_dir / f"{candidate['candidate_id']}.json"
        report = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if not str(report.get("evaluator_code_version", "")).startswith("qfh-evo-evaluator/2/"):
            candidate["eval_flags"] = []
        candidate.pop("eval_reason_codes", None)

    def _model_frontier(self) -> dict[str, Any]:
        frontier = self.archive.frontier_summary()
        counts = frontier["tier_counts"]
        counts["w1_pass"] += counts.pop("w2_pass", 0)
        for candidate in (*frontier["niche_elites"].values(), *frontier["top_mutation_targets"]):
            self._development_feedback(candidate)
        return frontier

    def handle(self, op: str, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        member = self.session_of(session_id)
        role = member["role"]

        if op == "archive_status":
            frontier = self._model_frontier()
            return {
                "dataset": self.dataset_label,
                "protocol_id": self.protocol_id,
                "research_window": {
                    "name": "W0",
                    "start": self.workbench.wb.window.start.isoformat(),
                    "end": self.workbench.wb.window.end.isoformat(),
                    "instruments": len(self.workbench.wb.market.instruments),
                    "trading_days": len(self.workbench._w0_dates),
                },
                "member": member,
                "frontier": frontier,
                "dsl_quick_guide": {
                    "fields": [f"${f}" for f in allowed_factor_fields(self.workbench.protocol)],
                    "field_metadata": self.workbench.protocol["eligibility"].get(
                        "field_metadata", {}
                    ),
                    "allowed_windows": list(self.workbench.wb.limits.windows),
                    "ts_ops": [
                        "Ref",
                        "Delta",
                        "Pct",
                        "Mean",
                        "Sum",
                        "Std",
                        "EMA",
                        "WMA",
                        "TsRank",
                        "TsZ",
                        "Corr",
                        "Cov",
                        "Slope",
                        "Rsq",
                        "Resi",
                        "Skew",
                        "Kurt",
                    ],
                    "cs_ops": ["Rank", "Zscore", "Demean", "Scale", "Neutralize"],
                    "elem_ops": [
                        "Abs",
                        "Sign",
                        "Log",
                        "Sqrt",
                        "SignedPower",
                        "Clip",
                        "Max2",
                        "Min2",
                        "If",
                    ],
                    "examples": ["Abs($close - $close)", "Mean($close - $close, 5)"],
                },
            }

        if op == "start_generation":
            if role != "orchestrator":
                raise ValueError("only orchestrator can start a new generation")
            gen = self.archive.start_generation(str(args.get("plan_note") or "Generation started"))
            with self._lock:
                self.sessions[session_id]["generation"] = gen
            return {"generation": gen, "status": "started"}

        if op == "begin_subagent":
            if role != "orchestrator":
                raise ValueError("only orchestrator can spawn subagents")
            sub_role = str(args["role"])
            if sub_role not in ("factor_worker", "critic", "strategist"):
                raise ValueError(f"unsupported subagent role: {sub_role}")
            frontier = self._model_frontier()
            if sub_role == "critic" and not frontier["pending_critic_candidates"]:
                return {"ok": False, "reason": "No candidates passed the host W0 screen for review"}
            gen = self.archive.current_generation()
            slug = sub_role.replace("_", "-")
            child_id = f"qfh-evo-{slug}-{uuid.uuid4().hex[:10]}"
            actor = f"{slug}-g{gen}-{uuid.uuid4().hex[:4]}"
            self.register_session(child_id, sub_role, actor, generation=gen)
            return {
                "child_id": child_id,
                "actor": actor,
                "role": sub_role,
                "generation": gen,
                "frontier_snapshot": {
                    "niche_elites": frontier["niche_elites"],
                    "unexplored_families": frontier["unexplored_families"],
                    "top_mutation_targets": frontier["top_mutation_targets"],
                    "pending_critic_candidates": frontier["pending_critic_candidates"]
                    if sub_role == "critic"
                    else [],
                    "recent_dead_end_lessons": frontier["recent_dead_end_lessons"],
                },
            }

        if op == "inspect_candidate":
            cid = str(args["candidate_id"])
            cand = self.archive.get_candidate(cid)
            if cand is None:
                raise ValueError(f"unknown candidate_id {cid}")
            self._development_feedback(cand)
            cand["niche_key"] = self.archive.frontier_summary()["candidate_niches"][cid]
            return cand

        if op == "validate_dsl":
            res = self.workbench.validate_dsl(
                str(args["expression"]),
                expected_sign=int(args.get("expected_sign", 1)),  # type: ignore[arg-type]
                horizon_days=int(args.get("horizon_days", 5)),
                archive_fingerprints=self.archive.all_fingerprints(),
            )
            return {k: v for k, v in res.items() if not k.startswith("_")}

        if op == "evaluate_w0_bounded":
            if role not in ("factor_worker", "orchestrator"):
                raise ValueError("only factor_worker or orchestrator may run W0 evaluations")
            parent_id = args.get("parent_id")
            parent_ids = args.get("parent_ids", [parent_id] if parent_id else [])
            if (
                not isinstance(parent_ids, list)
                or len(parent_ids) > 2
                or not all(isinstance(p, str) for p in parent_ids)
                or len(set(parent_ids)) != len(parent_ids)
                or (parent_id and parent_ids != [parent_id])
            ):
                raise ValueError("Supply up to two distinct parent IDs")
            parents = [self.archive.get_candidate(p) for p in parent_ids]
            if any(p is None for p in parents):
                raise ValueError("unknown parent_id")
            return self.workbench.evaluate_w0_bounded(
                worker_id=member["actor"],
                generation=member["generation"],
                expression=str(args["expression"]),
                expected_sign=int(args.get("expected_sign", 1)),  # type: ignore[arg-type]
                horizon_days=int(args.get("horizon_days", 5)),
                parent_record=parents[0] if parents else None,
                parent_ids=tuple(parent_ids),
                archive_expressions=self.archive.all_expressions(),
                archive_fingerprints=self.archive.all_fingerprints(),
            )

        if op == "submit_candidate":
            if role not in ("factor_worker", "orchestrator"):
                raise ValueError("only factor_worker may submit candidates")
            sub = CandidateSubmission.model_validate(args)
            val = self.workbench.validate_dsl(
                sub.expression,
                expected_sign=sub.expected_sign,
                horizon_days=sub.horizon_days,
                archive_fingerprints=self.archive.all_fingerprints(),
            )
            if not val["valid"]:
                raise ValueError(
                    f"DSL validation failed ({val.get('reason_code')}): {val.get('error')}"
                )
            evaluated = self.workbench.has_worker_evaluated(
                member["actor"],
                val["ast_hash"],
                expected_sign=sub.expected_sign,
                horizon_days=sub.horizon_days,
            )
            if evaluated is None:
                raise ValueError(
                    "Call evaluate_w0_bounded on this exact (expression, expected_sign, "
                    "horizon_days) tuple before submit_candidate."
                )
            if evaluated.get("snapshot_id") != self.workbench.wb.snapshot.snapshot_id:
                raise ValueError("Evaluate this candidate on the current W0 snapshot")
            if sub.parent_ids != evaluated.get("parent_ids", []):
                raise ValueError("Evaluate the candidate with the same declared parents")
            screen = _precritic_screen(self.workbench, evaluated)
            created = self.archive.add_candidate(
                generation=member["generation"],
                worker_id=member["actor"],
                submission=sub,
                w0_result={**evaluated, "precritic_screen": screen},
                fingerprint=evaluated["_fingerprint"],
            )
            return {
                "status": "accepted",
                "candidate_id": created["candidate_id"],
                "canonical_expression": created["canonical_expression"],
                "w0_fitness": created["w0_fitness"],
                "niche_key": self.archive.frontier_summary()["candidate_niches"][
                    created["candidate_id"]
                ],
                "precritic_screen": screen,
                "diagnostic_flags": created["w0_diagnostics"]["diagnostic_flags"],
            }

        if op == "record_dead_end":
            item = DeadEndSubmission.model_validate(args)
            return self.archive.record_dead_end(member["generation"], member["actor"], item)

        if op == "submit_critic_review":
            if role not in ("critic", "orchestrator"):
                raise ValueError("only critic may submit candidate reviews")
            dec = CriticDecision.model_validate(args)
            self._require_screened(dec.candidate_id)
            return self.archive.record_critic_review(dec)

        if op == "publish_generation_survivors":
            if role != "orchestrator":
                raise ValueError("only orchestrator may publish survivors to the Evaluator Outbox")
            cids = [str(x) for x in args.get("candidate_ids", [])]
            for cid in cids:
                self._require_screened(cid)
            published = (
                self.archive.publish_approved(
                    cids,
                    snapshot_id=self.workbench.wb.snapshot.snapshot_id,
                    protocol_id=self.protocol_id,
                )
                if cids
                else []
            )
            if args.get("complete_generation", True):
                self.archive.complete_generation(member["generation"])
            return {
                "published": published,
                "generation_completed": bool(args.get("complete_generation", True)),
                "note": "Independent Evaluator polls Outbox and releases enum feedback.",
            }

        raise ValueError(f"unknown daemon operation: {op}")

    def _require_screened(self, cid: str) -> None:
        candidate = self.archive.get_candidate(cid)
        if candidate is None:
            raise ValueError(f"unknown candidate_id {cid}")
        if candidate["w0_diagnostics"].get("precritic_screen", {}).get("passed") is not True:
            raise ValueError(f"{cid} did not pass the host W0 screen")


class ResearchDaemonServer:
    """Threaded loopback HTTP JSON server wrapping ResearchDaemonState."""

    def __init__(self, state: ResearchDaemonState, port: int = 0) -> None:
        self.state = state

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                self.close_connection = True
                if self.path != "/rpc":
                    self.send_error(404)
                    return
                auth = self.headers.get("x-qfh-daemon-token", "")
                if not secrets.compare_digest(auth, state.token):
                    self.send_response(401)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 524288:
                    self.send_error(413)
                    return
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                    result = sanitize_lossless_json(
                        state.handle(
                            str(payload["op"]),
                            str(payload["session_id"]),
                            payload.get("args") or {},
                        )
                    )
                    body = json.dumps({"ok": True, "result": result}).encode("utf-8")
                    status = 200
                except ValidationError as exc:
                    body = json.dumps(
                        {"ok": False, "error": f"Schema validation error: {exc.errors()}"}
                    ).encode("utf-8")
                    status = 200
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    status = 200
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}/rpc"

    def __enter__(self) -> ResearchDaemonServer:
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
