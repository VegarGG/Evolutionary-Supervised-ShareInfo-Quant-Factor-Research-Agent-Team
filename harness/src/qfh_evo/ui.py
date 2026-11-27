"""Interactive DSH Web UI entry point for Stage A evolutionary campaigns (W0 ONLY).

Launches `dsh web` wired to:
- `ResearchDaemonServer` (Bounded W0 Workbench + ShareInfo Archive, never `zones/full`),
- `MultiRouteGuardProxy` + shared `StageASpendLedger`,
- `harness/configs/web-credentials.patch.yml` and a generated `evo-web.patch.yml`.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from qfr_core.data.snapshot import ZoneDirs, current_snapshot

from qfh.budget import Ledger
from qfh.workspace import isolated_workspace
from qfh_evo.archive import ShareInfoArchive
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonServer, ResearchDaemonState
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.guard import (
    MultiRouteGuardProxy,
    StageASpendLedger,
    load_evo_roles_config,
    make_default_campaign_ledger,
)
from qfh_evo.protocol_card import build_public_protocol_card
from qfh_evo.runner import (
    _toolchain_path,
    ensure_dsh_credential_store,
    install_dsh_plugin,
    load_credentials,
    write_dsh_evo_patch,
)


def prepare_ui_session(
    *,
    private_dir: Path,
    dataset_key: str,
    campaign_id: str,
    profile_name: str = "glm_hetero",
    port: int = 3080,
    sublimit_cny: float | None = None,
    dry_run: bool = False,
    ledger_override: Ledger | None = None,
) -> dict[str, Any]:
    """Prepare W0 research state and DSH Web patch config without importing Evaluator."""
    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    proto_path = REPO_ROOT / dspec["protocol"]
    pub_card = build_public_protocol_card(
        proto_path, REPO_ROOT / "configs/release_policies/default_v1.yaml"
    )
    protocol_id = str(pub_card["protocol"]["protocol_id"])

    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    res_snap_path = current_snapshot(zones.research)

    camp_root = private_dir / "evo-campaigns" / campaign_id
    research_dir = camp_root / "research"
    ipc_dir = camp_root / "ipc"
    dsh_home = camp_root / "dsh-web-home"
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
        protocol_id=protocol_id,
        dataset_label=dspec["label"],
    )

    base_ledger = ledger_override or make_default_campaign_ledger(private_dir)
    sub_micro = int(round(sublimit_cny * 1_000_000)) if sublimit_cny is not None else None
    evo_ledger = StageASpendLedger(
        base_ledger, roles_cfg, campaign_id, sublimit_micro_cny=sub_micro
    )

    creds = load_credentials(private_dir)
    if dry_run:
        creds = {
            "ZAI_CODING_CN_API_KEY": creds.get("ZAI_CODING_CN_API_KEY") or "dry-run-key",
            "DEEPSEEK_API_KEY": creds.get("DEEPSEEK_API_KEY") or "dry-run-key",
        }
        ensure_dsh_credential_store(dsh_home, creds)
        patch_file = camp_root / "evo-web.patch.yml"
        routing = write_dsh_evo_patch(
            patch_file,
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            daemon_url="http://127.0.0.1:0/daemon",
            daemon_token=daemon_state.token,
            relay_url="http://127.0.0.1:0/relay",
            relay_key="dry-run-local-key",
            include_web_overrides=True,
        )
        return {
            "status": "dry_run_ready",
            "dataset": dataset_key,
            "profile": profile_name,
            "campaign_id": campaign_id,
            "port": port,
            "dsh_home": str(dsh_home),
            "workspace": str(workspace),
            "patch_file": str(patch_file),
            "web_credentials_patch": str(REPO_ROOT / "harness/configs/web-credentials.patch.yml"),
            "routing": routing,
        }

    return {
        "roles_cfg": roles_cfg,
        "daemon_state": daemon_state,
        "evo_ledger": evo_ledger,
        "creds": creds,
        "camp_root": camp_root,
        "dsh_home": dsh_home,
        "workspace": workspace,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), default="csi300_s1")
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument("--campaign-id", default="interactive-evo-ui")
    parser.add_argument("--port", type=int, default=3080)
    parser.add_argument("--sublimit-cny", type=float, default=None)
    parser.add_argument("--install-plugin", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    private_dir = args.private.resolve()
    private_dir.mkdir(parents=True, exist_ok=True)
    private_dir.chmod(0o700)

    if args.dry_run:
        summary = prepare_ui_session(
            private_dir=private_dir,
            dataset_key=args.dataset,
            campaign_id=args.campaign_id,
            profile_name=args.profile,
            port=args.port,
            sublimit_cny=args.sublimit_cny,
            dry_run=True,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0

    ctx = prepare_ui_session(
        private_dir=private_dir,
        dataset_key=args.dataset,
        campaign_id=args.campaign_id,
        profile_name=args.profile,
        port=args.port,
        sublimit_cny=args.sublimit_cny,
        dry_run=False,
    )
    dsh_bin = Path(sys.executable).with_name("dsh")
    dsh_home: Path = ctx["dsh_home"]
    workspace: Path = ctx["workspace"]
    camp_root: Path = ctx["camp_root"]
    creds: dict[str, str] = ctx["creds"]
    roles_cfg: dict[str, Any] = ctx["roles_cfg"]
    daemon_state: ResearchDaemonState = ctx["daemon_state"]
    evo_ledger: StageASpendLedger = ctx["evo_ledger"]

    if args.install_plugin:
        install_dsh_plugin(dsh_bin, dsh_home, profile="web")

    with (
        ResearchDaemonServer(daemon_state) as daemon,
        MultiRouteGuardProxy(
            ledger=evo_ledger,
            wire_dir=camp_root / "wire",
            allowed_models=set(roles_cfg["models"].keys()),
            allowed_tools=None,
            credentials=creds,
        ) as guard,
    ):
        ensure_dsh_credential_store(
            dsh_home,
            {
                "ZAI_CODING_CN_API_KEY": creds.get("ZAI_CODING_CN_API_KEY", ""),
                "DEEPSEEK_API_KEY": guard.local_key,
            },
        )
        patch_file = camp_root / "evo-web.patch.yml"
        write_dsh_evo_patch(
            patch_file,
            roles_cfg=roles_cfg,
            profile_name=args.profile,
            daemon_url=daemon.url,
            daemon_token=daemon_state.token,
            relay_url=guard.base_url,
            relay_key=guard.local_key,
            include_web_overrides=True,
        )
        env = {
            **os.environ,
            "PATH": _toolchain_path(),
            "DSH_HOME": str(dsh_home),
            "DSH_TELEMETRY_MODE": "DISABLED",
            "OTEL_SDK_DISABLED": "true",
            "DSH_PRIMARY_RUNTIME": "",
            "ANTHROPIC_API_KEY": "",
            "OPENAI_API_KEY": "",
        }
        web_cred_patch = REPO_ROOT / "harness/configs/web-credentials.patch.yml"
        proc = subprocess.Popen(
            [
                str(dsh_bin),
                "web",
                "--patch",
                str(web_cred_patch),
                "--patch",
                str(patch_file),
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--no-open",
            ],
            env=env,
            cwd=str(workspace),
        )
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait(timeout=15.0)
        return int(proc.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
