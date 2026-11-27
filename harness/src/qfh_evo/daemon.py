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

    def handle(self, op: str, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        member = self.session_of(session_id)
        role = member["role"]

        if op == "archive_status":
            frontier = self.archive.frontier_summary()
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
                    "fields": [
                        "$open",
                        "$high",
                        "$low",
                        "$close",
                        "$vwap",
                        "$volume",
                        "$amount",
                        "$ret",
                        "$adv20",
                    ],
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
                    "examples": [
                        "Rank(-Pct($close, 5))",
                        "Zscore(EMA($ret, 5) / Std($ret, 20))",
                        "Rank(-Corr($close, $volume, 10))",
                        "Neutralize(TsZ($vwap / $close - 1, 10))",
                    ],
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
            gen = self.archive.current_generation()
            slug = sub_role.replace("_", "-")
            child_id = f"qfh-evo-{slug}-{uuid.uuid4().hex[:10]}"
            actor = f"{slug}-g{gen}-{uuid.uuid4().hex[:4]}"
            self.register_session(child_id, sub_role, actor, generation=gen)
            frontier = self.archive.frontier_summary()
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
            parent_rec = self.archive.get_candidate(str(parent_id)) if parent_id else None
            if parent_id and parent_rec is None:
                raise ValueError(f"unknown parent_id {parent_id}")
            return self.workbench.evaluate_w0_bounded(
                worker_id=member["actor"],
                generation=member["generation"],
                expression=str(args["expression"]),
                expected_sign=int(args.get("expected_sign", 1)),  # type: ignore[arg-type]
                horizon_days=int(args.get("horizon_days", 5)),
                parent_record=parent_rec,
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
            created = self.archive.add_candidate(
                generation=member["generation"],
                worker_id=member["actor"],
                submission=sub,
                w0_result=evaluated,
                fingerprint=evaluated["_fingerprint"],
            )
            return {
                "status": "accepted",
                "candidate_id": created["candidate_id"],
                "canonical_expression": created["canonical_expression"],
                "w0_fitness": created["w0_fitness"],
                "niche_key": created["niche_key"],
                "diagnostic_flags": created["w0_diagnostics"]["diagnostic_flags"],
            }

        if op == "record_dead_end":
            item = DeadEndSubmission.model_validate(args)
            return self.archive.record_dead_end(member["generation"], member["actor"], item)

        if op == "submit_critic_review":
            if role not in ("critic", "orchestrator"):
                raise ValueError("only critic may submit candidate reviews")
            dec = CriticDecision.model_validate(args)
            return self.archive.record_critic_review(dec)

        if op == "publish_generation_survivors":
            if role != "orchestrator":
                raise ValueError("only orchestrator may publish survivors to the Evaluator Outbox")
            cids = [str(x) for x in args.get("candidate_ids", [])]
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
