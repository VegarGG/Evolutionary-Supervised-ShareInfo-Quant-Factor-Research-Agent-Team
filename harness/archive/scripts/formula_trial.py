"""Prepare and run the four November formula trials against the original local ledger."""

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import yaml
import zstandard

from qfh.case_research import CasePolicy
from qfh.coding_plan import CodingLedger, CodingPolicy, call_fingerprint, read_coding_credential
from qfh.research import Research
from qfh.shared_state import atomic_new, digest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "harness/scripts"
CONFIG = ROOT / "harness/configs/research-trial.yaml"
STUDY = "formula-matrix-20261126"
ORIGIN = "typed-completion-adaptive-05"
MODELS = {"53flash": "glm-5.3-flash", "54": "glm-5.4"}
ARMS = {
    f"formula-{tag}-{variant}": (model, variant)
    for tag, model in MODELS.items()
    for variant in ("fixed", "adaptive")
}
PRIOR_ROUTE = "glm53-typed-completion-2026-11-17"
CAP = 200_000_000


def read(path):
    return json.loads(path.read_bytes())


def utc():
    return datetime.now(UTC).isoformat()


def records(private):
    return private / "case-studies" / STUDY


def research(private):
    return Research(CONFIG, private)


def install_key(private, key_file):
    """Use macOS's RTF reader. Keep the unwrapped key out of arguments and logs."""
    raw = (
        subprocess.run(
            ["/usr/bin/textutil", "-convert", "txt", "-stdout", str(key_file.resolve())],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        .stdout.decode()
        .strip()
    )
    if not re.fullmatch(r"[A-Za-z0-9_.-]{10,256}", raw):
        raise ValueError("Expected a single API key in the supplied RTF")
    home = private / "research-ui-home"
    home.mkdir(mode=0o700, exist_ok=True)
    path = home / ".credentials.yaml"
    store = yaml.safe_load(path.read_text()) if path.exists() else {"version": 1, "refs": {}}
    if store.get("version") != 1 or not isinstance(store.get("refs"), dict):
        raise ValueError("Unsupported DSH credential-store version")
    if store["refs"].get("ZAI_CODING_CN_API_KEY") != raw:
        store["refs"]["ZAI_CODING_CN_API_KEY"] = raw
        with tempfile.NamedTemporaryFile(mode="w", dir=home, delete=False) as dst:
            yaml.safe_dump(store, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(dst.name, path)
    if read_coding_credential(private) != raw:
        raise ValueError("Native DSH credential readback failed")


def check_history(snapshot, plan):
    if any(c["state"] == "pending" for c in snapshot["calls"]):
        raise ValueError("Wait for pending calls before launching the next arm")
    old = plan["historical_call_fingerprints"]
    current = {c["id"]: c for c in snapshot["calls"]}
    if any(call_fingerprint(current[i]) != sha for i, sha in old.items()):
        raise ValueError("Historical ledger evidence changed; inspect before dispatch")
    old_reservations = plan["reserved_call_ids"]
    if {c["id"] for c in current.values() if c["state"] != "settled"} != set(old_reservations):
        raise ValueError("New unresolved billing evidence; inspect before dispatch")
    if snapshot["billing_baseline"] != plan["budget_before"]["billing_baseline"]:
        raise ValueError("Unexpected change to official historical baseline")
    if (
        sum(
            snapshot[k]
            for k in (
                "cumulative_micro_cny",
                "unresolved_micro_cny",
                "remaining_unreserved_micro_cny",
            )
        )
        != CAP
    ):
        raise ValueError("Expected the original 200 CNY campaign")


def prepare(private, key_file):
    folder = records(private)
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / "FROZEN_PLAN.json").exists():
        raise ValueError("Study is already prepared. Use run or status.")
    r = research(private)
    budget = r.ledger.snapshot()
    if len(budget["calls"]) != 501 or budget["cumulative_micro_cny"] != 101185168:
        raise ValueError("Campaign differs from the verified November 17 checkpoint")
    original = CasePolicy.model_validate_json(
        (private / "case-packages" / f"{ORIGIN}.json").read_bytes()
    )
    prompt = (private / "case-studies/typed-completion-20261117/PROMPT.txt").read_bytes()
    packages, routes = {}, {}
    for ident, (model, variant) in ARMS.items():
        tag = ident.split("-")[1]
        route = CodingPolicy.model_validate(
            yaml.safe_load((CONFIG.parent / f"formula-{tag}-2026-11-26.yaml").read_text())
        )
        assert route.model == model and route.reasoning_effort == "max"
        if ident not in route.reserved_connection_timeouts[0].groups:
            raise ValueError("Route does not admit this study group")
        for call in budget["calls"]:
            if call["state"] == "unknown":
                CodingLedger(r.ledger, route).verify_reserved_timeout(call)
        v = original.model_dump()
        v.update(
            package_id=ident,
            study_id=STUDY,
            variant=variant,
            model=model,
            route_id=route.id,
            authority=route.authority,
            formula_contract="host-v1",
            evidence_contract="typed-v1",
        )
        v["episode"]["episode_id"] = ident
        package = CasePolicy.model_validate(v)
        packages[ident] = package.model_dump()
        routes[route.id] = route.model_dump(mode="json")
    plan = {
        "study": STUDY,
        "prepared_at": utc(),
        "routes": routes,
        "packages": {i: digest(v) for i, v in packages.items()},
        "prompt_sha256": hashlib.sha256(prompt).hexdigest(),
        "frozen_rows_sha256": original.episode.data_snapshot_sha256,
        "historical_call_fingerprints": {c["id"]: call_fingerprint(c) for c in budget["calls"]},
        "reserved_call_ids": [c["id"] for c in budget["calls"] if c["state"] != "settled"],
        "budget_before": {k: v for k, v in budget.items() if k != "calls"},
        "scope": "One fixed and one adaptive arm per named model, serial real native DSH sessions. "
        "Same frozen prices, research prompt, per-arm bounds and maximum effort. "
        "All token traffic debits the original cumulative 200 CNY campaign.",
    }
    check_history(budget, plan)
    install_key(private, key_file)
    for ident, v in packages.items():
        atomic_new(private / "case-packages" / f"{ident}.json", v)
    (folder / "PROMPT.txt").write_bytes(prompt)
    atomic_new(folder / "FROZEN_PLAN.json", plan)
    print(
        json.dumps(
            {
                "prepared": list(packages),
                "key_installed": True,
                "provider_calls": 0,
                "budget_remaining_cny": budget["remaining_unreserved_micro_cny"] / 1e6,
            }
        )
    )


def terminal(private, ident):
    f = private / "cases" / ident / "root.json"
    if not f.exists():
        return None
    session = read(f)["session_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        raise ValueError("Unexpected native session identifier")
    paths = list((private / "research-ui-home/sessions").glob(f"*/{session}/session.v4.jsonl.zstd"))
    if not paths:
        return None
    if len(paths) != 1:
        raise ValueError("Ambiguous native session archive")
    try:
        with zstandard.ZstdDecompressor().stream_reader(
            io.BytesIO(paths[0].read_bytes()), read_across_frames=True
        ) as stream:
            events = [json.loads(line) for line in stream.read().splitlines() if line]
    except (ValueError, OSError, zstandard.ZstdError):
        return None
    if not events:
        return None
    if events[0].get("id") != session or events[0].get("type") != "session":
        raise ValueError("Native session archive header differs from binding")
    return next((e["data"]["reason"] for e in reversed(events) if e["type"] == "turn/end"), None)


def status(private, ident, controller=None):
    snap = (controller or research(private)).ledger.snapshot()
    own = [c for c in snap["calls"] if c["step"].startswith(f"case:{ident}:")]
    board = private / "cases" / ident / "board"
    return {
        "at": utc(),
        "arm": ident,
        "calls": dict(Counter(c["state"] for c in own)),
        "roles": dict(Counter(c["step"].split(":")[2] for c in own)),
        "events": dict(Counter(read(f)["kind"] for f in board.glob("event-*.json"))),
        "native_terminal": terminal(private, ident),
        "unreserved_cny": snap["remaining_unreserved_micro_cny"] / 1e6,
    }


def run(private, ident, args):
    folder = records(private)
    plan = read(folder / "FROZEN_PLAN.json")
    package_path = private / "case-packages" / f"{ident}.json"
    package = read(package_path)
    assert digest(package) == plan["packages"][ident]
    assert hashlib.sha256((folder / "PROMPT.txt").read_bytes()).hexdigest() == plan["prompt_sha256"]
    r = research(private)
    before = r.ledger.snapshot()
    check_history(before, plan)
    if any(c["step"].startswith(f"case:{ident}:") for c in before["calls"]):
        raise ValueError("This arm already issued a request. Inspect its existing native session.")
    output = folder / ident
    if output.exists() and (output / "SUBMIT_INTENT.json").exists():
        raise ValueError("This arm already has a submitted or uncertain prompt")
    output.mkdir(mode=0o700, exist_ok=True)
    route = CodingPolicy.model_validate(plan["routes"][package["route_id"]])
    with r.db() as db:
        active = r.active_model_route(db)["id"]
    if active not in {PRIOR_ROUTE, *plan["routes"]}:
        raise ValueError("Unexpected active operator route")
    r.activate_model_route(route, expected_previous_id=active)
    node = args.node.resolve()
    env = dict(os.environ)
    env.update(
        PATH=str(node.parent) + os.pathsep + env["PATH"],
        NODE_PATH=str(args.js_modules.resolve()),
        PYTHONPATH=str(ROOT / "harness/src"),
    )
    launcher = [
        sys.executable,
        "-u",
        str(SCRIPTS / "start_research_ui.py"),
        "--private",
        str(private),
        "--port",
        str(args.port),
        "--install-plugin",
        "--case-package",
        str(package_path),
    ]
    case_dir = private / "cases" / ident
    timed_out = False
    # Retries before submit may have older startup manifests and bootstrap URLs.
    # Identify this server using its own guarded launcher announcement.
    attempts = output / "attempts"
    attempt = attempts / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    attempt.mkdir(parents=True)
    server_log = attempt / "server.log"
    with server_log.open("x") as log:
        server = subprocess.Popen(launcher, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    ui = None
    try:
        for _ in range(240):
            if server.poll() is not None:
                raise RuntimeError("DSH exited during startup; inspect private server.log")
            server_output = server_log.read_text()
            if re.search(r"http://127\.0\.0\.1:\d+/\?token=", server_output):
                break
            time.sleep(0.5)
        else:
            raise TimeoutError("Native DSH did not become ready")
        announcements = [
            json.loads(line)
            for line in server_output.splitlines()
            if line.startswith('{"status": "starting_guarded_ui"')
        ]
        if len(announcements) != 1:
            raise ValueError("Ambiguous server attribution")
        evidence = Path(announcements[0]["evidence"]).resolve()
        if evidence.parent != (private / "research/servers").resolve():
            raise ValueError("Unexpected server evidence path")
        manifest = read(evidence / "manifest.json")
        if (manifest.get("case_package") or {}).get("package_id") != ident:
            raise ValueError("Server manifest is bound to another case")
        assert manifest["active_model_route"] == plan["routes"][package["route_id"]]
        atomic_new(folder / "RUNTIME_HASHES.json", manifest["source_sha256"])
        atomic_new(
            attempt / "SERVER.json",
            {
                "path": str(evidence),
                "manifest_sha256": hashlib.sha256(
                    (evidence / "manifest.json").read_bytes()
                ).hexdigest(),
            },
        )
        with (attempt / "ui.log").open("x") as uilog:
            ui = subprocess.Popen(
                [
                    str(node),
                    str(SCRIPTS / "formula_trial_ui.cjs"),
                    str(server_log),
                    str(output),
                    str(folder / "PROMPT.txt"),
                    route.model,
                ],
                cwd=ROOT,
                env=env,
                stdout=uilog,
                stderr=subprocess.STDOUT,
            )
        with (output / "progress.jsonl").open("a") as progress:
            last_progress = time.monotonic()
            previous = None
            while True:
                info = status(private, ident, r)
                progress.write(json.dumps(info) + "\n")
                progress.flush()
                observed = (info["calls"], info["events"])
                if previous != observed or info["calls"].get("pending"):
                    last_progress = time.monotonic()
                previous = observed
                if info["native_terminal"] and not info["calls"].get("pending"):
                    atomic_new(output / "TERMINAL.json", info)
                    break
                intent = output / "SUBMIT_INTENT.json"
                if intent.exists() and not (case_dir / "root.json").exists():
                    if time.time() - intent.stat().st_mtime > 120:
                        raise RuntimeError(
                            "Submitted prompt has no native case binding; inspect UI"
                        )
                if ui.poll() is not None and not (output / "SUBMIT_INTENT.json").exists():
                    raise RuntimeError("Browser stopped before submit. Inspect private ui.log")
                if ui.poll() is not None and time.monotonic() - last_progress > 180:
                    raise RuntimeError("Browser exited and native session stopped progressing")
                if server.poll() is not None:
                    raise RuntimeError("Native DSH stopped unexpectedly")
                time.sleep(2)
        try:
            ui.wait(timeout=8)
        except subprocess.TimeoutExpired:
            timed_out = True
        command = [
            sys.executable,
            str(SCRIPTS / "export_case_run.py"),
            "--private",
            str(private),
            "--package-id",
            ident,
            "--allow-unresolved",
            "--server-manifest",
            str(evidence / "manifest.json"),
        ]
        if info["calls"]:
            with (output / "export.log").open("w") as log:
                subprocess.run(
                    command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=True
                )
        result = read(case_dir / "RESULT.json") if (case_dir / "RESULT.json").exists() else {}
        print(
            json.dumps(
                {
                    "arm": ident,
                    "terminal": info["native_terminal"],
                    "calls": info["calls"],
                    "export": result.get("status"),
                    "unreserved_cny": info["unreserved_cny"],
                    "ui_capture_timed_out": timed_out,
                }
            ),
            flush=True,
        )
    finally:
        if ui is not None and ui.poll() is None:
            ui.terminate()
        if server.poll() is None:
            server.send_signal(signal.SIGINT)
            server.wait(timeout=45)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=ROOT / ".qfh-private")
    sub = parser.add_subparsers(dest="op", required=True)
    sub.add_parser("prepare").add_argument("--key-file", type=Path, required=True)
    for op in ("run", "status"):
        command = sub.add_parser(op)
        command.add_argument("arm", choices=list(ARMS))
        if op == "run":
            command.add_argument("--port", type=int, default=3091)
            command.add_argument("--node", type=Path, default=Path(shutil.which("node") or "node"))
            command.add_argument("--js-modules", type=Path, required=True)
    args = parser.parse_args()
    private = args.private.resolve()
    if args.op == "status":
        print(json.dumps(status(private, args.arm), indent=2))
        return
    folder = records(private)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".operator.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.op == "prepare":
            prepare(private, args.key_file)
        else:
            run(private, args.arm, args)


if __name__ == "__main__":
    main()
