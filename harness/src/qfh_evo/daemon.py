"""Persistent Loopback HTTP Research Daemon for DSH Native Tools (<100ms latency).

Holds the W0 Research Snapshot and BoundedWorkbench warm in memory, coordinates the
ShareInfo Evolutionary Archive, enforces role-scoped tool access (orchestrator,
factor_worker, critic), and never holds evaluator credentials or full-zone paths.

Access is fail-closed. A session id the daemon did not register gets no role and no
operation. The root orchestrator is registered explicitly (the SDK runner), or claims one of
a configured number of root slots (the interactive web UI). Every role has a fixed operation
list: the orchestrator plans, spawns and publishes, a factor worker evaluates and submits,
and a critic reviews. No session can both submit a candidate and review it.
"""

from __future__ import annotations

import json
import math
import secrets
import threading
import uuid
from functools import partial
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
from qfh_evo.eventlog import EventLog, get_event_log
from qfh_evo.ipc import decode_released_report, read_regular_file
from qfh_evo.protocol_card import allowed_factor_fields
from qfh_evo.systems import CampaignLimits, load_systems_config

ROLE_OPERATIONS: dict[str, frozenset[str]] = {
    "orchestrator": frozenset(
        {
            "archive_status",
            "start_generation",
            "begin_subagent",
            "inspect_candidate",
            "validate_dsl",
            "publish_generation_survivors",
        }
    ),
    "factor_worker": frozenset(
        {
            "archive_status",
            "inspect_candidate",
            "validate_dsl",
            "evaluate_w0_bounded",
            "submit_candidate",
            "record_dead_end",
        }
    ),
    "critic": frozenset(
        {"archive_status", "inspect_candidate", "validate_dsl", "submit_critic_review"}
    ),
    "strategist": frozenset({"archive_status", "inspect_candidate", "validate_dsl"}),
}
KNOWN_OPERATIONS: frozenset[str] = frozenset().union(*ROLE_OPERATIONS.values())
SUBAGENT_ROLES = ("factor_worker", "critic", "strategist")


class DaemonAccessError(ValueError):
    """An unknown session, or an operation outside the session's role."""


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
        limits: CampaignLimits | None = None,
        root_session_claims: int = 0,
        max_generation: int | None = None,
        log: EventLog | None = None,
    ) -> None:
        self.workbench = workbench
        self.archive = archive
        self.protocol_id = protocol_id
        self.dataset_label = dataset_label
        self.limits = limits or load_systems_config().campaign
        self.token = "qfh-daemon-" + secrets.token_hex(16)
        self._log = log or get_event_log("qfh-evo-daemon", "research")
        self._lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}
        # Unknown session ids are refused. The web UI cannot know the id DSH gives a new
        # root chat, so it may allow this many unknown ids to claim the orchestrator role.
        self._root_claims_left = max(0, int(root_session_claims))
        self.max_generation = (
            self.limits.max_generations if max_generation is None else int(max_generation)
        )

    def set_generation_ceiling(self, max_generation: int) -> None:
        """The highest generation `start_generation` may open (never above the campaign cap)."""
        with self._lock:
            self.max_generation = min(int(max_generation), self.limits.max_generations)

    def _remember(self, info: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.sessions[info["session_id"]] = dict(info)
        return dict(info)

    def register_root_session(
        self, session_id: str, *, generation: int | None = None
    ) -> dict[str, Any]:
        """Register the root orchestrator session before it makes its first call."""
        return self.register_session(session_id, "orchestrator", "orchestrator", generation)

    def register_session(
        self,
        session_id: str,
        role: str,
        actor: str,
        generation: int | None = None,
        *,
        parent_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a session with its role. The registration is recorded in the archive.

        Subagent registrations count toward the per-generation and campaign subagent caps.
        """
        if role not in ROLE_OPERATIONS:
            raise ValueError(f"unsupported session role: {role}")
        gen = int(generation or self.archive.current_generation())
        is_root = role == "orchestrator"
        self.archive.register_session(
            session_id=session_id,
            role=role,
            actor=actor,
            generation=gen,
            origin="root_registered" if is_root else "subagent",
            parent_session_id=parent_session_id,
            max_subagents_per_generation=None
            if is_root
            else self.limits.max_subagents_per_generation,
            max_subagents_total=None if is_root else self.limits.max_subagents_total,
        )
        info = {"session_id": session_id, "role": role, "actor": actor, "generation": gen}
        self._log.info(
            "daemon_session_registered",
            generation_id=gen,
            outcome="ok",
            session_id=session_id,
            role=role,
            actor=actor,
        )
        return self._remember(info)

    def session_of(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            known = self.sessions.get(session_id)
            if known is not None:
                return dict(known)
            if self._root_claims_left <= 0:
                self._log.warning(
                    "daemon_unknown_session_refused", outcome="failed", session_id=session_id[:200]
                )
                raise DaemonAccessError(
                    "unknown session id: this research daemon serves registered sessions only"
                )
            # DSH can dispatch parallel tools on a new chat's first turn. Publish
            # its durable identity and consume its claim as one visible transition.
            gen = self.archive.current_generation()
            self.archive.register_session(
                session_id=session_id,
                role="orchestrator",
                actor="orchestrator",
                generation=gen,
                origin="root_claimed",
            )
            self._root_claims_left -= 1
            remaining = self._root_claims_left
            member = {
                "session_id": session_id,
                "role": "orchestrator",
                "actor": "orchestrator",
                "generation": gen,
            }
            self.sessions[session_id] = member
        self._log.warning(
            "daemon_root_session_claimed",
            generation_id=gen,
            outcome="ok",
            session_id=session_id,
            claims_left=remaining,
        )
        return dict(member)

    def _development_feedback(self, candidate: dict[str, Any]) -> None:
        tier = candidate.get("eval_tier")
        if tier not in ("w1_pass", "w2_pass", "rejected"):
            return
        if tier == "w2_pass":
            candidate["eval_tier"] = "w1_pass"
        candidate.pop("eval_reason_codes", None)
        # Older archives can contain mixed-window flags. Bind the provenance check to the
        # settled candidate, even if its original feedback file has since been replaced.
        settled_flags = candidate.pop("eval_flags", [])
        candidate["eval_flags"] = []
        if not settled_flags:
            return
        cid = candidate["candidate_id"]
        try:
            raw = read_regular_file(
                self.archive.feedback_dir, f"{cid}.json", self.archive.max_feedback_bytes
            )
            report, _ = decode_released_report(raw)
        except (OSError, ValueError):
            return
        published = candidate if "ast_hash" in candidate else self.archive.get_candidate(cid)
        if (
            published
            and report.candidate_id == cid
            and report.ast_hash == published["ast_hash"]
            and report.protocol_id == self.protocol_id
            and report.protocol_version == str(self.workbench.protocol["version"])
            and report.tier == tier
            and report.diagnostic_flags == settled_flags
            and report.evaluator_code_version.startswith("qfh-evo-evaluator/2/")
        ):
            candidate["eval_flags"] = settled_flags

    def _model_frontier(self) -> dict[str, Any]:
        frontier = self.archive.frontier_summary()
        counts = frontier["tier_counts"]
        counts["w1_pass"] += counts.pop("w2_pass", 0)
        for candidate in (*frontier["niche_elites"].values(), *frontier["top_mutation_targets"]):
            self._development_feedback(candidate)
        return frontier

    def handle(self, op: str, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if op not in KNOWN_OPERATIONS:
            raise ValueError(f"unknown daemon operation: {op}")
        if not isinstance(args, dict):
            raise ValueError("operation arguments must be a JSON object")
        member = self.session_of(session_id)
        role = member["role"]
        if op not in ROLE_OPERATIONS.get(role, frozenset()):
            self._log.warning(
                "daemon_operation_denied",
                generation_id=member["generation"],
                outcome="failed",
                session_id=session_id,
                role=role,
                actor=member["actor"],
                operation=op,
            )
            raise DaemonAccessError(f"{role} sessions may not call {op}")

        if op == "archive_status":
            frontier = self._model_frontier()
            generation = self.archive.current_generation()
            return {
                "dataset": self.dataset_label,
                "protocol_id": self.protocol_id,
                **(
                    {"public_protocol": self.workbench.protocol}
                    if args.get("include_protocol") is True
                    else {}
                ),
                "research_window": {
                    "name": "W0",
                    "start": self.workbench.wb.window.start.isoformat(),
                    "end": self.workbench.wb.window.end.isoformat(),
                    "instruments": len(self.workbench.wb.market.instruments),
                    "trading_days": len(self.workbench._w0_dates),
                },
                "member": member,
                "campaign_limits": {
                    "max_generation": self.max_generation,
                    "max_subagents_per_generation": self.limits.max_subagents_per_generation,
                    "max_subagents_total": self.limits.max_subagents_total,
                    "max_published_per_generation": self.limits.max_published_per_generation,
                    "max_published_total": self.limits.max_published_total,
                    **self.archive.session_counts(generation),
                    **self.archive.publication_counts(generation),
                },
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
            gen = self.archive.start_generation(
                str(args.get("plan_note") or "Generation started"),
                max_generation=self.max_generation,
            )
            with self._lock:
                self.sessions[session_id]["generation"] = gen
            return {"generation": gen, "status": "started"}

        if op == "begin_subagent":
            sub_role = str(args["role"])
            if sub_role not in SUBAGENT_ROLES:
                raise ValueError(f"unsupported subagent role: {sub_role}")
            frontier = self._model_frontier()
            if sub_role == "critic" and not frontier["pending_critic_candidates"]:
                return {"ok": False, "reason": "No candidates passed the host W0 screen for review"}
            gen = self.archive.current_generation()
            slug = sub_role.replace("_", "-")
            child_id = f"qfh-evo-{slug}-{uuid.uuid4().hex[:10]}"
            actor = f"{slug}-g{gen}-{uuid.uuid4().hex[:4]}"
            # The subagent caps are checked and the slot is taken in one archive transaction.
            self.register_session(
                child_id, sub_role, actor, generation=gen, parent_session_id=session_id
            )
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
            # Reconcile feedback before reading the candidate's released tier.
            niches = self.archive.frontier_summary()["candidate_niches"]
            cand = self.archive.get_candidate(cid)
            if cand is None or cid not in niches:
                raise ValueError(f"unknown candidate_id {cid}")
            self._development_feedback(cand)
            cand["niche_key"] = niches[cid]
            return cand

        if op == "validate_dsl":
            refused = self.workbench.claim_validate_call(member["actor"], member["generation"])
            quota = self.workbench.validate_quota_status(member["actor"], member["generation"])
            if refused is not None:
                return {**refused, "validate_quota": quota}
            res = self.workbench.validate_dsl(
                str(args["expression"]),
                expected_sign=int(args.get("expected_sign", 1)),  # type: ignore[arg-type]
                horizon_days=int(args.get("horizon_days", 5)),
                archive_fingerprints=self.archive.all_fingerprints(),
            )
            return {
                **{k: v for k, v in res.items() if not k.startswith("_")},
                "validate_quota": quota,
            }

        if op == "evaluate_w0_bounded":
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
                precritic_screen=partial(_precritic_screen, self.workbench),
            )

        if op == "submit_candidate":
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
                near_duplicate_min=float(
                    self.workbench.protocol["dedup"]["behavioral_similarity_min"]
                ),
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
            dec = CriticDecision.model_validate(args)
            self._require_screened(dec.candidate_id)
            return self.archive.record_critic_review(
                dec,
                reviewer_session_id=session_id,
                reviewer_actor=member["actor"],
                reviewer_role=role,
            )

        if op == "publish_generation_survivors":
            raw_ids = args.get("candidate_ids", [])
            if not isinstance(raw_ids, list):
                raise ValueError("candidate_ids must be a list of candidate ids")
            cids = [str(x) for x in raw_ids]
            for cid in cids:
                self._require_screened(cid)
            published = (
                self.archive.publish_approved(
                    cids,
                    snapshot_id=self.workbench.wb.snapshot.snapshot_id,
                    protocol_id=self.protocol_id,
                    protocol_version=str(self.workbench.protocol["version"]),
                    publisher_session_id=session_id,
                    publisher_actor=member["actor"],
                    publish_generation=member["generation"],
                    max_per_generation=self.limits.max_published_per_generation,
                    max_total=self.limits.max_published_total,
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

        raise ValueError(f"unknown daemon operation: {op}")  # pragma: no cover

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
        max_request_bytes = load_systems_config().daemon.max_request_bytes

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def _reject_post(self, status: int, length: int | None) -> None:
                if status == 401:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    self.send_error(status)
                # Closing a socket with unread POST bytes can reset the response on macOS.
                # Send it first so a client can see the rejection even if it stops uploading.
                if length is not None and 0 < length <= max_request_bytes:
                    self.connection.settimeout(1.0)
                    try:
                        self.rfile.read(length)
                    except (ConnectionError, TimeoutError):
                        pass

            def do_POST(self) -> None:
                self.close_connection = True
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = None
                if self.path != "/rpc":
                    self._reject_post(404, length)
                    return
                auth = self.headers.get("x-qfh-daemon-token", "")
                if not secrets.compare_digest(auth, state.token):
                    self._reject_post(401, length)
                    return
                if length is None:
                    self._reject_post(400, length)
                    return
                if not 0 < length <= max_request_bytes:
                    self.send_error(413)
                    return
                raw = self.rfile.read(length)
                op = session_id = None
                try:
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        raise ValueError("request body must be a JSON object")
                    op, session_id = str(payload["op"]), str(payload["session_id"])
                    result = sanitize_lossless_json(
                        state.handle(op, session_id, payload.get("args") or {})
                    )
                    body = json.dumps({"ok": True, "result": result}).encode("utf-8")
                    status = 200
                except ValidationError as exc:
                    body = json.dumps(
                        {"ok": False, "error": f"Schema validation error: {exc.errors()}"}
                    ).encode("utf-8")
                    status = 200
                except (ValueError, KeyError) as exc:
                    # Refusals the agent can act on: a role denial, a cap, a bad argument.
                    body = json.dumps({"ok": False, "error": str(exc)}).encode("utf-8")
                    status = 200
                except Exception as exc:
                    state._log.error(
                        "daemon_operation_failed",
                        outcome="failed",
                        exc_info=True,
                        operation=op,
                        session_id=session_id,
                    )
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
