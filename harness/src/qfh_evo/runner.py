"""Stage A Evolutionary Campaign & DSH Web UI Runner.

Connects:
1. BoundedWorkbench + ShareInfoArchive inside ResearchDaemonServer (W0 Research Zone ONLY),
2. MultiRouteGuardProxy + StageASpendLedger over the shared SQLite campaign ledger,
3. Native DeepSeek Harness (SDK headless campaign mode OR interactive `dsh web` UI mode)
   with heterogeneous role routing (GLM-5.4 Orchestrator/Critic + GLM-5.3-Flash Workers,
   plus DeepSeek routes built in),
4. IndependentEvaluator (`zones/full` W1/W2/W3) running strictly between generations to
   release enum-only verdicts & DiagnosticFlags back to the Feedback directory.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from deepseek_harness import DeepSeekHarness
from qfr_core.data.snapshot import ZoneDirs, current_snapshot
from qfr_eval.ingest.config import load_epoch

from qfh.budget import Ledger
from qfh.workspace import isolated_workspace
from qfh_evo.archive import ShareInfoArchive
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonServer, ResearchDaemonState
from qfh_evo.evaluator import IndependentEvaluator
from qfh_evo.guard import (
    MultiRouteGuardProxy,
    StageASpendLedger,
    load_evo_roles_config,
    make_default_campaign_ledger,
)
from qfh_evo.protocol_card import build_public_protocol_card, load_full_protocol

REPO_ROOT = Path(__file__).resolve().parents[3]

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

DATASET_SPECS: dict[str, dict[str, str]] = {
    "csi300_s1": {
        "label": "A-Share CSI300 Stratified 30-Stock Subset (Rung S1)",
        "dir": "datasets/csi300_s1",
        "protocol": "configs/protocols/cn_csi300_subset_v1.yaml",
        "epoch": "stage_a_2022_2026",
        "market_note": (
            "China A-share CSI300 equities (T+1 settlement, 10%/20% price limits, "
            "5 bps buy / 15 bps sell incl. stamp duty). Focus on cross-sectional momentum, "
            "mean-reversion, volume-price divergence, volatility-scaled trend, and VWAP/close flow."
        ),
    },
    "cn_etf_e1": {
        "label": "Chinese Industry-Level ETFs 20-Sector Universe (Rung E1)",
        "dir": "datasets/cn_etf_e1",
        "protocol": "configs/protocols/cn_industry_etf_daily_v1.yaml",
        "epoch": "stage_a_2022_2026",
        "market_note": (
            "20 liquid Chinese sector/industry ETFs (zero stamp duty: 3 bps buy / 3 bps sell). "
            "Focus on cross-industry rotation, medium-horizon smoothed trend, volume-surge "
            "confirmation, dispersion/volatility scaling, and overextension reversal."
        ),
    },
}

ORCHESTRATOR_PERSONA = (
    "You are the Quantitative Factor Research Director leading a self-evolving multi-agent team. "
    "Workflow for one generation: "
    "(1) Call archive_status first to inspect W0 scope, MAP-Elites frontier, unexplored families, "
    "top mutation targets, released W1/W2 evaluator enum flags, and dead-end lessons. "
    "(2) If advancing beyond Generation 1, call start_generation with a concise evolutionary plan. "
    "(3) Delegate 2 focused factor_worker tasks via spawn_evo_worker (e.g., exploring distinct "
    "economic families in Gen 1, or mutating/crossing promising parents to cure HIGH_TURNOVER, "
    "COST_DOMINATED, or WEAK_SIGNAL in Gen 2+). "
    "(4) Call archive_status to see newly submitted pending_critic_candidates, then spawn 1 critic "
    "task via spawn_evo_worker to review every pending candidate. "
    "(5) Call archive_status and publish Critic-approved candidate_ids using "
    "publish_generation_survivors. Conclude with a concise summary of evolved factors."
)

WORKER_PERSONA = (
    "You are a fast Quantitative Factor Engineer working in qfr-dsl/1 on the W0 research snapshot. "
    "Fields start with $ ($open, $high, $low, $close, $vwap, $volume, $amount, $ret, $adv20). "
    "Workflow: "
    "(1) Use validate_dsl (free, unlimited) to verify syntax, coverage, lookahead, and uniqueness. "
    "(2) Use evaluate_w0_bounded (up to 6 evaluations) to test promising expressions and inspect "
    "signed_rankic_mean, subperiod stability, turnover, net_sharpe_band, diagnostic_flags, and "
    "parent_delta. Smooth noisy signals (e.g. EMA, Mean, WMA, TsZ) when turnover is high. "
    "(3) Submit 1 or 2 strongest non-duplicate candidates via submit_candidate. If an idea fails "
    "informatively, share one brief takeaway via record_dead_end, then finish concisely."
)

CRITIC_PERSONA = (
    "You are the Adversarial Quantitative Critic. Host code has already verified AST syntax, "
    "no-lookahead, coverage, and W0 arithmetic—never re-audit math or prose formatting. "
    "Your role is anti-bloat & economic plausibility filtering BEFORE the Independent W1/W2 "
    "Evaluator tests out-of-sample generalization: "
    "(1) REJECT candidates with SIGN_MISMATCH, near-zero/negative signed_rankic_mean (<0.010), "
    "extreme uncompensated turnover (>0.65), implausible economic narratives, or bloated >16-node "
    "Rube Goldberg formulas. "
    "(2) APPROVE parsimonious, economically coherent candidates that achieve positive W0 signal "
    "(signed_rankic_mean >= 0.012, turnover <= 0.55, w0_fitness >= 0.05) even when small-subset "
    "(20-30 instrument) NW t-stats are modest (0.5-1.8) or one subperiod is softer—so the "
    "Independent W1/W2 Evaluator can test out-of-sample survival and return enum feedback! "
    "Call submit_critic_review for every pending candidate with actionable mutation advice."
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


def load_credentials(private_dir: Path, secrets_dir: Path | None = None) -> dict[str, str]:
    """Load credentials from DSH store and/or operator secrets folder without logging values."""
    creds: dict[str, str] = {}
    dsh_cred_file = private_dir / "research-ui-home/.credentials.yaml"
    if dsh_cred_file.is_file():
        store = yaml.safe_load(dsh_cred_file.read_text(encoding="utf-8")) or {}
        refs = store.get("refs") or {}
        for k in ("ZAI_CODING_CN_API_KEY", "DEEPSEEK_API_KEY"):
            if isinstance(refs.get(k), str) and refs[k].strip():
                creds[k] = refs[k].strip()

    sdir = secrets_dir or (REPO_ROOT.parent / "secrets")
    if sdir.is_dir():
        glm_rtf = sdir / "glm_coding_plan_key.rtf"
        if "ZAI_CODING_CN_API_KEY" not in creds and glm_rtf.is_file():
            creds["ZAI_CODING_CN_API_KEY"] = read_rtf_secret(glm_rtf)
        ds_rtf = sdir / "deepseek_QFR_key.rtf"
        if "DEEPSEEK_API_KEY" not in creds and ds_rtf.is_file():
            creds["DEEPSEEK_API_KEY"] = read_rtf_secret(ds_rtf)
    return creds


def ensure_dsh_credential_store(dsh_home: Path, creds: dict[str, str]) -> None:
    dsh_home.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = dsh_home / ".credentials.yaml"
    store = (
        yaml.safe_load(path.read_text(encoding="utf-8"))
        if path.exists()
        else {"version": 1, "refs": {}}
    )
    store.setdefault("version", 1)
    store.setdefault("refs", {})
    changed = False
    for k, v in creds.items():
        if v and store["refs"].get(k) != v:
            store["refs"][k] = v
            changed = True
    if changed or not path.exists():
        path.write_text(yaml.safe_dump(store), encoding="utf-8")
        path.chmod(0o600)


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
                "config": {"maxTasks": 32},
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
    env = {
        **os.environ,
        "PATH": _toolchain_path(),
        "DSH_HOME": str(dsh_home),
        "DSH_TELEMETRY_MODE": "DISABLED",
        "OTEL_SDK_DISABLED": "true",
        "DSH_PRIMARY_RUNTIME": "",
    }
    for cmd_args in (["add", f"file:{plugin_dir}"], ["link", str(plugin_dir)]):
        proc = subprocess.run(
            [str(dsh_bin), "plugin", "--profile", profile, *cmd_args],
            env=env,
            capture_output=True,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace")[:800]
            raise RuntimeError(f"dsh plugin {' '.join(cmd_args)} failed ({proc.returncode}): {err}")


def run_evolution_campaign(
    *,
    private_dir: Path,
    dataset_key: str,
    campaign_id: str,
    generations: int = 1,
    profile_name: str = "glm_hetero",
    sublimit_cny: float | None = None,
    http_client_factory=None,
    ledger_override: Ledger | None = None,
) -> dict[str, Any]:
    """Execute a complete multi-generation evolutionary campaign via native DeepSeekHarness SDK."""
    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    epoch = load_epoch(REPO_ROOT / "configs", dspec["epoch"])
    proto_path = REPO_ROOT / dspec["protocol"]
    full_proto = load_full_protocol(proto_path)
    pub_card = build_public_protocol_card(
        proto_path, REPO_ROOT / "configs/release_policies/default_v1.yaml"
    )

    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    res_snap_path = current_snapshot(zones.research)
    full_snap_path = current_snapshot(zones.full)

    camp_root = private_dir / "evo-campaigns" / campaign_id
    research_dir = camp_root / "research"
    ipc_dir = camp_root / "ipc"
    eval_private_dir = camp_root / "eval_owner_private"
    dsh_home = camp_root / "dsh-home"
    workspace = isolated_workspace(camp_root)

    b_cfg = roles_cfg["stage_a_budget"]
    bwb = BoundedWorkbench(
        res_snap_path,
        pub_card,
        research_dir / "w0_trials.sqlite3",
        max_evals_per_worker=int(b_cfg["worker_w0_eval_quota"]),
        max_evals_per_generation=int(b_cfg["generation_w0_eval_quota"]),
    )
    archive = ShareInfoArchive(
        research_dir / "archive.sqlite3",
        ipc_dir / "outbox",
        ipc_dir / "feedback",
    )
    daemon_state = ResearchDaemonState(
        workbench=bwb,
        archive=archive,
        protocol_id=full_proto["protocol_id"],
        dataset_label=dspec["label"],
    )

    evaluator = IndependentEvaluator(
        full_snapshot_path=full_snap_path,
        protocol=full_proto,
        epoch=epoch,
        outbox_dir=ipc_dir / "outbox",
        feedback_dir=ipc_dir / "feedback",
        owner_private_dir=eval_private_dir,
    )

    base_ledger = ledger_override or make_default_campaign_ledger(private_dir)
    sub_micro = int(round(sublimit_cny * 1_000_000)) if sublimit_cny is not None else None
    evo_ledger = StageASpendLedger(
        base_ledger, roles_cfg, campaign_id, sublimit_micro_cny=sub_micro
    )

    creds = (
        {"ZAI_CODING_CN_API_KEY": "offline-key", "DEEPSEEK_API_KEY": "offline-key"}
        if http_client_factory is not None
        else load_credentials(private_dir)
    )
    dsh_bin = Path(sys.executable).with_name("dsh")
    install_dsh_plugin(dsh_bin, dsh_home, profile="sdk")

    generation_logs: list[dict[str, Any]] = []
    started_wall = time.monotonic()

    with (
        ResearchDaemonServer(daemon_state) as daemon,
        MultiRouteGuardProxy(
            ledger=evo_ledger,
            wire_dir=camp_root / "wire",
            allowed_models=set(roles_cfg["models"].keys()),
            allowed_tools=EVO_TOOLS,
            credentials=creds,
            http_client_factory=http_client_factory,
        ) as guard,
    ):
        ensure_dsh_credential_store(
            dsh_home,
            {
                "ZAI_CODING_CN_API_KEY": creds.get("ZAI_CODING_CN_API_KEY", ""),
                "DEEPSEEK_API_KEY": guard.local_key,
            },
        )
        patch_file = camp_root / "evo-sdk.patch.yml"
        routing = write_dsh_evo_patch(
            patch_file,
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            daemon_url=daemon.url,
            daemon_token=daemon_state.token,
            relay_url=guard.base_url,
            relay_key=guard.local_key,
        )
        orch = routing["orchestrator"]

        for gen_idx in range(1, generations + 1):
            gen_t0 = time.monotonic()
            archive.ensure_generation(gen_idx, f"Generation {gen_idx} campaign turn")
            prompt = (
                f"Execute Generation {gen_idx} of {generations} on {dspec['label']}.\n"
                f"Market context: {dspec['market_note']}\n"
                + (
                    "Generation 1 goal: Call archive_status, spawn 2 factor_worker tasks to "
                    "explore 2 distinct economic families (using validate_dsl & "
                    "evaluate_w0_bounded and submitting non-duplicate candidates), then spawn "
                    "1 critic task to review pending candidates, and call "
                    "publish_generation_survivors on approved IDs."
                    if gen_idx == 1
                    else f"Generation {gen_idx} goal: Call archive_status to inspect released "
                    "W1/W2 evaluator feedback (eval_tier and eval_flags), niche_elites, and "
                    "top_mutation_targets. Call start_generation with your evolutionary plan, "
                    "spawn 2 factor_worker tasks (at least 1 mutating/repairing an existing parent "
                    "using parent_id to improve turnover/signal/orthogonality, and 1 exploring an "
                    "uncovered family or crossover), then spawn 1 critic task to review new "
                    "candidates, and call publish_generation_survivors."
                )
            )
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
                env={
                    "PATH": _toolchain_path(),
                    "DSH_TELEMETRY_MODE": "DISABLED",
                    "OTEL_SDK_DISABLED": "true",
                    "DSH_PRIMARY_RUNTIME": "",
                    "ANTHROPIC_API_KEY": "",
                    "OPENAI_API_KEY": "",
                },
                request_timeout_seconds=600.0,
                shutdown_timeout_seconds=15.0,
            ) as harness:
                run_res = harness.run(
                    prompt,
                    session_id=f"{campaign_id}-gen{gen_idx}",
                )

            # Independent Evaluator polls Outbox on its schedule between generations!
            released_reports = evaluator.poll_once()
            archive.sync_released_feedback()
            frontier_now = archive.frontier_summary()

            gen_record = {
                "generation": gen_idx,
                "elapsed_seconds": round(time.monotonic() - gen_t0, 2),
                "dsh_finish_reason": run_res.finish_reason,
                "orchestrator_summary": run_res.final_response[:1200]
                if run_res.final_response
                else "",
                "newly_evaluated_reports": released_reports,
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

    final_frontier = archive.frontier_summary()
    final_spend = evo_ledger.stage_a_spend_summary()
    summary_doc = {
        "campaign_id": campaign_id,
        "completed_at": datetime.now(UTC).isoformat(),
        "dataset": dataset_key,
        "profile": profile_name,
        "routing": routing,
        "elapsed_seconds": round(time.monotonic() - started_wall, 2),
        "generations": generation_logs,
        "final_frontier": final_frontier,
        "spend": final_spend,
    }
    (camp_root / "CAMPAIGN_SUMMARY.json").write_text(
        json.dumps(summary_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return summary_doc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--generations", type=int, default=1)
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument("--sublimit-cny", type=float, default=None)
    args = parser.parse_args()

    result = run_evolution_campaign(
        private_dir=args.private.resolve(),
        dataset_key=args.dataset,
        campaign_id=args.campaign_id,
        generations=args.generations,
        profile_name=args.profile,
        sublimit_cny=args.sublimit_cny,
    )
    print(
        json.dumps(
            {
                "campaign_id": result["campaign_id"],
                "dataset": result["dataset"],
                "generations_completed": len(result["generations"]),
                "total_candidates": result["final_frontier"]["total_candidates"],
                "tier_counts": result["final_frontier"]["tier_counts"],
                "spend": result["spend"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
