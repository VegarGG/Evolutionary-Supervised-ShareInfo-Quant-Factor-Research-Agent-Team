"""SDK runner and web UI entry points share one guard and DSH configuration.

Offline only: synthetic ledgers, scripted upstreams and loopback sockets. No test reads a real
credential; every live-mode path here has `load_credentials` replaced first.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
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
    DRY_RUN_RELAY_KEY,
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
    assert live.sublimit_micro_cny == 65_000_000, "--sublimit-cny can not exceed the configured cap"
    with pytest.raises(BudgetRefused, match="no Stage A authority is recorded"):
        live.reserve_request("r1", "evo:c:glm-5.4:s", "glm-5.4", 100, 64)

    record_stage_a_authority(
        live.base, providers=["glm_coding"], sublimit_micro_cny=30_000_000, authority=AUTHORITY
    )
    assert live.sublimit_micro_cny == 30_000_000
    live.reserve_request("r1", "evo:c:glm-5.4:s", "glm-5.4", 100, 64)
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


def test_live_launch_is_refused_by_the_owner_controls_before_a_credential_is_read(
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

    def refused(match: str) -> None:
        for launch in (runner.preflight_campaign, runner.run_evolution_campaign):
            with pytest.raises(BudgetRefused, match=match):
                launch(**request)
        assert not (private / "evo-campaigns").exists()

    # No owner record at all, then a provider admission alone: neither funds Stage A.
    refused("no Stage A authority is recorded")
    canonical.set_provider_admission(
        ProviderAdmission(providers=["glm_coding", "deepseek"], authority=AUTHORITY)
    )
    refused("no Stage A authority is recorded")

    # An authority that leaves out a provider of the profile (glm_hetero needs glm_coding).
    first = record_stage_a_authority(
        canonical, providers=["deepseek"], sublimit_micro_cny=65_000_000, authority=AUTHORITY
    )
    refused("provider disabled by the owner")

    # An unacknowledged unknown Stage A charge.
    record_stage_a_authority(
        canonical,
        providers=["glm_coding"],
        sublimit_micro_cny=65_000_000,
        authority=AUTHORITY,
        expected_revision=first["revision"],
    )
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
    refused("unresolved unknown charge")


def test_ui_dry_run_reads_no_credential_and_opens_no_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forbid_credential_reads(monkeypatch)

    def no_ledger(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the dry run opened a ledger")

    monkeypatch.setattr(ui, "open_stage_a_ledger", no_ledger)
    private = _private_with_dataset(tmp_path)

    summary = ui.prepare_ui_session(
        private_dir=private, dataset_key="csi300_s1", campaign_id="ui-dry", dry_run=True
    )

    assert summary["status"] == "dry_run_ready"
    assert summary["credentials_read"] is False and summary["ledger_opened"] is False
    assert not (private / "campaign").exists()
    store = yaml.safe_load(
        (private / "evo-campaigns/ui-dry/dsh-web-home/.credentials.yaml").read_text("utf-8")
    )
    assert set(store["refs"].values()) == {DRY_RUN_RELAY_KEY}
    patch_doc = yaml.safe_load(Path(summary["patch_file"]).read_text(encoding="utf-8"))
    service = next(
        svc
        for entry in patch_doc
        if "insert" in entry
        for svc in entry["insert"]
        if svc["id"] == "qfh-evo-service"
    )
    assert service["config"]["allowedModels"] == ["glm-5.3-flash", "glm-5.4"]
    assert service["config"]["relayCredential"] == DRY_RUN_RELAY_KEY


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
