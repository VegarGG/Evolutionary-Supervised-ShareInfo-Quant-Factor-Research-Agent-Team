"""Launch Stage A campaign with IndependentEvaluator running in a separate OS process."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from qfh_evo.archive import ShareInfoArchive
from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
from qfh_evo.runner import run_evolution_campaign


def _subprocess_env() -> dict[str, str]:
    py_paths = [
        str(REPO_ROOT / "harness/src"),
        str(REPO_ROOT / "packages/qfr_core/src"),
        str(REPO_ROOT / "packages/qfr_eval/src"),
    ]
    existing = os.environ.get("PYTHONPATH", "")
    if existing:
        py_paths.append(existing)
    return {**os.environ, "PYTHONPATH": os.pathsep.join(py_paths)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--generations", type=int, default=1)
    parser.add_argument("--profile", default="glm_hetero")
    parser.add_argument("--sublimit-cny", type=float, default=None)
    parser.add_argument("--poll-interval-seconds", type=float, default=0.25)
    parser.add_argument("--feedback-wait-seconds", type=float, default=60.0)
    args = parser.parse_args(argv)

    private_dir = args.private.resolve()
    env = _subprocess_env()
    eval_cmd = [
        sys.executable,
        "-m",
        "qfh_evo.evaluator",
        "--private",
        str(private_dir),
        "--dataset",
        args.dataset,
        "--campaign-id",
        args.campaign_id,
    ]
    eval_proc = subprocess.Popen(
        [
            *eval_cmd,
            "--daemon",
            "--poll-interval-seconds",
            str(args.poll_interval_seconds),
        ],
        env=env,
    )
    try:
        result = run_evolution_campaign(
            private_dir=private_dir,
            dataset_key=args.dataset,
            campaign_id=args.campaign_id,
            generations=args.generations,
            profile_name=args.profile,
            sublimit_cny=args.sublimit_cny,
            feedback_wait_seconds=args.feedback_wait_seconds,
        )
    finally:
        eval_proc.terminate()
        try:
            eval_proc.wait(timeout=10.0)
        except subprocess.TimeoutExpired:
            eval_proc.kill()
            eval_proc.wait(timeout=5.0)

    # Final --once drain so any late outbox survivor is settled cleanly in the archive.
    subprocess.run([*eval_cmd, "--once"], env=env, check=True)
    camp_root = private_dir / "evo-campaigns" / args.campaign_id
    archive = ShareInfoArchive(
        camp_root / "research" / "archive.sqlite3",
        camp_root / "ipc" / "outbox",
        camp_root / "ipc" / "feedback",
    )
    archive.sync_released_feedback()
    result["final_frontier"] = archive.frontier_summary()
    (camp_root / "CAMPAIGN_SUMMARY.json").write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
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
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
