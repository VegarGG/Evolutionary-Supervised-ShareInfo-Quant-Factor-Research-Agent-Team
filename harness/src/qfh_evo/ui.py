"""Interactive DSH Web UI entry point for Stage A evolutionary campaigns (W0 ONLY).

Launches `dsh web` wired to:
- `ResearchDaemonServer` (Bounded W0 Workbench + ShareInfo Archive, never `zones/full`),
- the same guard configuration as the SDK runner (`runner.build_stage_a_guard`): the Stage A
  tool allowlist, the active profile's models only, and the existing campaign ledger,
- `harness/configs/web-credentials.patch.yml` and a generated `evo-web.patch.yml`.

The DSH child receives the guard's loopback relay key and a sanitized environment. A dry run
only prints the planned launch. By default an independent evaluator is supervised alongside
the web server to deliver released W1 feedback.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from qfr_core.data.snapshot import ZoneDirs, current_snapshot

from qfh.budget import BudgetRefused, Ledger
from qfh.workspace import isolated_workspace
from qfh_evo.daemon import ResearchDaemonServer
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.guard import MultiRouteGuardProxy, load_evo_roles_config
from qfh_evo.protocol_card import build_public_protocol_card
from qfh_evo.runner import (
    DRY_RUN_RELAY_KEY,
    DshSessionConfig,
    build_research_state,
    build_stage_a_guard,
    configure_dsh_session,
    install_dsh_plugin,
    open_stage_a_ledger,
    profile_models,
    resolve_upstream_credentials,
    write_dsh_evo_patch,
)
from qfh_evo.supervisor import (
    EvaluatorStartError,
    SupervisedEvaluator,
    restore_committed_manifests,
    run_supervised,
    settle_archive,
)
from qfh_evo.systems import load_systems_config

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
    """Preflight the UI and describe its configuration without importing the evaluator.

    A live launch opens the existing campaign ledger and reads the profile's credentials
    before any campaign folder is created. `offline=True` is the scripted test mode with a
    synthetic `ledger_override`. A dry run does neither.
    """
    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    roles_cfg = load_evo_roles_config(REPO_ROOT / "configs/evo/roles.yaml")
    camp_root = private_dir / "evo-campaigns" / campaign_id
    dsh_home = camp_root / "dsh-web-home"
    patch_file = camp_root / "evo-web.patch.yml"
    if dry_run:
        profile_models(roles_cfg, profile_name)
        routing = write_dsh_evo_patch(
            None,
            roles_cfg=roles_cfg,
            profile_name=profile_name,
            daemon_url="http://127.0.0.1:0/daemon",
            daemon_token="dry-run",
            relay_url="http://127.0.0.1:0/relay",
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
            "workspace": str(camp_root / "research-workspace"),
            "patch_file": str(patch_file),
            "web_credentials_patch": str(WEB_CREDENTIALS_PATCH),
            "routing": routing,
            "credentials_read": False,
            "ledger_opened": False,
        }

    evo_ledger = open_stage_a_ledger(
        private_dir=private_dir,
        roles_cfg=roles_cfg,
        campaign_id=campaign_id,
        sublimit_cny=sublimit_cny,
        ledger_override=ledger_override,
        offline=offline,
    )
    evo_ledger.check_admission(profile_models(roles_cfg, profile_name))
    creds = resolve_upstream_credentials(private_dir, roles_cfg, profile_name, offline=offline)
    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    return {
        "research_snapshot_path": current_snapshot(zones.research),
        "public_card": build_public_protocol_card(REPO_ROOT / dspec["protocol"]),
        "dataset_label": dspec["label"],
        "roles_cfg": roles_cfg,
        "profile_name": profile_name,
        "evo_ledger": evo_ledger,
        "creds": creds,
        "camp_root": camp_root,
        "dsh_home": dsh_home,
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
    camp_root: Path = ctx["camp_root"]
    daemon_state = build_research_state(
        research_snapshot_path=ctx["research_snapshot_path"],
        public_card=ctx["public_card"],
        roles_cfg=ctx["roles_cfg"],
        camp_root=camp_root,
        dataset_label=ctx["dataset_label"],
        root_session_claims=load_systems_config().campaign.ui_root_session_claims,
    ).daemon_state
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


def _stop_web(proc: subprocess.Popen, timeout: float) -> None:
    # The native launcher can exit before its Web descendants. Target the session that
    # this launcher created, including when the main DSH process has already returned.
    if os.name == "posix":
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                proc.poll()  # Reap the leader so a zombie cannot keep its group alive.
                os.killpg(proc.pid, 0)
                time.sleep(min(0.05, remaining))
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
    proc.wait(timeout=timeout)


def _serve_web(
    prepared: dict[str, Any],
    port: int,
    install_plugin: bool,
    evaluator_alive: Callable[[], bool] | None,
) -> int:
    settings = load_systems_config().launcher
    dsh_bin = Path(sys.executable).with_name("dsh")
    if install_plugin:
        install_dsh_plugin(dsh_bin, prepared["dsh_home"], profile="web")

    with ui_services(prepared) as services:
        if evaluator_alive is not None and not evaluator_alive():
            raise RuntimeError("evaluator exited before DSH Web started")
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
                str(port),
                "--no-open",
            ],
            env=services.session.env,
            start_new_session=os.name == "posix",
            cwd=str(isolated_workspace(prepared["camp_root"])),
        )
        try:
            if evaluator_alive is None:
                return proc.wait()
            while evaluator_alive():
                try:
                    return proc.wait(timeout=settings.evaluator_ready_poll_seconds)
                except subprocess.TimeoutExpired:
                    continue
            raise RuntimeError("evaluator exited while DSH Web was running")
        except KeyboardInterrupt:
            return 130
        finally:
            _stop_web(proc, settings.dsh_shutdown_timeout_seconds)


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
        help="Stage A total exposure limit in CNY (default: roles.yaml)",
    )
    parser.add_argument("--install-plugin", action="store_true")
    parser.add_argument(
        "--evaluator",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="manage the paired evaluator (default); use --no-evaluator for an external daemon",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    private_dir = args.private.resolve()
    if not args.dry_run and private_dir.is_dir():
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
        print(
            json.dumps(
                {**prepared, "evaluator": "paired" if args.evaluator else "external"},
                indent=2,
                sort_keys=True,
            )
        )
        return 0

    def serve(alive: Callable[[], bool] | None = None) -> int:
        return _serve_web(prepared, args.port, args.install_plugin, alive)

    if not args.evaluator:
        return serve()

    evaluator = SupervisedEvaluator(
        private_dir=private_dir, dataset_key=args.dataset, campaign_id=args.campaign_id
    )
    try:
        run = run_supervised(
            evaluator,
            lambda alive: {"exit_code": serve(alive)},
            before_drain=lambda: restore_committed_manifests(prepared["camp_root"]),
            drain_only_if_ready=True,
        )
    finally:
        if evaluator.ready:
            settle_archive(prepared["camp_root"])
    if run.error is not None:
        print(str(run.error), file=sys.stderr)
        return 2 if isinstance(run.error, EvaluatorStartError) else 1
    assert run.result is not None
    exit_code = int(run.result["exit_code"])
    if run.evaluator["exited_before_stop"] or run.evaluator["final_drain"]["status"] != "ok":
        return exit_code or 1
    return exit_code


if __name__ == "__main__":
    # Service supervisors may terminate the launcher directly instead of sending Ctrl-C.
    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _terminate)
    raise SystemExit(main())
