"""Stage A Evolutionary Campaign Runner (Research Zone W0 ONLY).

Connects:
1. BoundedWorkbench + ShareInfoArchive inside ResearchDaemonServer (W0 Research Zone ONLY),
2. MultiRouteGuardProxy + StageASpendLedger over the shared SQLite campaign ledger,
3. Native DeepSeek Harness (SDK headless campaign mode) with heterogeneous role routing
   (GLM-5.4 Orchestrator/Critic + GLM-5.3-Flash or DeepSeek-Flash Workers),
4. File-based Outbox/Feedback IPC to an out-of-process IndependentEvaluator
   (`python -m qfh_evo.evaluator`), never importing evaluator code or reading `zones/full`
   or `eval_owner_private` inside this research runner process.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from deepseek_harness import DeepSeekHarness
from qfr_core.data.snapshot import ZoneDirs, current_snapshot

from qfh.budget import Ledger
from qfh.workspace import isolated_workspace
from qfh_evo.archive import ShareInfoArchive
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonServer, ResearchDaemonState
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.eventlog import get_event_log
from qfh_evo.guard import (
    MultiRouteGuardProxy,
    StageASpendLedger,
    is_canonical_ledger_path,
    load_evo_roles_config,
    open_campaign_ledger,
)
from qfh_evo.protocol_card import build_public_protocol_card
from qfh_evo.systems import load_systems_config

# The only value a DSH child ever holds as a model credential is the guard's loopback relay
# key. Upstream credentials stay in the guard process.
RELAY_KEY_PREFIX = "sk-qfh-evo-"
DRY_RUN_RELAY_KEY = RELAY_KEY_PREFIX + "dry-run-placeholder"
OFFLINE_UPSTREAM_KEY = "offline-scripted-upstream-key"
DSH_CREDENTIAL_REFS = ("ZAI_CODING_CN_API_KEY", "DEEPSEEK_API_KEY")
_SENSITIVE_ENV = re.compile(
    r"(?i)(api[_-]?key|token|secret|password|passwd|credential|authorization|cookie|private[_-]?key)"
)
_PROVIDER_ENDPOINT_ENV = re.compile(
    r"(?i)^(DEEPSEEK|ANTHROPIC|OPENAI|ZAI|ZHIPU|BIGMODEL|GLM|MOONSHOT|KIMI)_"
    r"[A-Z0-9_]*(URL|BASE|ENDPOINT|HOST)$"
)

EVO_TOOLS = {
    "archive_status",
    "start_generation",
    "validate_dsl",
    "evaluate_w0_bounded",
    "submit_candidate",
    "record_dead_end",
    "inspect_candidate",
    "submit_critic_review",
    "publish_generation_survivors",
    "spawn_evo_worker",
}

ORCHESTRATOR_PERSONA = (
    "You direct the evolutionary research team. Read archive_status for the W0 frontier, "
    "behavioral niches, mutation targets, dead ends and released W1 development flags. "
    "Delegate two independent hypotheses or repairs to factor workers. For later generations "
    "record your plan with start_generation. Review the updated archive and spawn a critic "
    "only when pending_critic_candidates is nonempty. Publish the approved IDs and summarize."
)

WORKER_PERSONA = (
    "ROLE: FACTOR_WORKER. Design an economic hypothesis with a decision-time mechanism, "
    "expected sign and horizon. Consult archive_status for the eligible fields and units. "
    "Validate the syntax, then use evaluate_w0_bounded within the available quota. Consider "
    "costs, benchmark excess, walk-forward consistency and signed Newey-West significance. "
    "Use released W1 development flags for repairs. Declare parents before evaluation and "
    "submit the same lineage or record a dead end."
)

CRITIC_PERSONA = (
    "ROLE: CRITIC. Review each pending candidate that passed the host's quantitative W0 screen. "
    "Assess whether the economic mechanism explains the declared sign and horizon, whether "
    "the fields support that interpretation, and whether the complexity is justified. "
    "Use only W0 diagnostics and released W1 development flags. Submit an independent "
    "approve or reject decision with a specific rationale for each pending candidate."
)


def read_rtf_secret(rtf_path: Path) -> str:
    out = (
        subprocess.run(
            ["/usr/bin/textutil", "-convert", "txt", "-stdout", str(rtf_path.resolve())],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        .stdout.decode("utf-8")
        .strip()
    )
    tokens = re.findall(r"[A-Za-z0-9_.-]{16,256}", out)
    if not tokens:
        raise ValueError(f"no valid credential token found in {rtf_path.name}")
    return tokens[-1]


def load_credentials(
    private_dir: Path,
    secrets_dir: Path | None = None,
    refs: Iterable[str] | None = None,
) -> dict[str, str]:
    """Load upstream credentials for the guard process only, without logging values.

    `refs` limits the read to the credential references the active profile needs, so a
    GLM-only campaign never reads the DeepSeek key.
    """
    wanted = set(DSH_CREDENTIAL_REFS if refs is None else refs)
    creds: dict[str, str] = {}
    dsh_cred_file = private_dir / "research-ui-home/.credentials.yaml"
    if dsh_cred_file.is_file():
        store = yaml.safe_load(dsh_cred_file.read_text(encoding="utf-8")) or {}
        stored = store.get("refs") or {}
        for k in DSH_CREDENTIAL_REFS:
            if k in wanted and isinstance(stored.get(k), str) and stored[k].strip():
                creds[k] = stored[k].strip()

    sdir = secrets_dir or (REPO_ROOT.parent / "secrets")
    if sdir.is_dir():
        glm_rtf = sdir / "glm_coding_plan_key.rtf"
        if (
            "ZAI_CODING_CN_API_KEY" in wanted
            and "ZAI_CODING_CN_API_KEY" not in creds
            and glm_rtf.is_file()
        ):
            creds["ZAI_CODING_CN_API_KEY"] = read_rtf_secret(glm_rtf)
        ds_rtf = sdir / "deepseek_QFR_key.rtf"
        if "DEEPSEEK_API_KEY" in wanted and "DEEPSEEK_API_KEY" not in creds and ds_rtf.is_file():
            creds["DEEPSEEK_API_KEY"] = read_rtf_secret(ds_rtf)
    return creds


def ensure_dsh_credential_store(dsh_home: Path, relay_key: str) -> Path:
    """Write a DSH credential store that holds the guard's loopback relay key and nothing else.

    DSH only talks to the loopback guard, and the guard injects the upstream credential
    from its own memory. The file is replaced as a whole, so an upstream key that an earlier
    version of this harness copied into the same folder is removed.
    """
    if not isinstance(relay_key, str) or not relay_key.startswith(RELAY_KEY_PREFIX):
        raise ValueError("only the guard's loopback relay key may enter a DSH credential store")
    dsh_home.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = dsh_home / ".credentials.yaml"
    store = {"version": 1, "refs": {ref: relay_key for ref in DSH_CREDENTIAL_REFS}}
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(yaml.safe_dump(store))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    path.chmod(0o600)
    return path


def profile_models(roles_cfg: dict[str, Any], profile_name: str) -> set[str]:
    """Models the active profile routes to. The guard admits no other model."""
    profiles = roles_cfg["profiles"]
    if profile_name not in profiles:
        raise ValueError(f"unknown profile {profile_name}; choose from {sorted(profiles)}")
    return {str(role["model"]) for role in profiles[profile_name]["roles"].values()}


def profile_credential_refs(roles_cfg: dict[str, Any], profile_name: str) -> set[str]:
    models = roles_cfg["models"]
    return {str(models[m]["credential_ref"]) for m in profile_models(roles_cfg, profile_name)}


def require_loopback_url(url: str) -> str:
    """Refuse any DSH model or tool endpoint that is not http://127.0.0.1:<port>."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port is None
        or parts.username is not None
        or parts.password is not None
    ):
        raise ValueError("DSH endpoints must be pinned to http://127.0.0.1:<port>")
    return url


def without_credentials(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """An environment with every credential-like or provider-endpoint variable removed.

    For child processes that need no model access at all, such as the evaluator.
    """
    base = os.environ if source is None else source
    return {
        name: value
        for name, value in base.items()
        if not _SENSITIVE_ENV.search(name) and not _PROVIDER_ENDPOINT_ENV.match(name)
    }


def build_dsh_child_env(
    *,
    dsh_home: Path,
    relay_key: str | None = None,
    anthropic_base_url: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The one environment for every DSH child process (SDK runner, web UI, plugin install).

    The DSH SDK merges its `env` over the parent environment, so an inherited variable can
    only be blanked, never removed. Every variable whose name looks like a credential or a
    provider endpoint is blanked. The DeepSeek transport is pinned to the loopback guard and
    receives the relay key.
    """
    source = os.environ if base_env is None else base_env
    env = {
        name: "" if _SENSITIVE_ENV.search(name) or _PROVIDER_ENDPOINT_ENV.match(name) else value
        for name, value in source.items()
    }
    kept = [
        host.strip()
        for name in ("NO_PROXY", "no_proxy")
        for host in source.get(name, "").split(",")
        if host.strip()
    ]
    no_proxy = ",".join(dict.fromkeys(["127.0.0.1", "localhost", *kept]))
    env["NO_PROXY"] = env["no_proxy"] = no_proxy
    env.update(
        {
            "PATH": _toolchain_path(),
            "DSH_HOME": str(dsh_home),
            "DSH_TELEMETRY_MODE": "DISABLED",
            "OTEL_SDK_DISABLED": "true",
            "DSH_PRIMARY_RUNTIME": "",
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "",
            "ZAI_CODING_CN_API_KEY": relay_key or "",
            "DEEPSEEK_API_KEY": relay_key or "",
            "DEEPSEEK_BASE_URL": require_loopback_url(anthropic_base_url)
            if anthropic_base_url
            else "",
        }
    )
    return env


def open_stage_a_ledger(
    *,
    private_dir: Path,
    roles_cfg: dict[str, Any],
    campaign_id: str,
    sublimit_cny: float | None,
    ledger_override: Ledger | None,
    offline: bool,
) -> StageASpendLedger:
    """Bind a campaign to its spend ledger.

    Live modes (real credentials) open the existing canonical ledger and require a recorded
    owner authority. They never create a ledger, so a new --private path cannot restart the
    cumulative accounting. Only the offline scripted mode takes a ledger from the caller, and
    that ledger must be an explicit synthetic file outside the canonical location.
    """
    if sublimit_cny is not None and sublimit_cny <= 0:
        raise ValueError("--sublimit-cny must be positive; it can only tighten the Stage A limit")
    if offline:
        if ledger_override is None:
            raise ValueError(
                "offline mode needs an explicit synthetic ledger (qfh_evo.guard."
                "make_synthetic_ledger); it never opens or creates the campaign ledger"
            )
        if is_canonical_ledger_path(ledger_override.path):
            raise ValueError("offline mode must not use the canonical campaign ledger path")
        base_ledger = ledger_override
    else:
        if ledger_override is not None:
            raise ValueError("live mode always uses the existing canonical campaign ledger")
        base_ledger = open_campaign_ledger(private_dir)
    sub_micro = int(round(sublimit_cny * 1_000_000)) if sublimit_cny is not None else None
    return StageASpendLedger(
        base_ledger,
        roles_cfg,
        campaign_id,
        sublimit_micro_cny=sub_micro,
        require_recorded_authority=not offline,
    )


def resolve_upstream_credentials(
    private_dir: Path, roles_cfg: dict[str, Any], profile_name: str, *, offline: bool
) -> dict[str, str]:
    """Upstream credentials for the guard process: only the references the profile needs.

    Offline mode reads nothing and returns a placeholder that no provider accepts.
    """
    needed = profile_credential_refs(roles_cfg, profile_name)
    if offline:
        return dict.fromkeys(sorted(needed), OFFLINE_UPSTREAM_KEY)
    creds = load_credentials(private_dir, refs=needed)
    missing = sorted(needed - set(creds))
    if missing:
        raise RuntimeError(
            f"missing credential for {', '.join(missing)}; enter it in DSH Settings before a "
            "live run"
        )
    return {ref: creds[ref] for ref in sorted(needed)}


def build_stage_a_guard(
    *,
    evo_ledger: StageASpendLedger,
    roles_cfg: dict[str, Any],
    profile_name: str,
    wire_dir: Path,
    credentials: dict[str, str],
    http_client_factory=None,
    bind_server: bool = True,
) -> MultiRouteGuardProxy:
    """The single guard configuration shared by the SDK runner and the web UI."""
    return MultiRouteGuardProxy(
        ledger=evo_ledger,
        wire_dir=wire_dir,
        allowed_models=profile_models(roles_cfg, profile_name),
        allowed_tools=set(EVO_TOOLS),
        credentials=credentials,
        http_client_factory=http_client_factory,
        bind_server=bind_server,
    )


@dataclass(frozen=True)
class DshSessionConfig:
    """What a DSH child needs: its patch file, the role routing and its environment."""

    patch_file: Path
    routing: dict[str, Any]
    env: dict[str, str]
    credential_store: Path


def configure_dsh_session(
    *,
    dsh_home: Path,
    patch_file: Path,
    roles_cfg: dict[str, Any],
    profile_name: str,
    daemon_url: str,
    daemon_token: str,
    relay_url: str,
    anthropic_base_url: str,
    relay_key: str,
    include_web_overrides: bool = False,
) -> DshSessionConfig:
    """Write the relay-key-only credential store and the DSH patch, and build the child env.

    Shared by the SDK runner, the web UI and its dry run, so the three cannot drift apart.
    """
    for url in (daemon_url, relay_url, anthropic_base_url):
        require_loopback_url(url)
    store = ensure_dsh_credential_store(dsh_home, relay_key)
    routing = write_dsh_evo_patch(
        patch_file,
        roles_cfg=roles_cfg,
        profile_name=profile_name,
        daemon_url=daemon_url,
        daemon_token=daemon_token,
        relay_url=relay_url,
        relay_key=relay_key,
        include_web_overrides=include_web_overrides,
    )
    env = build_dsh_child_env(
        dsh_home=dsh_home, relay_key=relay_key, anthropic_base_url=anthropic_base_url
    )
    return DshSessionConfig(patch_file=patch_file, routing=routing, env=env, credential_store=store)


def write_dsh_evo_patch(
    patch_path: Path,
    *,
    roles_cfg: dict[str, Any],
    profile_name: str,
    daemon_url: str,
    daemon_token: str,
    relay_url: str,
    relay_key: str,
    include_web_overrides: bool = False,
) -> dict[str, Any]:
    """Emit a concrete DSH Cordis patch configuring heterogeneous models, presets, and evo tools."""
    prof = roles_cfg["profiles"][profile_name]["roles"]
    models_cfg = roles_cfg["models"]
    used_models = sorted({r["model"] for r in prof.values()})

    by_dsh_provider: dict[str, list[dict[str, Any]]] = {}
    needs_deepseek_official = any(
        models_cfg[m_id]["dsh_provider_id"] == "deepseek-official" for m_id in used_models
    )
    for m_id in used_models:
        mspec = models_cfg[m_id]
        pid = mspec["dsh_provider_id"]
        if pid == "deepseek-official":
            continue
        entry: dict[str, Any] = {
            "id": m_id,
            "name": f"{m_id} · Stage A Guarded",
            "contextWindow": int(mspec["context_window"]),
            "maxTokens": int(mspec["max_output_tokens"]),
            "input": ["text"],
        }
        if mspec.get("supports_reasoning_effort"):
            entry["reasoningEfforts"] = {"low": "low", "high": "high", "max": "max"}
            entry["compat"] = {
                "thinkingFormat": mspec.get("thinking_format", "zai"),
                "supportsReasoningEffort": True,
            }
        by_dsh_provider.setdefault(pid, []).append(entry)

    providers_block: dict[str, Any] = {}
    for pid, model_entries in by_dsh_provider.items():
        cred_ref = "ZAI_CODING_CN_API_KEY" if pid == "zai-coding-cn" else "DEEPSEEK_API_KEY"
        providers_block[pid] = {
            "displayName": f"{pid} · Stage A Guarded",
            "apiKeyEnv": cred_ref,
            "api": "openai-completions",
            "baseURL": relay_url,
            "retryPolicy": {"mode": "normal", "maxRetries": 0},
            "models": model_entries,
        }

    orch_m = prof["orchestrator"]["model"]
    orch_prov = models_cfg[orch_m]["dsh_provider_id"]
    orch_eff = (
        prof["orchestrator"]["reasoning_effort"]
        if models_cfg[orch_m].get("supports_reasoning_effort")
        else ""
    )
    worker_m = prof["factor_worker"]["model"]
    worker_prov = models_cfg[worker_m]["dsh_provider_id"]
    worker_eff = (
        prof["factor_worker"]["reasoning_effort"]
        if models_cfg[worker_m].get("supports_reasoning_effort")
        else ""
    )
    critic_m = prof["critic"]["model"]
    critic_prov = models_cfg[critic_m]["dsh_provider_id"]
    critic_eff = (
        prof["critic"]["reasoning_effort"]
        if models_cfg[critic_m].get("supports_reasoning_effort")
        else ""
    )

    patch_doc: list[dict[str, Any]] = [
        {"id": entry_id, "disabled": True}
        for entry_id in (
            "tool-plugin-manager",
            "session-log-deepseek",
            "plugin-package-inventory-deepseek",
            "session-telemetry-otel",
            "llm-deepseek-account",
            "tool-working-directory",
            "tool-bash",
            "tool-pwsh",
            "tool-jobs",
            "tool-fs",
            "tool-fs-search",
            "tool-skill",
            "skill-office",
            "tool-office",
            "plan-mode",
            "tool-agent-team",
            "tool-subagent-control",
            "tool-subagent",
            "tool-subagent-fork",
            "tool-workflow",
            "tool-todo",
            "tool-goal",
            "web-search-deepseek",
            "web-deepseek-api",
            "tool-web",
            "tool-schedule",
            "tool-ask-user",
            "present",
            "qfh-data",
        )
    ]
    if include_web_overrides:
        patch_doc.append({"id": "hmr", "disabled": True})

    patch_doc.extend(
        [
            {"id": "llm-deepseek", "disabled": not needs_deepseek_official},
            (
                {
                    "id": "llm-pi-ai",
                    "disabled": False,
                    "config": {"providers": providers_block},
                }
                if providers_block
                else {"id": "llm-pi-ai", "disabled": True}
            ),
            {
                "id": "agent-default-model",
                "config": {
                    "provider": orch_prov,
                    "model": orch_m,
                    **({"reasoningEffort": orch_eff} if orch_eff else {}),
                },
            },
            {
                "id": "agent-team",
                "config": {"defaultEnabled": True, "maxTasks": 32}
                if include_web_overrides
                else {"maxTasks": 32},
            },
            {
                "id": "system-prompt",
                "config": {
                    "personaPrefix": ORCHESTRATOR_PERSONA,
                },
            },
            {
                "insert": [
                    {
                        "id": "qfh-evo-service",
                        "name": "@qfh/dsh-data/evo",
                        "config": {
                            "daemonURL": daemon_url,
                            "daemonToken": daemon_token,
                            "relayURL": relay_url,
                            "relayCredential": relay_key,
                            "allowedModels": used_models,
                            "workerProviderId": worker_prov,
                            "workerModel": worker_m,
                            "orchestratorTemperature": float(prof["orchestrator"]["temperature"]),
                            "workerTemperature": float(prof["factor_worker"]["temperature"]),
                            "criticTemperature": float(prof["critic"]["temperature"]),
                            "workerDirective": WORKER_PERSONA,
                            "criticDirective": CRITIC_PERSONA,
                            "workerEffort": worker_eff,
                            "workerMaxTokens": int(prof["factor_worker"]["max_tokens"]),
                            "criticProviderId": critic_prov,
                            "criticModel": critic_m,
                            "criticEffort": critic_eff,
                            "criticMaxTokens": int(prof["critic"]["max_tokens"]),
                        },
                    },
                ]
            },
        ]
    )
    patch_path.write_text(yaml.safe_dump(patch_doc, sort_keys=False), encoding="utf-8")
    return {
        "orchestrator": {
            "provider": orch_prov,
            "model": orch_m,
            "effective_effort": orch_eff,
            **prof["orchestrator"],
        },
        "factor_worker": {"provider": worker_prov, "model": worker_m, **prof["factor_worker"]},
        "critic": {"provider": critic_prov, "model": critic_m, **prof["critic"]},
        "allowed_models": used_models,
    }


@dataclass(frozen=True)
class ResearchState:
    """The research-zone services one campaign folder holds (W0 only)."""

    workbench: BoundedWorkbench
    archive: ShareInfoArchive
    daemon_state: ResearchDaemonState


def build_research_state(
    *,
    research_snapshot_path: Path,
    public_card: dict[str, Any],
    roles_cfg: dict[str, Any],
    camp_root: Path,
    dataset_label: str,
    root_session_claims: int,
) -> ResearchState:
    """Build the workbench, archive and daemon state for the SDK runner and the web UI.

    Both entry points get the same W0 quotas, campaign caps and fail-closed session rules.
    `root_session_claims` is 0 for the SDK runner, which registers every root session id
    itself before DSH starts.
    """
    budget = roles_cfg["stage_a_budget"]
    limits = load_systems_config().campaign
    workbench = BoundedWorkbench(
        research_snapshot_path,
        public_card,
        camp_root / "research" / "w0_trials.sqlite3",
        max_evals_per_worker=int(budget["worker_w0_eval_quota"]),
        max_evals_per_generation=int(budget["generation_w0_eval_quota"]),
        max_evals_per_campaign=int(budget["campaign_w0_eval_quota"]),
    )
    archive = ShareInfoArchive(
        camp_root / "research" / "archive.sqlite3",
        camp_root / "ipc" / "outbox",
        camp_root / "ipc" / "feedback",
    )
    daemon_state = ResearchDaemonState(
        workbench=workbench,
        archive=archive,
        protocol_id=str(public_card["protocol"]["protocol_id"]),
        dataset_label=dataset_label,
        limits=limits,
        root_session_claims=root_session_claims,
    )
    return ResearchState(workbench=workbench, archive=archive, daemon_state=daemon_state)


@contextmanager
def generation_attempt(
    state: ResearchState, generation: int, session_prefix: str
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Journal one runner attempt at a generation and register its root session.

    Every attempt gets its own session id (`<prefix>`, then `<prefix>-a2`, ...), so a retry
    never collides with the DSH session of an earlier attempt. The attempt is closed as
    `failed` unless the caller sets `outcome["status"]`, including when the body raises.
    """
    attempt = state.archive.begin_generation_attempt(generation, session_prefix)
    # The orchestrator agent may open this generation and no later one.
    state.daemon_state.set_generation_ceiling(generation)
    state.daemon_state.register_root_session(attempt["session_id"], generation=generation)
    outcome: dict[str, Any] = {"status": "failed", "detail": {}}
    try:
        yield attempt, outcome
    except BaseException as exc:
        outcome["status"] = "failed"
        outcome["detail"].setdefault("error_type", type(exc).__name__)
        raise
    finally:
        outcome["generation_status"] = state.archive.finish_generation_attempt(
            generation, attempt["attempt"], outcome["status"], outcome["detail"]
        )


def _toolchain_path() -> str:
    setup_tools = REPO_ROOT.parent / ".mac-studio-setup/tools"
    extra = [
        setup_tools / "node-v22.23.4-darwin-arm64/bin",
        setup_tools / "pnpm/node_modules/.bin",
    ]
    prefix = os.pathsep.join(str(p) for p in extra if p.is_dir())
    cur = os.environ.get("PATH", "")
    return f"{prefix}{os.pathsep}{cur}" if prefix else cur


def install_dsh_plugin(dsh_bin: Path, dsh_home: Path, profile: str = "sdk") -> None:
    plugin_dir = REPO_ROOT / "harness/dsh-plugin"
    env = build_dsh_child_env(dsh_home=dsh_home)
    for cmd_args in (["add", f"file:{plugin_dir}"], ["link", str(plugin_dir)]):
        proc = subprocess.run(
            [str(dsh_bin), "plugin", "--profile", profile, *cmd_args],
            env=env,
            capture_output=True,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"dsh plugin {' '.join(cmd_args)} failed ({proc.returncode}): {err}")


def _validate_campaign_request(dataset_key: str, generations: int) -> None:
    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    max_generations = load_systems_config().campaign.max_generations
    if not 1 <= generations <= max_generations:
        raise ValueError(
            f"--generations must be between 1 and {max_generations} "
            "(campaign.max_generations in configs/evo/systems.yaml)"
        )


def preflight_campaign(
    *,
    private_dir: Path,
    dataset_key: str,
    campaign_id: str,
    generations: int = 1,
    profile_name: str = "glm_hetero",
    sublimit_cny: float | None = None,
    ledger_override: Ledger | None = None,
    offline: bool = False,
) -> None:
    """Every refusal a launch can meet, raised before any process starts or folder is made.

    The paired launcher calls this before it starts the evaluator, so a refused launch leaves
    no campaign folder behind. `run_evolution_campaign` makes the same checks again itself.
    Raises BudgetRefused, ValueError or RuntimeError.
    """
    _validate_campaign_request(dataset_key, generations)
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    open_stage_a_ledger(
        private_dir=private_dir,
        roles_cfg=roles_cfg,
        campaign_id=campaign_id,
        sublimit_cny=sublimit_cny,
        ledger_override=ledger_override,
        offline=offline,
    ).check_admission(profile_models(roles_cfg, profile_name))
    resolve_upstream_credentials(private_dir, roles_cfg, profile_name, offline=offline)
    zones = ZoneDirs.under(private_dir / DATASET_SPECS[dataset_key]["dir"] / "snapshots")
    current_snapshot(zones.research)


def run_evolution_campaign(
    *,
    private_dir: Path,
    dataset_key: str,
    campaign_id: str,
    generations: int = 1,
    profile_name: str = "glm_hetero",
    sublimit_cny: float | None = None,
    feedback_wait_seconds: float = 0.0,
    http_client_factory=None,
    ledger_override: Ledger | None = None,
    evaluator_alive: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute a multi-generation evolutionary campaign via native DeepSeekHarness SDK (W0 only).

    `evaluator_alive` is the launcher's liveness probe for the out-of-process evaluator. When
    it reports the evaluator gone, the campaign stops before spending on another generation.
    A generation that already completed in this campaign folder is skipped, and one that
    ended incomplete or failed is retried under a new session id. The returned summary
    carries `status`: `completed` only when every requested generation completed.
    """
    _validate_campaign_request(dataset_key, generations)
    systems = load_systems_config()
    dspec = DATASET_SPECS[dataset_key]
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    proto_path = REPO_ROOT / dspec["protocol"]
    pub_card = build_public_protocol_card(
        proto_path, REPO_ROOT / "configs/release_policies/default_v1.yaml"
    )
    log = get_event_log("qfh-evo-runner", "research")

    # Spend authority and credentials are checked before any campaign state is created.
    offline = http_client_factory is not None
    evo_ledger = open_stage_a_ledger(
        private_dir=private_dir,
        roles_cfg=roles_cfg,
        campaign_id=campaign_id,
        sublimit_cny=sublimit_cny,
        ledger_override=ledger_override,
        offline=offline,
    )
    # The owner's controls for every provider of the profile, before a credential is read.
    evo_ledger.check_admission(profile_models(roles_cfg, profile_name))
    creds = resolve_upstream_credentials(private_dir, roles_cfg, profile_name, offline=offline)

    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    res_snap_path = current_snapshot(zones.research)

    camp_root = private_dir / "evo-campaigns" / campaign_id
    dsh_home = camp_root / "dsh-home"
    workspace = isolated_workspace(camp_root)

    state = build_research_state(
        research_snapshot_path=res_snap_path,
        public_card=pub_card,
        roles_cfg=roles_cfg,
        camp_root=camp_root,
        dataset_label=dspec["label"],
        root_session_claims=0,
    )
    archive = state.archive
    daemon_state = state.daemon_state

    dsh_bin = Path(sys.executable).with_name("dsh")
    install_dsh_plugin(dsh_bin, dsh_home, profile="sdk")

    generation_logs: list[dict[str, Any]] = []
    started_wall = time.monotonic()
    campaign_status = "completed"
    stop_reason: str | None = None

    def evaluator_gone(generation: int, stage: str) -> bool:
        if evaluator_alive is None or evaluator_alive():
            return False
        log.error(
            "evaluator_unavailable",
            generation_id=generation,
            run_id=campaign_id,
            outcome="failed",
            stage=stage,
        )
        return True

    with (
        ResearchDaemonServer(daemon_state) as daemon,
        build_stage_a_guard(
            evo_ledger=evo_ledger,
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            wire_dir=camp_root / "wire",
            credentials=creds,
            http_client_factory=http_client_factory,
        ) as guard,
    ):
        session_cfg = configure_dsh_session(
            dsh_home=dsh_home,
            patch_file=camp_root / "evo-sdk.patch.yml",
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            daemon_url=daemon.url,
            daemon_token=daemon_state.token,
            relay_url=guard.base_url,
            anthropic_base_url=guard.anthropic_base_url,
            relay_key=guard.local_key,
        )
        patch_file = session_cfg.patch_file
        routing = session_cfg.routing
        orch = routing["orchestrator"]

        for gen_idx in range(1, generations + 1):
            gen_t0 = time.monotonic()
            if archive.generation_status(gen_idx) == "completed":
                gen_record: dict[str, Any] = {
                    "generation": gen_idx,
                    "status": "completed",
                    "skipped": "already_completed",
                }
                generation_logs.append(gen_record)
                continue
            # No evaluator, no research spend: checked before the generation is opened.
            if evaluator_gone(gen_idx, "before_generation"):
                campaign_status, stop_reason = "incomplete", "evaluator_unavailable"
                generation_logs.append(
                    {"generation": gen_idx, "status": "not_started", "reason": stop_reason}
                )
                break
            prompt = (
                f"Execute Generation {gen_idx} of {generations} on {dspec['label']}.\n"
                f"Market context: {dspec['market_note']}\n"
                + (
                    "Generation 1 goal: Call archive_status, spawn 2 factor_worker tasks to "
                    "explore 2 distinct economic families (using validate_dsl & "
                    "evaluate_w0_bounded and submitting non-duplicate candidates), then spawn "
                    "a critic only if the quantitative screen admits any candidates, and call "
                    "publish_generation_survivors on approved IDs."
                    if gen_idx == 1
                    else f"Generation {gen_idx} goal: Call archive_status to inspect released "
                    "W1 development flags (eval_flags), niche_elites, and "
                    "top_mutation_targets. Call start_generation with your evolutionary plan, "
                    "spawn 2 factor_worker tasks (at least 1 mutating/repairing an existing parent "
                    "using parent_id to improve turnover/signal/orthogonality, and 1 exploring an "
                    "distinct behavior or crossover), then ask a critic to review any screened "
                    "candidates, and call publish_generation_survivors."
                )
            )
            with generation_attempt(state, gen_idx, f"{campaign_id}-gen{gen_idx}") as (
                attempt,
                outcome,
            ):
                with DeepSeekHarness(
                    dsh_bin=str(dsh_bin),
                    dsh_home=str(dsh_home),
                    cwd=str(workspace),
                    runtime_cwd=str(workspace),
                    profile="sdk",
                    patches=(str(patch_file),),
                    provider=orch["provider"],
                    model=orch["model"],
                    max_tokens=int(orch["max_tokens"]),
                    reasoning_effort=orch["effective_effort"] or None,
                    base_url=guard.anthropic_base_url,
                    api_key=guard.local_key,
                    env=session_cfg.env,
                    request_timeout_seconds=systems.launcher.dsh_request_timeout_seconds,
                    shutdown_timeout_seconds=systems.launcher.dsh_shutdown_timeout_seconds,
                ) as harness:
                    run_res = harness.run(prompt, session_id=attempt["session_id"])

                # Passive IPC wait only: IndependentEvaluator runs in a separate OS process.
                released_reports = archive.sync_released_feedback()
                if feedback_wait_seconds > 0:
                    deadline = time.monotonic() + feedback_wait_seconds
                    while archive.pending_publications() and time.monotonic() < deadline:
                        if evaluator_alive is not None and not evaluator_alive():
                            break
                        time.sleep(systems.launcher.feedback_poll_seconds)
                        released_reports.extend(archive.sync_released_feedback())
                awaiting = archive.pending_publications()
                evaluator_lost = evaluator_gone(gen_idx, "after_generation")

                dsh_completed = run_res.finish_reason == "completed"
                if dsh_completed and not evaluator_lost:
                    outcome["status"] = "completed"
                else:
                    outcome["status"] = "incomplete"
                    outcome["detail"]["reason"] = (
                        "evaluator_unavailable" if evaluator_lost else "dsh_run_not_completed"
                    )
                outcome["detail"]["dsh_finish_reason"] = str(run_res.finish_reason)
                outcome["detail"]["awaiting_feedback"] = awaiting

            frontier_now = archive.frontier_summary()
            gen_record = {
                "generation": gen_idx,
                "status": outcome["generation_status"],
                "attempt": attempt["attempt"],
                "attempt_status": outcome["status"],
                "session_id": attempt["session_id"],
                "interrupted_attempts": attempt["interrupted_attempts"],
                "elapsed_seconds": round(time.monotonic() - gen_t0, 2),
                "dsh_finish_reason": run_res.finish_reason,
                "orchestrator_summary": run_res.final_response[:1200]
                if run_res.final_response
                else "",
                "newly_evaluated_reports": released_reports,
                "awaiting_feedback": awaiting,
                "tier_counts": frontier_now["tier_counts"],
                "total_candidates": frontier_now["total_candidates"],
                "spend_snapshot": evo_ledger.stage_a_spend_summary(),
            }
            if run_res.finish_reason != "completed" or frontier_now["total_candidates"] == 0:
                gen_record["debug_tool_results"] = [
                    e["data"]["message"]
                    for e in run_res.events
                    if e.get("type") == "tool/result" and isinstance(e.get("data"), dict)
                ]
            generation_logs.append(gen_record)
            (camp_root / f"generation_{gen_idx:02d}.json").write_text(
                json.dumps(gen_record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
            if outcome["generation_status"] != "completed":
                # A generation that did not complete is never built upon by the next one.
                campaign_status = "incomplete"
                stop_reason = outcome["detail"].get("reason", "generation_not_completed")
                log.error(
                    "generation_not_completed",
                    generation_id=gen_idx,
                    run_id=attempt["session_id"],
                    outcome="failed",
                    generation_status=outcome["generation_status"],
                    reason=stop_reason,
                )
                break

    final_frontier = archive.frontier_summary()
    final_spend = evo_ledger.stage_a_spend_summary()
    summary_doc = {
        "campaign_id": campaign_id,
        "completed_at": datetime.now(UTC).isoformat(),
        "status": campaign_status,
        "stop_reason": stop_reason,
        "generations_requested": generations,
        "dataset": dataset_key,
        "profile": profile_name,
        "routing": routing,
        "elapsed_seconds": round(time.monotonic() - started_wall, 2),
        "generations": generation_logs,
        "generation_attempts": archive.generation_attempts(),
        "final_frontier": final_frontier,
        "spend": final_spend,
    }
    (camp_root / "CAMPAIGN_SUMMARY.json").write_text(
        json.dumps(summary_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary_doc


def campaign_exit_code(summary: dict[str, Any]) -> int:
    """0 only when every requested generation completed."""
    return 0 if summary.get("status") == "completed" else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--generations", type=int, default=1)
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument("--sublimit-cny", type=float, default=None)
    parser.add_argument("--feedback-wait-seconds", type=float, default=0.0)
    args = parser.parse_args()

    result = run_evolution_campaign(
        private_dir=args.private.resolve(),
        dataset_key=args.dataset,
        campaign_id=args.campaign_id,
        generations=args.generations,
        profile_name=args.profile,
        sublimit_cny=args.sublimit_cny,
        feedback_wait_seconds=args.feedback_wait_seconds,
    )
    print(json.dumps(campaign_report(result), indent=2))
    return campaign_exit_code(result)


def campaign_report(result: dict[str, Any]) -> dict[str, Any]:
    """The short operator summary printed by the runner and the paired launcher."""
    return {
        "campaign_id": result["campaign_id"],
        "dataset": result["dataset"],
        "status": result["status"],
        "stop_reason": result["stop_reason"],
        "generations_requested": result["generations_requested"],
        "generations_completed": sum(g.get("status") == "completed" for g in result["generations"]),
        "total_candidates": result["final_frontier"]["total_candidates"],
        "tier_counts": result["final_frontier"]["tier_counts"],
        "spend": result["spend"],
    }


if __name__ == "__main__":
    raise SystemExit(main())
