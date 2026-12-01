"""Stage A spend guard: owner authority, sublimit ceiling, one relay path, strict SSE parsing.

The socket tests use real loopback sockets on both sides: an HTTP client talks to the guard's
listener, and the guard talks to a scripted fake provider bound to 127.0.0.1. Nothing leaves
the machine and every ledger is a synthetic file under the test's temporary directory.
"""

from __future__ import annotations

import copy
import json
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from qfh.budget import BudgetPolicy, BudgetRefused, Ledger, ProviderAdmission, StageAAuthority
from qfh_evo import guard as guard_module
from qfh_evo.guard import (
    ConcurrencyLimit,
    MultiRouteGuardProxy,
    StageASpendLedger,
    is_canonical_ledger_path,
    ledger_status,
    load_evo_roles_config,
    make_default_campaign_ledger,
    make_synthetic_ledger,
    open_campaign_ledger,
    open_existing_ledger,
    parse_anthropic_sse_usage,
    parse_sse_chat_usage,
    record_stage_a_authority,
)
from qfh_evo.systems import GuardSettings, load_systems_config

REPO_ROOT = Path(__file__).resolve().parents[2]
GLM_KEY = "fake-glm-key-for-tests-000000000000"
DS_KEY = "fake-deepseek-key-for-tests-0000000"
AUTHORITY = "Owner instruction recorded for an offline unit test only."


def _roles(upstream_port: int | None = None, **budget: Any) -> dict[str, Any]:
    roles = copy.deepcopy(load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml"))
    roles["stage_a_budget"].update(budget)
    if upstream_port is not None:
        for spec in roles["models"].values():
            route = (
                "/anthropic/v1/messages"
                if spec["transport"] == "anthropic-messages"
                else "/v1/chat/completions"
            )
            spec["upstream_url"] = f"http://127.0.0.1:{upstream_port}{route}"
    return roles


def _policy() -> BudgetPolicy:
    return BudgetPolicy(
        total_micro_cny=200_000_000,
        carry_micro_cny=100_000_000,
        carry_requests=500,
        carry_source_sha256="0" * 64,
        package_micro_cny=100_000_000,
        input_micro_cny_per_token=2,
        output_micro_cny_per_token=3,
        provider_context_tokens=131072,
        provider_max_output_tokens=16384,
        concurrency=4,
        max_requests_per_step=20,
    )


def _settings(**changes: Any) -> GuardSettings:
    base = load_systems_config().guard
    return base.model_copy(update={"connect_retry_delays_seconds": (0.0, 0.01), **changes})


def _stage_a(
    tmp_path: Path,
    roles: dict[str, Any] | None = None,
    *,
    campaign_id: str = "guard-unit",
    settings: GuardSettings | None = None,
    **kwargs: Any,
) -> StageASpendLedger:
    base = make_synthetic_ledger(tmp_path / "synthetic-spend.sqlite3", _policy())
    return StageASpendLedger(
        base, roles or _roles(), campaign_id, settings=settings or _settings(), **kwargs
    )


def _calls(ledger: StageASpendLedger) -> list[dict[str, Any]]:
    return ledger.base.snapshot()["calls"]


def _openai_lines(
    model: str,
    *,
    usage: dict[str, Any] | None = None,
    done: bool = True,
    error: bool = False,
) -> list[str]:
    usage = (
        usage
        if usage is not None
        else {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "total_tokens": 1200,
            "prompt_tokens_details": {"cached_tokens": 600},
        }
    )
    lines = [
        "data: "
        + json.dumps(
            {
                "id": "chat-1",
                "model": model,
                "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
            }
        ),
        "",
    ]
    if error:
        lines += ["data: " + json.dumps({"error": {"message": "upstream overloaded"}}), ""]
    lines += [
        "data: " + json.dumps({"id": "chat-1", "model": model, "choices": [], "usage": usage}),
        "",
    ]
    if done:
        lines += ["data: [DONE]", ""]
    return lines


def _anthropic_lines(model: str, *, stop: bool = True, output_tokens: int = 200) -> list[str]:
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "usage": {
                    "input_tokens": 400,
                    "cache_read_input_tokens": 600,
                    "cache_creation_input_tokens": 0,
                    "output_tokens": 0,
                },
            },
        },
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": output_tokens},
        },
    ]
    if stop:
        events.append({"type": "message_stop"})
    lines: list[str] = []
    for event in events:
        lines += ["event: " + event["type"], "data: " + json.dumps(event), ""]
    return lines


class FakeUpstream:
    """A scripted provider on a real loopback socket."""

    def __init__(self, behavior) -> None:
        self.behavior = behavior
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                self.close_connection = True
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                body = json.loads(raw)
                outer.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                outer.behavior(self, body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *_args: None  # type: ignore[method-assign]
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakeUpstream:
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def _start_chunked(handler: BaseHTTPRequestHandler, status: int = 200) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Transfer-Encoding", "chunked")
    handler.send_header("Connection", "close")
    handler.end_headers()


def _chunk(handler: BaseHTTPRequestHandler, text: str) -> None:
    data = text.encode("utf-8")
    handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
    handler.wfile.flush()


def _end_chunks(handler: BaseHTTPRequestHandler) -> None:
    handler.wfile.write(b"0\r\n\r\n")
    handler.wfile.flush()


def serve_sse(lines_for) -> Any:
    def behavior(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        _start_chunked(handler)
        for line in lines_for(handler, body):
            _chunk(handler, line + "\n")
        _end_chunks(handler)

    return behavior


def serve_status(status: int) -> Any:
    def behavior(handler: BaseHTTPRequestHandler, _body: dict[str, Any]) -> None:
        payload = json.dumps({"error": {"message": f"scripted {status}"}}).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(payload)

    return behavior


def _default_lines(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> list[str]:
    if "/anthropic/" in handler.path:
        return _anthropic_lines(body["model"])
    return _openai_lines(body["model"])


def _proxy(ledger: StageASpendLedger, tmp_path: Path, **kwargs: Any) -> MultiRouteGuardProxy:
    defaults: dict[str, Any] = {
        "ledger": ledger,
        "wire_dir": tmp_path / "wire",
        "allowed_models": {"glm-5.4", "glm-5.3-flash", "deepseek-flash"},
        "allowed_tools": {"archive_status", "validate_dsl"},
        "credentials": {"ZAI_CODING_CN_API_KEY": GLM_KEY, "DEEPSEEK_API_KEY": DS_KEY},
    }
    return MultiRouteGuardProxy(**{**defaults, **kwargs})


def _chat(model: str = "glm-5.4", **extra: Any) -> dict[str, Any]:
    return {"model": model, "messages": [{"role": "user", "content": "hi"}], **extra}


def _post(
    proxy: MultiRouteGuardProxy,
    body: dict[str, Any] | bytes,
    *,
    path: str = "/v1/chat/completions",
    headers: dict[str, str] | None = None,
    session: str = "orch",
) -> httpx.Response:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    url = proxy.base_url.removesuffix("/v1") + path
    send = (
        headers
        if headers is not None
        else {"x-qfh-relay-key": proxy.local_key, "x-qfh-session-id": session}
    )
    with httpx.Client(trust_env=False, timeout=20.0) as client:
        return client.post(url, content=raw, headers={"content-type": "application/json", **send})


def _wait_for(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")


# --------------------------------------------------------------------------------------
# Real loopback socket tests (the path that carries live requests)
# --------------------------------------------------------------------------------------


def test_socket_success_on_both_routes_and_relay_key_never_reaches_upstream(
    tmp_path: Path,
) -> None:
    with FakeUpstream(serve_sse(_default_lines)) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            glm = _post(proxy, _chat("glm-5.4"))
            # The DSH SDK presents the relay key as the DeepSeek API key on this route.
            deepseek = _post(
                proxy,
                _chat("deepseek-flash", max_tokens=64),
                path="/anthropic/v1/messages",
                headers={"x-api-key": proxy.local_key, "x-qfh-session-id": "worker-1"},
            )
            relay_key = proxy.local_key

    assert glm.status_code == 200 and "data: [DONE]" in glm.text
    assert deepseek.status_code == 200 and "message_stop" in deepseek.text
    assert [c["state"] for c in _calls(ledger)] == ["settled", "settled"]

    glm_seen, ds_seen = upstream.requests
    assert glm_seen["headers"]["authorization"] == f"Bearer {GLM_KEY}"
    assert ds_seen["headers"]["x-api-key"] == DS_KEY
    for seen in upstream.requests:
        assert relay_key not in json.dumps(seen)
        assert "x-qfh-relay-key" not in seen["headers"]
    assert glm_seen["body"]["stream"] is True
    assert glm_seen["body"]["stream_options"] == {"include_usage": True}
    assert ds_seen["body"]["max_tokens"] == 64

    summary = ledger.stage_a_spend_summary()
    assert summary["campaign_call_states"] == {"settled": 2}
    assert summary["campaign_cache_hit_rate"] == pytest.approx(0.6)


def test_socket_connect_failure_is_retried_then_released_as_pre_http_abort(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    dead_port = closed.getsockname()[1]
    closed.close()

    ledger = _stage_a(tmp_path, _roles(dead_port))
    with _proxy(ledger, tmp_path) as proxy:
        response = _post(proxy, _chat())

    assert response.status_code == 503
    (call,) = _calls(ledger)
    assert call["state"] == "aborted_pre_http"
    assert call["charged"] == 0
    assert ledger.stage_a_spend_summary()["stage_a_used_or_reserved_cny"] == 0.0
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line]
    failure = next(line for line in logged if line["event"] == "guard_upstream_connect_failed")
    assert failure["request_id"] == call["id"]
    assert failure["payload"]["attempts"] == 2


@pytest.mark.parametrize("status", [400, 429])
def test_socket_upstream_4xx_is_rejected_upstream_not_a_pre_http_abort(
    tmp_path: Path, status: int
) -> None:
    with FakeUpstream(serve_status(status)) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            refused = _post(proxy, _chat())
            # A provider refusal is not an unknown charge: Stage A stays open.
            upstream.behavior = serve_sse(_default_lines)
            after = _post(proxy, _chat())

    assert refused.status_code == status
    assert after.status_code == 200
    first, second = _calls(ledger)
    assert first["state"] == "rejected_upstream"
    assert first["charged"] == 0
    assert json.loads(first["detail"])["upstream_rejection"] == f"HTTP_{status}"
    assert second["state"] == "settled"
    assert len(upstream.requests) == 2, "a dispatched request is never retried"


def test_socket_upstream_500_is_unknown_and_blocks_until_the_owner_acknowledges(
    tmp_path: Path,
) -> None:
    with FakeUpstream(serve_status(500)) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            failed = _post(proxy, _chat())
            upstream.behavior = serve_sse(_default_lines)
            blocked = _post(proxy, _chat())

            (call,) = _calls(ledger)
            assert call["state"] == "unknown" and call["charged"] is None
            assert call["reserved"] > 0
            assert ledger.stage_a_spend_summary()["stage_a_blocking_call_ids"] == [call["id"]]

            record_stage_a_authority(
                ledger.base,
                providers=["glm_coding", "deepseek"],
                sublimit_micro_cny=65_000_000,
                authority=AUTHORITY,
                acknowledged_call_ids=[call["id"]],
            )
            resumed = _post(proxy, _chat())

    assert failed.status_code == 500
    assert blocked.status_code == 409
    assert "unresolved unknown charge" in blocked.json()["error"]["message"]
    assert resumed.status_code == 200
    states = [c["state"] for c in _calls(ledger)]
    assert states == ["unknown", "settled"]
    # The acknowledged reservation stays counted.
    assert _calls(ledger)[0]["reserved"] == call["reserved"]
    assert len(upstream.requests) == 2


def test_socket_mid_stream_drop_keeps_reservation_and_withholds_terminal_line(
    tmp_path: Path,
) -> None:
    def cut(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        _start_chunked(handler)
        for line in _openai_lines(body["model"])[:2]:
            _chunk(handler, line + "\n")
        # Return without the terminating chunk: the socket closes mid-body.

    with FakeUpstream(cut) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            response = _post(proxy, _chat())

    assert response.status_code == 200, "headers were already relayed"
    assert "[DONE]" not in response.text
    (call,) = _calls(ledger)
    assert call["state"] == "unknown"
    assert call["charged"] is None and call["reserved"] > 0
    assert json.loads(call["detail"])["stream_error"] in {"RemoteProtocolError", "ReadError"}


def test_socket_stream_that_ends_without_terminator_is_unknown(tmp_path: Path) -> None:
    behavior = serve_sse(lambda _h, body: _openai_lines(body["model"], done=False))
    with FakeUpstream(behavior) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            response = _post(proxy, _chat())

    assert "[DONE]" not in response.text
    (call,) = _calls(ledger)
    assert call["state"] == "unknown"
    assert json.loads(call["detail"])["stream_error"] == "ValueError"


def test_socket_client_disconnect_does_not_stop_settlement(tmp_path: Path) -> None:
    client_gone = threading.Event()

    def slow(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        lines = _openai_lines(body["model"])
        _start_chunked(handler)
        for line in lines[:2]:
            _chunk(handler, line + "\n")
        client_gone.wait(timeout=10)
        for line in ["data: " + json.dumps({"choices": [{"delta": {"content": "x" * 4096}}]})] * 40:
            _chunk(handler, line + "\n")
        for line in lines[2:]:
            _chunk(handler, line + "\n")
        _end_chunks(handler)

    with FakeUpstream(slow) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            raw = json.dumps(_chat()).encode()
            port = int(proxy.base_url.split(":")[2].split("/")[0])
            client = socket.create_connection(("127.0.0.1", port), timeout=10)
            client.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                + f"x-qfh-relay-key: {proxy.local_key}\r\n".encode()
                + f"Content-Length: {len(raw)}\r\n\r\n".encode()
                + raw
            )
            assert client.recv(64).startswith(b"HTTP/1.0 200")
            client.close()
            client_gone.set()
            _wait_for(lambda: [c["state"] for c in _calls(ledger)] == ["settled"])

    (call,) = _calls(ledger)
    assert call["charged"] == 1000 * 4 + 200 * 16
    assert (tmp_path / "wire" / call["id"] / "result.json").is_file()


def test_socket_tool_allowlist_rejection_never_reaches_the_ledger_or_upstream(
    tmp_path: Path,
) -> None:
    def tool(name: str) -> dict[str, Any]:
        return {"type": "function", "function": {"name": name, "parameters": {}}}

    with FakeUpstream(serve_sse(_default_lines)) as upstream:
        ledger = _stage_a(tmp_path, _roles(upstream.port))
        with _proxy(ledger, tmp_path) as proxy:
            unapproved = _post(proxy, _chat(tools=[tool("archive_status"), tool("bash")]))
            server_tool = _post(proxy, _chat(tools=[{"type": "web_search", "web_search": {}}]))
            anthropic_server_tool = _post(
                proxy,
                _chat("deepseek-flash", tools=[{"type": "web_search_20250305", "name": "search"}]),
                path="/anthropic/v1/messages",
                headers={"x-api-key": proxy.local_key},
            )
            malformed = _post(proxy, _chat(tools="archive_status"))
            assert not _calls(ledger) and not upstream.requests
            approved = _post(proxy, _chat(tools=[tool("archive_status"), tool("validate_dsl")]))

    for response in (unapproved, server_tool, anthropic_server_tool, malformed):
        assert response.status_code == 409
    assert "unapproved tool" in unapproved.json()["error"]["message"]
    assert approved.status_code == 200
    assert [c["state"] for c in _calls(ledger)] == ["settled"]
    assert len(upstream.requests) == 1


def test_socket_rejects_bad_credentials_routes_sizes_and_bodies_without_a_ledger_row(
    tmp_path: Path,
) -> None:
    with FakeUpstream(serve_sse(_default_lines)) as upstream:
        ledger = _stage_a(
            tmp_path, _roles(upstream.port), settings=_settings(max_request_bytes=4096)
        )
        with _proxy(ledger, tmp_path) as proxy:
            no_key = _post(proxy, _chat(), headers={})
            wrong_key = _post(proxy, _chat(), headers={"Authorization": "Bearer sk-not-the-key"})
            upstream_key = _post(proxy, _chat(), headers={"Authorization": f"Bearer {GLM_KEY}"})
            wrong_route = _post(proxy, _chat(), path="/v1/embeddings")
            too_large = _post(proxy, _chat(messages=[{"role": "user", "content": "x" * 8192}]))
            empty = _post(proxy, b"")
            not_json = _post(proxy, b"{not json")
            not_object = _post(proxy, b"[1, 2]")
            other_model = _post(proxy, _chat("deepseek-v4-pro"))
            two_choices = _post(proxy, _chat(n=2))
            bad_max = _post(proxy, _chat(max_tokens="many"))

    assert [r.status_code for r in (no_key, wrong_key, upstream_key)] == [401, 401, 401]
    assert wrong_route.status_code == 404
    assert too_large.status_code == 413
    assert empty.status_code == 411
    assert not_json.status_code == 400 and not_object.status_code == 400
    assert [r.status_code for r in (other_model, two_choices, bad_max)] == [409, 409, 409]
    assert not _calls(ledger)
    assert not upstream.requests


def test_socket_bounded_wait_queue_serves_a_request_once_a_slot_frees(tmp_path: Path) -> None:
    release = threading.Event()
    first_in = threading.Event()

    def hold_first(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        if not first_in.is_set():
            first_in.set()
            release.wait(timeout=10)
        serve_sse(_default_lines)(handler, body)

    with FakeUpstream(hold_first) as upstream:
        ledger = _stage_a(
            tmp_path,
            _roles(upstream.port, max_concurrency=1),
            settings=_settings(concurrency_wait_seconds=10.0, concurrency_poll_seconds=0.02),
        )
        with _proxy(ledger, tmp_path) as proxy:
            results: dict[str, int] = {}

            def call(name: str) -> None:
                results[name] = _post(proxy, _chat(), session=name).status_code

            first = threading.Thread(target=call, args=("first",))
            first.start()
            assert first_in.wait(timeout=10)
            second = threading.Thread(target=call, args=("second",))
            second.start()
            _wait_for(lambda: proxy._waiters == 1)
            assert len(_calls(ledger)) == 1, "the queued request holds no reservation yet"
            release.set()
            first.join(timeout=20)
            second.join(timeout=20)
            assert proxy._waiters == 0

    assert results == {"first": 200, "second": 200}
    assert [c["state"] for c in _calls(ledger)] == ["settled", "settled"]


def test_socket_wait_queue_times_out_and_overflows_with_409(tmp_path: Path) -> None:
    release = threading.Event()
    first_in = threading.Event()

    def hold(handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        first_in.set()
        release.wait(timeout=10)
        serve_sse(_default_lines)(handler, body)

    with FakeUpstream(hold) as upstream:
        roles = _roles(upstream.port, max_concurrency=1)
        ledger = _stage_a(
            tmp_path,
            roles,
            settings=_settings(concurrency_wait_seconds=0.15, concurrency_poll_seconds=0.02),
        )
        with _proxy(ledger, tmp_path) as proxy:
            holder = threading.Thread(target=lambda: _post(proxy, _chat()))
            holder.start()
            assert first_in.wait(timeout=10)
            timed_out = _post(proxy, _chat())

            no_queue = StageASpendLedger(
                ledger.base,
                roles,
                "guard-unit",
                settings=_settings(concurrency_wait_seconds=10.0, concurrency_wait_queue=0),
            )
            with _proxy(no_queue, tmp_path) as second_proxy:
                overflow = _post(second_proxy, _chat())
            release.set()
            holder.join(timeout=20)

    assert timed_out.status_code == 409
    assert "no slot freed" in timed_out.json()["error"]["message"]
    assert overflow.status_code == 409
    assert "wait queue is full" in overflow.json()["error"]["message"]
    assert [c["state"] for c in _calls(ledger)] == ["settled"]


# --------------------------------------------------------------------------------------
# One relay implementation behind both transports
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scenario", "status", "state"),
    [
        ("ok", 200, "settled"),
        ("http_429", 429, "rejected_upstream"),
        ("http_500", 500, "unknown"),
        ("no_done", 502, "unknown"),
        ("stream_error", 502, "unknown"),
        ("null_details", 200, "settled"),
    ],
)
def test_in_process_transport_runs_the_same_relay(
    tmp_path: Path, scenario: str, status: int, state: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        if scenario.startswith("http_"):
            return httpx.Response(int(scenario[5:]), json={"error": "scripted"})
        usage = None
        if scenario == "null_details":
            usage = {"prompt_tokens": 50, "completion_tokens": 5, "prompt_tokens_details": None}
        lines = _openai_lines(
            model, usage=usage, done=scenario != "no_done", error=scenario == "stream_error"
        )
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content="\n".join(lines).encode()
        )

    ledger = _stage_a(tmp_path)
    proxy = _proxy(
        ledger,
        tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        bind_server=False,
    )
    got, body = proxy.dispatch_inprocess(json.dumps(_chat()).encode(), relay_key=proxy.local_key)

    assert got == status
    (call,) = _calls(ledger)
    assert call["state"] == state
    if state == "settled":
        assert b"[DONE]" in body
    else:
        assert b"[DONE]" not in body
    assert MultiRouteGuardProxy.dispatch_inprocess is not None
    # Both transports call the single private relay; neither carries its own copy.
    source = Path(guard_module.__file__).read_text(encoding="utf-8")
    assert source.count("self.ledger.settle_request(") == 1
    assert source.count("def _relay(") == 1


def test_in_process_transport_refuses_a_wrong_relay_key(tmp_path: Path) -> None:
    ledger = _stage_a(tmp_path)
    proxy = _proxy(ledger, tmp_path, bind_server=False)
    status, _ = proxy.dispatch_inprocess(json.dumps(_chat()).encode(), relay_key="sk-wrong")
    assert status == 401
    assert not _calls(ledger)


def test_guard_requires_an_explicit_tool_allowlist_and_known_models(tmp_path: Path) -> None:
    ledger = _stage_a(tmp_path)
    with pytest.raises(ValueError, match="allowed_tools"):
        _proxy(ledger, tmp_path, allowed_tools=None, bind_server=False)
    with pytest.raises(ValueError, match="allowed_tools"):
        _proxy(ledger, tmp_path, allowed_tools="archive_status", bind_server=False)
    with pytest.raises(ValueError, match="allowed_models"):
        _proxy(ledger, tmp_path, allowed_models={"gpt-4o"}, bind_server=False)


def test_output_cap_is_clamped_to_the_model_maximum(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="\n".join(_openai_lines(body["model"])).encode(),
        )

    ledger = _stage_a(tmp_path)
    proxy = _proxy(
        ledger,
        tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        bind_server=False,
    )
    status, _ = proxy.dispatch_inprocess(
        json.dumps(_chat(max_completion_tokens=10_000_000)).encode(), relay_key=proxy.local_key
    )
    assert status == 200
    assert seen[0]["max_tokens"] == 32768 and seen[0]["max_completion_tokens"] == 32768
    assert json.loads(_calls(ledger)[0]["detail"])["requested_max_tokens"] == 32768


# --------------------------------------------------------------------------------------
# SSE usage parsing
# --------------------------------------------------------------------------------------


def test_parse_sse_chat_usage_accepts_null_missing_and_alternate_cache_fields() -> None:
    base = {"prompt_tokens": 100, "completion_tokens": 7}
    assert (
        parse_sse_chat_usage([{"usage": {**base, "prompt_tokens_details": None}}]).model_dump()[
            "input_cached"
        ]
        == 0
    )
    assert parse_sse_chat_usage([{"usage": base}]).input_uncached == 100
    alternate = parse_sse_chat_usage([{"usage": {**base, "prompt_cache_hit_tokens": 40}}])
    assert (alternate.input_cached, alternate.input_uncached, alternate.output) == (40, 60, 7)
    nested = parse_sse_chat_usage(
        [{"usage": {**base, "prompt_tokens_details": {"cached_tokens": 999}}}]
    )
    assert (nested.input_cached, nested.input_uncached) == (100, 0), "cached is clamped to prompt"
    null_cached = parse_sse_chat_usage(
        [{"usage": {**base, "prompt_tokens_details": {"cached_tokens": None}}}]
    )
    assert null_cached.input_cached == 0


@pytest.mark.parametrize(
    ("events", "done_seen", "message"),
    [
        ([{"usage": {"prompt_tokens": 1, "completion_tokens": 1}}], False, "no \\[DONE\\]"),
        ([{"choices": []}], True, "omitted usage"),
        (
            [{"error": {"message": "x"}}, {"usage": {"prompt_tokens": 1, "completion_tokens": 1}}],
            True,
            "error event",
        ),
        ([{"usage": {"prompt_tokens": None, "completion_tokens": 1}}], True, "prompt_tokens"),
        ([{"usage": {"prompt_tokens": 5, "completion_tokens": -1}}], True, "completion_tokens"),
        ([{"usage": {"prompt_tokens": True, "completion_tokens": 1}}], True, "prompt_tokens"),
    ],
)
def test_parse_sse_chat_usage_rejects_incomplete_or_error_streams(
    events: list[dict[str, Any]], done_seen: bool, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        parse_sse_chat_usage(events, done_seen=done_seen)


def test_parse_anthropic_sse_usage_requires_a_complete_non_error_stream() -> None:
    def events(lines: list[str]) -> list[dict[str, Any]]:
        return [json.loads(line[6:]) for line in lines if line.startswith("data: ")]

    complete = events(_anthropic_lines("deepseek-flash"))
    usage = parse_anthropic_sse_usage(complete)
    assert (usage.input_uncached, usage.input_cached, usage.output) == (400, 600, 200)

    with pytest.raises(ValueError, match="incomplete"):
        parse_anthropic_sse_usage(events(_anthropic_lines("deepseek-flash", stop=False)))
    with pytest.raises(ValueError, match="incomplete"):
        parse_anthropic_sse_usage([e for e in complete if e["type"] != "message_start"])
    with pytest.raises(ValueError, match="incomplete"):
        parse_anthropic_sse_usage([e for e in complete if e["type"] != "message_delta"])
    with pytest.raises(ValueError, match="error event"):
        parse_anthropic_sse_usage(
            [*complete[:2], {"type": "error", "error": {"type": "overloaded_error"}}, *complete[2:]]
        )
    billed_tool = copy.deepcopy(complete)
    billed_tool[2]["usage"]["server_tool_use"] = {"web_search_requests": 1}
    with pytest.raises(ValueError, match="server tool"):
        parse_anthropic_sse_usage(billed_tool)


def test_anthropic_stream_without_message_stop_is_unknown_in_the_ledger(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="\n".join(_anthropic_lines(model, stop=False)).encode(),
        )

    ledger = _stage_a(tmp_path)
    proxy = _proxy(
        ledger,
        tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        bind_server=False,
    )
    status, body = proxy.dispatch_inprocess(
        json.dumps(_chat("deepseek-flash")).encode(),
        relay_key=proxy.local_key,
        path="/anthropic/v1/messages",
    )
    assert status == 502 and b"message_stop" not in body
    assert _calls(ledger)[0]["state"] == "unknown"


# --------------------------------------------------------------------------------------
# Owner authority inside reserve_request
# --------------------------------------------------------------------------------------


def _reserve(ledger: StageASpendLedger, request_id: str, model: str = "glm-5.4") -> int:
    return ledger.reserve_request(request_id, f"evo:{ledger.campaign_id}:{model}:s", model, 100, 64)


def test_provider_check_and_reservation_share_a_write_transaction(tmp_path: Path, monkeypatch):
    ledger = _stage_a(tmp_path)
    actual_admission = Ledger.provider_admission
    statements = []

    def trace_admission(db):
        assert db.in_transaction
        # The provider control cannot change between this read and the pending reservation.
        with sqlite3.connect(ledger.base.path, timeout=0) as operator:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                operator.execute("BEGIN IMMEDIATE")
        db.set_trace_callback(statements.append)
        return actual_admission(db)

    monkeypatch.setattr(Ledger, "provider_admission", staticmethod(trace_admission))
    _reserve(ledger, "atomic")
    insert = next(
        (i for i, sql in enumerate(statements) if sql.startswith("INSERT INTO calls")), None
    )
    assert insert is not None
    assert not {"COMMIT", "ROLLBACK"}.intersection(statements[:insert])


def test_reserve_request_enforces_provider_admission_and_stage_a_authority(tmp_path: Path) -> None:
    roles = _roles(max_concurrency=10)
    ledger = _stage_a(tmp_path, roles)
    strict = StageASpendLedger(
        ledger.base, roles, "guard-unit", settings=_settings(), require_recorded_authority=True
    )

    _reserve(ledger, "free")
    with pytest.raises(BudgetRefused, match="no Stage A authority is recorded"):
        _reserve(strict, "strict-0")

    admitted = ledger.base.set_provider_admission(
        ProviderAdmission(providers=["glm_coding"], authority=AUTHORITY)
    )
    _reserve(ledger, "glm-1")
    with pytest.raises(BudgetRefused, match="provider disabled by the owner"):
        _reserve(ledger, "ds-1", "deepseek-flash")

    ledger.check_admission(["glm-5.4"])
    paused = ledger.base.set_provider_admission(
        ProviderAdmission(providers=[], authority="safely paused and gracefully quit all services"),
        expected_revision=admitted["revision"],
    )
    with pytest.raises(BudgetRefused, match="provider disabled by the owner"):
        _reserve(ledger, "paused")
    assert "paused" not in {call["id"] for call in _calls(ledger)}

    # Appending an optional authority (e.g. to acknowledge a charge) cannot resume a pause.
    authority = record_stage_a_authority(
        ledger.base,
        providers=["glm_coding", "deepseek"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
    )
    assert authority["admission_revision"] == paused["revision"]
    for mode in (ledger, strict):
        with pytest.raises(BudgetRefused, match=f"provider admission {paused['revision']}"):
            mode.check_admission(["glm-5.4"])
        with pytest.raises(BudgetRefused, match=f"provider admission {paused['revision']}"):
            _reserve(mode, "still-paused")
    # A provider control may explicitly resume one provider.
    glm_only = ledger.base.set_provider_admission(
        ProviderAdmission(providers=["glm_coding"], authority="switch Stage A testing to GLM only"),
        expected_revision=paused["revision"],
    )
    for mode in (ledger, strict):
        _reserve(mode, f"glm-{mode.require_recorded_authority}")
        with pytest.raises(BudgetRefused, match=f"provider admission {glm_only['revision']}"):
            _reserve(mode, "ds-3", "deepseek-flash")
    detail = json.loads(_calls(ledger)[-1]["detail"])
    assert detail["stage_a_authority_revision"] == authority["revision"]
    assert detail["provider_admission_revision"] == glm_only["revision"]
    assert detail["provider"] == "glm_coding"


def test_optional_strict_authority_further_restricts_admitted_providers(tmp_path: Path) -> None:
    roles = _roles(max_concurrency=10)
    ledger = _stage_a(tmp_path, roles)
    live_like = StageASpendLedger(
        ledger.base, roles, "guard-unit", settings=_settings(), require_recorded_authority=True
    )
    authority = record_stage_a_authority(
        ledger.base, providers=["glm_coding"], sublimit_micro_cny=40_000_000, authority=AUTHORITY
    )
    wider = ledger.base.set_provider_admission(
        ProviderAdmission(
            providers=["glm_coding", "deepseek"], authority="both providers for another package"
        )
    )
    assert wider["revision"] > authority["revision"]

    _reserve(ledger, "ds-default", "deepseek-flash")
    _reserve(live_like, "glm-strict")
    with pytest.raises(BudgetRefused, match=f"Stage A authority {authority['revision']}"):
        _reserve(live_like, "ds-strict", "deepseek-flash")
    assert live_like.sublimit_micro_cny == 40_000_000, "the recorded sublimit still binds"
    record_stage_a_authority(
        ledger.base,
        providers=["glm_coding"],
        sublimit_micro_cny=100_000_000,
        authority=AUTHORITY,
        expected_revision=authority["revision"],
    )
    strict_override = StageASpendLedger(
        ledger.base,
        roles,
        "strict",
        sublimit_micro_cny=120_000_000,
        require_recorded_authority=True,
    )
    assert strict_override.sublimit_micro_cny == 65_000_000


def test_check_admission_applies_the_owner_controls_without_reserving(tmp_path: Path) -> None:
    roles = _roles(max_concurrency=10)
    ledger = _stage_a(tmp_path, roles)
    live_like = StageASpendLedger(
        ledger.base, roles, "guard-unit", settings=_settings(), require_recorded_authority=True
    )
    profile = ["glm-5.4", "deepseek-flash"]

    ledger.check_admission(profile)  # a synthetic ledger without control records
    with pytest.raises(BudgetRefused, match="no Stage A authority is recorded"):
        live_like.check_admission(profile)
    with pytest.raises(BudgetRefused, match="unauthorized model"):
        ledger.check_admission(["not-a-model"])

    first = record_stage_a_authority(
        ledger.base, providers=["glm_coding"], sublimit_micro_cny=65_000_000, authority=AUTHORITY
    )
    live_like.check_admission(["glm-5.4"])
    with pytest.raises(BudgetRefused, match="provider disabled by the owner"):
        live_like.check_admission(profile)
    assert _calls(ledger) == [], "the check reserves nothing"

    # An unknown charge closes the launch until the owner acknowledges that exact call.
    _reserve(live_like, "lost")
    live_like.mark_unknown_stream("lost", "ReadTimeout")
    with pytest.raises(BudgetRefused, match="unresolved unknown charge"):
        live_like.check_admission(["glm-5.4"])
    record_stage_a_authority(
        ledger.base,
        providers=["glm_coding"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        acknowledged_call_ids=["lost"],
        expected_revision=first["revision"],
    )
    live_like.check_admission(["glm-5.4"])
    assert [c["id"] for c in _calls(ledger)] == ["lost"]


def test_stage_a_authority_record_is_append_only_idempotent_and_revision_checked(
    tmp_path: Path,
) -> None:
    ledger = _stage_a(tmp_path)
    first = record_stage_a_authority(
        ledger.base, providers=["glm_coding"], sublimit_micro_cny=40_000_000, authority=AUTHORITY
    )
    same = record_stage_a_authority(
        ledger.base, providers=["glm_coding"], sublimit_micro_cny=40_000_000, authority=AUTHORITY
    )
    assert same["revision"] == first["revision"], "an identical record is not appended twice"

    with pytest.raises(ValueError, match="Stage A authority changed"):
        record_stage_a_authority(
            ledger.base, providers=[], sublimit_micro_cny=1_000_000, authority=AUTHORITY
        )
    second = record_stage_a_authority(
        ledger.base,
        providers=[],
        sublimit_micro_cny=1_000_000,
        authority=AUTHORITY,
        expected_revision=first["revision"],
    )
    assert second["revision"] == first["revision"] + 1

    with pytest.raises(ValueError, match="cumulative ceiling"):
        record_stage_a_authority(
            ledger.base,
            providers=[],
            sublimit_micro_cny=200_000_001,
            authority=AUTHORITY,
            expected_revision=second["revision"],
        )
    with pytest.raises(ValueError, match="not a Stage A call"):
        record_stage_a_authority(
            ledger.base,
            providers=[],
            sublimit_micro_cny=1_000_000,
            authority=AUTHORITY + " again",
            acknowledged_call_ids=["no-such-call"],
            expected_revision=second["revision"],
        )
    with pytest.raises(ValueError):
        StageAAuthority(providers=["glm_coding", "glm_coding"], sublimit_micro_cny=1, authority="x")
    with pytest.raises(ValueError):
        StageAAuthority(providers=["openai"], sublimit_micro_cny=1, authority=AUTHORITY)

    db = sqlite3.connect(ledger.base.path)
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        db.execute("UPDATE config SET body='{}' WHERE id=?", (first["revision"],))
    with pytest.raises(sqlite3.DatabaseError, match="append only"):
        db.execute("DELETE FROM config WHERE id=?", (first["revision"],))
    assert db.execute("SELECT COUNT(*) FROM config").fetchone()[0] == 3


def test_unknown_charge_blocks_stage_a_until_that_exact_call_is_acknowledged(
    tmp_path: Path,
) -> None:
    ledger = _stage_a(tmp_path)
    _reserve(ledger, "lost-1")
    ledger.mark_unknown_stream("lost-1", "ReadTimeout")
    with pytest.raises(BudgetRefused, match="unresolved unknown charge"):
        _reserve(ledger, "next")

    first = record_stage_a_authority(
        ledger.base,
        providers=["glm_coding", "deepseek"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        acknowledged_call_ids=["lost-1"],
    )
    _reserve(ledger, "after-ack")

    # A new unknown charge blocks again; the earlier acknowledgement does not cover it.
    ledger.mark_unknown_stream("after-ack", "ReadError")
    with pytest.raises(BudgetRefused, match="after-ack"):
        _reserve(ledger, "blocked-again")
    record_stage_a_authority(
        ledger.base,
        providers=["glm_coding", "deepseek"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        acknowledged_call_ids=["lost-1", "after-ack"],
        expected_revision=first["revision"],
    )
    _reserve(ledger, "open-again")
    summary = ledger.stage_a_spend_summary()
    assert summary["stage_a_blocking_call_ids"] == []
    assert summary["campaign_call_states"] == {"unknown": 2, "pending": 1}

    # A non-Stage-A unknown call can not be acknowledged through the Stage A record.
    ledger.base._reserve("historical", "old-step", datetime.now(UTC), 1000, provider="deepseek")
    ledger.base.unknown("historical", "pre-existing")
    with pytest.raises(ValueError, match="not a Stage A call"):
        record_stage_a_authority(
            ledger.base,
            providers=["glm_coding"],
            sublimit_micro_cny=65_000_000,
            authority=AUTHORITY,
            acknowledged_call_ids=["historical"],
            expected_revision=first["revision"] + 1,
        )


def test_explicit_or_configured_sublimit_governs_all_stage_a_reservations(tmp_path: Path) -> None:
    roles = _roles()
    base = make_synthetic_ledger(tmp_path / "synthetic-spend.sqlite3", _policy())
    configured = 65_000_000

    assert StageASpendLedger(base, roles, "c").sublimit_micro_cny == configured
    raised = StageASpendLedger(base, roles, "c", sublimit_micro_cny=201_000_000)
    assert raised.sublimit_micro_cny == 201_000_000
    tightened = StageASpendLedger(base, roles, "c", sublimit_micro_cny=5_000_000)
    assert tightened.sublimit_micro_cny == 5_000_000
    with pytest.raises(ValueError, match="positive"):
        StageASpendLedger(base, roles, "c", sublimit_micro_cny=0)

    record_stage_a_authority(
        base, providers=["glm_coding"], sublimit_micro_cny=2_000_000, authority=AUTHORITY
    )
    assert raised.sublimit_micro_cny == 201_000_000
    assert tightened.sublimit_micro_cny == 5_000_000
    assert StageASpendLedger(base, roles, "c").sublimit_micro_cny == configured
    strict = StageASpendLedger(base, roles, "c", require_recorded_authority=True)
    assert strict.sublimit_micro_cny == 2_000_000
    summary = raised.stage_a_spend_summary()
    assert summary["stage_a_sublimit_cny"] == 201.0
    assert summary["stage_a_sublimit_configured_cny"] == 65.0
    assert summary["stage_a_sublimit_recorded_cny"] == 2.0
    assert summary["stage_a_sublimit_requested_cny"] == 201.0

    # 2 CNY admits three ~0.54 CNY reservations and refuses the fourth.
    for index in range(3):
        raised.reserve_request(f"r{index}", "evo:c:glm-5.4:s", "glm-5.4", 100, 32768)
        raised.settle_request(
            f"r{index}",
            "glm-5.4",
            parse_sse_chat_usage([{"usage": {"prompt_tokens": 4096, "completion_tokens": 32768}}]),
        )
    next_campaign = StageASpendLedger(base, roles, "next", sublimit_micro_cny=2_000_000)
    with pytest.raises(BudgetRefused, match="2 CNY sublimit"):
        next_campaign.reserve_request("r3", "evo:next:glm-5.4:s", "glm-5.4", 100, 32768)
    raised.reserve_request("r3", "evo:c:glm-5.4:s", "glm-5.4", 100, 32768)

    # The cumulative policy still includes earlier, non-Stage-A spend and the carry.
    remaining = base.snapshot()["remaining_unreserved_micro_cny"]
    base._reserve("historical", "old-step", datetime.now(UTC), remaining, provider="glm_coding")
    with pytest.raises(BudgetRefused, match="200 CNY cumulative"):
        raised.reserve_request("r4", "evo:c:glm-5.4:s", "glm-5.4", 100, 32768)


def test_reservation_is_a_worst_case_bound_on_the_wire_body(tmp_path: Path) -> None:
    ledger = _stage_a(tmp_path)
    bound = ledger.settings.reservation

    small_in, small_out, small = ledger.reservation_for("glm-5.4", 100, 1)
    assert small_in == bound.input_floor_tokens
    assert small_out == bound.output_floor_tokens
    assert small == small_in * 4 + small_out * 16

    body_bytes = 300_000
    tokens, out, reservation = ledger.reservation_for("glm-5.4", body_bytes, 32768)
    assert tokens == body_bytes + bound.input_overhead_tokens, "one token per byte plus overhead"
    assert reservation == tokens * 4 + 32768 * 16
    assert out == 32768

    capped, _, _ = ledger.reservation_for("glm-5.4", 5_000_000, 32768)
    assert capped == 1_048_576, "never more than the model context window"
    _, capped_out, _ = ledger.reservation_for("glm-5.4", 100, 10_000_000)
    assert capped_out == 32768


def test_charge_above_reservation_is_recorded_and_latches_stage_a_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        huge = {"prompt_tokens": 900_000, "completion_tokens": 10}
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="\n".join(_openai_lines(model, usage=huge)).encode(),
        )

    ledger = _stage_a(tmp_path)
    proxy = _proxy(
        ledger,
        tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        bind_server=False,
    )
    raw = json.dumps(_chat(max_tokens=256)).encode()
    status, body = proxy.dispatch_inprocess(raw, relay_key=proxy.local_key)
    assert status == 200 and b"[DONE]" in body

    (call,) = _calls(ledger)
    detail = json.loads(call["detail"])
    charge = 900_000 * 4 + 10 * 16
    assert call["state"] == "settled" and call["charged"] == charge
    assert call["reserved"] == charge, "the whole charge is counted"
    assert detail["reservation_exceeded"] is True
    assert detail["reserved_before_overrun_micro_cny"] < charge
    assert ledger.stage_a_spend_summary()["stage_a_blocking_call_ids"] == [call["id"]]

    blocked, _ = proxy.dispatch_inprocess(raw, relay_key=proxy.local_key)
    assert blocked == 409
    record_stage_a_authority(
        ledger.base,
        providers=["glm_coding"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        acknowledged_call_ids=[call["id"]],
    )
    # The latch opens only for the acknowledged call; the next overrun latches again.
    reopened, _ = proxy.dispatch_inprocess(raw, relay_key=proxy.local_key)
    assert reopened == 200
    again, _ = proxy.dispatch_inprocess(raw, relay_key=proxy.local_key)
    assert again == 409

    events = [json.loads(line)["event"] for line in capsys.readouterr().err.splitlines() if line]
    assert events.count("stage_a_reservation_exceeded") == 2


def test_stale_pending_rows_become_unknown_and_keep_their_reservation(tmp_path: Path) -> None:
    ledger = _stage_a(tmp_path, _roles(max_concurrency=4))
    for request_id in ("dead-pid", "reused-pid", "legacy", "live"):
        _reserve(ledger, request_id)
    reserved_before = ledger.stage_a_spend_summary()["stage_a_used_or_reserved_cny"]

    finished = subprocess.Popen([sys.executable, "-c", "pass"])
    finished.wait()
    db = sqlite3.connect(ledger.base.path)
    for request_id, patch in {
        "dead-pid": {"guard_pid": finished.pid, "guard_started": 1.0},
        "reused-pid": {"guard_started": 12345.0},
        "legacy": {"guard_pid": None, "guard_started": None},
    }.items():
        detail = json.loads(
            db.execute("SELECT detail FROM calls WHERE id=?", (request_id,)).fetchone()[0]
        )
        detail.update(patch)
        db.execute("UPDATE calls SET detail=? WHERE id=?", (json.dumps(detail), request_id))
    db.commit()
    db.close()

    assert ledger.sweep_stale_pending() == ["dead-pid", "reused-pid"]
    states = {c["id"]: c["state"] for c in _calls(ledger)}
    assert states == {
        "dead-pid": "unknown",
        "reused-pid": "unknown",
        "legacy": "pending",
        "live": "pending",
    }
    swept = next(c for c in _calls(ledger) if c["id"] == "dead-pid")
    assert swept["charged"] is None and swept["reserved"] > 0
    assert json.loads(swept["detail"])["swept_reason"] == "guard_process_gone"
    assert ledger.stage_a_spend_summary()["stage_a_used_or_reserved_cny"] == reserved_before

    later = datetime.now(UTC) + timedelta(seconds=ledger.settings.stale_pending_seconds + 1)
    assert ledger.sweep_stale_pending(now=later) == ["legacy", "live"]
    assert {c["state"] for c in _calls(ledger)} == {"unknown"}
    assert ledger.stage_a_spend_summary()["stage_a_used_or_reserved_cny"] == reserved_before
    assert ledger.sweep_stale_pending(now=later) == [], "the sweep is idempotent"


def test_guard_start_sweeps_abandoned_leases_so_they_stop_blocking_concurrency(
    tmp_path: Path,
) -> None:
    ledger = _stage_a(tmp_path, _roles(max_concurrency=2))
    _reserve(ledger, "abandoned-1")
    _reserve(ledger, "abandoned-2")
    with pytest.raises(ConcurrencyLimit):
        _reserve(ledger, "third")

    db = sqlite3.connect(ledger.base.path)
    for request_id in ("abandoned-1", "abandoned-2"):
        detail = json.loads(
            db.execute("SELECT detail FROM calls WHERE id=?", (request_id,)).fetchone()[0]
        )
        detail["guard_started"] = 1.0
        db.execute("UPDATE calls SET detail=? WHERE id=?", (json.dumps(detail), request_id))
    db.commit()
    db.close()

    proxy = _proxy(ledger, tmp_path, bind_server=False)
    assert proxy.swept_on_start == ["abandoned-1", "abandoned-2"]
    # The concurrency slots are free; the retained exposure now needs the owner's acknowledgement.
    with pytest.raises(BudgetRefused, match="unresolved unknown charge"):
        _reserve(ledger, "after-restart")
    record_stage_a_authority(
        ledger.base,
        providers=["glm_coding"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        acknowledged_call_ids=["abandoned-1", "abandoned-2"],
    )
    _reserve(ledger, "after-acknowledgement")


def test_closing_a_call_twice_never_changes_a_final_state(tmp_path: Path) -> None:
    ledger = _stage_a(tmp_path)
    _reserve(ledger, "a")
    ledger.reject_upstream("a", "HTTP_429")
    ledger.abort_pre_http("a", "late")
    ledger.mark_unknown_stream("a", "late")
    (call,) = _calls(ledger)
    assert call["state"] == "rejected_upstream"
    usage = parse_sse_chat_usage([{"usage": {"prompt_tokens": 1, "completion_tokens": 1}}])
    with pytest.raises(ValueError, match="rejected_upstream"):
        ledger.settle_request("a", "glm-5.4", usage)
    with pytest.raises(ValueError, match="unknown request_id"):
        ledger.settle_request("missing", "glm-5.4", usage)
    with pytest.raises(BudgetRefused, match="duplicate request_id"):
        _reserve(ledger, "a")
    with pytest.raises(BudgetRefused, match="unauthorized model"):
        ledger.reserve_request("b", "evo:c:x:s", "gpt-4o", 10, 10)


# --------------------------------------------------------------------------------------
# The canonical ledger must pre-exist; synthetic ledgers are explicit
# --------------------------------------------------------------------------------------


def test_live_modes_never_create_or_reset_the_campaign_ledger(tmp_path: Path) -> None:
    private = tmp_path / "fresh-private"
    for opener in (open_campaign_ledger, make_default_campaign_ledger):
        with pytest.raises(BudgetRefused, match="never create"):
            opener(private)
    assert not private.exists(), "a refused open leaves no file or folder behind"

    canonical = private / "campaign" / "spend.sqlite3"
    assert is_canonical_ledger_path(canonical)
    with pytest.raises(ValueError, match="canonical campaign ledger path"):
        make_synthetic_ledger(canonical, _policy())
    assert not canonical.exists()

    not_a_ledger = tmp_path / "campaign" / "spend.sqlite3"
    not_a_ledger.parent.mkdir()
    sqlite3.connect(not_a_ledger).close()
    with pytest.raises(BudgetRefused, match="not a campaign ledger"):
        open_existing_ledger(not_a_ledger)


def test_existing_ledger_is_opened_with_its_saved_policy_and_history(tmp_path: Path) -> None:
    path = tmp_path / "elsewhere" / "ledger.sqlite3"
    original = make_synthetic_ledger(path, _policy())
    original._reserve("old-call", "old-step", datetime.now(UTC), 1234, provider="deepseek")
    before = path.read_bytes()

    reopened = open_existing_ledger(path)
    assert reopened.policy == _policy()
    assert [c["id"] for c in reopened.snapshot()["calls"]] == ["old-call"]
    assert reopened.snapshot()["remaining_unreserved_micro_cny"] == 100_000_000 - 1234
    status = ledger_status(path)
    assert status["stage_a_call_states"] == {} and status["stage_a_authority"] is None
    assert path.read_bytes() == before, "status and open are read-only"


# --------------------------------------------------------------------------------------
# Operator command
# --------------------------------------------------------------------------------------


def test_operator_cli_reads_status_and_appends_authority(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "synthetic-spend.sqlite3"
    ledger = StageASpendLedger(make_synthetic_ledger(path, _policy()), _roles(), "cli")
    _reserve(ledger, "lost")
    ledger.mark_unknown_stream("lost", "ReadTimeout")
    capsys.readouterr()

    assert guard_module.main(["status", "--ledger", str(path)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["stage_a_blocking_call_ids"] == ["lost"]
    assert status["stage_a_call_states"] == {"unknown": 1}
    assert status["stage_a_authority"] is None

    args = [
        "authorize-stage-a",
        "--ledger",
        str(path),
        "--providers",
        "glm_coding, deepseek",
        "--sublimit-cny",
        "65",
        "--authority",
        AUTHORITY,
        "--acknowledge-call",
        "lost",
    ]
    assert guard_module.main(args) == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["providers"] == ["glm_coding", "deepseek"]
    assert recorded["sublimit_micro_cny"] == 65_000_000
    assert recorded["acknowledged_call_ids"] == ["lost"]
    _reserve(ledger, "after-cli")

    # A changed record needs the revision the operator read.
    changed = [*args[:6], "30", *args[7:]]
    assert guard_module.main(changed) == 2
    assert "Stage A authority changed" in json.loads(capsys.readouterr().err)["error"]
    assert guard_module.main([*changed, "--expected-revision", str(recorded["revision"])]) == 0
    assert json.loads(capsys.readouterr().out)["sublimit_micro_cny"] == 30_000_000
    assert ledger.sublimit_micro_cny == 65_000_000
    strict = StageASpendLedger(ledger.base, _roles(), "cli", require_recorded_authority=True)
    assert strict.sublimit_micro_cny == 30_000_000


def test_operator_cli_never_creates_a_ledger(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "campaign" / "spend.sqlite3"
    assert guard_module.main(["status", "--ledger", str(missing)]) == 2
    assert (
        guard_module.main(
            [
                "authorize-stage-a",
                "--ledger",
                str(missing),
                "--providers",
                "glm_coding",
                "--sublimit-cny",
                "65",
                "--authority",
                AUTHORITY,
            ]
        )
        == 2
    )
    errors = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line]
    assert all("not found" in e["error"] for e in errors) and len(errors) == 2
    assert not missing.parent.exists()


def test_guard_log_lines_carry_the_request_id_and_never_a_credential(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError(f"connection reset while sending Bearer {GLM_KEY}")

    ledger = _stage_a(tmp_path)
    proxy = _proxy(
        ledger,
        tmp_path,
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)),
        bind_server=False,
    )
    status, body = proxy.dispatch_inprocess(json.dumps(_chat()).encode(), relay_key=proxy.local_key)
    refused, _ = proxy.dispatch_inprocess(
        json.dumps(_chat("gpt-4o")).encode(), relay_key=proxy.local_key
    )
    assert (status, refused) == (502, 409)

    err = capsys.readouterr().err
    assert GLM_KEY not in err and proxy.local_key not in err
    assert GLM_KEY.encode() not in body
    lines = [json.loads(line) for line in err.splitlines() if line]
    failed = next(line for line in lines if line["event"] == "guard_relay_failed")
    assert failed["request_id"] == _calls(ledger)[0]["id"]
    assert failed["run_id"] == "guard-unit"
    assert failed["error_type"] == "ReadError"
    assert failed["payload"]["call_state"] == "unknown"
    assert any(line["event"] == "guard_request_refused" for line in lines)
    assert {line["service"] for line in lines} == {"qfh-evo-guard"}


def test_cumulative_ceiling_and_separate_stage_a_sublimit(tmp_path: Path) -> None:
    from qfh.budget import CumulativeCeiling

    base = Ledger(
        tmp_path / "spend.db", _policy().model_copy(update={"carry_micro_cny": 200_000_000})
    )
    stage = StageASpendLedger(base, _roles(), "test", sublimit_micro_cny=109_078_753)
    model = "glm-5.4"
    step = "evo:test:glm-5.4:s"
    bound = stage.reservation_for(model, 100, 16)[2]
    with pytest.raises(BudgetRefused, match="200 CNY cumulative"):
        stage.reserve_request("blocked", step, model, 100, 16)
    amended = base.record_cumulative_ceiling(
        CumulativeCeiling(total_micro_cny=226_000_000, authority=AUTHORITY), expected_revision=1
    )
    base._reserve("carry", "historical", datetime.now(UTC), 26_000_000 - bound)
    tight = StageASpendLedger(base, _roles(), "test", sublimit_micro_cny=bound - 1)
    with pytest.raises(BudgetRefused, match="sublimit"):
        tight.reserve_request("sub", step, model, 100, 16)
    assert stage.reserve_request("exact", step, model, 100, 16) == bound
    with pytest.raises(BudgetRefused, match="226 CNY cumulative"):
        stage.reserve_request("one-more", step, model, 100, 16)
    snap = base.snapshot()
    assert snap["remaining_unreserved_micro_cny"] == 0
    exact = next(c for c in snap["calls"] if c["id"] == "exact")
    assert json.loads(exact["detail"])["cumulative_ceiling_revision"] == amended["revision"]
