"""Supervision of the out-of-process IndependentEvaluator for a paired Stage A launch.

Operator tooling. It starts `python -m qfh_evo.evaluator` as its own OS process and never
imports evaluator code, so research and official measurement stay in separate processes.

What it gives the paired launcher and the offline smoke:
- research starts only after the evaluator daemon holds its lock, has passed its ledger
  binding check and reports ready;
- the runner gets a liveness probe, so a dead evaluator stops the campaign before the next
  generation spends anything;
- the daemon is always stopped and one final `--once` drain always runs, also when the
  campaign raised, and neither cleanup step can hide the campaign's own error.

The evaluator's output goes to a log file inside its owner-private directory. It can hold
stack traces from official measurement, so it is never mixed into the research console.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from qfh_evo.archive import ShareInfoArchive
from qfh_evo.datasets import REPO_ROOT
from qfh_evo.eventlog import get_event_log
from qfh_evo.ipc import EVALUATOR_STATUS_FILE, EvaluatorStatus, parse_json_strict
from qfh_evo.runner import without_credentials
from qfh_evo.systems import LauncherSettings, load_systems_config

EVALUATOR_LOG_FILE = "evaluator.log"
_MAX_STATUS_BYTES = 4096
# The daemon writes its status after the launcher recorded the start time. A small allowance
# covers clocks that tick between the two processes' reads.
_STATUS_CLOCK_ALLOWANCE = timedelta(seconds=2)


class EvaluatorStartError(RuntimeError):
    """The evaluator daemon did not become ready. Research was not started."""


def evaluator_child_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """The evaluator child's environment: no credential variables, source roots on PYTHONPATH.

    Official measurement needs no model access and no network, so nothing that looks like a
    credential or a provider endpoint is passed on.
    """
    env = without_credentials(source)
    roots = [
        str(REPO_ROOT / "harness/src"),
        str(REPO_ROOT / "packages/qfr_core/src"),
        str(REPO_ROOT / "packages/qfr_eval/src"),
    ]
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join([*roots, existing] if existing else roots)
    return env


class SupervisedEvaluator:
    """One campaign's evaluator daemon: start, readiness, liveness, stop and final drain."""

    def __init__(
        self,
        *,
        private_dir: Path,
        dataset_key: str,
        campaign_id: str,
        settings: LauncherSettings | None = None,
        poll_interval_seconds: float | None = None,
        env: Mapping[str, str] | None = None,
        python: str | None = None,
    ) -> None:
        self.settings = settings or load_systems_config().launcher
        self.campaign_id = campaign_id
        camp_root = private_dir / "evo-campaigns" / campaign_id
        self.feedback_dir = camp_root / "ipc" / "feedback"
        self.owner_private_dir = camp_root / "eval_owner_private"
        self.log_path = self.owner_private_dir / EVALUATOR_LOG_FILE
        self.command = [
            python or sys.executable,
            "-m",
            "qfh_evo.evaluator",
            "--private",
            str(private_dir),
            "--dataset",
            dataset_key,
            "--campaign-id",
            campaign_id,
        ]
        self._daemon_args = ["--daemon"]
        if poll_interval_seconds is not None:
            self._daemon_args += ["--poll-interval-seconds", str(poll_interval_seconds)]
        self._env = dict(evaluator_child_env() if env is None else env)
        self._log = get_event_log("qfh-evo-supervisor", "control")
        self._proc: subprocess.Popen[bytes] | None = None
        self._started_at: datetime | None = None
        self.ready = False
        self.daemon_exit_code: int | None = None
        self.exited_before_stop = False

    # ---------------------------------------------------------------- process control

    def _open_log(self) -> int:
        self.owner_private_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        return os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def start(self) -> None:
        """Start the daemon. Its output goes to the owner-private evaluator log."""
        if self._proc is not None:
            raise RuntimeError("the evaluator daemon was already started")
        log_fd = self._open_log()
        try:
            self._started_at = datetime.now(UTC)
            self._proc = subprocess.Popen(
                [*self.command, *self._daemon_args],
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
            )
        finally:
            os.close(log_fd)
        self._log.info(
            "evaluator_started", run_id=self.campaign_id, outcome="ok", pid=self._proc.pid
        )

    def _read_status(self) -> EvaluatorStatus | None:
        path = self.feedback_dir / EVALUATOR_STATUS_FILE
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        if len(raw) > _MAX_STATUS_BYTES:
            return None
        try:
            return EvaluatorStatus.model_validate(parse_json_strict(raw))
        except (ValueError, ValidationError):
            return None

    def _reports_ready(self) -> bool:
        status = self._read_status()
        if status is None or self._proc is None or self._started_at is None:
            return False
        if status.state != "ready" or status.pid != self._proc.pid:
            return False  # A status left behind by an earlier daemon.
        updated = datetime.fromisoformat(status.updated_at)
        return updated >= self._started_at - _STATUS_CLOCK_ALLOWANCE

    def wait_ready(self) -> None:
        """Block until the daemon reports ready. Raises EvaluatorStartError otherwise."""
        if self._proc is None:
            raise RuntimeError("start the evaluator daemon first")
        deadline = time.monotonic() + self.settings.evaluator_ready_timeout_seconds
        while True:
            code = self._proc.poll()
            if code is not None:
                self.exited_before_stop = True
                self.daemon_exit_code = code
                raise EvaluatorStartError(
                    f"the evaluator daemon exited with code {code} before it was ready "
                    f"(2: ledger binding or configuration refused, 3: another evaluator holds "
                    f"the lock); see {self.log_path}"
                )
            if self._reports_ready():
                self.ready = True
                self._log.info("evaluator_ready_confirmed", run_id=self.campaign_id, outcome="ok")
                return
            if time.monotonic() >= deadline:
                limit = self.settings.evaluator_ready_timeout_seconds
                raise EvaluatorStartError(
                    f"the evaluator daemon did not report ready within {limit:g} seconds; "
                    f"see {self.log_path}"
                )
            time.sleep(self.settings.evaluator_ready_poll_seconds)

    def alive(self) -> bool:
        """The runner's liveness probe: is the daemon process still running?"""
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> int | None:
        """Stop the daemon: SIGTERM, then SIGKILL after the stop timeout. Never raises."""
        proc = self._proc
        if proc is None:
            return None
        code = proc.poll()
        if code is not None:
            if self.daemon_exit_code is None:
                self.exited_before_stop = True
            self.daemon_exit_code = code
            if self.exited_before_stop:
                self._log.error(
                    "evaluator_exited_early", run_id=self.campaign_id, outcome="failed", code=code
                )
            return code
        try:
            proc.terminate()
            try:
                code = proc.wait(timeout=self.settings.evaluator_stop_timeout_seconds)
            except subprocess.TimeoutExpired:
                self._log.error("evaluator_stop_timeout", run_id=self.campaign_id, outcome="failed")
                proc.kill()
                code = proc.wait(timeout=self.settings.evaluator_kill_timeout_seconds)
        except (OSError, subprocess.TimeoutExpired):
            self._log.error(
                "evaluator_stop_failed", run_id=self.campaign_id, outcome="failed", exc_info=True
            )
            code = proc.poll()
        self.daemon_exit_code = code
        return code

    def drain(self) -> dict[str, Any]:
        """Run one final `--once` pass in a fresh evaluator process. Never raises.

        It settles every publication the daemon had not reached. Its JSON result stays in the
        owner-private log; only the exit status comes back.
        """
        record: dict[str, Any] = {"status": "failed", "returncode": None}
        try:
            log_fd = self._open_log()
        except OSError:
            self._log.error(
                "evaluator_drain_failed", run_id=self.campaign_id, outcome="failed", exc_info=True
            )
            return record
        try:
            completed = subprocess.run(
                [*self.command, "--once"],
                env=self._env,
                stdin=subprocess.DEVNULL,
                stdout=log_fd,
                stderr=log_fd,
                timeout=self.settings.final_drain_timeout_seconds,
            )
            record["returncode"] = completed.returncode
            record["status"] = "ok" if completed.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            record["status"] = "timeout"
        except OSError:
            record["status"] = "failed"
        finally:
            os.close(log_fd)
        self._log.emit(
            "INFO" if record["status"] == "ok" else "ERROR",
            "evaluator_final_drain",
            run_id=self.campaign_id,
            outcome="ok" if record["status"] == "ok" else "failed",
            drain_status=record["status"],
            returncode=record["returncode"],
        )
        return record

    def report(self, drain: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "ready": self.ready,
            "daemon_exit_code": self.daemon_exit_code,
            "exited_before_stop": self.exited_before_stop,
            "final_drain": drain or {"status": "not_run", "returncode": None},
            "log_file": str(self.log_path),
        }


def open_campaign_archive(camp_root: Path) -> ShareInfoArchive | None:
    """The campaign's research archive, or None when research never started in this folder.

    Opening it restores every committed publication whose outbox file is missing.
    """
    archive_db = camp_root / "research" / "archive.sqlite3"
    if not archive_db.is_file():
        return None
    return ShareInfoArchive(
        archive_db, camp_root / "ipc" / "outbox", camp_root / "ipc" / "feedback"
    )


def restore_committed_manifests(camp_root: Path) -> None:
    """Put back the outbox file of every committed publication that still awaits feedback."""
    open_campaign_archive(camp_root)


def settle_archive(camp_root: Path) -> tuple[ShareInfoArchive, dict[str, Any]] | None:
    """After the final drain: sync the released feedback and return the archive and frontier."""
    archive = open_campaign_archive(camp_root)
    if archive is None:
        return None
    archive.sync_released_feedback()
    return archive, archive.frontier_summary()


@dataclass(frozen=True)
class SupervisedRun:
    """What a supervised launch produced. Exactly one of `result` and `error` is set."""

    result: dict[str, Any] | None
    error: Exception | None
    evaluator: dict[str, Any]


def run_supervised(
    evaluator: SupervisedEvaluator,
    campaign: Callable[[Callable[[], bool]], dict[str, Any]],
    *,
    before_drain: Callable[[], None] | None = None,
    drain_only_if_ready: bool = False,
) -> SupervisedRun:
    """Run `campaign(alive_probe)` beside a supervised evaluator daemon.

    Research starts only after the daemon reports ready. Whatever happens next, the daemon is
    stopped and the final drain runs before this returns. An error from the campaign, or an
    evaluator that never became ready (`EvaluatorStartError`), comes back in `error` together
    with the evaluator report, so the caller can still record what the cleanup did.
    `before_drain` runs between the stop and the drain (the launcher uses it to restore
    committed manifests). An error in it is logged and does not skip the drain.
    An interactive launch can limit both operations to a daemon that acquired its binding
    and lock, since the campaign may already be served by an external evaluator.
    """
    log = get_event_log("qfh-evo-supervisor", "control")
    result: dict[str, Any] | None = None
    error: Exception | None = None
    drain: dict[str, Any] | None = None
    try:
        evaluator.start()
        evaluator.wait_ready()
        result = campaign(evaluator.alive)
    except EvaluatorStartError as exc:
        error = exc
        log.error("evaluator_not_ready", run_id=evaluator.campaign_id, outcome="failed")
    except Exception as exc:
        error = exc
        log.error(
            "supervised_campaign_raised",
            run_id=evaluator.campaign_id,
            outcome="failed",
            exc_info=True,
        )
    finally:
        evaluator.stop()
        if evaluator.ready or not drain_only_if_ready:
            if before_drain is not None:
                try:
                    before_drain()
                except Exception:
                    log.error(
                        "before_drain_failed",
                        run_id=evaluator.campaign_id,
                        outcome="failed",
                        exc_info=True,
                    )
            drain = evaluator.drain()
    return SupervisedRun(result=result, error=error, evaluator=evaluator.report(drain))
