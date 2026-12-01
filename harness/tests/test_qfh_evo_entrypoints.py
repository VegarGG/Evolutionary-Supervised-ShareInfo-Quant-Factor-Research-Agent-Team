"""SDK runner and web UI entry points share one guard and DSH configuration.

Offline only: synthetic ledgers, scripted upstreams and loopback sockets. No test reads a real
credential; every live-mode path here has `load_credentials` replaced first.
"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from test_qfh_evo import _make_fixture_world

from qfh.budget import BudgetPolicy, BudgetRefused, Ledger, ProviderAdmission
from qfh_evo import runner, ui
from qfh_evo.guard import (
    load_evo_roles_config,
    make_synthetic_ledger,
    record_stage_a_authority,
)
from qfh_evo.runner import (
    EVO_TOOLS,
    OFFLINE_UPSTREAM_KEY,
    build_dsh_child_env,
    ensure_dsh_credential_store,
    open_stage_a_ledger,
    profile_credential_refs,
    profile_models,
    require_loopback_url,
    resolve_upstream_credentials,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_LOOKING_KEY = "sk-real-upstream-key-must-never-be-copied-0000"
AUTHORITY = "Owner instruction recorded for an offline unit test only."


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


def _roles() -> dict[str, Any]:
    return load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")


def _private_with_dataset(tmp_path: Path) -> Path:
    """A private folder whose csi300_s1 dataset is the small synthetic fixture world."""
    built, *_ = _make_fixture_world(tmp_path / "fixture")
    private = tmp_path / "private"
    dataset = private / "datasets" / "csi300_s1"
    dataset.mkdir(parents=True)
    (dataset / "snapshots").symlink_to(built.snapshots["research"].path.parents[1])
    return private


def _forbid_credential_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a credential was read")

    monkeypatch.setattr(runner, "load_credentials", refuse)
    monkeypatch.setattr(runner, "read_rtf_secret", refuse)


def _sse(model: str) -> bytes:
    lines = [
        "data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "ok"}}]}),
        "",
        "data: "
        + json.dumps(
            {"model": model, "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        ),
        "",
        "data: [DONE]",
        "",
    ]
    return "\n".join(lines).encode()


# --------------------------------------------------------------------------------------
# Credential store, child environment and URL pinning
# --------------------------------------------------------------------------------------


def test_credential_store_holds_the_relay_key_and_nothing_else(tmp_path: Path) -> None:
    dsh_home = tmp_path / "dsh-home"
    dsh_home.mkdir()
    store_path = dsh_home / ".credentials.yaml"
    # What an earlier harness version left behind: a copy of the upstream key.
    store_path.write_text(
        yaml.safe_dump(
            {
                "version": 1,
                "refs": {"ZAI_CODING_CN_API_KEY": REAL_LOOKING_KEY, "OTHER": REAL_LOOKING_KEY},
            }
        ),
        encoding="utf-8",
    )

    relay_key = "sk-qfh-evo-0123456789abcdef"
    written = ensure_dsh_credential_store(dsh_home, relay_key)

    text = store_path.read_text(encoding="utf-8")
    assert written == store_path
    assert REAL_LOOKING_KEY not in text
    assert yaml.safe_load(text) == {
        "version": 1,
        "refs": {"ZAI_CODING_CN_API_KEY": relay_key, "DEEPSEEK_API_KEY": relay_key},
    }
    assert stat.S_IMODE(store_path.stat().st_mode) == 0o600
    assert [p.name for p in dsh_home.iterdir()] == [".credentials.yaml"], "no temp file is left"

    for not_a_relay_key in (REAL_LOOKING_KEY, "", "dry-run-key"):
        with pytest.raises(ValueError, match="relay key"):
            ensure_dsh_credential_store(dsh_home, not_a_relay_key)
    assert yaml.safe_load(store_path.read_text(encoding="utf-8"))["refs"] == {
        "ZAI_CODING_CN_API_KEY": relay_key,
        "DEEPSEEK_API_KEY": relay_key,
    }


def test_child_environment_blanks_credentials_and_pins_the_loopback_guard(tmp_path: Path) -> None:
    parent = {
        "HOME": "/home/operator",
        "LANG": "en_US.UTF-8",
        "ZAI_CODING_CN_API_KEY": REAL_LOOKING_KEY,
        "DEEPSEEK_API_KEY": REAL_LOOKING_KEY,
        "OPENAI_API_KEY": REAL_LOOKING_KEY,
        "ANTHROPIC_AUTH_TOKEN": REAL_LOOKING_KEY,
        "GITHUB_TOKEN": REAL_LOOKING_KEY,
        "AWS_SECRET_ACCESS_KEY": REAL_LOOKING_KEY,
        "RQDATAC_PASSWORD": REAL_LOOKING_KEY,
        "DEEPSEEK_BASE_URL": "https://api.deepseek.com/anthropic",
        "OPENAI_BASE_URL": "https://api.openai.com/v1",
        "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
        "ZAI_API_BASE": "https://open.bigmodel.cn/api",
        "HTTPS_PROXY": "http://proxy.internal:3128",
        "NO_PROXY": "internal.example",
    }
    relay_key = "sk-qfh-evo-feedfeedfeedfeed"
    env = build_dsh_child_env(
        dsh_home=tmp_path / "dsh-home",
        relay_key=relay_key,
        anthropic_base_url="http://127.0.0.1:45678/anthropic",
        base_env=parent,
    )

    assert REAL_LOOKING_KEY not in env.values()
    for name in ("OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "GITHUB_TOKEN", "RQDATAC_PASSWORD"):
        assert env[name] == ""
    for name in ("OPENAI_BASE_URL", "ANTHROPIC_BASE_URL", "ZAI_API_BASE"):
        assert env[name] == ""
    assert env["DEEPSEEK_BASE_URL"] == "http://127.0.0.1:45678/anthropic"
    assert env["DEEPSEEK_API_KEY"] == relay_key and env["ZAI_CODING_CN_API_KEY"] == relay_key
    assert env["NO_PROXY"] == "127.0.0.1,localhost,internal.example" == env["no_proxy"]
    assert env["HOME"] == "/home/operator" and env["HTTPS_PROXY"] == "http://proxy.internal:3128"
    assert env["DSH_HOME"] == str(tmp_path / "dsh-home")
    assert env["DSH_TELEMETRY_MODE"] == "DISABLED" and env["OTEL_SDK_DISABLED"] == "true"

    plugin_env = build_dsh_child_env(dsh_home=tmp_path / "dsh-home", base_env=parent)
    assert REAL_LOOKING_KEY not in plugin_env.values()
    assert plugin_env["DEEPSEEK_API_KEY"] == "" and plugin_env["DEEPSEEK_BASE_URL"] == ""

    with pytest.raises(ValueError, match="pinned"):
        build_dsh_child_env(
            dsh_home=tmp_path, relay_key=relay_key, anthropic_base_url="https://api.deepseek.com"
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8080/v1",
        "http://localhost:8080/v1",
        "http://127.0.0.1/v1",
        "http://user:pw@127.0.0.1:8080/v1",
        "http://127.0.0.1.evil.example:8080/v1",
        "http://open.bigmodel.cn:80/api",
        "http://127.0.0.1:notaport/v1",
        "",
    ],
)
def test_only_loopback_endpoints_are_accepted(url: str) -> None:
    with pytest.raises(ValueError, match="pinned"):
        require_loopback_url(url)
    assert require_loopback_url("http://127.0.0.1:8080/v1") == "http://127.0.0.1:8080/v1"


def test_profile_scopes_models_and_credential_references() -> None:
    roles = _roles()
    assert profile_models(roles, "glm_hetero") == {"glm-5.4", "glm-5.3-flash"}
    assert profile_credential_refs(roles, "glm_hetero") == {"ZAI_CODING_CN_API_KEY"}
    assert profile_models(roles, "deepseek_glm_hybrid") == {"glm-5.4", "deepseek-flash"}
    assert profile_credential_refs(roles, "deepseek_hetero") == {"DEEPSEEK_API_KEY"}
    with pytest.raises(ValueError, match="unknown profile"):
        profile_models(roles, "no_such_profile")


def test_live_credentials_are_limited_to_the_profile_and_must_be_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[set[str]] = []

    def fake_load(_private: Path, secrets_dir: Path | None = None, refs=None) -> dict[str, str]:
        asked.append(set(refs))
        return {"ZAI_CODING_CN_API_KEY": "unit-test-glm"} if "ZAI_CODING_CN_API_KEY" in refs else {}

    monkeypatch.setattr(runner, "load_credentials", fake_load)
    roles = _roles()

    assert resolve_upstream_credentials(tmp_path, roles, "glm_hetero", offline=False) == {
        "ZAI_CODING_CN_API_KEY": "unit-test-glm"
    }
    assert asked == [{"ZAI_CODING_CN_API_KEY"}], "the DeepSeek key is never requested"
    with pytest.raises(RuntimeError, match="missing credential for DEEPSEEK_API_KEY"):
        resolve_upstream_credentials(tmp_path, roles, "deepseek_glm_hybrid", offline=False)

    _forbid_credential_reads(monkeypatch)
    offline = resolve_upstream_credentials(tmp_path, roles, "deepseek_glm_hybrid", offline=True)
    assert offline == {
        "DEEPSEEK_API_KEY": OFFLINE_UPSTREAM_KEY,
        "ZAI_CODING_CN_API_KEY": OFFLINE_UPSTREAM_KEY,
    }


def test_load_credentials_reads_only_the_requested_references(tmp_path: Path) -> None:
    store = tmp_path / "research-ui-home" / ".credentials.yaml"
    store.parent.mkdir()
    store.write_text(
        yaml.safe_dump(
            {"refs": {"ZAI_CODING_CN_API_KEY": " unit-glm ", "DEEPSEEK_API_KEY": "unit-deepseek"}}
        ),
        encoding="utf-8",
    )
    empty_secrets = tmp_path / "no-secrets"
    empty_secrets.mkdir()
    assert runner.load_credentials(tmp_path, empty_secrets, refs={"ZAI_CODING_CN_API_KEY"}) == {
        "ZAI_CODING_CN_API_KEY": "unit-glm"
    }
    assert runner.load_credentials(tmp_path, empty_secrets, refs=set()) == {}


# --------------------------------------------------------------------------------------
# The campaign ledger must pre-exist in live modes
# --------------------------------------------------------------------------------------


def test_live_modes_open_the_existing_ledger_and_never_create_one(tmp_path: Path) -> None:
    roles = _roles()
    private = tmp_path / "new-private"
    common = {"private_dir": private, "roles_cfg": roles, "campaign_id": "c"}

    with pytest.raises(BudgetRefused, match="never create"):
        open_stage_a_ledger(**common, sublimit_cny=None, ledger_override=None, offline=False)
    assert not private.exists()

    synthetic = make_synthetic_ledger(tmp_path / "synthetic.sqlite3", _policy())
    with pytest.raises(ValueError, match="live mode always uses the existing"):
        open_stage_a_ledger(**common, sublimit_cny=None, ledger_override=synthetic, offline=False)
    with pytest.raises(ValueError, match="explicit synthetic ledger"):
        open_stage_a_ledger(**common, sublimit_cny=None, ledger_override=None, offline=True)
    with pytest.raises(ValueError, match="must be positive"):
        open_stage_a_ledger(**common, sublimit_cny=0.0, ledger_override=synthetic, offline=True)

    # A ledger file at the canonical location stands for the owner's existing ledger.
    canonical = Ledger(private / "campaign" / "spend.sqlite3", _policy())
    canonical._reserve("carried", "old-step", __import__("datetime").datetime.now().astimezone(), 7)
    with pytest.raises(ValueError, match="canonical campaign ledger path"):
        open_stage_a_ledger(**common, sublimit_cny=None, ledger_override=canonical, offline=True)

    live = open_stage_a_ledger(**common, sublimit_cny=199.0, ledger_override=None, offline=False)
    assert live.base.path == private / "campaign" / "spend.sqlite3"
    assert [c["id"] for c in live.base.snapshot()["calls"]] == ["carried"], "history is kept"
    assert live.sublimit_micro_cny == 199_000_000
    live.reserve_request("r1", "evo:c:glm-5.4:s", "glm-5.4", 100, 64)

    record_stage_a_authority(
        live.base, providers=["glm_coding"], sublimit_micro_cny=30_000_000, authority=AUTHORITY
    )
    assert live.sublimit_micro_cny == 199_000_000
    tighter = open_stage_a_ledger(**common, sublimit_cny=1.5, ledger_override=None, offline=False)
    assert tighter.sublimit_micro_cny == 1_500_000


def test_runner_refuses_a_live_run_without_ledger_before_touching_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_credential_reads(monkeypatch)

    def no_plugin_install(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("DSH must not start")

    monkeypatch.setattr(runner, "install_dsh_plugin", no_plugin_install)
    private = _private_with_dataset(tmp_path)

    with pytest.raises(BudgetRefused, match="never create"):
        runner.run_evolution_campaign(
            private_dir=private, dataset_key="csi300_s1", campaign_id="live-without-ledger"
        )
    with pytest.raises(ValueError, match="explicit synthetic ledger"):
        runner.run_evolution_campaign(
            private_dir=private,
            dataset_key="csi300_s1",
            campaign_id="offline-without-ledger",
            http_client_factory=lambda: httpx.Client(),
        )
    assert not (private / "campaign").exists()
    assert not (private / "evo-campaigns").exists()


# --------------------------------------------------------------------------------------
# Web UI entry point
# --------------------------------------------------------------------------------------


def test_live_entrypoints_check_provider_and_unknown_controls_before_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_credential_reads(monkeypatch)

    def no_plugin_install(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("DSH must not start")

    monkeypatch.setattr(runner, "install_dsh_plugin", no_plugin_install)
    private = _private_with_dataset(tmp_path)
    # A ledger file at the canonical location stands for the owner's existing ledger.
    canonical = Ledger(private / "campaign" / "spend.sqlite3", _policy())
    request = {"private_dir": private, "dataset_key": "csi300_s1", "campaign_id": "live-closed"}

    def reached_credentials(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("test stopped at credential lookup")

    monkeypatch.setattr(runner, "resolve_upstream_credentials", reached_credentials)
    monkeypatch.setattr(ui, "resolve_upstream_credentials", reached_credentials)

    def check(outcome: type[Exception], match: str) -> None:
        for launch in (
            runner.preflight_campaign,
            runner.run_evolution_campaign,
            ui.prepare_ui_session,
        ):
            with pytest.raises(outcome, match=match):
                launch(**request)
        assert not (private / "evo-campaigns").exists()

    check(RuntimeError, "test stopped at credential lookup")
    restriction = canonical.set_provider_admission(
        ProviderAdmission(providers=["deepseek"], authority=AUTHORITY)
    )
    check(BudgetRefused, "provider disabled by the owner")

    canonical.set_provider_admission(
        ProviderAdmission(providers=["glm_coding"], authority=AUTHORITY),
        expected_revision=restriction["revision"],
    )
    check(RuntimeError, "test stopped at credential lookup")
    stage_a = open_stage_a_ledger(
        private_dir=private,
        roles_cfg=_roles(),
        campaign_id="earlier",
        sublimit_cny=None,
        ledger_override=None,
        offline=False,
    )
    stage_a.reserve_request("lost", "evo:earlier:glm-5.4:s", "glm-5.4", 100, 64)
    stage_a.mark_unknown_stream("lost", "ReadTimeout")
    check(BudgetRefused, "unresolved unknown charge")


@pytest.mark.parametrize("evaluator", [True, False])
def test_ui_dry_run_only_previews_launch(
    evaluator: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _forbid_credential_reads(monkeypatch)
    private = tmp_path / "private"
    campaign = private / "evo-campaigns" / "ui-dry"
    home = campaign / "dsh-web-home"
    home.mkdir(parents=True)
    store = home / ".credentials.yaml"
    store.write_text("preserve the current session's relay")
    private.chmod(0o750)

    def unexpected(*_args, **_kwargs):
        pytest.fail("a dry run attempted live launch setup")

    for name in ("open_stage_a_ledger", "SupervisedEvaluator", "install_dsh_plugin", "ui_services"):
        monkeypatch.setattr(ui, name, unexpected)

    args = ["--private", str(private), "--campaign-id", "ui-dry", "--dry-run", "--install-plugin"]
    if not evaluator:
        args.append("--no-evaluator")
    assert ui.main(args) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["evaluator"] == ("paired" if evaluator else "external")
    assert summary["credentials_read"] is False and summary["ledger_opened"] is False
    assert summary["routing"]["allowed_models"] == ["glm-5.3-flash", "glm-5.4"]
    assert store.read_text() == "preserve the current session's relay"
    assert set(private.rglob("*")) == {private / "evo-campaigns", campaign, home, store}
    assert stat.S_IMODE(private.stat().st_mode) == 0o750


def test_default_ui_waits_for_its_evaluator_then_runs_the_final_drain(tmp_path, monkeypatch):
    private = _private_with_dataset(tmp_path)
    root = private / "evo-campaigns" / "interactive-evo-ui"
    status_file = root / "ipc/feedback/.evaluator.status.json"
    monkeypatch.setattr(ui, "prepare_ui_session", lambda **_: {"camp_root": root})

    def web(prepared, port, install_plugin, alive):
        assert prepared["camp_root"] == root
        assert alive() and json.loads(status_file.read_text())["state"] == "ready"
        return 0

    monkeypatch.setattr(ui, "_serve_web", web)
    assert ui.main(["--private", str(private)]) == 0
    assert json.loads(status_file.read_text())["state"] == "stopped"
    assert '"evaluated_count": 0' in (root / "eval_owner_private/evaluator.log").read_text()


def test_ui_refuses_existing_evaluator_unless_external_mode_is_selected(tmp_path, monkeypatch):
    private = _private_with_dataset(tmp_path)
    root = private / "evo-campaigns" / "external"
    args = ["--private", str(private), "--campaign-id", "external"]
    monkeypatch.setattr(ui, "prepare_ui_session", lambda **_: {"camp_root": root})
    web_calls = []
    monkeypatch.setattr(ui, "_serve_web", lambda *args: web_calls.append(args[-1]) or 0)
    external = ui.SupervisedEvaluator(
        private_dir=private, dataset_key="csi300_s1", campaign_id="external"
    )

    def unexpected(*args, **kwargs):
        pytest.fail("the launcher tried to drain or settle an externally owned campaign")

    monkeypatch.setattr(ui.SupervisedEvaluator, "drain", unexpected)
    monkeypatch.setattr(ui, "restore_committed_manifests", unexpected)
    monkeypatch.setattr(ui, "settle_archive", unexpected)
    external.start()
    try:
        external.wait_ready()
        assert ui.main(args) == 2
        assert web_calls == []
        assert ui.main([*args, "--no-evaluator"]) == 0
        assert web_calls == [None] and external.alive()
        assert '"evaluated_count"' not in external.log_path.read_text()
    finally:
        external.stop()


@pytest.mark.parametrize("interrupted", [False, True])
def test_web_process_is_reaped_on_evaluator_loss_or_interrupt(tmp_path, monkeypatch, interrupted):
    services = SimpleNamespace(session=SimpleNamespace(patch_file=tmp_path / "patch", env={}))
    monkeypatch.setattr(ui, "ui_services", lambda _: nullcontext(services))
    monkeypatch.setattr(ui, "isolated_workspace", lambda _: tmp_path)

    class Web:
        def wait(self, timeout):
            if interrupted:
                raise KeyboardInterrupt
            raise subprocess.TimeoutExpired("dsh", timeout)

    proc = Web()
    stopped = []
    monkeypatch.setattr(ui, "_stop_web", lambda child, timeout: stopped.append(child))
    monkeypatch.setattr(ui.subprocess, "Popen", lambda *a, **kw: proc)
    states = iter((True, True, False))
    args = ({"camp_root": tmp_path}, 3000, False, lambda: next(states))
    if interrupted:
        assert ui._serve_web(*args) == 130
    else:
        with pytest.raises(RuntimeError, match="evaluator exited"):
            ui._serve_web(*args)
    assert stopped == [proc]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
def test_web_descendant_has_time_to_close_after_launcher_exits(tmp_path):
    script = """
import os, signal, time
from pathlib import Path

if os.fork():
    os._exit(0)
def close(*_):
    time.sleep(0.1)
    Path('closed').touch()
    os._exit(0)
signal.signal(signal.SIGTERM, close)
Path('ready').touch()
signal.pause()
"""
    proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True, cwd=tmp_path)
    try:
        assert proc.wait(timeout=10) == 0
        deadline = time.monotonic() + 5
        while not (tmp_path / "ready").exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        ui._stop_web(proc, 1.0)
        assert (tmp_path / "closed").exists()
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)


def test_ui_cli_refuses_a_live_launch_without_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _forbid_credential_reads(monkeypatch)
    private = _private_with_dataset(tmp_path)

    code = ui.main(["--private", str(private), "--dataset", "csi300_s1", "--campaign-id", "x"])

    assert code == 2
    refusal = json.loads(capsys.readouterr().err)
    assert refusal["status"] == "refused" and "never create" in refusal["error"]
    assert not (private / "campaign").exists()
    assert not (private / "evo-campaigns").exists()


def test_ui_guard_matches_the_sdk_guard_tools_models_store_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_credential_reads(monkeypatch)
    monkeypatch.setenv("ZAI_CODING_CN_API_KEY", REAL_LOOKING_KEY)
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/anthropic")
    private = _private_with_dataset(tmp_path)
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(json.loads(request.content)["model"]),
        )

    ctx = ui.prepare_ui_session(
        private_dir=private,
        dataset_key="csi300_s1",
        campaign_id="ui-offline",
        ledger_override=make_synthetic_ledger(tmp_path / "synthetic-spend.sqlite3", _policy()),
        offline=True,
    )

    def tool(name: str) -> dict[str, Any]:
        return {"type": "function", "function": {"name": name, "parameters": {}}}

    def post(guard, body: dict[str, Any]) -> httpx.Response:
        with httpx.Client(trust_env=False, timeout=20.0) as client:
            return client.post(
                guard.base_url + "/chat/completions",
                json=body,
                headers={"x-qfh-relay-key": guard.local_key, "x-qfh-session-id": "ui-root"},
            )

    message = [{"role": "user", "content": "hi"}]
    with ui.ui_services(
        ctx, http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(upstream))
    ) as services:
        guard = services.guard
        assert guard.allowed_tools == frozenset(EVO_TOOLS)
        assert guard.allowed_models == {"glm-5.4", "glm-5.3-flash"}

        evo_tool = post(
            guard, {"model": "glm-5.4", "messages": message, "tools": [tool("archive_status")]}
        )
        other_tool = post(guard, {"model": "glm-5.4", "messages": message, "tools": [tool("bash")]})
        other_model = post(guard, {"model": "deepseek-flash", "messages": message})

        patch = yaml.safe_load(services.session.patch_file.read_text())
        by_id = {entry["id"]: entry for entry in patch if "id" in entry}
        assert by_id["hmr"]["disabled"] and by_id["agent-team"]["config"]["defaultEnabled"]
        (service,) = [
            svc
            for entry in patch
            for svc in entry.get("insert", [])
            if svc["id"] == "qfh-evo-service"
        ]
        assert service["config"]["allowedModels"] == ["glm-5.3-flash", "glm-5.4"]
        assert service["config"]["daemonURL"] == services.daemon.url
        assert service["config"]["relayURL"] == guard.base_url
        assert service["config"]["relayCredential"] == guard.local_key

        env = services.session.env
        store = yaml.safe_load((ctx["dsh_home"] / ".credentials.yaml").read_text("utf-8"))
        relay_key = guard.local_key
        anthropic_url = guard.anthropic_base_url

    assert evo_tool.status_code == 200, "a tool-using turn works through the UI guard"
    assert other_tool.status_code == 409 and "unapproved tool" in other_tool.text
    assert other_model.status_code == 409 and "not enabled" in other_model.text
    assert len(seen) == 1
    assert seen[0].headers["authorization"] == f"Bearer {OFFLINE_UPSTREAM_KEY}"
    assert relay_key not in str(seen[0].headers) and relay_key.encode() not in seen[0].content

    assert set(store["refs"].values()) == {relay_key}
    assert REAL_LOOKING_KEY not in env.values()
    assert env["DEEPSEEK_BASE_URL"] == anthropic_url
    assert env["DEEPSEEK_API_KEY"] == relay_key
    assert env["DSH_HOME"] == str(ctx["dsh_home"])
    assert os.environ["ZAI_CODING_CN_API_KEY"] == REAL_LOOKING_KEY, "the parent env is untouched"
    states = [c["state"] for c in ctx["evo_ledger"].base.snapshot()["calls"]]
    assert states == ["settled"]
