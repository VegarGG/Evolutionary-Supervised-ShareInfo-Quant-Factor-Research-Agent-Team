"""Multi-Route Heterogeneous Spend Guard & Loopback Relay (Stage A).

Preserves 100% of historical rows and reservations in .qfh-private/campaign/spend.sqlite3
while solving the three live reliability bottlenecks:
1. Realistic per-request cash reservation based on actual prompt bytes + requested max_tokens.
2. Clean pre-HTTP transient connection retry & zero-charge abort so TCP/DNS blips never brick
   the campaign ledger.
3. Multi-model & multi-vendor routing (GLM-5.4 + GLM-5.3-Flash + DeepSeek Reasoner/Chat)
   with configurable concurrency (1..4) and an explicit CNY 50 Stage A sublimit inside the
   immutable CNY 200 cumulative ceiling.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import yaml

from qfh.budget import BudgetPolicy, BudgetRefused, Ledger, Usage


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


class StageASpendLedger:
    """Atomic multi-model spend adapter over the existing SQLite campaign ledger."""

    def __init__(
        self,
        base_ledger: Ledger,
        roles_config: dict[str, Any],
        campaign_id: str,
        *,
        sublimit_micro_cny: int | None = None,
    ) -> None:
        self.base = base_ledger
        self.models = roles_config["models"]
        self.campaign_id = campaign_id
        budget_cfg = roles_config["stage_a_budget"]
        self.sublimit_micro_cny = (
            sublimit_micro_cny
            if sublimit_micro_cny is not None
            else int(round(float(budget_cfg["stage_a_sublimit_cny"]) * 1_000_000))
        )
        self.max_concurrency = int(budget_cfg.get("max_concurrency", 3))

    def stage_a_spend_summary(self) -> dict[str, Any]:
        snap = self.base.snapshot()
        own_calls = [
            c for c in snap["calls"] if str(c["step"]).startswith(f"evo:{self.campaign_id}:")
        ]
        all_evo_calls = [c for c in snap["calls"] if str(c["step"]).startswith("evo:")]
        stage_a_used = sum(
            (c["charged"] if c["charged"] is not None else c["reserved"])
            for c in all_evo_calls
            if c["state"] != "aborted_pre_http"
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
        for c in own_calls:
            det = (
                json.loads(c["detail"])
                if c.get("detail") and str(c["detail"]).startswith("{")
                else {}
            )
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

        return {
            "campaign_id": self.campaign_id,
            "campaign_calls": len(own_calls),
            "campaign_settled_cny": round(campaign_settled / 1_000_000, 6),
            "campaign_input_tokens": in_tok,
            "campaign_cached_tokens": cached_tok,
            "campaign_cache_hit_rate": round(cached_tok / in_tok, 4) if in_tok > 0 else 0.0,
            "campaign_output_tokens": out_tok,
            "by_model": by_model,
            "stage_a_used_or_reserved_cny": round(stage_a_used / 1_000_000, 6),
            "stage_a_sublimit_cny": round(self.sublimit_micro_cny / 1_000_000, 6),
            "stage_a_remaining_cny": round(
                max(0, self.sublimit_micro_cny - stage_a_used) / 1_000_000, 6
            ),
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
        in_rate = int(spec["input_micro_cny_per_token"])
        out_rate = int(spec["output_micro_cny_per_token"])
        # Conservative prompt token upper bound (~2 UTF-8 bytes/token, floor 4096 tokens)
        est_input_tokens = min(int(spec["context_window"]), max(4096, raw_bytes_len // 2))
        max_out = min(int(spec["max_output_tokens"]), max(256, requested_max_tokens))
        reservation = est_input_tokens * in_rate + max_out * out_rate

        detail = json.dumps(
            {
                "funding": "stage_a_evo",
                "campaign_id": self.campaign_id,
                "model": model,
                "provider": spec["provider"],
                "est_input_tokens": est_input_tokens,
                "requested_max_tokens": max_out,
                "in_micro_cny_per_token": in_rate,
                "out_micro_cny_per_token": out_rate,
            },
            sort_keys=True,
        )

        with self.base.transaction() as db:
            if db.execute("SELECT 1 FROM calls WHERE id=?", (request_id,)).fetchone():
                raise BudgetRefused("duplicate request_id")
            pending = db.execute(
                "SELECT COALESCE(SUM(state='pending'), 0) FROM calls WHERE step LIKE 'evo:%'"
            ).fetchone()[0]
            if pending >= self.max_concurrency:
                raise BudgetRefused(f"Stage A concurrency limit ({self.max_concurrency}) reached")

            stage_a_used = db.execute(
                "SELECT COALESCE(SUM(COALESCE(charged, reserved)), 0) FROM calls "
                "WHERE step LIKE 'evo:%' AND state != 'aborted_pre_http'"
            ).fetchone()[0]
            if stage_a_used + reservation > self.sublimit_micro_cny:
                raise BudgetRefused(
                    f"Stage A {self.sublimit_micro_cny / 1_000_000:g} CNY sublimit "
                    "exhausted or reserved"
                )

            if self.base._effective_total(db) + reservation > self.base.policy.total_micro_cny:
                raise BudgetRefused("Original 200 CNY cumulative campaign budget exhausted")

            db.execute(
                "INSERT INTO calls "
                "(id, step, started, state, reserved, detail) VALUES (?,?,?,?,?,?)",
                (request_id, step, datetime.now(UTC).isoformat(), "pending", reservation, detail),
            )
        return reservation

    def abort_pre_http(self, request_id: str, reason: str) -> None:
        """Release reservation cleanly when TCP/TLS connection failed before upstream dispatch."""
        with self.base.transaction() as db:
            row = db.execute(
                "SELECT detail FROM calls WHERE id=? AND state='pending'", (request_id,)
            ).fetchone()
            if not row:
                return
            det = json.loads(row[0]) if row[0] else {}
            det["abort_reason"] = reason
            db.execute(
                "UPDATE calls SET state='aborted_pre_http', charged=0, detail=?, finished=? "
                "WHERE id=? AND state='pending'",
                (json.dumps(det, sort_keys=True), datetime.now(UTC).isoformat(), request_id),
            )

    def mark_unknown_stream(self, request_id: str, reason: str) -> None:
        with self.base.transaction() as db:
            row = db.execute(
                "SELECT detail FROM calls WHERE id=? AND state='pending'", (request_id,)
            ).fetchone()
            if not row:
                return
            det = json.loads(row[0]) if row[0] else {}
            det["stream_error"] = reason
            db.execute(
                "UPDATE calls SET state='unknown', detail=?, finished=? "
                "WHERE id=? AND state='pending'",
                (json.dumps(det, sort_keys=True), datetime.now(UTC).isoformat(), request_id),
            )

    def settle_request(self, request_id: str, model: str, usage: Usage) -> int:
        spec = self.models[model]
        in_rate = int(spec["input_micro_cny_per_token"])
        out_rate = int(spec["output_micro_cny_per_token"])
        charge = usage.input_total * in_rate + usage.output * out_rate
        body = usage.model_dump_json()
        with self.base.transaction() as db:
            row = db.execute(
                "SELECT state, reserved, detail FROM calls WHERE id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise ValueError("cannot settle unknown request_id")
            if row[0] == "settled":
                return charge
            reserved = max(int(row[1]), charge)
            db.execute(
                "UPDATE calls SET state='settled', reserved=?, charged=?, usage=?, finished=? "
                "WHERE id=?",
                (reserved, charge, body, datetime.now(UTC).isoformat(), request_id),
            )
        return charge


def parse_sse_chat_usage(events: list[dict[str, Any]]) -> Usage:
    usages = [e["usage"] for e in events if isinstance(e, dict) and e.get("usage")]
    if not usages:
        raise ValueError("provider stream omitted usage block")
    u = usages[-1]
    prompt = int(u["prompt_tokens"])
    output = int(u["completion_tokens"])
    cached = u.get("prompt_tokens_details", {}).get("cached_tokens")
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens", 0)
    cached_i = max(0, min(prompt, int(cached or 0)))
    return Usage(
        input_uncached=prompt - cached_i,
        input_cached=cached_i,
        input_cache_write=0,
        output=output,
    )


def parse_anthropic_sse_usage(events: list[dict[str, Any]]) -> Usage:
    """Extract usage counters from an Anthropic Messages SSE stream (e.g. DeepSeek Anthropic)."""
    usage: dict[str, Any] = {}
    complete = False
    final = False
    for event in events:
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "message_start" and isinstance(event.get("message"), dict):
            usage.update(event["message"].get("usage") or {})
        elif etype == "message_delta" and isinstance(event.get("usage"), dict):
            usage.update(event["usage"])
            final = "output_tokens" in event["usage"]
        elif etype == "message_stop":
            complete = True
        if usage.get("server_tool_use"):
            raise ValueError("unexpected separately charged server tool")
    if not (complete and final):
        raise ValueError("incomplete Anthropic SSE stream")
    return Usage(
        input_uncached=int(usage.get("input_tokens", 0)),
        input_cached=int(usage.get("cache_read_input_tokens", 0)),
        input_cache_write=int(usage.get("cache_creation_input_tokens", 0)),
        output=int(usage.get("output_tokens", 0)),
    )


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
        timeout_seconds: float = 300.0,
        http_client_factory=None,
        bind_server: bool = True,
    ) -> None:
        self.ledger = ledger
        self.wire_dir = wire_dir
        self.allowed_models = allowed_models
        self.allowed_tools = allowed_tools
        self.credentials = credentials
        self.timeout_seconds = timeout_seconds
        self.http_client_factory = http_client_factory or (
            lambda: httpx.Client(
                timeout=httpx.Timeout(timeout_seconds, connect=15.0),
                trust_env=False,
                follow_redirects=False,
            )
        )
        self.local_key = "sk-qfh-evo-" + secrets.token_hex(16)
        self.wire_dir.mkdir(parents=True, exist_ok=True)
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                self.close_connection = True
                if self.path not in (
                    "/v1/chat/completions",
                    "/chat/completions",
                    "/anthropic/v1/messages",
                    "/anthropic/messages",
                    "/v1/messages",
                ):
                    self.send_error(404)
                    return

                relay_hdr = self.headers.get("x-qfh-relay-key", "")
                api_key_hdr = self.headers.get("x-api-key", "")
                auth_hdr = self.headers.get("Authorization", "")
                bearer = auth_hdr[7:].strip() if auth_hdr.startswith("Bearer ") else ""
                if not any(
                    secrets.compare_digest(tok, proxy.local_key)
                    for tok in (relay_hdr, api_key_hdr, bearer)
                    if tok
                ):
                    self._json_error(401, "invalid local relay credential")
                    return

                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 1_048_576:
                    self._json_error(413, "request body exceeds 1 MiB limit")
                    return

                raw = self.rfile.read(length)
                session_id = (
                    self.headers.get("x-qfh-session-id")
                    or self.headers.get("x-deepseek-harness-session-id")
                    or "root"
                )
                request_id: str | None = None
                upstream_dispatched = False
                response_started = False
                model = "unknown"

                try:
                    body = json.loads(raw)
                    model = str(body.get("model", ""))
                    if model not in proxy.allowed_models:
                        raise BudgetRefused(f"model {model!r} is not enabled in active profile")
                    spec = proxy.ledger.models[model]
                    is_anthropic = (
                        self.path
                        in ("/anthropic/v1/messages", "/anthropic/messages", "/v1/messages")
                        or spec.get("transport") == "anthropic-messages"
                    )
                    if body.get("stream") is not True:
                        body["stream"] = True

                    if is_anthropic:
                        for tool in body.get("tools") or []:
                            if "type" in tool or tool.get("name") not in proxy.allowed_tools:
                                raise BudgetRefused(
                                    f"unapproved tool in Anthropic request: {tool.get('name')}"
                                )
                    else:
                        body["stream_options"] = {"include_usage": True}
                        for tool in body.get("tools") or []:
                            tname = (tool.get("function") or {}).get("name")
                            if tool.get("type") != "function" or tname not in proxy.allowed_tools:
                                raise BudgetRefused(f"unapproved tool in wire request: {tname}")

                    max_tok = int(
                        body.get("max_tokens")
                        or body.get("max_completion_tokens")
                        or spec["max_output_tokens"]
                    )
                    max_tok = min(max_tok, int(spec["max_output_tokens"]))
                    body["max_tokens"] = max_tok

                    cred_ref = spec["credential_ref"]
                    upstream_key = proxy.credentials.get(cred_ref) or (
                        bearer
                        if bearer and bearer != proxy.local_key
                        else (api_key_hdr if api_key_hdr and api_key_hdr != proxy.local_key else "")
                    )
                    if not upstream_key:
                        raise BudgetRefused(f"missing credential for {cred_ref}")

                    forward_raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                    step = f"evo:{proxy.ledger.campaign_id}:{model}:{session_id[:36]}"
                    request_id = uuid.uuid4().hex
                    proxy.ledger.reserve_request(request_id, step, model, len(forward_raw), max_tok)

                    call_dir = proxy.wire_dir / request_id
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
                    events: list[dict[str, Any]] = []
                    done_line: str | None = None
                    peer_ok = True
                    started = time.monotonic()

                    # Retry pre-HTTP connection errors cleanly before any upstream bytes flow.
                    last_conn_err: Exception | None = None
                    for attempt_idx, delay in enumerate((0.0, 1.5, 4.0)):
                        if delay > 0:
                            time.sleep(delay)
                        try:
                            with proxy.http_client_factory() as client:
                                upstream_dispatched = True
                                with client.stream(
                                    "POST",
                                    upstream_url,
                                    content=forward_raw,
                                    headers=upstream_headers,
                                ) as resp:
                                    last_conn_err = None
                                    (call_dir / "http.json").write_text(
                                        json.dumps(
                                            {
                                                "status": resp.status_code,
                                                "model": model,
                                                "transport": "anthropic"
                                                if is_anthropic
                                                else "openai",
                                                "upstream": upstream_url,
                                                "attempt": attempt_idx + 1,
                                                "request_sha256": hashlib.sha256(
                                                    forward_raw
                                                ).hexdigest(),
                                            }
                                        ),
                                        encoding="utf-8",
                                    )
                                    if resp.status_code != 200:
                                        err_bytes = resp.read()
                                        (call_dir / "error_body.txt").write_bytes(err_bytes[:8192])
                                        if resp.status_code >= 500 or resp.status_code == 408:
                                            proxy.ledger.mark_unknown_stream(
                                                request_id, f"HTTP_{resp.status_code}"
                                            )
                                        else:
                                            proxy.ledger.abort_pre_http(
                                                request_id, f"HTTP_{resp.status_code}"
                                            )
                                        self._json_error(
                                            resp.status_code,
                                            f"Upstream HTTP {resp.status_code}",
                                        )
                                        return

                                    response_started = True
                                    try:
                                        self.send_response(200)
                                        self.send_header(
                                            "Content-Type",
                                            resp.headers.get("content-type", "text/event-stream"),
                                        )
                                        self.end_headers()
                                    except (BrokenPipeError, ConnectionResetError):
                                        peer_ok = False

                                    with (call_dir / "response.sse").open(
                                        "w", encoding="utf-8"
                                    ) as sse:
                                        for line in resp.iter_lines():
                                            sse.write(line + "\n")
                                            if line.startswith("data: "):
                                                data_s = line[6:].strip()
                                                if not is_anthropic and data_s == "[DONE]":
                                                    done_line = line
                                                    continue
                                                try:
                                                    ev = json.loads(data_s)
                                                    events.append(ev)
                                                    if (
                                                        is_anthropic
                                                        and isinstance(ev, dict)
                                                        and ev.get("type") == "message_stop"
                                                    ):
                                                        done_line = line
                                                        continue
                                                except ValueError:
                                                    pass
                                            if done_line is not None:
                                                continue
                                            if peer_ok:
                                                try:
                                                    self.wfile.write((line + "\n").encode("utf-8"))
                                                    self.wfile.flush()
                                                except (BrokenPipeError, ConnectionResetError):
                                                    peer_ok = False
                            break
                        except (httpx.ConnectTimeout, httpx.ConnectError) as conn_exc:
                            if response_started:
                                raise
                            upstream_dispatched = False
                            last_conn_err = conn_exc

                    if last_conn_err is not None:
                        proxy.ledger.abort_pre_http(request_id, type(last_conn_err).__name__)
                        self._json_error(
                            503, f"Upstream connection failed: {type(last_conn_err).__name__}"
                        )
                        return

                    usage = (
                        parse_anthropic_sse_usage(events)
                        if is_anthropic
                        else parse_sse_chat_usage(events)
                    )
                    charged = proxy.ledger.settle_request(request_id, model, usage)
                    if peer_ok and done_line:
                        try:
                            self.wfile.write((done_line + "\n\n").encode("utf-8"))
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            pass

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
                    if request_id:
                        proxy.ledger.abort_pre_http(request_id, str(exc))
                    if not response_started:
                        self._json_error(409, str(exc))
                except Exception as exc:
                    if request_id:
                        if upstream_dispatched or response_started:
                            proxy.ledger.mark_unknown_stream(request_id, type(exc).__name__)
                        else:
                            proxy.ledger.abort_pre_http(request_id, type(exc).__name__)
                    if not response_started:
                        status_out = 502 if upstream_dispatched else 500
                        self._json_error(status_out, f"Guard relay error: {type(exc).__name__}")

            def _json_error(self, status: int, message: str) -> None:
                payload = json.dumps(
                    {"error": {"type": "qfh_evo_guard", "message": message}}
                ).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass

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
        """In-process execution path for strict-sandbox unit testing without TCP sockets."""
        if not secrets.compare_digest(relay_key, self.local_key):
            return 401, b'{"error":"invalid local relay credential"}'
        request_id: str | None = None
        upstream_dispatched = False
        response_started = False
        try:
            body = json.loads(raw_body)
            model = str(body.get("model", ""))
            if model not in self.allowed_models:
                raise BudgetRefused(f"model {model!r} is not enabled in active profile")
            spec = self.ledger.models[model]
            is_anthropic = (
                path in ("/anthropic/v1/messages", "/anthropic/messages", "/v1/messages")
                or spec.get("transport") == "anthropic-messages"
            )
            body["stream"] = True
            if is_anthropic:
                for tool in body.get("tools") or []:
                    if "type" in tool or tool.get("name") not in self.allowed_tools:
                        raise BudgetRefused(
                            f"unapproved tool in Anthropic request: {tool.get('name')}"
                        )
            else:
                body["stream_options"] = {"include_usage": True}
                for tool in body.get("tools") or []:
                    tname = (tool.get("function") or {}).get("name")
                    if tool.get("type") != "function" or tname not in self.allowed_tools:
                        raise BudgetRefused(f"unapproved tool in wire request: {tname}")
            max_tok = min(
                int(body.get("max_tokens") or spec["max_output_tokens"]),
                int(spec["max_output_tokens"]),
            )
            body["max_tokens"] = max_tok
            upstream_key = self.credentials.get(spec["credential_ref"], "")
            if not upstream_key:
                raise BudgetRefused(f"missing credential for {spec['credential_ref']}")
            forward_raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            step = f"evo:{self.ledger.campaign_id}:{model}:{session_id[:36]}"
            request_id = uuid.uuid4().hex
            self.ledger.reserve_request(request_id, step, model, len(forward_raw), max_tok)
            call_dir = self.wire_dir / request_id
            call_dir.mkdir(parents=True, exist_ok=True)
            (call_dir / "request.json").write_bytes(forward_raw)

            upstream_headers = (
                {
                    "x-api-key": upstream_key,
                    "content-type": "application/json",
                    "anthropic-version": "2023-06-01",
                }
                if is_anthropic
                else {"Authorization": f"Bearer {upstream_key}"}
            )
            events: list[dict[str, Any]] = []
            chunks: list[bytes] = []
            last_conn_err: Exception | None = None
            for delay in retry_delays:
                if delay > 0:
                    time.sleep(delay)
                try:
                    with self.http_client_factory() as client:
                        upstream_dispatched = True
                        with client.stream(
                            "POST",
                            spec["upstream_url"],
                            content=forward_raw,
                            headers=upstream_headers,
                        ) as resp:
                            last_conn_err = None
                            if resp.status_code != 200:
                                if resp.status_code >= 500 or resp.status_code == 408:
                                    self.ledger.mark_unknown_stream(
                                        request_id, f"HTTP_{resp.status_code}"
                                    )
                                else:
                                    self.ledger.abort_pre_http(
                                        request_id, f"HTTP_{resp.status_code}"
                                    )
                                return resp.status_code, b'{"error":"upstream non-200"}'
                            response_started = True
                            for line in resp.iter_lines():
                                chunks.append((line + "\n").encode("utf-8"))
                                if line.startswith("data: "):
                                    ds = line[6:].strip()
                                    if ds != "[DONE]":
                                        events.append(json.loads(ds))
                    break
                except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
                    if response_started:
                        raise
                    upstream_dispatched = False
                    last_conn_err = exc
            if last_conn_err is not None:
                self.ledger.abort_pre_http(request_id, type(last_conn_err).__name__)
                return 503, b'{"error":"upstream connect failed"}'
            usage = (
                parse_anthropic_sse_usage(events) if is_anthropic else parse_sse_chat_usage(events)
            )
            self.ledger.settle_request(request_id, model, usage)
            return 200, b"".join(chunks)
        except BudgetRefused as exc:
            if request_id:
                self.ledger.abort_pre_http(request_id, str(exc))
            return 409, json.dumps({"error": str(exc)}).encode("utf-8")
        except Exception as exc:
            if request_id:
                if upstream_dispatched or response_started:
                    self.ledger.mark_unknown_stream(request_id, type(exc).__name__)
                else:
                    self.ledger.abort_pre_http(request_id, type(exc).__name__)
            if upstream_dispatched or response_started:
                return 502, b'{"error":"upstream stream or header failure; reservation retained"}'
            return 500, json.dumps({"error": type(exc).__name__}).encode("utf-8")


def make_default_campaign_ledger(private_dir: Path) -> Ledger:
    """Open the canonical shared campaign ledger (.qfh-private/campaign/spend.sqlite3)."""
    db_path = private_dir / "campaign/spend.sqlite3"
    if db_path.exists():
        import sqlite3

        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT body FROM config WHERE id=1").fetchone()
        finally:
            conn.close()
        if row:
            policy = BudgetPolicy.model_validate_json(row[0])
            return Ledger(db_path, policy)
    cfg = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "configs/phase1.yaml").read_text(encoding="utf-8")
    )
    return Ledger(db_path, BudgetPolicy.model_validate(cfg["budget"]))
