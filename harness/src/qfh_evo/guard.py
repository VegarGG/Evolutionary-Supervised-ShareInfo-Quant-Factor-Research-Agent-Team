"""Multi-Route Heterogeneous Spend Guard & Loopback Relay (Stage A).

Preserves 100% of historical rows and reservations in .qfh-private/campaign/spend.sqlite3
and admits every Stage A wire request atomically against it:

1. Owner authority. A request is admitted only for a provider that the ledger's newest
   provider-admission record, or a newer append-only Stage A authority record, allows. An
   unresolved unknown charge or a reservation overrun blocks further Stage A dispatch until
   the owner acknowledges that exact call in a Stage A authority record.
2. Sublimit ceiling. The Stage A sublimit is the smallest of the configured value
   (configs/evo/roles.yaml), the recorded authority and the caller's request. A caller can
   tighten it and can never raise it. The immutable CNY 200 cumulative ceiling still applies.
3. Worst-case reservation from the wire body size and the capped max_tokens, a clean
   zero-charge abort for connections that never reached the provider, a distinct
   `rejected_upstream` state for dispatched requests the provider refused, and `unknown`
   with the reservation retained for everything else.
4. One relay implementation behind two transports: the loopback HTTP server that DSH uses
   and an in-process entry point for socket-free tests.

Live modes open the existing canonical ledger and never create one.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import psutil
import yaml

from qfh.budget import BudgetPolicy, BudgetRefused, Ledger, StageAAuthority, Usage
from qfh_evo.eventlog import get_event_log
from qfh_evo.systems import GuardSettings, load_systems_config

_OPENAI_ROUTES = ("/v1/chat/completions", "/chat/completions")
_ANTHROPIC_ROUTES = ("/anthropic/v1/messages", "/anthropic/messages", "/v1/messages")
_OVERRUN_MARK = '"reservation_exceeded": true'
_CANONICAL_LEDGER = Path("campaign") / "spend.sqlite3"
_SESSION_UNSAFE = re.compile(r"[^A-Za-z0-9._:-]")
_PROCESS_STARTED = round(psutil.Process(os.getpid()).create_time(), 3)


def _log():
    return get_event_log("qfh-evo-guard", "control")


def load_evo_roles_config(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or "models" not in raw or "profiles" not in raw:
        raise ValueError(f"invalid roles config: {path}")
    for p_name, prof in raw["profiles"].items():
        roles = prof["roles"]
        if roles["critic"].get("must_differ_from_worker"):
            if roles["critic"]["model"] == roles["factor_worker"]["model"]:
                raise ValueError(f"profile {p_name}: critic model must differ from factor_worker")
    return raw


class ConcurrencyLimit(BudgetRefused):
    """Every Stage A concurrency slot is taken; the relay may wait for one."""


def _detail(raw: str | None) -> dict[str, Any]:
    if raw and raw.startswith("{"):
        try:
            loaded = json.loads(raw)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _holder_alive(detail: dict[str, Any]) -> bool | None:
    """Whether the guard process that wrote a pending row still runs (None when unrecorded)."""
    pid, started = detail.get("guard_pid"), detail.get("guard_started")
    if not isinstance(pid, int) or isinstance(pid, bool) or not isinstance(started, (int, float)):
        return None
    try:
        return abs(psutil.Process(pid).create_time() - float(started)) < 1.0
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:
        return True


class StageASpendLedger:
    """Atomic multi-model spend adapter over the existing SQLite campaign ledger."""

    def __init__(
        self,
        base_ledger: Ledger,
        roles_config: dict[str, Any],
        campaign_id: str,
        *,
        sublimit_micro_cny: int | None = None,
        settings: GuardSettings | None = None,
        require_recorded_authority: bool = False,
    ) -> None:
        if sublimit_micro_cny is not None and sublimit_micro_cny <= 0:
            raise ValueError("a requested Stage A sublimit must be positive")
        self.base = base_ledger
        self.models = roles_config["models"]
        self.campaign_id = campaign_id
        budget_cfg = roles_config["stage_a_budget"]
        self.configured_sublimit_micro_cny = int(
            round(float(budget_cfg["stage_a_sublimit_cny"]) * 1_000_000)
        )
        self.requested_sublimit_micro_cny = sublimit_micro_cny
        self.max_concurrency = int(budget_cfg.get("max_concurrency", 3))
        self.settings = settings or load_systems_config().guard
        # Live modes require an explicit owner record in the ledger. A synthetic offline
        # ledger with no control record at all is unrestricted.
        self.require_recorded_authority = require_recorded_authority

    def _effective_sublimit(self, authority: dict[str, Any] | None) -> int:
        """The caller can only tighten: min(configured, recorded authority, requested)."""
        bounds = [self.configured_sublimit_micro_cny]
        if authority is not None:
            bounds.append(int(authority["sublimit_micro_cny"]))
        if self.requested_sublimit_micro_cny is not None:
            bounds.append(self.requested_sublimit_micro_cny)
        return min(bounds)

    @property
    def sublimit_micro_cny(self) -> int:
        with self.base.transaction() as db:
            return self._effective_sublimit(Ledger.stage_a_authority(db))

    @staticmethod
    def _blocking_calls(db, authority: dict[str, Any] | None) -> list[str]:
        """Stage A calls with an unknown charge or a reservation overrun not yet acknowledged."""
        acknowledged = set((authority or {}).get("acknowledged_call_ids") or [])
        rows = db.execute(
            "SELECT id FROM calls WHERE step LIKE 'evo:%' "
            "AND (state='unknown' OR instr(COALESCE(detail,''), ?) > 0) ORDER BY started, id",
            (_OVERRUN_MARK,),
        ).fetchall()
        return [row[0] for row in rows if row[0] not in acknowledged]

    def _recorded_authority(self, db) -> dict | None:
        """The newest Stage A authority record. Live modes refuse to go on without one."""
        authority = Ledger.stage_a_authority(db)
        if authority is None and self.require_recorded_authority:
            raise BudgetRefused(
                "no Stage A authority is recorded in the campaign ledger; the owner records one "
                "with `python -m qfh_evo.guard authorize-stage-a`"
            )
        return authority

    def _admit_provider(self, db, provider: str) -> tuple[dict | None, dict | None]:
        """The owner's controls for one provider, read inside the caller's transaction.

        A Stage A authority record names the providers Stage A may use, and live modes need
        one: a provider-admission record alone never funds Stage A, because it carries no
        Stage A sublimit. A provider-admission record written after the authority (a pause or
        a switch) can only tighten, so the provider must then be allowed by both records. One
        written before it is superseded, because the owner recorded the authority with that
        restriction in force. The offline mode does not require an authority. Without one,
        the newest provider-admission record governs alone, and a ledger without any control
        record is unrestricted.
        """
        admission = Ledger.provider_admission(db)
        authority = self._recorded_authority(db)
        controls: list[tuple[list[str], str]] = []
        if authority is not None:
            controls.append((authority["providers"], f"Stage A authority {authority['revision']}"))
        if admission is not None and (
            authority is None or admission["revision"] > authority["revision"]
        ):
            controls.append((admission["providers"], f"provider admission {admission['revision']}"))
        for allowed, source in controls:
            if provider not in allowed:
                raise BudgetRefused(
                    f"provider disabled by the owner's campaign instruction ({provider}; {source})"
                )
        return admission, authority

    def check_admission(self, models: Iterable[str]) -> None:
        """Raise BudgetRefused now if a request for one of these models could not be admitted.

        The same owner controls as `reserve_request`, read in one transaction and without
        reserving anything, so a launch that the ledger would refuse stops before any process
        starts. Limits that depend on the request itself (sublimit, total, concurrency) are
        still decided per request.
        """
        with self.base.transaction() as db:
            authority = self._recorded_authority(db)
            for model in sorted(set(models)):
                if model not in self.models:
                    raise BudgetRefused(f"unauthorized model: {model}")
                _, authority = self._admit_provider(db, str(self.models[model]["provider"]))
            blocking = self._blocking_calls(db, authority)
            if blocking:
                raise BudgetRefused(self._blocking_refusal(blocking))

    @staticmethod
    def _blocking_refusal(blocking: list[str]) -> str:
        return (
            "Stage A has an unresolved unknown charge or reservation overrun "
            f"({', '.join(blocking[:4])}); the owner must acknowledge it in a "
            "Stage A authority record before dispatch continues"
        )

    def reservation_for(
        self, model: str, raw_bytes_len: int, requested_max_tokens: int
    ) -> tuple[int, int, int]:
        """(input token bound, output token bound, reservation in micro-CNY)."""
        spec = self.models[model]
        bound = self.settings.reservation
        est_input_tokens = min(
            int(spec["context_window"]),
            max(
                bound.input_floor_tokens,
                math.ceil(raw_bytes_len * bound.input_tokens_per_byte)
                + bound.input_overhead_tokens,
            ),
        )
        max_out = min(
            int(spec["max_output_tokens"]), max(bound.output_floor_tokens, requested_max_tokens)
        )
        reservation = est_input_tokens * int(spec["input_micro_cny_per_token"]) + max_out * int(
            spec["output_micro_cny_per_token"]
        )
        return est_input_tokens, max_out, reservation

    def stage_a_spend_summary(self) -> dict[str, Any]:
        snap = self.base.snapshot()
        own_calls = [
            c for c in snap["calls"] if str(c["step"]).startswith(f"evo:{self.campaign_id}:")
        ]
        all_evo_calls = [c for c in snap["calls"] if str(c["step"]).startswith("evo:")]
        stage_a_used = sum(
            (c["charged"] if c["charged"] is not None else c["reserved"]) for c in all_evo_calls
        )
        campaign_settled = sum(c["charged"] or 0 for c in own_calls)
        in_tok = sum(
            (c["usage"] or {}).get("input_uncached", 0)
            + (c["usage"] or {}).get("input_cached", 0)
            + (c["usage"] or {}).get("input_cache_write", 0)
            for c in own_calls
            if c["usage"]
        )
        cached_tok = sum((c["usage"] or {}).get("input_cached", 0) for c in own_calls if c["usage"])
        out_tok = sum((c["usage"] or {}).get("output", 0) for c in own_calls if c["usage"])
        by_model: dict[str, dict[str, int | float]] = {}
        by_state: dict[str, int] = {}
        for c in own_calls:
            det = _detail(c.get("detail"))
            m = det.get("model", "unknown")
            entry = by_model.setdefault(m, {"calls": 0, "tokens": 0, "micro_cny": 0})
            entry["calls"] += 1
            if c["usage"]:
                entry["tokens"] += (
                    c["usage"].get("input_uncached", 0)
                    + c["usage"].get("input_cached", 0)
                    + c["usage"].get("input_cache_write", 0)
                    + c["usage"].get("output", 0)
                )
            entry["micro_cny"] += c["charged"] or 0
            by_state[c["state"]] = by_state.get(c["state"], 0) + 1

        authority = snap.get("stage_a_authority")
        admission = snap.get("provider_admission")
        acknowledged = set((authority or {}).get("acknowledged_call_ids") or [])
        blocking = [
            c["id"]
            for c in all_evo_calls
            if (c["state"] == "unknown" or _OVERRUN_MARK in (c.get("detail") or ""))
            and c["id"] not in acknowledged
        ]
        sublimit = self._effective_sublimit(authority)
        return {
            "campaign_id": self.campaign_id,
            "campaign_calls": len(own_calls),
            "campaign_call_states": by_state,
            "campaign_settled_cny": round(campaign_settled / 1_000_000, 6),
            "campaign_input_tokens": in_tok,
            "campaign_cached_tokens": cached_tok,
            "campaign_cache_hit_rate": round(cached_tok / in_tok, 4) if in_tok > 0 else 0.0,
            "campaign_output_tokens": out_tok,
            "by_model": by_model,
            "stage_a_used_or_reserved_cny": round(stage_a_used / 1_000_000, 6),
            "stage_a_sublimit_cny": round(sublimit / 1_000_000, 6),
            "stage_a_sublimit_configured_cny": round(
                self.configured_sublimit_micro_cny / 1_000_000, 6
            ),
            "stage_a_sublimit_recorded_cny": round(
                int(authority["sublimit_micro_cny"]) / 1_000_000, 6
            )
            if authority
            else None,
            "stage_a_sublimit_requested_cny": round(
                self.requested_sublimit_micro_cny / 1_000_000, 6
            )
            if self.requested_sublimit_micro_cny is not None
            else None,
            "stage_a_remaining_cny": round(max(0, sublimit - stage_a_used) / 1_000_000, 6),
            "stage_a_authority_revision": authority["revision"] if authority else None,
            "provider_admission_revision": admission["revision"] if admission else None,
            "stage_a_blocking_call_ids": blocking,
            "ledger_unreserved_cny": round(snap["remaining_unreserved_micro_cny"] / 1_000_000, 6),
        }

    def reserve_request(
        self,
        request_id: str,
        step: str,
        model: str,
        raw_bytes_len: int,
        requested_max_tokens: int,
    ) -> int:
        if model not in self.models:
            raise BudgetRefused(f"unauthorized model: {model}")
        spec = self.models[model]
        est_input_tokens, max_out, reservation = self.reservation_for(
            model, raw_bytes_len, requested_max_tokens
        )

        with self.base.transaction() as db:
            if db.execute("SELECT 1 FROM calls WHERE id=?", (request_id,)).fetchone():
                raise BudgetRefused("duplicate request_id")
            admission, authority = self._admit_provider(db, str(spec["provider"]))
            blocking = self._blocking_calls(db, authority)
            if blocking:
                raise BudgetRefused(self._blocking_refusal(blocking))
            pending = db.execute(
                "SELECT COALESCE(SUM(state='pending'), 0) FROM calls WHERE step LIKE 'evo:%'"
            ).fetchone()[0]
            if pending >= self.max_concurrency:
                raise ConcurrencyLimit(
                    f"Stage A concurrency limit ({self.max_concurrency}) reached"
                )

            sublimit = self._effective_sublimit(authority)
            stage_a_used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(charged, reserved)), 0) FROM calls "
                "WHERE step LIKE 'evo:%'"
            ).fetchone()[0]
            if stage_a_used + reservation > sublimit:
                raise BudgetRefused(
                    f"Stage A {sublimit / 1_000_000:g} CNY sublimit exhausted or reserved"
                )

            if self.base._effective_total(db) + reservation > self.base.policy.total_micro_cny:
                raise BudgetRefused("Original 200 CNY cumulative campaign budget exhausted")

            detail = json.dumps(
                {
                    "funding": "stage_a_evo",
                    "campaign_id": self.campaign_id,
                    "model": model,
                    "provider": spec["provider"],
                    "raw_bytes": raw_bytes_len,
                    "est_input_tokens": est_input_tokens,
                    "requested_max_tokens": max_out,
                    "in_micro_cny_per_token": int(spec["input_micro_cny_per_token"]),
                    "out_micro_cny_per_token": int(spec["output_micro_cny_per_token"]),
                    "sublimit_micro_cny": sublimit,
                    "provider_admission_revision": admission["revision"] if admission else None,
                    "stage_a_authority_revision": authority["revision"] if authority else None,
                    "guard_pid": os.getpid(),
                    "guard_started": _PROCESS_STARTED,
                },
                sort_keys=True,
            )
            db.execute(
                "INSERT INTO calls "
                "(id, step, started, state, reserved, detail) VALUES (?,?,?,?,?,?)",
                (request_id, step, datetime.now(UTC).isoformat(), "pending", reservation, detail),
            )
        return reservation

    def _close_pending(
        self, request_id: str, state: str, key: str, reason: str, *, charged: int | None
    ) -> bool:
        with self.base.transaction() as db:
            row = db.execute(
                "SELECT detail FROM calls WHERE id=? AND state='pending'", (request_id,)
            ).fetchone()
            if not row:
                return False
            det = _detail(row[0])
            det[key] = reason
            db.execute(
                "UPDATE calls SET state=?, charged=?, detail=?, finished=? "
                "WHERE id=? AND state='pending'",
                (
                    state,
                    charged,
                    json.dumps(det, sort_keys=True),
                    datetime.now(UTC).isoformat(),
                    request_id,
                ),
            )
        return True

    def abort_pre_http(self, request_id: str, reason: str) -> None:
        """Release the reservation when no request byte reached the provider."""
        self._close_pending(request_id, "aborted_pre_http", "abort_reason", reason, charged=0)

    def reject_upstream(self, request_id: str, reason: str) -> None:
        """A dispatched request that the provider refused with a 4xx answer: no charge."""
        self._close_pending(
            request_id, "rejected_upstream", "upstream_rejection", reason, charged=0
        )

    def mark_unknown_stream(self, request_id: str, reason: str) -> None:
        """Outcome unknown after dispatch: keep the whole reservation counted."""
        self._close_pending(request_id, "unknown", "stream_error", reason, charged=None)

    def sweep_stale_pending(self, now: datetime | None = None) -> list[str]:
        """Turn abandoned `pending` Stage A rows into `unknown`, keeping their reservation.

        A row is abandoned when the guard process that wrote it is gone, or when it is older
        than `stale_pending_seconds`. Rows of a guard that still runs are left alone.
        """
        now = now or datetime.now(UTC)
        swept: list[str] = []
        with self.base.transaction() as db:
            rows = db.execute(
                "SELECT id, started, detail FROM calls "
                "WHERE step LIKE 'evo:%' AND state='pending' ORDER BY started, id"
            ).fetchall()
            for call_id, started, raw in rows:
                det = _detail(raw)
                try:
                    age = (now - datetime.fromisoformat(started)).total_seconds()
                except ValueError:
                    age = math.inf
                alive = _holder_alive(det)
                if alive is False:
                    reason = "guard_process_gone"
                elif age > self.settings.stale_pending_seconds:
                    reason = "older_than_stale_limit"
                else:
                    continue
                det["stream_error"] = "stale_pending_swept"
                det["swept_reason"] = reason
                det["swept_at"] = now.isoformat()
                db.execute(
                    "UPDATE calls SET state='unknown', detail=?, finished=? "
                    "WHERE id=? AND state='pending'",
                    (json.dumps(det, sort_keys=True), now.isoformat(), call_id),
                )
                swept.append(call_id)
        for call_id in swept:
            _log().warning(
                "stage_a_stale_pending_swept",
                request_id=call_id,
                run_id=self.campaign_id,
                outcome="failed",
                payload={"new_state": "unknown", "reservation": "retained"},
            )
        return swept

    def settle_request(self, request_id: str, model: str, usage: Usage) -> int:
        spec = self.models[model]
        in_rate = int(spec["input_micro_cny_per_token"])
        out_rate = int(spec["output_micro_cny_per_token"])
        charge = usage.input_total * in_rate + usage.output * out_rate
        body = usage.model_dump_json()
        exceeded_by: int | None = None
        with self.base.transaction() as db:
            row = db.execute(
                "SELECT state, reserved, detail FROM calls WHERE id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise ValueError("cannot settle unknown request_id")
            if row[0] == "settled":
                return charge
            if row[0] not in ("pending", "unknown"):
                raise ValueError(f"cannot settle a call in state {row[0]}")
            reserved_before = int(row[1])
            det = _detail(row[2])
            if charge > reserved_before:
                # The reservation bound was wrong. Record it and latch Stage A closed until
                # the owner acknowledges this call (see _blocking_calls).
                exceeded_by = charge - reserved_before
                det["reservation_exceeded"] = True
                det["reserved_before_overrun_micro_cny"] = reserved_before
            db.execute(
                "UPDATE calls SET state='settled', reserved=?, charged=?, usage=?, detail=?, "
                "finished=? WHERE id=?",
                (
                    max(reserved_before, charge),
                    charge,
                    body,
                    json.dumps(det, sort_keys=True),
                    datetime.now(UTC).isoformat(),
                    request_id,
                ),
            )
        if exceeded_by is not None:
            _log().error(
                "stage_a_reservation_exceeded",
                request_id=request_id,
                run_id=self.campaign_id,
                outcome="failed",
                payload={"model": model, "exceeded_by_micro_cny": exceeded_by, "latched": True},
            )
        return charge


def _count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"usage block has no valid {name}")
    return value


def parse_sse_chat_usage(events: list[dict[str, Any]], *, done_seen: bool = True) -> Usage:
    """Usage of a complete OpenAI chat-completions stream.

    The stream must carry no error event, a usage block and the terminal `[DONE]` line.
    """
    if any(isinstance(e, dict) and e.get("error") for e in events):
        raise ValueError("provider stream carried an error event")
    if not done_seen:
        raise ValueError("incomplete OpenAI SSE stream: no [DONE] terminator")
    usages = [
        e["usage"] for e in events if isinstance(e, dict) and isinstance(e.get("usage"), dict)
    ]
    if not usages:
        raise ValueError("provider stream omitted usage block")
    u = usages[-1]
    prompt = _count(u.get("prompt_tokens"), "prompt_tokens")
    output = _count(u.get("completion_tokens"), "completion_tokens")
    details = u.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens")
    cached_i = max(0, min(prompt, _count(cached, "cached_tokens") if cached is not None else 0))
    return Usage(
        input_uncached=prompt - cached_i,
        input_cached=cached_i,
        input_cache_write=0,
        output=output,
    )


def parse_anthropic_sse_usage(events: list[dict[str, Any]]) -> Usage:
    """Usage of a complete Anthropic Messages stream (for example DeepSeek's endpoint).

    Requires message_start, a final message_delta with output_tokens and message_stop, in a
    stream without an error event.
    """
    usage: dict[str, Any] = {}
    started = False
    complete = False
    final = False
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "error" or event.get("error"):
            raise ValueError("provider stream carried an error event")
        if etype == "message_start" and isinstance(event.get("message"), dict):
            started = True
            usage.update(event["message"].get("usage") or {})
        elif etype == "message_delta" and isinstance(event.get("usage"), dict):
            usage.update(event["usage"])
            final = "output_tokens" in event["usage"]
        elif etype == "message_stop":
            complete = True
        if usage.get("server_tool_use"):
            raise ValueError("unexpected separately charged server tool")
    if not (started and complete and final):
        raise ValueError("incomplete Anthropic SSE stream")
    return Usage(
        input_uncached=_count(usage.get("input_tokens", 0) or 0, "input_tokens"),
        input_cached=_count(usage.get("cache_read_input_tokens", 0) or 0, "cache_read"),
        input_cache_write=_count(usage.get("cache_creation_input_tokens", 0) or 0, "cache_write"),
        output=_count(usage.get("output_tokens"), "output_tokens"),
    )


def _error_payload(message: str) -> bytes:
    return json.dumps({"error": {"type": "qfh_evo_guard", "message": message}}).encode("utf-8")


class _SocketSink:
    """Streams relay output to the DSH client. Client write failures never stop accounting."""

    def __init__(self, handler: BaseHTTPRequestHandler) -> None:
        self.handler = handler
        self.started = False
        self.peer_ok = True
        self.status = 0

    def fail(self, status: int, message: str) -> None:
        payload = _error_payload(message)
        self.status = status
        try:
            self.handler.send_response(status)
            self.handler.send_header("Content-Type", "application/json")
            self.handler.send_header("Content-Length", str(len(payload)))
            self.handler.end_headers()
            self.handler.wfile.write(payload)
        except OSError:
            self.peer_ok = False

    def start(self, content_type: str) -> None:
        self.started = True
        self.status = 200
        try:
            self.handler.send_response(200)
            self.handler.send_header("Content-Type", content_type)
            self.handler.end_headers()
        except OSError:
            self.peer_ok = False

    def write_line(self, line: str, terminator: str = "\n") -> None:
        if not self.peer_ok:
            return
        try:
            self.handler.wfile.write((line + terminator).encode("utf-8"))
            self.handler.wfile.flush()
        except OSError:
            self.peer_ok = False

    def abort(self, _message: str) -> None:
        # Headers are already out; closing the connection without the terminal line tells
        # the client the stream is incomplete.
        self.status = 502


class _BufferSink:
    """Collects relay output for the in-process transport."""

    def __init__(self) -> None:
        self.started = False
        self.status = 0
        self.chunks: list[bytes] = []

    def fail(self, status: int, message: str) -> None:
        self.status = status
        self.chunks = [_error_payload(message)]

    def start(self, _content_type: str) -> None:
        self.started = True
        self.status = 200

    def write_line(self, line: str, terminator: str = "\n") -> None:
        self.chunks.append((line + terminator).encode("utf-8"))

    def abort(self, message: str) -> None:
        self.status = 502
        self.chunks = [_error_payload(message)]


class MultiRouteGuardProxy:
    """Loopback guard supporting OpenAI Chat Completions (GLM) and Anthropic Messages (DeepSeek)."""

    def __init__(
        self,
        *,
        ledger: StageASpendLedger,
        wire_dir: Path,
        allowed_models: set[str],
        allowed_tools: set[str],
        credentials: dict[str, str],
        timeout_seconds: float | None = None,
        http_client_factory=None,
        bind_server: bool = True,
    ) -> None:
        if allowed_tools is None or isinstance(allowed_tools, str):
            raise ValueError("allowed_tools must be an explicit set of tool names")
        unknown_models = set(allowed_models) - set(ledger.models)
        if unknown_models:
            raise ValueError(f"allowed_models not in roles config: {sorted(unknown_models)}")
        self.ledger = ledger
        self.settings = ledger.settings
        self.wire_dir = wire_dir
        self.allowed_models = set(allowed_models)
        self.allowed_tools = frozenset(allowed_tools)
        self.credentials = credentials
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else self.settings.upstream_timeout_seconds
        )
        self.http_client_factory = http_client_factory or (
            lambda: httpx.Client(
                timeout=httpx.Timeout(
                    self.timeout_seconds, connect=self.settings.upstream_connect_timeout_seconds
                ),
                trust_env=False,
                follow_redirects=False,
            )
        )
        self.retry_delays: tuple[float, ...] = tuple(self.settings.connect_retry_delays_seconds)
        self.local_key = "sk-qfh-evo-" + secrets.token_hex(16)
        self.wire_dir.mkdir(parents=True, exist_ok=True)
        self._slot_cond = threading.Condition()
        self._waiters = 0
        for value in credentials.values():
            _log().add_secret(value)
        _log().add_secret(self.local_key)
        # Startup recovery: abandoned leases stop counting toward the concurrency cap and
        # become unknown charges that the owner has to acknowledge.
        self.swept_on_start = ledger.sweep_stale_pending()
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                self.close_connection = True
                auth_hdr = self.headers.get("Authorization", "")
                bearer = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                proxy._relay(
                    path=self.path,
                    presented=(
                        self.headers.get("x-qfh-relay-key", ""),
                        self.headers.get("x-api-key", ""),
                        bearer,
                    ),
                    session_id=(
                        self.headers.get("x-qfh-session-id")
                        or self.headers.get("x-deepseek-harness-session-id")
                        or "root"
                    ),
                    declared_length=length,
                    read_body=lambda: self.rfile.read(length),
                    sink=_SocketSink(self),
                    retry_delays=proxy.retry_delays,
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler) if bind_server else None
        self.thread = (
            threading.Thread(target=self.server.serve_forever, daemon=True)
            if self.server is not None
            else None
        )

    @property
    def base_url(self) -> str:
        if self.server is None:
            return "http://127.0.0.1:0/v1"
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    @property
    def anthropic_base_url(self) -> str:
        if self.server is None:
            return "http://127.0.0.1:0/anthropic"
        return f"http://127.0.0.1:{self.server.server_port}/anthropic"

    def __enter__(self) -> MultiRouteGuardProxy:
        if self.thread is not None:
            self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        if self.server is not None and self.thread is not None:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)

    def dispatch_inprocess(
        self,
        raw_body: bytes,
        *,
        relay_key: str,
        session_id: str = "root",
        path: str = "/v1/chat/completions",
        retry_delays: tuple[float, ...] = (0.0, 0.01, 0.02),
    ) -> tuple[int, bytes]:
        """Socket-free transport over the same relay implementation as the HTTP server."""
        sink = _BufferSink()
        self._relay(
            path=path,
            presented=(relay_key,),
            session_id=session_id,
            declared_length=len(raw_body),
            read_body=lambda: raw_body,
            sink=sink,
            retry_delays=retry_delays,
        )
        return sink.status, b"".join(sink.chunks)

    def _check_tools(self, body: dict[str, Any], is_anthropic: bool) -> None:
        tools = body.get("tools")
        if tools is None:
            return
        if not isinstance(tools, list):
            raise BudgetRefused("malformed tools field in wire request")
        for tool in tools:
            if not isinstance(tool, dict):
                raise BudgetRefused("malformed tool entry in wire request")
            if is_anthropic:
                if "type" in tool or tool.get("name") not in self.allowed_tools:
                    raise BudgetRefused(f"unapproved tool in Anthropic request: {tool.get('name')}")
            else:
                function = tool.get("function")
                tname = function.get("name") if isinstance(function, dict) else None
                if tool.get("type") != "function" or tname not in self.allowed_tools:
                    raise BudgetRefused(f"unapproved tool in wire request: {tname}")

    @staticmethod
    def _cap_output_tokens(body: dict[str, Any], spec: dict[str, Any]) -> int:
        requested = (
            body.get("max_tokens") or body.get("max_completion_tokens") or spec["max_output_tokens"]
        )
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
            raise BudgetRefused("max_tokens must be a positive integer")
        # Several completions per request would multiply output beyond the reservation.
        if body.get("n") not in (None, 1) or isinstance(body.get("n"), bool):
            raise BudgetRefused("only one completion per request is admitted (n must be 1)")
        max_tok = min(requested, int(spec["max_output_tokens"]))
        body["max_tokens"] = max_tok
        if "max_completion_tokens" in body:
            body["max_completion_tokens"] = max_tok
        return max_tok

    def _reserve_with_wait(
        self, request_id: str, step: str, model: str, raw_bytes_len: int, max_tok: int
    ) -> int:
        """Reserve, waiting in a bounded queue while every concurrency slot is taken."""
        deadline = time.monotonic() + self.settings.concurrency_wait_seconds
        queued = False
        try:
            while True:
                try:
                    return self.ledger.reserve_request(
                        request_id, step, model, raw_bytes_len, max_tok
                    )
                except ConcurrencyLimit as exc:
                    with self._slot_cond:
                        if not queued:
                            if self._waiters >= self.settings.concurrency_wait_queue:
                                raise BudgetRefused(f"{exc}; wait queue is full") from None
                            self._waiters += 1
                            queued = True
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BudgetRefused(
                                f"{exc}; no slot freed within "
                                f"{self.settings.concurrency_wait_seconds:g}s"
                            ) from None
                        self._slot_cond.wait(
                            timeout=min(remaining, self.settings.concurrency_poll_seconds)
                        )
        finally:
            if queued:
                with self._slot_cond:
                    self._waiters -= 1

    def _relay(
        self,
        *,
        path: str,
        presented: Iterable[str],
        session_id: str,
        declared_length: int,
        read_body: Callable[[], bytes],
        sink: Any,
        retry_delays: tuple[float, ...],
    ) -> None:
        """Admission, dispatch, stream relay and accounting shared by both transports."""
        if path not in _OPENAI_ROUTES + _ANTHROPIC_ROUTES:
            sink.fail(404, "unknown guard route")
            return
        if not any(tok and secrets.compare_digest(tok, self.local_key) for tok in presented):
            sink.fail(401, "invalid local relay credential")
            return
        if declared_length <= 0:
            sink.fail(411, "a positive Content-Length is required")
            return
        if declared_length > self.settings.max_request_bytes:
            sink.fail(413, f"request body exceeds {self.settings.max_request_bytes} byte limit")
            return
        # The session label reaches the ledger step and one upstream header.
        session_id = _SESSION_UNSAFE.sub("_", session_id)[:64] or "root"

        request_id: str | None = None
        reserved = False
        upstream_dispatched = False
        model = "unknown"
        try:
            try:
                body = json.loads(read_body())
            except ValueError:
                sink.fail(400, "request body is not valid JSON")
                return
            if not isinstance(body, dict):
                sink.fail(400, "request body must be a JSON object")
                return
            model = str(body.get("model", ""))
            if model not in self.allowed_models:
                raise BudgetRefused(f"model {model!r} is not enabled in active profile")
            spec = self.ledger.models[model]
            is_anthropic = (
                path in _ANTHROPIC_ROUTES or spec.get("transport") == "anthropic-messages"
            )
            body["stream"] = True
            if not is_anthropic:
                body["stream_options"] = {"include_usage": True}
            self._check_tools(body, is_anthropic)
            max_tok = self._cap_output_tokens(body, spec)

            cred_ref = spec["credential_ref"]
            # The upstream credential lives only in this process. A key presented by the
            # client is a relay credential and is never forwarded.
            upstream_key = self.credentials.get(cred_ref) or ""
            if not upstream_key:
                raise BudgetRefused(f"missing credential for {cred_ref}")

            forward_raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            step = f"evo:{self.ledger.campaign_id}:{model}:{session_id[:36]}"
            request_id = uuid.uuid4().hex
            self._reserve_with_wait(request_id, step, model, len(forward_raw), max_tok)
            reserved = True

            call_dir = self.wire_dir / request_id
            call_dir.mkdir(parents=True, exist_ok=True)
            (call_dir / "request.json").write_bytes(forward_raw)

            upstream_url = spec["upstream_url"]
            upstream_headers = (
                {
                    "x-api-key": upstream_key,
                    "content-type": "application/json",
                    "anthropic-version": "2023-06-01",
                    "user-agent": "qfh-evo/0.2",
                    "x-deepseek-harness-session-id": session_id,
                }
                if is_anthropic
                else {
                    "Authorization": f"Bearer {upstream_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "qfh-evo/0.2",
                }
            )
            events: list[Any] = []
            done_line: str | None = None
            started = time.monotonic()

            # Only a connection that never opened is retried: no request byte was sent.
            last_conn_err: Exception | None = None
            for attempt_idx, delay in enumerate(retry_delays):
                if delay > 0:
                    time.sleep(delay)
                try:
                    with self.http_client_factory() as client:
                        upstream_dispatched = True
                        with client.stream(
                            "POST", upstream_url, content=forward_raw, headers=upstream_headers
                        ) as resp:
                            last_conn_err = None
                            (call_dir / "http.json").write_text(
                                json.dumps(
                                    {
                                        "status": resp.status_code,
                                        "model": model,
                                        "transport": "anthropic" if is_anthropic else "openai",
                                        "upstream": upstream_url,
                                        "attempt": attempt_idx + 1,
                                        "request_sha256": hashlib.sha256(forward_raw).hexdigest(),
                                    }
                                ),
                                encoding="utf-8",
                            )
                            if resp.status_code != 200:
                                err_bytes = resp.read()
                                (call_dir / "error_body.txt").write_bytes(
                                    err_bytes[: self.settings.error_body_bytes]
                                )
                                reason = f"HTTP_{resp.status_code}"
                                if resp.status_code >= 500 or resp.status_code == 408:
                                    self.ledger.mark_unknown_stream(request_id, reason)
                                    new_state = "unknown"
                                else:
                                    self.ledger.reject_upstream(request_id, reason)
                                    new_state = "rejected_upstream"
                                _log().warning(
                                    "guard_upstream_refused",
                                    request_id=request_id,
                                    run_id=self.ledger.campaign_id,
                                    outcome="failed",
                                    error_code=reason,
                                    payload={"model": model, "call_state": new_state},
                                )
                                sink.fail(resp.status_code, f"Upstream HTTP {resp.status_code}")
                                return

                            sink.start(resp.headers.get("content-type", "text/event-stream"))
                            with (call_dir / "response.sse").open("w", encoding="utf-8") as sse:
                                for line in resp.iter_lines():
                                    sse.write(line + "\n")
                                    if line.startswith("data:"):
                                        data_s = line[5:].strip()
                                        if not is_anthropic and data_s == "[DONE]":
                                            done_line = line
                                            continue
                                        try:
                                            ev = json.loads(data_s)
                                        except ValueError:
                                            ev = None
                                        if ev is not None:
                                            events.append(ev)
                                        if (
                                            is_anthropic
                                            and isinstance(ev, dict)
                                            and ev.get("type") == "message_stop"
                                        ):
                                            done_line = line
                                            continue
                                    if done_line is not None:
                                        continue
                                    sink.write_line(line)
                    break
                except (httpx.ConnectTimeout, httpx.ConnectError) as conn_exc:
                    if sink.started:
                        raise
                    upstream_dispatched = False
                    last_conn_err = conn_exc

            if last_conn_err is not None:
                reason = type(last_conn_err).__name__
                self.ledger.abort_pre_http(request_id, reason)
                _log().warning(
                    "guard_upstream_connect_failed",
                    request_id=request_id,
                    run_id=self.ledger.campaign_id,
                    outcome="failed",
                    error_type=reason,
                    payload={"model": model, "attempts": len(retry_delays)},
                )
                sink.fail(503, f"Upstream connection failed: {reason}")
                return

            usage = (
                parse_anthropic_sse_usage(events)
                if is_anthropic
                else parse_sse_chat_usage(events, done_seen=done_line is not None)
            )
            charged = self.ledger.settle_request(request_id, model, usage)
            # The terminal line is released only after the charge is settled.
            if done_line is not None:
                sink.write_line(done_line, "\n\n")
            (call_dir / "result.json").write_text(
                json.dumps(
                    {
                        "model": model,
                        "usage": usage.model_dump(),
                        "charged_micro_cny": charged,
                        "latency_seconds": round(time.monotonic() - started, 3),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        except BudgetRefused as exc:
            if request_id and reserved:
                if upstream_dispatched or sink.started:
                    self.ledger.mark_unknown_stream(request_id, "BudgetRefused")
                else:
                    self.ledger.abort_pre_http(request_id, str(exc))
            _log().warning(
                "guard_request_refused",
                request_id=request_id,
                run_id=self.ledger.campaign_id,
                outcome="failed",
                error_type=type(exc).__name__,
                payload={"model": model, "reason": str(exc)},
            )
            if sink.started:
                sink.abort(str(exc))
            else:
                sink.fail(409, str(exc))
        except Exception as exc:
            new_state = "none"
            if request_id and reserved:
                if upstream_dispatched or sink.started:
                    self.ledger.mark_unknown_stream(request_id, type(exc).__name__)
                    new_state = "unknown"
                else:
                    self.ledger.abort_pre_http(request_id, type(exc).__name__)
                    new_state = "aborted_pre_http"
            _log().warning(
                "guard_relay_failed",
                request_id=request_id,
                run_id=self.ledger.campaign_id,
                outcome="failed",
                error_type=type(exc).__name__,
                payload={"model": model, "call_state": new_state},
            )
            if sink.started:
                sink.abort("upstream stream failure; reservation retained")
            elif upstream_dispatched:
                sink.fail(502, f"Guard relay error: {type(exc).__name__}; reservation retained")
            else:
                sink.fail(500, f"Guard relay error: {type(exc).__name__}")
        finally:
            if reserved:
                with self._slot_cond:
                    self._slot_cond.notify_all()


def _saved_policy(db_path: Path) -> BudgetPolicy:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT body FROM config WHERE id=1").fetchone()
    except sqlite3.DatabaseError as exc:
        raise BudgetRefused(f"{db_path} is not a campaign ledger: {exc}") from None
    finally:
        conn.close()
    if not row:
        raise BudgetRefused(f"{db_path} holds no saved budget policy")
    return BudgetPolicy.model_validate_json(row[0])


def open_existing_ledger(db_path: Path) -> Ledger:
    """Open a ledger that already exists. Never creates or re-initialises one."""
    if not db_path.is_file():
        raise BudgetRefused(
            f"campaign ledger not found at {db_path}. Live SDK and UI modes never create a "
            "ledger: a new private path must not restart the cumulative 200 CNY accounting."
        )
    return Ledger(db_path, _saved_policy(db_path))


def open_campaign_ledger(private_dir: Path) -> Ledger:
    """Open the canonical shared campaign ledger (.qfh-private/campaign/spend.sqlite3)."""
    return open_existing_ledger(private_dir / _CANONICAL_LEDGER)


def make_default_campaign_ledger(private_dir: Path) -> Ledger:
    """Kept for callers of the old name. Opens the existing ledger and never creates one."""
    return open_campaign_ledger(private_dir)


def is_canonical_ledger_path(path: Path) -> bool:
    return path.name == _CANONICAL_LEDGER.name and path.parent.name == _CANONICAL_LEDGER.parent.name


def make_synthetic_ledger(path: Path, policy: BudgetPolicy) -> Ledger:
    """Explicit offline initialisation of a synthetic ledger for tests and scripted smokes.

    Refuses the canonical ledger location, so a synthetic policy can never stand in for the
    real cumulative accounting.
    """
    if is_canonical_ledger_path(path):
        raise ValueError("a synthetic ledger must not use the canonical campaign ledger path")
    return Ledger(path, policy)


def record_stage_a_authority(
    ledger: Ledger,
    *,
    providers: list[str],
    sublimit_micro_cny: int,
    authority: str,
    acknowledged_call_ids: Iterable[str] = (),
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """Operator helper: append the owner's Stage A provider and sublimit authority."""
    control = StageAAuthority(
        providers=providers,  # type: ignore[arg-type]
        sublimit_micro_cny=sublimit_micro_cny,
        acknowledged_call_ids=list(acknowledged_call_ids),
        authority=authority,
    )
    return ledger.record_stage_a_authority(control, expected_revision=expected_revision)


def ledger_status(db_path: Path) -> dict[str, Any]:
    """Read-only view of the Stage A controls and exposure in an existing ledger."""
    if not db_path.is_file():
        raise BudgetRefused(f"campaign ledger not found at {db_path}")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        admission = Ledger.provider_admission(conn)
        authority = Ledger.stage_a_authority(conn)
        states = dict(
            conn.execute(
                "SELECT state, COUNT(*) FROM calls WHERE step LIKE 'evo:%' GROUP BY state"
            ).fetchall()
        )
        used = conn.execute(
            "SELECT COALESCE(SUM(COALESCE(charged, reserved)), 0) FROM calls "
            "WHERE step LIKE 'evo:%'"
        ).fetchone()[0]
        blocking = StageASpendLedger._blocking_calls(conn, authority)
    finally:
        conn.close()
    return {
        "ledger": str(db_path),
        "provider_admission": admission,
        "stage_a_authority": authority,
        "stage_a_call_states": states,
        "stage_a_used_or_reserved_cny": round(used / 1_000_000, 6),
        "stage_a_blocking_call_ids": blocking,
    }


def main(argv: list[str] | None = None) -> int:
    """Operator commands for the Stage A spend controls. Neither command dispatches a request."""
    parser = argparse.ArgumentParser(prog="python -m qfh_evo.guard", description=main.__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="read-only view of Stage A controls and exposure")
    status.add_argument("--ledger", type=Path, required=True)
    auth = sub.add_parser(
        "authorize-stage-a",
        help="append the owner's Stage A provider and sublimit authority to an existing ledger",
    )
    auth.add_argument("--ledger", type=Path, required=True)
    auth.add_argument(
        "--providers", required=True, help="comma-separated: glm_coding,deepseek (may be empty)"
    )
    auth.add_argument("--sublimit-cny", type=float, required=True)
    auth.add_argument("--authority", required=True, help="the owner's instruction, verbatim")
    auth.add_argument(
        "--acknowledge-call",
        action="append",
        default=[],
        help="id of a Stage A call whose unknown charge or overrun the owner accepts (repeat)",
    )
    auth.add_argument(
        "--expected-revision",
        type=int,
        default=None,
        help="revision of the Stage A authority you read with `status` (omit when none exists)",
    )
    args = parser.parse_args(argv)

    try:
        if args.command == "status":
            print(json.dumps(ledger_status(args.ledger.resolve()), indent=2, sort_keys=True))
            return 0
        ledger = open_existing_ledger(args.ledger.resolve())
        recorded = record_stage_a_authority(
            ledger,
            providers=[p.strip() for p in args.providers.split(",") if p.strip()],
            sublimit_micro_cny=int(round(args.sublimit_cny * 1_000_000)),
            authority=args.authority,
            acknowledged_call_ids=args.acknowledge_call,
            expected_revision=args.expected_revision,
        )
        print(json.dumps(recorded, indent=2, sort_keys=True))
        return 0
    except (BudgetRefused, ValueError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
