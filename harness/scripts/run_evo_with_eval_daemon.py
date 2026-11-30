"""Launch a Stage A campaign with its IndependentEvaluator supervised in a separate OS process.

This is the paired operator target (`just harness-evo-paired`). Order of work:

1. Preflight. Spend authority, credentials and the dataset are checked before any process
   starts, so a refused launch leaves no campaign folder behind.
2. The evaluator daemon starts and must report ready: it holds the owner-private lock and its
   official ledger is bound to this snapshot pair, protocol, epoch and metric code.
3. The campaign runs with a liveness probe. If the evaluator dies, the campaign stops before
   the next generation spends anything and the generation is recorded as incomplete.
4. Always, also after an error: the daemon is stopped, committed manifests are restored to the
   outbox, and one final `--once` drain settles what the daemon had not reached.
5. Released feedback is synced into the archive and CAMPAIGN_SUMMARY.json is written.

Exit codes: 0 every requested generation completed and the drain was clean; 1 the campaign is
incomplete or failed, the evaluator exited early, or the drain failed; 2 the launch was
refused before research started.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qfh.budget import BudgetRefused
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.runner import (
    campaign_exit_code,
    campaign_report,
    preflight_campaign,
    run_evolution_campaign,
)
from qfh_evo.supervisor import (
    EvaluatorStartError,
    SupervisedEvaluator,
    restore_committed_manifests,
    run_supervised,
    settle_archive,
)
from qfh_evo.systems import load_systems_config

_REFUSALS = (BudgetRefused, ValueError, RuntimeError)


def _write_summary(camp_root: Path, summary: dict[str, Any]) -> None:
    (camp_root / "CAMPAIGN_SUMMARY.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    launcher = load_systems_config().launcher
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--generations", type=int, default=1)
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument(
        "--sublimit-cny",
        type=float,
        default=None,
        help="tighten the Stage A sublimit for this launch; it can never raise it",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=None,
        help="evaluator poll interval; default evaluator.poll_interval_seconds in systems.yaml",
    )
    parser.add_argument(
        "--feedback-wait-seconds",
        type=float,
        default=launcher.feedback_wait_seconds,
        help="how long each generation waits for released feedback before the next one",
    )
    args = parser.parse_args(argv)

    private_dir = args.private.resolve()
    request = dict(
        private_dir=private_dir,
        dataset_key=args.dataset,
        campaign_id=args.campaign_id,
        generations=args.generations,
        profile_name=args.profile,
        sublimit_cny=args.sublimit_cny,
    )
    try:
        preflight_campaign(**request)
    except _REFUSALS as exc:
        # A missing ledger, authority, credential or dataset stops the launch here.
        print(json.dumps({"status": "refused", "error": str(exc)}), file=sys.stderr)
        return 2

    camp_root = private_dir / "evo-campaigns" / args.campaign_id
    evaluator = SupervisedEvaluator(
        private_dir=private_dir,
        dataset_key=args.dataset,
        campaign_id=args.campaign_id,
        settings=launcher,
        poll_interval_seconds=args.poll_interval_seconds,
    )
    run = run_supervised(
        evaluator,
        lambda alive: run_evolution_campaign(
            **request,
            feedback_wait_seconds=args.feedback_wait_seconds,
            evaluator_alive=alive,
        ),
        before_drain=lambda: restore_committed_manifests(camp_root),
    )
    settled = settle_archive(camp_root)
    archive, frontier = settled if settled is not None else (None, None)

    report: dict[str, Any]
    if run.result is not None:
        summary = run.result
        if frontier is not None:
            summary["final_frontier"] = frontier
        summary["evaluator"] = run.evaluator
        _write_summary(camp_root, summary)
        report = campaign_report(summary)
        exit_code = campaign_exit_code(summary)
    else:
        not_ready = isinstance(run.error, EvaluatorStartError)
        error_type = type(run.error).__name__ if run.error is not None else "unknown"
        report = {
            "campaign_id": args.campaign_id,
            "dataset": args.dataset,
            "status": "refused" if not_ready else "failed",
            "stop_reason": "evaluator_not_ready" if not_ready else f"campaign_raised:{error_type}",
            "generations_requested": args.generations,
        }
        if isinstance(run.error, (EvaluatorStartError, *_REFUSALS)):
            report["error"] = str(run.error)[:500]
        if archive is not None and frontier is not None:
            report["total_candidates"] = frontier["total_candidates"]
            report["tier_counts"] = frontier["tier_counts"]
            _write_summary(
                camp_root,
                {
                    **report,
                    "completed_at": datetime.now(UTC).isoformat(),
                    "profile": args.profile,
                    "generation_attempts": archive.generation_attempts(),
                    "final_frontier": frontier,
                    "evaluator": run.evaluator,
                },
            )
        exit_code = 2 if not_ready else 1
    report["evaluator"] = run.evaluator
    if run.evaluator["exited_before_stop"] or run.evaluator["final_drain"]["status"] != "ok":
        exit_code = exit_code or 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
