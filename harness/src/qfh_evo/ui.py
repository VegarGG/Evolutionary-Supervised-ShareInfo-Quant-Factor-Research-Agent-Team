"""Interactive DSH Web UI entry point for Stage A evolutionary campaigns (W0 ONLY).

Launches `dsh web` wired to:
- `ResearchDaemonServer` (Bounded W0 Workbench + ShareInfo Archive, never `zones/full`),
- the same guard configuration as the SDK runner (`runner.build_stage_a_guard`): the Stage A
  tool allowlist, the active profile's models only, and the existing campaign ledger,
- `harness/configs/web-credentials.patch.yml` and a generated `evo-web.patch.yml`.

The DSH child receives the guard's loopback relay key and a sanitized environment. A dry run
reads no credential and opens no ledger.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qfr_core.data.snapshot import ZoneDirs, current_snapshot

from qfh.budget import BudgetRefused, Ledger
from qfh.workspace import isolated_workspace
from qfh_evo.archive import ShareInfoArchive
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonServer, ResearchDaemonState
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.guard import MultiRouteGuardProxy, load_evo_roles_config
from qfh_evo.protocol_card import build_public_protocol_card
from qfh_evo.runner import (
    DRY_RUN_RELAY_KEY,
    DshSessionConfig,
    build_stage_a_guard,
    configure_dsh_session,
    install_dsh_plugin,
    open_stage_a_ledger,
    resolve_upstream_credentials,
)

WEB_CREDENTIALS_PATCH = REPO_ROOT / "harness/configs/web-credentials.patch.yml"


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
    offline: bool = False,
) -> dict[str, Any]:
    """Prepare W0 research state and DSH Web patch config without importing Evaluator.

    A live launch opens the existing campaign ledger and reads the profile's credentials
    before any campaign folder is created. `offline=True` is the scripted test mode with a
    synthetic `ledger_override`. A dry run does neither.
    """
    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    proto_path = REPO_ROOT / dspec["protocol"]
    pub_card = build_public_protocol_card(
        proto_path, REPO_ROOT / "configs/release_policies/default_v1.yaml"
    )
    protocol_id = str(pub_card["protocol"]["protocol_id"])

    evo_ledger = None
    creds: dict[str, str] = {}
    if not dry_run:
        evo_ledger = open_stage_a_ledger(
            private_dir=private_dir,
            roles_cfg=roles_cfg,
            campaign_id=campaign_id,
            sublimit_cny=sublimit_cny,
            ledger_override=ledger_override,
            offline=offline,
        )
        creds = resolve_upstream_credentials(private_dir, roles_cfg, profile_name, offline=offline)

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

    if dry_run:
        session_cfg = configure_dsh_session(
            dsh_home=dsh_home,
            patch_file=camp_root / "evo-web.patch.yml",
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            daemon_url="http://127.0.0.1:0/daemon",
            daemon_token=daemon_state.token,
            relay_url="http://127.0.0.1:0/relay",
            anthropic_base_url="http://127.0.0.1:0/anthropic",
            relay_key=DRY_RUN_RELAY_KEY,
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
            "patch_file": str(session_cfg.patch_file),
            "web_credentials_patch": str(WEB_CREDENTIALS_PATCH),
            "routing": session_cfg.routing,
            "credentials_read": False,
            "ledger_opened": False,
        }

    return {
        "roles_cfg": roles_cfg,
        "profile_name": profile_name,
        "daemon_state": daemon_state,
        "evo_ledger": evo_ledger,
        "creds": creds,
        "camp_root": camp_root,
        "dsh_home": dsh_home,
        "workspace": workspace,
    }


@dataclass(frozen=True)
class UiServices:
    daemon: ResearchDaemonServer
    guard: MultiRouteGuardProxy
    session: DshSessionConfig


@contextmanager
def ui_services(ctx: dict[str, Any], *, http_client_factory=None) -> Iterator[UiServices]:
    """Start the research daemon and the guard for a web UI launch, and configure DSH.

    Uses the runner's guard and session builders, so the UI gets the same tool allowlist,
    model set, relay-key-only credential store and sanitized environment as the SDK path.
    """
    daemon_state: ResearchDaemonState = ctx["daemon_state"]
    camp_root: Path = ctx["camp_root"]
    with (
        ResearchDaemonServer(daemon_state) as daemon,
        build_stage_a_guard(
            evo_ledger=ctx["evo_ledger"],
            roles_cfg=ctx["roles_cfg"],
            profile_name=ctx["profile_name"],
            wire_dir=camp_root / "wire",
            credentials=ctx["creds"],
            http_client_factory=http_client_factory,
        ) as guard,
    ):
        session_cfg = configure_dsh_session(
            dsh_home=ctx["dsh_home"],
            patch_file=camp_root / "evo-web.patch.yml",
            roles_cfg=ctx["roles_cfg"],
            profile_name=ctx["profile_name"],
            daemon_url=daemon.url,
            daemon_token=daemon_state.token,
            relay_url=guard.base_url,
            anthropic_base_url=guard.anthropic_base_url,
            relay_key=guard.local_key,
            include_web_overrides=True,
        )
        yield UiServices(daemon=daemon, guard=guard, session=session_cfg)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), default="csi300_s1")
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument("--campaign-id", default="interactive-evo-ui")
    parser.add_argument("--port", type=int, default=3080)
    parser.add_argument(
        "--sublimit-cny",
        type=float,
        default=None,
        help="tighten the Stage A sublimit for this launch; it can never raise it",
    )
    parser.add_argument("--install-plugin", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    private_dir = args.private.resolve()
    if private_dir.is_dir():
        private_dir.chmod(0o700)

    try:
        prepared = prepare_ui_session(
            private_dir=private_dir,
            dataset_key=args.dataset,
            campaign_id=args.campaign_id,
            profile_name=args.profile,
            port=args.port,
            sublimit_cny=args.sublimit_cny,
            dry_run=args.dry_run,
        )
    except (BudgetRefused, ValueError, RuntimeError) as exc:
        # A missing ledger, a missing credential or a missing dataset stops the launch here.
        print(json.dumps({"status": "refused", "error": str(exc)}), file=sys.stderr)
        return 2
    if args.dry_run:
        print(json.dumps(prepared, indent=2, sort_keys=True))
        return 0

    dsh_bin = Path(sys.executable).with_name("dsh")
    if args.install_plugin:
        install_dsh_plugin(dsh_bin, prepared["dsh_home"], profile="web")

    with ui_services(prepared) as services:
        proc = subprocess.Popen(
            [
                str(dsh_bin),
                "web",
                "--patch",
                str(WEB_CREDENTIALS_PATCH),
                "--patch",
                str(services.session.patch_file),
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--no-open",
            ],
            env=services.session.env,
            cwd=str(prepared["workspace"]),
        )
        try:
            proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait(timeout=15.0)
        return int(proc.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
