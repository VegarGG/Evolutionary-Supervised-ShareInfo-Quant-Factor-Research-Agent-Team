"""The supervised evaluator lifecycle, the paired launcher and the runner's generation journal.

Offline only. The supervisor is driven with a scripted child process, and the runner with a
scripted DSH harness, a synthetic dataset and a synthetic spend ledger.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import stat
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from evo_fixtures import CapturedLog, child_env

import qfh_evo.runner as runner_module
import qfh_evo.supervisor as supervisor_module
from qfh.budget import BudgetPolicy, BudgetRefused
from qfh_evo.guard import make_synthetic_ledger
from qfh_evo.ipc import EVALUATOR_STATUS_FILE
from qfh_evo.supervisor import (
    EvaluatorStartError,
    SupervisedEvaluator,
    evaluator_child_env,
    run_supervised,
)
from qfh_evo.systems import load_systems_config

REPO = Path(__file__).resolve().parents[2]

# A stand-in for `python -m qfh_evo.evaluator`: same status protocol, scripted behaviour.
FAKE_EVALUATOR = r"""
import json, os, signal, sys, time
from datetime import datetime, timezone
from pathlib import Path

mode, feedback, markers = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
args = sys.argv[4:]
print("fake evaluator", mode, " ".join(args), flush=True)


def status(state):
    feedback.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema": "qfh_evo.evaluator_status.v1",
        "state": state,
        "pid": os.getpid(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "evaluator_code_version": "fake/1",
    }
    tmp = feedback / ".status.tmp"
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, feedback / ".evaluator.status.json")


if "--once" in args:
    seen = (markers / "before_drain").exists()
    (markers / "drain_ran").write_text("after_before_drain" if seen else "no_before_drain")
    if "drain-fails" in mode:
        sys.exit(1)
    if "drain-hangs" in mode:
        time.sleep(120)
    sys.exit(0)

(markers / "daemon_args").write_text(" ".join(args))
base = mode.split("+")[0]
if base.startswith("exit-early:"):
    sys.exit(int(base.split(":")[1]))
if base == "never-ready":
    time.sleep(120)
    sys.exit(0)
stop = []
if base == "ignore-term":
    signal.signal(signal.SIGTERM, lambda *_: None)
else:
    signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
status("ready")
if base == "die-after-ready":
    time.sleep(0.3)
    sys.exit(1)
while not stop:
    time.sleep(0.02)
status("stopped")
sys.exit(0)
"""


def _settings(**changes: Any):
    fast = {
        "evaluator_ready_timeout_seconds": 30.0,
        "evaluator_ready_poll_seconds": 0.02,
        "evaluator_stop_timeout_seconds": 15.0,
        "evaluator_kill_timeout_seconds": 10.0,
        "final_drain_timeout_seconds": 30.0,
    }
    return load_systems_config().launcher.model_copy(update={**fast, **changes})


@pytest.fixture
def scripted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Build a SupervisedEvaluator whose child is the scripted stand-in."""
    captured = CapturedLog("qfh-evo-supervisor", "control")
    monkeypatch.setattr(supervisor_module, "get_event_log", lambda *_: captured.log)
    script = tmp_path / "fake_evaluator.py"
    script.write_text(FAKE_EVALUATOR, encoding="utf-8")
    markers = tmp_path / "markers"
    markers.mkdir()

    def build(mode: str, campaign_id: str = "camp-a", **settings: Any) -> SupervisedEvaluator:
        supervised = SupervisedEvaluator(
            private_dir=tmp_path / "private",
            dataset_key="csi300_s1",
            campaign_id=campaign_id,
            settings=_settings(**settings),
            poll_interval_seconds=0.1,
        )
        supervised.command = [sys.executable, str(script), mode, str(supervised.feedback_dir)]
        supervised.command.append(str(markers))
        return supervised

    return SimpleNamespace(build=build, markers=markers, log=captured, root=tmp_path)


def _wait_until_dead(alive, seconds: float = 30.0) -> None:
    deadline = time.monotonic() + seconds
    while alive() and time.monotonic() < deadline:
        time.sleep(0.01)


# --- The supervised lifecycle ------------------------------------------------------------------


def test_research_starts_only_after_ready_and_cleanup_always_runs(scripted) -> None:
    supervised = scripted.build("ready")
    assert supervised.command[:3] != [sys.executable, "-m", "qfh_evo.evaluator"]  # Replaced.
    seen: dict[str, Any] = {}

    def campaign(alive) -> dict[str, Any]:
        # By the time research runs, the daemon has reported ready and is alive.
        seen["ready"], seen["alive"] = supervised.ready, alive()
        seen["status"] = json.loads(
            (supervised.feedback_dir / EVALUATOR_STATUS_FILE).read_text(encoding="utf-8")
        )
        return {"status": "completed"}

    def before_drain() -> None:
        (scripted.markers / "before_drain").write_text("ran")

    run = run_supervised(supervised, campaign, before_drain=before_drain)
    assert run.error is None and run.result == {"status": "completed"}
    assert seen["ready"] is True and seen["alive"] is True and seen["status"]["state"] == "ready"
    assert run.evaluator == {
        "ready": True,
        "daemon_exit_code": 0,
        "exited_before_stop": False,
        "final_drain": {"status": "ok", "returncode": 0},
        "log_file": str(supervised.log_path),
    }
    assert supervised.alive() is False
    # The daemon was asked to stop (it wrote `stopped`), then the drain ran after before_drain.
    final = json.loads((supervised.feedback_dir / EVALUATOR_STATUS_FILE).read_text())
    assert final["state"] == "stopped"
    assert (scripted.markers / "drain_ran").read_text() == "after_before_drain"
    assert (scripted.markers / "daemon_args").read_text() == "--daemon --poll-interval-seconds 0.1"
    # The child's output goes to the owner-private log, never to the research console.
    assert supervised.log_path.parent.name == "eval_owner_private"
    assert stat.S_IMODE(supervised.log_path.stat().st_mode) == 0o600
    log_text = supervised.log_path.read_text(encoding="utf-8")
    assert "fake evaluator ready --daemon" in log_text and "fake evaluator ready --once" in log_text
    events = [line["event"] for line in scripted.log.lines()]
    assert events == ["evaluator_started", "evaluator_ready_confirmed", "evaluator_final_drain"]
    with pytest.raises(RuntimeError, match="already started"):
        supervised.start()


def test_campaign_error_does_not_skip_stop_or_drain(scripted) -> None:
    supervised = scripted.build("ready")
    calls: list[str] = []

    def campaign(_alive) -> dict[str, Any]:
        raise RuntimeError("DSH session crashed mid-generation")

    def before_drain() -> None:
        calls.append("before_drain")
        raise OSError("archive could not be opened")  # Must not skip the drain either.

    run = run_supervised(supervised, campaign, before_drain=before_drain)
    assert run.result is None
    assert isinstance(run.error, RuntimeError) and "crashed mid-generation" in str(run.error)
    assert calls == ["before_drain"]
    assert run.evaluator["ready"] is True and run.evaluator["daemon_exit_code"] == 0
    assert run.evaluator["final_drain"] == {"status": "ok", "returncode": 0}
    assert (scripted.markers / "drain_ran").is_file() and supervised.alive() is False
    events = [line["event"] for line in scripted.log.lines()]
    assert events[2:] == [
        "supervised_campaign_raised",
        "before_drain_failed",
        "evaluator_final_drain",
    ]
    raised = scripted.log.events("supervised_campaign_raised")[0]
    assert raised["error_type"] == "RuntimeError" and raised["run_id"] == "camp-a"


@pytest.mark.parametrize("code", [2, 3])
def test_evaluator_that_exits_before_ready_blocks_research(scripted, code: int) -> None:
    supervised = scripted.build(f"exit-early:{code}")

    def campaign(_alive) -> dict[str, Any]:
        raise AssertionError("research must not start without a ready evaluator")

    run = run_supervised(supervised, campaign)
    assert run.result is None and isinstance(run.error, EvaluatorStartError)
    assert f"exited with code {code} before it was ready" in str(run.error)
    assert str(supervised.log_path) in str(run.error)
    assert run.evaluator["ready"] is False
    assert run.evaluator["daemon_exit_code"] == code
    assert run.evaluator["exited_before_stop"] is True
    assert run.evaluator["final_drain"]["status"] == "ok"  # The drain is still attempted.
    assert [e["event"] for e in scripted.log.events("evaluator_not_ready")] == [
        "evaluator_not_ready"
    ]


def test_evaluator_that_never_reports_ready_times_out(scripted) -> None:
    supervised = scripted.build("never-ready", evaluator_ready_timeout_seconds=0.5)
    # A status left behind by an earlier daemon (another process id) must not count as ready.
    supervised.feedback_dir.mkdir(parents=True)
    stale = {
        "schema": "qfh_evo.evaluator_status.v1",
        "state": "ready",
        "pid": os.getpid(),
        "updated_at": datetime.now(UTC).isoformat(),
        "evaluator_code_version": "fake/1",
    }
    (supervised.feedback_dir / EVALUATOR_STATUS_FILE).write_text(json.dumps(stale))

    run = run_supervised(supervised, lambda _alive: pytest.fail("research must not start"))
    assert isinstance(run.error, EvaluatorStartError)
    assert "did not report ready within 0.5 seconds" in str(run.error)
    assert run.evaluator["ready"] is False and supervised.alive() is False
    assert run.evaluator["daemon_exit_code"] == -15  # Stopped by the supervisor's SIGTERM.
    assert run.evaluator["exited_before_stop"] is False


def test_ready_status_must_come_from_this_daemon(scripted) -> None:
    supervised = scripted.build("ready")
    supervised.feedback_dir.mkdir(parents=True)
    path = supervised.feedback_dir / EVALUATOR_STATUS_FILE
    started = datetime.now(UTC)
    supervised._proc = SimpleNamespace(pid=4242)  # type: ignore[assignment]
    supervised._started_at = started

    def status(**changes: Any) -> bytes:
        doc = {
            "schema": "qfh_evo.evaluator_status.v1",
            "state": "ready",
            "pid": 4242,
            "updated_at": started.isoformat(),
            "evaluator_code_version": "fake/1",
        }
        doc.update(changes)
        return json.dumps(doc).encode()

    assert supervised._reports_ready() is False  # No file yet.
    for bad in (
        status(pid=4243),
        status(state="stopped"),
        status(updated_at=(started - timedelta(minutes=5)).isoformat()),
        status(extra="field"),
        status(schema="qfh_evo.evaluator_status.v0"),
        b"not json",
        b'{"state": "ready"}',
        status() + b" " * 5000,
    ):
        path.write_bytes(bad)
        assert supervised._reports_ready() is False, bad[:60]
    path.write_bytes(status())
    assert supervised._reports_ready() is True
    supervised._proc = None  # Nothing to stop in this test.
    assert supervised.stop() is None


def test_evaluator_death_is_visible_to_the_campaign(scripted) -> None:
    supervised = scripted.build("die-after-ready")
    probes: list[bool] = []

    def campaign(alive) -> dict[str, Any]:
        probes.append(alive())
        _wait_until_dead(alive)
        probes.append(alive())
        # What the runner does: stop before the next generation and report it.
        return {"status": "incomplete", "stop_reason": "evaluator_unavailable"}

    run = run_supervised(supervised, campaign)
    assert probes == [True, False]
    assert run.result == {"status": "incomplete", "stop_reason": "evaluator_unavailable"}
    assert run.evaluator["exited_before_stop"] is True and run.evaluator["daemon_exit_code"] == 1
    assert run.evaluator["final_drain"]["status"] == "ok"
    (early,) = scripted.log.events("evaluator_exited_early")
    assert early["payload"]["code"] == 1 and early["outcome"] == "failed"


def test_stop_escalates_to_kill_and_drain_failures_are_reported(scripted) -> None:
    stubborn = scripted.build("ignore-term+drain-fails", evaluator_stop_timeout_seconds=0.4)
    run = run_supervised(stubborn, lambda alive: {"status": "completed", "alive": alive()})
    assert run.result == {"status": "completed", "alive": True}
    assert run.evaluator["daemon_exit_code"] == -9 and stubborn.alive() is False
    assert run.evaluator["final_drain"] == {"status": "failed", "returncode": 1}
    assert [e["event"] for e in scripted.log.events("evaluator_stop_timeout")] == [
        "evaluator_stop_timeout"
    ]
    (drain,) = scripted.log.events("evaluator_final_drain")
    assert drain["level"] == "ERROR" and drain["payload"]["drain_status"] == "failed"

    hanging = scripted.build("ready+drain-hangs", "camp-b", final_drain_timeout_seconds=0.5)
    run = run_supervised(hanging, lambda _alive: {"status": "completed"})
    assert run.evaluator["final_drain"] == {"status": "timeout", "returncode": None}
    assert run.evaluator["daemon_exit_code"] == 0


def test_evaluator_child_environment_has_no_credentials() -> None:
    source = {
        "PATH": "/usr/bin",
        "HOME": "/home/owner",
        "PYTHONPATH": "/already/there",
        "GLM_API_KEY": "glm-secret",
        "DEEPSEEK_API_KEY": "ds-secret",
        "ZAI_API_KEY": "zai-secret",
        "ANTHROPIC_AUTH_TOKEN": "token-secret",
        "RQDATA_PASSWORD": "rq-secret",
        "OPENAI_BASE_URL": "https://api.example.com/v1",
        "ANTHROPIC_BASE_URL": "https://anthropic.example.com",
        "QFH_DAEMON_TOKEN": "qfh-daemon-secret",
    }
    env = evaluator_child_env(source)
    assert env["PATH"] == "/usr/bin" and env["HOME"] == "/home/owner"
    assert set(env) == {"PATH", "HOME", "PYTHONPATH"}
    assert not any("secret" in value or "example.com" in value for value in env.values())
    roots = env["PYTHONPATH"].split(os.pathsep)
    assert roots == [
        str(REPO / "harness/src"),
        str(REPO / "packages/qfr_core/src"),
        str(REPO / "packages/qfr_eval/src"),
        "/already/there",
    ]
    # The real command line names the dataset and campaign, never a credential or a snapshot.
    supervised = SupervisedEvaluator(
        private_dir=Path("/p"), dataset_key="csi300_s1", campaign_id="c1", env=env
    )
    assert supervised.command == [
        sys.executable,
        "-m",
        "qfh_evo.evaluator",
        "--private",
        "/p",
        "--dataset",
        "csi300_s1",
        "--campaign-id",
        "c1",
    ]
    assert supervised._env == env


def test_supervisor_and_launcher_keep_the_evaluator_out_of_process() -> None:
    for relative in (
        "harness/src/qfh_evo/supervisor.py",
        "harness/scripts/run_evo_with_eval_daemon.py",
        "harness/src/qfh_evo/ui.py",
    ):
        tree = ast.parse((REPO / relative).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: set[str] = set()
            if isinstance(node, ast.ImportFrom):
                names = {node.module or ""} | {alias.name for alias in node.names}
            elif isinstance(node, ast.Import):
                names = {alias.name for alias in node.names}
            assert "qfh_evo.evaluator" not in names, relative
            assert not names & {"IndependentEvaluator", "build_campaign_evaluator"}, relative
    probe = (
        "import sys, runpy, qfh_evo.supervisor; "
        f"runpy.run_path({str(REPO / 'harness/scripts/run_evo_with_eval_daemon.py')!r}); "
        "assert 'qfh_evo.evaluator' not in sys.modules, 'evaluator must stay out of process'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe], env=child_env(), capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout


# --- The paired launcher -------------------------------------------------------------------------


def _load_script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO / "harness/scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _summary(status: str, stop_reason: str | None = None) -> dict[str, Any]:
    return {
        "campaign_id": "camp-a",
        "dataset": "csi300_s1",
        "status": status,
        "stop_reason": stop_reason,
        "generations_requested": 1,
        "generations": [{"generation": 1, "status": status}],
        "final_frontier": {"total_candidates": 0, "tier_counts": {}},
        "spend": {"campaign_calls": 0},
    }


@pytest.fixture
def launcher(scripted, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    module = _load_script("run_evo_with_eval_daemon")
    private = scripted.root / "private"
    state: dict[str, Any] = {"mode": "ready", "campaign": lambda **_: _summary("completed")}
    monkeypatch.setattr(module, "preflight_campaign", lambda **_: None)
    monkeypatch.setattr(
        module,
        "SupervisedEvaluator",
        lambda **kwargs: scripted.build(state["mode"], kwargs["campaign_id"]),
    )
    monkeypatch.setattr(
        module, "run_evolution_campaign", lambda **kwargs: state["campaign"](**kwargs)
    )

    def run(*extra: str) -> tuple[int, dict[str, Any]]:
        (private / "evo-campaigns/camp-a").mkdir(parents=True, exist_ok=True)
        argv = ["--private", str(private), "--dataset", "csi300_s1", "--campaign-id", "camp-a"]
        code = module.main([*argv, *extra])
        out = capsys.readouterr()
        return code, json.loads(out.out) if out.out.strip() else json.loads(out.err)

    return SimpleNamespace(run=run, state=state, private=private, module=module)


def test_launcher_exit_codes_follow_campaign_evaluator_and_drain(launcher) -> None:
    code, report = launcher.run()
    assert code == 0 and report["status"] == "completed"
    assert report["evaluator"]["final_drain"]["status"] == "ok"
    saved = json.loads(
        (launcher.private / "evo-campaigns/camp-a/CAMPAIGN_SUMMARY.json").read_text()
    )
    assert saved["evaluator"]["ready"] is True and saved["status"] == "completed"

    launcher.state["campaign"] = lambda **_: _summary("incomplete", "dsh_run_not_completed")
    code, report = launcher.run()
    assert code == 1 and report["stop_reason"] == "dsh_run_not_completed"

    # The liveness probe handed to the runner is the supervisor's.
    def probing(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["evaluator_alive"]() is True
        assert (
            kwargs["feedback_wait_seconds"] == load_systems_config().launcher.feedback_wait_seconds
        )
        return _summary("completed")

    launcher.state["campaign"] = probing
    assert launcher.run()[0] == 0

    def crash(**_: Any) -> dict[str, Any]:
        raise KeyError("unexpected")

    launcher.state["campaign"] = crash
    code, report = launcher.run()
    assert code == 1 and report["status"] == "failed"
    assert report["stop_reason"] == "campaign_raised:KeyError"
    assert report["evaluator"]["final_drain"]["status"] == "ok"  # Cleanup ran after the crash.

    # A campaign that reports success is still a failed launch when the evaluator died or the
    # final drain did not finish.
    launcher.state["campaign"] = lambda **_: _summary("completed")
    launcher.state["mode"] = "ready+drain-fails"
    code, report = launcher.run()
    assert code == 1 and report["status"] == "completed"
    assert report["evaluator"]["final_drain"]["status"] == "failed"

    def outlives_the_evaluator(**kwargs: Any) -> dict[str, Any]:
        _wait_until_dead(kwargs["evaluator_alive"])
        return _summary("completed")

    launcher.state["campaign"] = outlives_the_evaluator
    launcher.state["mode"] = "die-after-ready"
    code, report = launcher.run()
    assert code == 1 and report["evaluator"]["exited_before_stop"] is True


def test_launcher_refuses_before_research_when_the_evaluator_is_not_ready(launcher) -> None:
    launcher.state["mode"] = "exit-early:2"
    launcher.state["campaign"] = lambda **_: pytest.fail("research must not start")
    code, report = launcher.run()
    assert code == 2
    assert (report["status"], report["stop_reason"]) == ("refused", "evaluator_not_ready")
    assert "exited with code 2 before it was ready" in report["error"]
    assert report["evaluator"]["ready"] is False


def test_launcher_preflight_refusal_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load_script("run_evo_with_eval_daemon")

    def forbidden(*_args: Any, **_kwargs: Any):
        raise AssertionError("a refused launch must not read credentials or start a process")

    monkeypatch.setattr(runner_module, "load_credentials", forbidden)
    monkeypatch.setattr(runner_module, "read_rtf_secret", forbidden)
    monkeypatch.setattr(module, "SupervisedEvaluator", forbidden)
    monkeypatch.setattr(module, "run_evolution_campaign", forbidden)
    private = tmp_path / "fresh-private"
    argv = ["--private", str(private), "--dataset", "csi300_s1", "--campaign-id", "camp-a"]

    # No canonical spend ledger under this --private path: a live launch is refused, and the
    # refusal creates neither a ledger nor a campaign folder.
    assert module.main(argv) == 2
    refusal = json.loads(capsys.readouterr().err)
    assert refusal["status"] == "refused" and "spend.sqlite3" in refusal["error"]
    assert not private.exists()

    for generations in ("0", "99"):
        assert module.main([*argv, "--generations", generations]) == 2
        assert "--generations must be between 1 and" in json.loads(capsys.readouterr().err)["error"]
    assert module.main([*argv, "--sublimit-cny", "-1"]) == 2
    assert "--sublimit-cny must be positive" in json.loads(capsys.readouterr().err)["error"]
    assert not private.exists()

    def refuse(**_: Any) -> None:
        raise BudgetRefused("provider admission paused")

    monkeypatch.setattr(module, "preflight_campaign", refuse)
    assert module.main(argv) == 2
    assert json.loads(capsys.readouterr().err) == {
        "status": "refused",
        "error": "provider admission paused",
    }


# --- The runner's generation journal -----------------------------------------------------------


@pytest.fixture(scope="module")
def smoke_private(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A private folder holding only the synthetic csi300_s1 dataset of the offline smoke."""
    private = tmp_path_factory.mktemp("runner_private")
    _load_script("evo_offline_smoke")._build_smoke_dataset(private, REPO)
    return private


class _ScriptedHarness:
    """Stands in for DeepSeekHarness: records the session id and returns a scripted result."""

    def __init__(self, sessions: list[str], behaviour) -> None:
        self._sessions, self._behaviour = sessions, behaviour

    def __call__(self, **_kwargs: Any) -> _ScriptedHarness:
        return self

    def __enter__(self) -> _ScriptedHarness:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def run(self, _prompt: str, session_id: str) -> SimpleNamespace:
        self._sessions.append(session_id)
        finish = self._behaviour(session_id)
        return SimpleNamespace(finish_reason=finish, final_response="scripted", events=[])


@pytest.fixture
def campaign(smoke_private: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def forbidden(*_args: Any, **_kwargs: Any):
        raise AssertionError("an offline campaign must not read a real credential")

    monkeypatch.setattr(runner_module, "load_credentials", forbidden)
    monkeypatch.setattr(runner_module, "read_rtf_secret", forbidden)
    monkeypatch.setattr(runner_module, "install_dsh_plugin", lambda *_a, **_k: None)
    policy = BudgetPolicy(
        total_micro_cny=200_000_000,
        carry_micro_cny=0,
        carry_requests=0,
        carry_source_sha256="0" * 64,
        package_micro_cny=50_000_000,
        input_micro_cny_per_token=2,
        output_micro_cny_per_token=8,
        provider_context_tokens=131072,
        provider_max_output_tokens=16384,
        concurrency=4,
        max_requests_per_step=20,
    )
    ledger = make_synthetic_ledger(tmp_path / "synthetic-spend.sqlite3", policy)
    sessions: list[str] = []
    upstream: list[str] = []

    def no_upstream(request: httpx.Request) -> httpx.Response:
        upstream.append(str(request.url))
        return httpx.Response(500)

    def run(campaign_id: str, behaviour, *, alive=None, generations: int = 2) -> dict[str, Any]:
        monkeypatch.setattr(runner_module, "DeepSeekHarness", _ScriptedHarness(sessions, behaviour))
        return runner_module.run_evolution_campaign(
            private_dir=smoke_private,
            dataset_key="csi300_s1",
            campaign_id=campaign_id,
            generations=generations,
            profile_name="glm_hetero",
            sublimit_cny=5.0,
            http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(no_upstream)),
            ledger_override=ledger,
            evaluator_alive=alive,
        )

    return SimpleNamespace(run=run, sessions=sessions, upstream=upstream, private=smoke_private)


def _attempts(summary: dict[str, Any]) -> list[tuple]:
    return [
        (row["generation"], row["attempt"], row["session_id"], row["event"], row["status"])
        for row in summary["generation_attempts"]
    ]


def test_dead_evaluator_stops_the_campaign_before_any_generation(campaign) -> None:
    summary = campaign.run("journal-dead", lambda _sid: "completed", alive=lambda: False)
    assert (summary["status"], summary["stop_reason"]) == ("incomplete", "evaluator_unavailable")
    assert summary["generations"] == [
        {"generation": 1, "status": "not_started", "reason": "evaluator_unavailable"}
    ]
    assert summary["generation_attempts"] == [] and campaign.sessions == []
    assert summary["spend"]["campaign_calls"] == 0 and campaign.upstream == []
    assert runner_module.campaign_exit_code(summary) == 1


def test_incomplete_generation_is_marked_and_retried_under_a_new_session(campaign) -> None:
    alive = {"now": True}

    def loses_the_evaluator(_session_id: str) -> str:
        alive["now"] = False  # The evaluator dies while generation 1 is running.
        return "completed"

    first = campaign.run("journal-retry", loses_the_evaluator, alive=lambda: alive["now"])
    assert (first["status"], first["stop_reason"]) == ("incomplete", "evaluator_unavailable")
    (generation,) = first["generations"]  # Generation 2 was never opened.
    assert (generation["status"], generation["attempt_status"]) == ("incomplete", "incomplete")
    assert _attempts(first) == [
        (1, 1, "journal-retry-gen1", "started", "running"),
        (1, 1, "journal-retry-gen1", "finished", "incomplete"),
    ]
    assert first["generation_attempts"][1]["detail"]["reason"] == "evaluator_unavailable"
    assert runner_module.campaign_exit_code(first) == 1

    # The DSH run itself stopping short is recorded the same way, with its own reason.
    alive["now"] = True
    second = campaign.run("journal-retry", lambda _sid: "max_turns", alive=lambda: alive["now"])
    assert (second["status"], second["stop_reason"]) == ("incomplete", "dsh_run_not_completed")
    assert second["generation_attempts"][-1]["detail"]["dsh_finish_reason"] == "max_turns"

    third = campaign.run("journal-retry", lambda _sid: "completed", alive=lambda: alive["now"])
    assert (third["status"], third["stop_reason"]) == ("completed", None)
    assert [g["status"] for g in third["generations"]] == ["completed", "completed"]
    assert runner_module.campaign_exit_code(third) == 0
    # Every attempt ran under its own DSH session id.
    assert campaign.sessions == [
        "journal-retry-gen1",
        "journal-retry-gen1-a2",
        "journal-retry-gen1-a3",
        "journal-retry-gen2",
    ]
    assert [row[4] for row in _attempts(third) if row[3] == "finished"] == [
        "incomplete",
        "incomplete",
        "completed",
        "completed",
    ]
    saved = json.loads(
        (campaign.private / "evo-campaigns/journal-retry/CAMPAIGN_SUMMARY.json").read_text()
    )
    assert saved["status"] == "completed"

    # A finished campaign folder is not run again: both generations are skipped.
    fourth = campaign.run("journal-retry", lambda _sid: pytest.fail("must not run"), alive=None)
    assert [g.get("skipped") for g in fourth["generations"]] == ["already_completed"] * 2
    assert len(campaign.sessions) == 4 and fourth["status"] == "completed"


def test_generation_that_raises_is_recorded_as_failed(campaign) -> None:
    def crash(_session_id: str) -> str:
        raise ConnectionError("DSH subprocess went away")

    with pytest.raises(ConnectionError, match="went away"):
        campaign.run("journal-failed", crash, generations=1)
    # The journal is on disk even though the campaign raised.
    archive = supervisor_module.open_campaign_archive(
        campaign.private / "evo-campaigns/journal-failed"
    )
    assert archive is not None
    journal = archive.generation_attempts(1)
    assert [(r["attempt"], r["event"], r["status"]) for r in journal] == [
        (1, "started", "running"),
        (1, "finished", "failed"),
    ]
    assert journal[1]["detail"] == {"error_type": "ConnectionError"}
    assert archive.generation_status(1) == "failed"

    retry = campaign.run("journal-failed", lambda _sid: "completed", generations=1)
    assert retry["status"] == "completed"
    assert campaign.sessions == ["journal-failed-gen1", "journal-failed-gen1-a2"]
    assert retry["generation_attempts"][2]["detail"] == {"reopened_from": "failed"}
