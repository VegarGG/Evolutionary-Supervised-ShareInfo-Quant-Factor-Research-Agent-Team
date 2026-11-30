"""The evaluator's manifest boundary: schema, confinement, quarantine, lock and ledger bindings.

Offline only. Manifests are hand-written files in a temp outbox, evaluated against the
synthetic fixture snapshot.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import qfr_core
import yaml
from evo_fixtures import (
    CapturedLog,
    add_candidate,
    child_env,
    ledger_rows,
    make_archive,
    outbox_manifest,
    publish,
    review,
    write_manifest,
)
from test_qfh_evo import _make_fixture_world

import qfh_evo.evaluator as evaluator_module
from qfh_evo.evaluator import (
    EvaluatorConfigError,
    EvaluatorLockError,
    IndependentEvaluator,
    LedgerBindingError,
    compute_evaluator_code_version,
    compute_qfr_core_source_digest,
)
from qfh_evo.ipc import EVALUATOR_STATUS_FILE, EvaluatorStatus, ReleasedReport
from qfh_evo.systems import load_systems_config

REPORT_KEYS = {
    "schema",
    "visibility",
    "candidate_id",
    "ast_hash",
    "protocol_id",
    "protocol_version",
    "evaluator_code_version",
    "full_snapshot_id",
    "evaluated_at",
    "tier",
    "reason_codes",
    "diagnostic_flags",
}


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> SimpleNamespace:
    root = tmp_path_factory.mktemp("boundary_world")
    built, epoch, protocol, _card, data, source = _make_fixture_world(root)
    return SimpleNamespace(
        root=root,
        epoch=epoch,
        protocol=protocol,
        data=data,
        source=source,
        full=built.snapshots["full"],
        research=built.snapshots["research"],
    )


def _evaluator(world: SimpleNamespace, root: Path, **kwargs: Any) -> IndependentEvaluator:
    options: dict[str, Any] = {
        "full_snapshot_path": world.full.path,
        "protocol": world.protocol,
        "epoch": world.epoch,
        "outbox_dir": root / "ipc/outbox",
        "feedback_dir": root / "ipc/feedback",
        "owner_private_dir": root / "eval_owner_private",
    }
    options.update(kwargs)
    return IndependentEvaluator(**options)


def _listen(evaluator: IndependentEvaluator) -> CapturedLog:
    captured = CapturedLog("qfh-evo-evaluator", "eval")
    evaluator._log = captured.log
    return captured


def _ledger(evaluator: IndependentEvaluator, sql: str, *args: object) -> list[tuple]:
    return ledger_rows(evaluator.ledger_path, sql, *args)


def _names(directory: Path) -> list[str]:
    return sorted(os.listdir(directory)) if directory.is_dir() else []


def _feedback(evaluator: IndependentEvaluator) -> list[str]:
    return [name for name in _names(evaluator.feedback_dir) if not name.startswith(".")]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- A valid manifest ----------------------------------------------------------------------


def test_valid_manifest_is_evaluated_and_recorded_with_its_bindings(tmp_path, world) -> None:
    ev = _evaluator(world, tmp_path)
    path = write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id))
    digest = _sha(path.read_bytes())
    assert _ledger(ev, "SELECT COUNT(*) FROM ledger_bindings") == [(0,)]  # Bound at first use.

    (report,) = ev.poll_once()
    ReleasedReport.model_validate(report)
    assert set(report) == REPORT_KEYS and report["candidate_id"] == "cand_0001"
    assert report["tier"] in ("w1_pass", "rejected")
    assert _names(ev.outbox_dir) == ["cand_0001.json"]  # A consumed manifest stays as the record.
    assert _names(ev.quarantine_dir) == []
    assert _ledger(ev, "SELECT COUNT(*) FROM invalid_manifests") == [(0,)]

    assert _ledger(
        ev,
        "SELECT epoch_id, epoch_sha256, protocol_sha256, full_snapshot_id, research_snapshot_id, "
        "qfr_core_source_sha256, metric_kernel_version, manifest_sha256, evaluator_code_version "
        "FROM trial_ledger",
    ) == [
        (
            world.epoch.epoch_id,
            ev.epoch_sha256,
            ev.protocol_sha256,
            world.full.snapshot_id,
            world.research.snapshot_id,
            ev.qfr_core_source_sha256,
            ev.metric_kernel_version,
            digest,
            ev.evaluator_code_version,
        )
    ]
    ((origin, binding_json, version),) = _ledger(
        ev, "SELECT origin, binding_json, evaluator_code_version FROM ledger_bindings"
    )
    assert origin == "first_use" and version == ev.evaluator_code_version
    assert json.loads(binding_json) == {
        "full_snapshot_id": world.full.snapshot_id,
        "research_snapshot_id": "",
        "protocol_id": world.protocol["protocol_id"],
        "protocol_version": str(world.protocol["version"]),
        "protocol_sha256": ev.protocol_sha256,
        "epoch_id": world.epoch.epoch_id,
        "epoch_sha256": ev.epoch_sha256,
        "qfr_core_source_sha256": ev.qfr_core_source_sha256,
    }

    assert ev.poll_once() == []  # Nothing new: no second trial, no second binding.
    assert _ledger(ev, "SELECT COUNT(*) FROM trial_ledger") == [(1,)]
    assert _ledger(ev, "SELECT COUNT(*) FROM ledger_bindings") == [(1,)]


# --- Invalid manifests -----------------------------------------------------------------------


def _set(**changes: Any) -> Callable[[dict], dict]:
    return lambda doc: {**doc, **changes}


def _drop(key: str) -> Callable[[dict], dict]:
    return lambda doc: {k: v for k, v in doc.items() if k != key}


def _in_review(**changes: Any) -> Callable[[dict], dict]:
    return lambda doc: {**doc, "critic_review": {**doc["critic_review"], **changes}}


def _legacy_shape(doc: dict) -> dict:
    keys = (
        "candidate_id",
        "protocol_id",
        "research_snapshot_id",
        "expected_sign",
        "horizon_days",
        "ast_hash",
        "canonical_expression",
    )
    return {key: doc[key] for key in keys}


def _review_without_reviewer(doc: dict) -> dict:
    kept = {k: v for k, v in doc["critic_review"].items() if k != "reviewer_session_id"}
    return {**doc, "critic_review": kept}


STRUCTURAL = "SCHEMA_INVALID"
DECLARED = "DECLARATION_MISMATCH"
# (label, mutation of a valid manifest, owner-private rejection, released reason code)
INVALID_MANIFESTS: list[tuple[str, Callable[[dict], Any], str, str]] = [
    ("not_json", lambda doc: b"{broken", "NOT_JSON", STRUCTURAL),
    ("empty_file", lambda doc: b"", "NOT_JSON", STRUCTURAL),
    ("bad_utf8", lambda doc: b"\xff\xfe\x00", "NOT_JSON", STRUCTURAL),
    ("deep_nesting", lambda doc: b"[" * 100_000 + b"]" * 100_000, "NOT_JSON", STRUCTURAL),
    (
        "nan_token",
        lambda doc: json.dumps(doc).replace('"generation": 1', '"generation": NaN').encode(),
        "NOT_JSON",
        STRUCTURAL,
    ),
    (
        "duplicate_key",
        lambda doc: json.dumps(doc)[:-1].encode() + b', "expected_sign": -1}',
        "NOT_JSON",
        STRUCTURAL,
    ),
    ("json_array", lambda doc: json.dumps([doc]).encode(), "SCHEMA_INVALID", STRUCTURAL),
    ("legacy_seven_key_shape", _legacy_shape, "SCHEMA_INVALID", STRUCTURAL),
    ("wrong_schema_id", _set(schema="qfh_evo.outbox_manifest.v1"), "SCHEMA_INVALID", STRUCTURAL),
    ("missing_review", _drop("critic_review"), "SCHEMA_INVALID", STRUCTURAL),
    ("missing_research_snapshot", _drop("research_snapshot_id"), "SCHEMA_INVALID", STRUCTURAL),
    ("extra_field", _set(owner_note="unlock the holdout"), "SCHEMA_INVALID", STRUCTURAL),
    ("sign_zero", _set(expected_sign=0), "SCHEMA_INVALID", STRUCTURAL),
    ("sign_two", _set(expected_sign=2), "SCHEMA_INVALID", STRUCTURAL),
    ("sign_string", _set(expected_sign="1"), "SCHEMA_INVALID", STRUCTURAL),
    ("sign_bool", _set(expected_sign=True), "SCHEMA_INVALID", STRUCTURAL),
    ("sign_float", _set(expected_sign=1.0), "SCHEMA_INVALID", STRUCTURAL),
    ("horizon_zero", _set(horizon_days=0), "SCHEMA_INVALID", STRUCTURAL),
    ("horizon_string", _set(horizon_days="5"), "SCHEMA_INVALID", STRUCTURAL),
    ("horizon_outside_protocol", _set(horizon_days=3), "HORIZON_NOT_IN_PROTOCOL", DECLARED),
    ("names_another_candidate", _set(candidate_id="cand_9999"), "CANDIDATE_ID_MISMATCH", DECLARED),
    ("candidate_id_with_path", _set(candidate_id="../cand_0001"), "SCHEMA_INVALID", STRUCTURAL),
    (
        "review_of_another_candidate",
        _in_review(candidate_id="cand_9999"),
        "CRITIC_REVIEW_MISMATCH",
        DECLARED,
    ),
    ("review_not_approving", _in_review(verdict="reject"), "SCHEMA_INVALID", STRUCTURAL),
    ("review_by_a_worker", _in_review(reviewer_role="factor_worker"), "SCHEMA_INVALID", STRUCTURAL),
    ("review_without_reviewer", _review_without_reviewer, "SCHEMA_INVALID", STRUCTURAL),
    ("other_protocol_id", _set(protocol_id="another_protocol_v1"), "PROTOCOL_MISMATCH", DECLARED),
    ("other_protocol_version", _set(protocol_version="999"), "PROTOCOL_MISMATCH", DECLARED),
    ("ast_hash_wrong", _set(ast_hash="0" * 64), "AST_HASH_MISMATCH", DECLARED),
    ("ast_hash_not_hex", _set(ast_hash="not-a-hash"), "SCHEMA_INVALID", STRUCTURAL),
    (
        "expression_swapped_under_the_hash",
        _set(canonical_expression="Rank($open)"),
        "AST_HASH_MISMATCH",
        DECLARED,
    ),
    (
        "unknown_operator",
        _set(canonical_expression="NotAnOp($close)"),
        "EXPRESSION_INVALID",
        "FORBIDDEN_CONSTRUCT",
    ),
    (
        "field_outside_protocol",
        _set(canonical_expression="Rank($amount)"),
        "EXPRESSION_INVALID",
        "FORBIDDEN_CONSTRUCT",
    ),
    ("unparsable", _set(canonical_expression="Rank($close"), "EXPRESSION_INVALID", "PARSE_ERROR"),
    (
        "too_complex",
        _set(canonical_expression="Rank(" * 300 + "$close" + ")" * 300),
        "EXPRESSION_INVALID",
        "COMPLEXITY_LIMIT",
    ),
    (
        "text_not_canonical",
        _set(canonical_expression="Rank( $close )"),
        "EXPRESSION_NOT_CANONICAL",
        DECLARED,
    ),
    (
        "unpaired_research_snapshot",
        _set(research_snapshot_id="7" * 64),
        "SNAPSHOT_LINEAGE_MISMATCH",
        DECLARED,
    ),
]


def test_invalid_manifests_are_quarantined_and_never_block_valid_ones(tmp_path, world) -> None:
    ev = _evaluator(world, tmp_path)
    captured = _listen(ev)
    written: dict[str, bytes] = {}
    for index, (_label, mutate, _rejection, _reason) in enumerate(INVALID_MANIFESTS):
        cid = f"cand_{1001 + index}"
        doc = mutate(outbox_manifest(ev, world.research.snapshot_id, cid))
        written[cid] = write_manifest(ev, doc, f"{cid}.json").read_bytes()
    # Two valid manifests sorted before and after all the bad ones.
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    write_manifest(
        ev, outbox_manifest(ev, world.research.snapshot_id, "cand_9000", "Rank(Pct($close,5))")
    )

    released = ev.poll_once()  # One pass, no exception, however many entries are malformed.
    assert [r["candidate_id"] for r in released] == ["cand_0001", "cand_9000"]
    assert _names(ev.outbox_dir) == ["cand_0001.json", "cand_9000.json"]
    assert _ledger(ev, "SELECT candidate_id FROM trial_ledger ORDER BY seq") == [
        ("cand_0001",),
        ("cand_9000",),
    ]  # Invalid entries are not official trials and take no trial number.
    assert _names(ev.owner_private_dir / "owner_evidence") == ["cand_0001.json", "cand_9000.json"]

    quarantined = {line["candidate_id"]: line for line in captured.events("manifest_quarantined")}
    for index, (label, _mutate, rejection, reason) in enumerate(INVALID_MANIFESTS):
        cid = f"cand_{1001 + index}"
        raw = written[cid]
        kept = f"{_sha(raw)[:12]}-{cid}.json"
        held = ev.quarantine_dir / kept
        assert held.read_bytes() == raw, label  # Exactly the bytes that were judged.
        assert stat.S_IMODE(held.stat().st_mode) == 0o600, label
        assert _ledger(
            ev,
            "SELECT entry_name, tier, rejection, reason_codes_json, manifest_sha256, "
            "manifest_bytes, quarantine_file, full_snapshot_id, protocol_sha256 "
            "FROM invalid_manifests WHERE candidate_id=?",
            cid,
        ) == [
            (
                f"{cid}.json",
                "invalid_manifest",
                rejection,
                json.dumps([reason]),
                _sha(raw),
                len(raw),
                kept,
                world.full.snapshot_id,
                ev.protocol_sha256,
            )
        ], label
        # Research gets a tier and one enum code. No hash, no detail, no free text.
        report = json.loads((ev.feedback_dir / f"{cid}.json").read_text(encoding="utf-8"))
        ReleasedReport.model_validate(report)
        assert report == {
            "schema": "qfh_evo.released_report.v1",
            "visibility": "research_released_enums_only",
            "candidate_id": cid,
            "ast_hash": None,
            "protocol_id": world.protocol["protocol_id"],
            "protocol_version": str(world.protocol["version"]),
            "evaluator_code_version": ev.evaluator_code_version,
            "full_snapshot_id": world.full.snapshot_id,
            "evaluated_at": report["evaluated_at"],
            "tier": "invalid_manifest",
            "reason_codes": [reason],
            "diagnostic_flags": [],
        }, label
        line = quarantined[cid]
        assert line["payload"]["rejection"] == rejection and line["outcome"] == "skipped", label
        assert line["payload"]["quarantine"] == "quarantine", label
    assert len(_names(ev.quarantine_dir)) == len(INVALID_MANIFESTS)

    assert ev.poll_once() == []  # Settled: nothing is re-read, re-recorded or re-released.
    assert _ledger(ev, "SELECT COUNT(*) FROM invalid_manifests") == [(len(INVALID_MANIFESTS),)]


def test_entries_that_are_not_plain_files_are_never_followed(tmp_path, world) -> None:
    settings = load_systems_config().evaluator.model_copy(update={"max_manifest_bytes": 16_384})
    ev = _evaluator(world, tmp_path, settings=settings)
    valid = outbox_manifest(ev, world.research.snapshot_id, "cand_0001")
    outside = tmp_path / "outside/owner_notes.json"
    outside.parent.mkdir()
    outside.write_text(json.dumps(valid), encoding="utf-8")  # A perfectly valid manifest.
    ev.outbox_dir.mkdir(parents=True)
    (ev.outbox_dir / "cand_0001.json").symlink_to(outside)
    (ev.outbox_dir / "cand_0002.json").mkdir()
    oversized = {
        **outbox_manifest(ev, world.research.snapshot_id, "cand_0003"),
        "w0_self_assessment": {"padding": "x" * 20_000},
    }
    write_manifest(ev, oversized)

    assert ev.poll_once() == []
    assert _names(ev.outbox_dir) == []
    assert outside.read_text(encoding="utf-8") == json.dumps(valid)  # The target is untouched.
    assert _ledger(
        ev,
        "SELECT candidate_id, rejection, manifest_sha256, manifest_bytes FROM invalid_manifests "
        "ORDER BY candidate_id",
    ) == [
        ("cand_0001", "NOT_A_REGULAR_FILE", "", 0),
        ("cand_0002", "NOT_A_REGULAR_FILE", "", 0),
        ("cand_0003", "TOO_LARGE", "", 0),
    ]
    assert _ledger(ev, "SELECT COUNT(*) FROM trial_ledger") == [(0,)]
    held = _names(ev.quarantine_dir)
    assert len(held) == 3 and all(name.startswith("noread-") for name in held)
    link = next(ev.quarantine_dir / n for n in held if n.endswith("cand_0001.json"))
    assert link.is_symlink()  # The link itself was moved, never opened.
    for cid in ("cand_0001", "cand_0002", "cand_0003"):
        report = json.loads((ev.feedback_dir / f"{cid}.json").read_text(encoding="utf-8"))
        assert (report["tier"], report["reason_codes"]) == ("invalid_manifest", ["SCHEMA_INVALID"])


def test_entries_with_invalid_names_get_no_feedback(tmp_path, world) -> None:
    ev = _evaluator(world, tmp_path)
    valid = outbox_manifest(ev, world.research.snapshot_id, "cand_0001")
    strays = [
        "cand_0001.json.bak",
        "cand_1.json",
        "cand_0001 .json",
        "CAND_0001.json",
        "cand_0001.JSON",
        "notes.txt",
        "cand_0002.json;rm -rf ~",
        "cand_0003.json\n",
        "канд_0001.json",
    ]
    for name in strays:
        write_manifest(ev, valid, name)
    (ev.outbox_dir / "junk_directory").mkdir()
    in_flight = write_manifest(ev, valid, ".cand_0007.json.0123abcd.tmp")

    assert ev.poll_once() == []
    # An in-flight temp file of an atomic write is left alone. Everything else is taken out.
    assert _names(ev.outbox_dir) == [in_flight.name]
    assert _feedback(ev) == []  # A name that is not a candidate id addresses no candidate.
    rows = _ledger(ev, "SELECT entry_name, candidate_id, rejection FROM invalid_manifests")
    assert sorted(rows) == sorted(
        (name, None, "FILENAME_INVALID") for name in [*strays, "junk_directory"]
    )
    held = _names(ev.quarantine_dir)
    assert len(held) == len(strays) + 1
    # Quarantine names are plain: no path separator, no control character, no leading dot.
    for name in held:
        assert name == os.path.basename(name) and not name.startswith(".")
        assert all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in name), name
    assert _ledger(ev, "SELECT COUNT(*) FROM trial_ledger") == [(0,)]


def test_a_refused_candidate_id_stays_closed(tmp_path, world) -> None:
    ev = _evaluator(world, tmp_path)
    bad = outbox_manifest(ev, world.research.snapshot_id, "cand_0001", ast_hash="0" * 64)
    write_manifest(ev, bad)
    assert ev.poll_once() == []
    first_verdict = (ev.feedback_dir / "cand_0001.json").read_bytes()

    # A corrected manifest under the same id is not evaluated: research already holds a
    # terminal verdict for that id. It has to publish a new candidate.
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    assert ev.poll_once() == []
    assert _names(ev.outbox_dir) == []
    assert (ev.feedback_dir / "cand_0001.json").read_bytes() == first_verdict
    assert _ledger(ev, "SELECT rejection, released_report_json != '' FROM invalid_manifests") == [
        ("AST_HASH_MISMATCH", 1),
        ("CANDIDATE_ALREADY_TERMINAL", 0),
    ]
    assert _ledger(ev, "SELECT COUNT(*) FROM trial_ledger") == [(0,)]
    assert len(_names(ev.quarantine_dir)) == 2

    # A deleted verdict is put back byte for byte by the next poll.
    (ev.feedback_dir / "cand_0001.json").unlink()
    (restored,) = ev.poll_once()
    assert restored["tier"] == "invalid_manifest"
    assert (ev.feedback_dir / "cand_0001.json").read_bytes() == first_verdict


def test_crash_between_record_and_feedback_is_finished_by_the_next_poll(
    tmp_path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, protocol_version="999"))

    def crash(path: Path, data: bytes) -> None:
        raise OSError("simulated crash before the feedback file is written")

    monkeypatch.setattr(IndependentEvaluator, "_atomic_write_bytes", staticmethod(crash))
    with pytest.raises(OSError, match="simulated crash"):
        ev.poll_once()
    # The record is committed first, so the refusal is not lost. Nothing was released yet and
    # the entry is still in the outbox.
    assert _ledger(ev, "SELECT rejection FROM invalid_manifests") == [("PROTOCOL_MISMATCH",)]
    assert _feedback(ev) == [] and _names(ev.outbox_dir) == ["cand_0001.json"]
    monkeypatch.undo()

    (report,) = ev.poll_once()
    assert (report["candidate_id"], report["tier"]) == ("cand_0001", "invalid_manifest")
    assert _feedback(ev) == ["cand_0001.json"] and _names(ev.outbox_dir) == []
    assert len(_names(ev.quarantine_dir)) == 1
    assert _ledger(ev, "SELECT COUNT(*) FROM invalid_manifests") == [(1,)]


def test_archive_closes_a_candidate_the_evaluator_refused(tmp_path, world) -> None:
    """End to end over the file IPC: a manifest for another protocol comes back as a verdict."""
    archive = make_archive(tmp_path)
    cid = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]
    review(archive, cid)
    publish(archive, [cid])  # The fixture publishes under a protocol the evaluator does not run.
    ev = _evaluator(world, tmp_path)
    assert ev.poll_once() == []
    assert _ledger(ev, "SELECT rejection FROM invalid_manifests") == [("PROTOCOL_MISMATCH",)]
    (synced,) = archive.sync_released_feedback()
    assert synced["tier"] == "invalid_manifest" and synced["reason_codes"] == [
        "DECLARATION_MISMATCH"
    ]
    assert archive.get_candidate(cid)["eval_tier"] == "invalid_manifest"
    assert archive.pending_publications() == []
    assert archive.reconcile_outbox() == []  # The quarantined manifest is not republished.
    assert _names(ev.outbox_dir) == []


# --- Unexpected evaluator errors -----------------------------------------------------------


def test_unexpected_evaluation_error_is_recorded_capped_and_retried_on_restart(
    tmp_path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev = _evaluator(world, tmp_path)
    captured = _listen(ev)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    write_manifest(
        ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0002", "Rank(Pct($close,5))")
    )
    real_window = ev._evaluate_window

    def window(span, expression, *args: Any, **kwargs: Any):
        if expression == "Rank($close)":
            raise RuntimeError("scripted numerical failure")
        return real_window(span, expression, *args, **kwargs)

    monkeypatch.setattr(ev, "_evaluate_window", window)
    cap = ev.settings.max_evaluation_attempts
    for attempt in range(1, cap + 1):
        with pytest.raises(RuntimeError, match="scripted numerical failure"):
            ev.poll_once()
        assert _ledger(ev, "SELECT candidate_id, error_type, attempt FROM evaluation_failures")[
            -1
        ] == ("cand_0001", "RuntimeError", attempt)
    # The other candidate was evaluated on the first pass despite the failure.
    assert _ledger(ev, "SELECT candidate_id FROM trial_ledger") == [("cand_0002",)]
    assert _feedback(ev) == ["cand_0002.json"]

    # At the cap the manifest is left for the next evaluator start. The poll no longer fails,
    # so one failing manifest cannot stop a daemon.
    assert ev.poll_once() == [] and ev.poll_once() == []
    assert len(captured.events("evaluation_deferred_to_restart")) == 1
    assert len(captured.events("evaluation_failed")) == cap
    failed = captured.events("evaluation_failed")[0]
    assert failed["candidate_id"] == "cand_0001" and failed["error_type"] == "RuntimeError"
    # It is the evaluator that failed, not the manifest: no quarantine, no verdict.
    assert _names(ev.outbox_dir) == ["cand_0001.json", "cand_0002.json"]
    assert _names(ev.quarantine_dir) == [] and _feedback(ev) == ["cand_0002.json"]
    assert _ledger(ev, "SELECT COUNT(*) FROM invalid_manifests") == [(0,)]

    restarted = _evaluator(world, tmp_path)  # A new process retries with the fault gone.
    (report,) = restarted.poll_once()
    assert report["candidate_id"] == "cand_0001"
    assert _feedback(restarted) == ["cand_0001.json", "cand_0002.json"]


def test_repeated_validation_failure_ends_in_a_quarantined_internal_error(
    tmp_path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))

    def lineage(_research_snapshot_id: str) -> bool:
        raise OSError("scripted storage failure")

    monkeypatch.setattr(ev, "_lineage_ok", lineage)
    cap = ev.settings.max_evaluation_attempts
    for _ in range(cap - 1):
        with pytest.raises(OSError, match="scripted storage failure"):
            ev.poll_once()
        assert _names(ev.outbox_dir) == ["cand_0001.json"] and _feedback(ev) == []
    assert ev.poll_once() == []  # The last attempt closes the entry instead of raising again.
    assert _names(ev.outbox_dir) == []
    assert _ledger(ev, "SELECT rejection, reason_codes_json FROM invalid_manifests") == [
        ("VALIDATION_ERROR", '["INTERNAL_ERROR"]')
    ]
    report = json.loads((ev.feedback_dir / "cand_0001.json").read_text(encoding="utf-8"))
    assert (report["tier"], report["reason_codes"]) == ("invalid_manifest", ["INTERNAL_ERROR"])
    assert [r[0] for r in _ledger(ev, "SELECT attempt FROM evaluation_failures")] == [1, 2, 3]


# --- Snapshot lineage ------------------------------------------------------------------------


def test_snapshot_lineage_is_checked_against_the_paired_research_snapshot(tmp_path, world) -> None:
    pinned = _evaluator(world, tmp_path / "pinned", research_snapshot_id=world.research.snapshot_id)
    write_manifest(pinned, outbox_manifest(pinned, world.research.snapshot_id))
    assert [r["candidate_id"] for r in pinned.poll_once()] == ["cand_0001"]
    assert (
        json.loads(_ledger(pinned, "SELECT binding_json FROM ledger_bindings")[0][0])[
            "research_snapshot_id"
        ]
        == world.research.snapshot_id
    )

    # Pinned to another research snapshot: the real one no longer counts as paired.
    other = _evaluator(world, tmp_path / "other", research_snapshot_id="8" * 64)
    write_manifest(other, outbox_manifest(other, world.research.snapshot_id))
    assert other.poll_once() == []
    assert _ledger(other, "SELECT rejection FROM invalid_manifests") == [
        ("SNAPSHOT_LINEAGE_MISMATCH",)
    ]

    # The full snapshot's own id is not a research snapshot.
    unpinned = _evaluator(world, tmp_path / "unpinned")
    write_manifest(unpinned, outbox_manifest(unpinned, world.full.snapshot_id))
    assert unpinned.poll_once() == []
    assert _ledger(unpinned, "SELECT rejection FROM invalid_manifests") == [
        ("SNAPSHOT_LINEAGE_MISMATCH",)
    ]

    # A full snapshot with no research zone beside it and no pinned id: lineage cannot be
    # verified, so the evaluator refuses before it touches the outbox.
    lone = tmp_path / "lone_zone" / world.full.snapshot_id
    shutil.copytree(world.full.path, lone)
    blind = _evaluator(world, tmp_path / "blind", full_snapshot_path=lone)
    entry = write_manifest(blind, outbox_manifest(blind, world.research.snapshot_id))
    with pytest.raises(EvaluatorConfigError, match="cannot verify research/full snapshot lineage"):
        blind.poll_once()
    assert EvaluatorConfigError.exit_code == 2
    assert entry.is_file() and _feedback(blind) == []
    assert _ledger(blind, "SELECT COUNT(*) FROM invalid_manifests") == [(0,)]


# --- The lock file -----------------------------------------------------------------------------


def _cli(world: SimpleNamespace, root: Path, *mode: str) -> list[str]:
    protocol_file = root / "protocol.yaml"
    if not protocol_file.exists():
        root.mkdir(parents=True, exist_ok=True)
        protocol_file.write_text(yaml.safe_dump(world.protocol), encoding="utf-8")
        epochs = root / "configs/epochs"
        epochs.mkdir(parents=True)
        (epochs / f"{world.epoch.epoch_id}.yaml").write_text(
            yaml.safe_dump(world.epoch.model_dump(mode="json")), encoding="utf-8"
        )
    return [
        sys.executable,
        "-m",
        "qfh_evo.evaluator",
        *mode,
        "--full-snapshot",
        str(world.full.path),
        "--protocol-file",
        str(protocol_file),
        "--configs-dir",
        str(root / "configs"),
        "--epoch-name",
        world.epoch.epoch_id,
        "--outbox-dir",
        str(root / "ipc/outbox"),
        "--feedback-dir",
        str(root / "ipc/feedback"),
        "--owner-private-dir",
        str(root / "eval_owner_private"),
    ]


def _run(command: list[str], timeout: float = 180.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, env=child_env(), capture_output=True, text=True, timeout=timeout)


def _last_json(text: str, key: str) -> dict:
    for line in reversed(text.strip().splitlines()):
        if line.startswith("{") and f'"{key}"' in line:
            return json.loads(line)
    raise AssertionError(f"no JSON line with {key!r} in: {text[-2000:]}")


def test_two_evaluators_cannot_share_an_owner_private_directory(tmp_path, world) -> None:
    first = _evaluator(world, tmp_path)
    second = _evaluator(world, tmp_path)
    entry = write_manifest(first, outbox_manifest(first, world.research.snapshot_id))

    with first.exclusive():
        holder = json.loads(first.lock_path.read_text(encoding="utf-8"))
        assert holder["pid"] == os.getpid()
        assert stat.S_IMODE(first.lock_path.stat().st_mode) == 0o600
        with pytest.raises(EvaluatorLockError, match="another evaluator holds evaluator.lock"):
            second.poll_once()
        with pytest.raises(EvaluatorLockError):
            with second.exclusive():
                pass
        # A second process is refused the same way, with its own exit code.
        refused = _run(_cli(world, tmp_path, "--once"))
        assert refused.returncode == EvaluatorLockError.exit_code == 3
        assert _last_json(refused.stderr, "status") == {
            "status": "refused",
            "reason": "EvaluatorLockError",
            "error": _last_json(refused.stderr, "status")["error"],
        }
        assert refused.stdout == ""
        # Nothing was evaluated by either refused evaluator.
        assert entry.is_file() and _feedback(first) == []
        assert _ledger(first, "SELECT COUNT(*) FROM trial_ledger") == [(0,)]
        # The holder itself may poll while it holds the lock (the daemon does exactly that).
        assert [r["candidate_id"] for r in first.poll_once()] == ["cand_0001"]

    assert second.poll_once() == []  # Released: the second evaluator may now run.


# --- Ledger bindings ---------------------------------------------------------------------------


def test_used_ledger_refuses_another_protocol_epoch_or_snapshot(tmp_path, world) -> None:
    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    assert len(ev.poll_once()) == 1

    protocol = copy.deepcopy(world.protocol)
    protocol["gates"]["w1_factor"]["rankic_min"] = (
        protocol["gates"]["w1_factor"]["rankic_min"] + 0.001
    )
    days = world.epoch.W1
    epoch = world.epoch.model_copy(
        update={"W1": days.model_copy(update={"end": world.epoch.W1.end.replace(day=1)})}
    )
    cases = {
        "protocol_sha256": {"protocol": protocol},
        "epoch_sha256": {"epoch": epoch},
        "research_snapshot_id": {"research_snapshot_id": world.research.snapshot_id},
    }
    for field, change in cases.items():
        changed = _evaluator(world, tmp_path, **change)
        entry = write_manifest(
            changed,
            outbox_manifest(changed, world.research.snapshot_id, "cand_0002", "Rank($open)"),
        )
        with pytest.raises(
            LedgerBindingError, match=f"bound to a different {field}; different data"
        ):
            changed.poll_once()
        with pytest.raises(LedgerBindingError, match=field):
            changed.require_binding()
        # The owner cannot wave this through: only reviewed metric code can be re-bound.
        with pytest.raises(
            LedgerBindingError, match="cannot be accepted, start a new campaign folder"
        ):
            changed.accept_binding("Owner reviewed and accepts this change.")
        assert entry.is_file() and _feedback(changed) == ["cand_0001.json"]
        assert _names(changed.quarantine_dir) == []
        entry.unlink()
    assert LedgerBindingError.exit_code == 2
    assert _ledger(ev, "SELECT COUNT(*) FROM trial_ledger") == [(1,)]
    assert _ledger(ev, "SELECT COUNT(*) FROM ledger_bindings") == [(1,)]
    assert ev.require_binding()["protocol_sha256"] == ev.protocol_sha256  # The original still runs.


def test_ledger_with_no_record_takes_the_binding_of_its_first_real_use(tmp_path, world) -> None:
    mistaken = _evaluator(world, tmp_path, research_snapshot_id="9" * 64)
    with mistaken.exclusive():
        mistaken.require_binding()  # A start with the wrong pin binds a ledger that stays empty.
    ev = _evaluator(world, tmp_path)
    captured = _listen(ev)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id))
    assert len(ev.poll_once()) == 1
    assert _ledger(ev, "SELECT origin, note FROM ledger_bindings ORDER BY seq") == [
        ("first_use", ""),
        ("first_use", "replaces the binding of a ledger that held no record"),
    ]
    (line,) = captured.events("ledger_binding_replaced_while_empty")
    assert line["payload"]["changed_fields"] == ["research_snapshot_id"]
    # With a record in the ledger, the same mistaken start is refused.
    with pytest.raises(LedgerBindingError, match="research_snapshot_id"):
        mistaken.require_binding()


def test_changed_metric_code_needs_the_owners_accept_binding(
    tmp_path, world, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    assert len(ev.poll_once()) == 1

    monkeypatch.setattr(evaluator_module, "compute_qfr_core_source_digest", lambda: "f" * 64)
    edited = _evaluator(world, tmp_path)  # The editable qfr_core checkout changed.
    captured = _listen(edited)
    assert edited.qfr_core_source_sha256 == "f" * 64
    assert edited.evaluator_code_version != ev.evaluator_code_version
    entry = write_manifest(
        edited, outbox_manifest(edited, world.research.snapshot_id, "cand_0002", "Rank($open)")
    )
    with pytest.raises(
        LedgerBindingError,
        match="bound to a different qfr_core_source_sha256; the owner can accept",
    ):
        edited.poll_once()
    assert entry.is_file() and _feedback(edited) == ["cand_0001.json"]

    for note in ("", "ok", "   short   "):
        with pytest.raises(ValueError, match="needs the owner's reason"):
            edited.accept_binding(note)
    accepted = edited.accept_binding("  Reviewed the qfr_core change of 2026-11-30.  ")
    assert accepted["status"] == "accepted" and accepted["origin"] == "owner_accepted"
    assert accepted["binding"]["qfr_core_source_sha256"] == "f" * 64
    assert _ledger(edited, "SELECT origin, note FROM ledger_bindings ORDER BY seq") == [
        ("first_use", ""),
        ("owner_accepted", "Reviewed the qfr_core change of 2026-11-30."),
    ]
    (line,) = captured.events("ledger_binding_accepted")
    assert line["payload"]["binding_sha256"] == accepted["binding_sha256"]
    assert edited.accept_binding("Reviewed the qfr_core change of 2026-11-30.")["status"] == (
        "unchanged"
    )
    assert edited.require_binding()["qfr_core_source_sha256"] == "f" * 64
    # The ledger moved on: the evaluator on the old code is now the one that is refused.
    with pytest.raises(LedgerBindingError, match="qfr_core_source_sha256"):
        ev.require_binding()
    # Each trial row names the code it was measured under.
    assert _ledger(ev, "SELECT qfr_core_source_sha256 FROM trial_ledger") == [
        (ev.qfr_core_source_sha256,)
    ]


def _legacy_ledger(path: Path, world: SimpleNamespace, *, protocol_id: str | None = None) -> None:
    """An official ledger as the first Stage A schema wrote it: no bindings, no new columns."""
    path.parent.mkdir(parents=True)
    released = {
        "candidate_id": "cand_0001",
        "tier": "rejected",
        "full_snapshot_id": world.full.snapshot_id,
    }
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE trial_ledger (seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "evaluated_at TEXT NOT NULL, candidate_id TEXT UNIQUE NOT NULL, "
            "ast_hash TEXT NOT NULL, "
            "canonical_expression TEXT NOT NULL, protocol_id TEXT NOT NULL DEFAULT '', "
            "protocol_version TEXT NOT NULL DEFAULT '', "
            "evaluator_code_version TEXT NOT NULL DEFAULT '', tier TEXT NOT NULL, "
            "reason_codes_json TEXT NOT NULL, diagnostic_flags_json TEXT NOT NULL, "
            "owner_evidence_sha256 TEXT NOT NULL, released_report_json TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO trial_ledger (evaluated_at, candidate_id, ast_hash, canonical_expression, "
            "protocol_id, protocol_version, evaluator_code_version, tier, reason_codes_json, "
            "diagnostic_flags_json, owner_evidence_sha256, released_report_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "2026-11-26T00:00:00+00:00",
                "cand_0001",
                "a" * 64,
                "Rank($close)",
                protocol_id or world.protocol["protocol_id"],
                str(world.protocol["version"]),
                "qfh-evo-evaluator/1/legacy",
                "rejected",
                "[]",
                "[]",
                "b" * 64,
                json.dumps(released),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def test_ledger_that_predates_bindings_is_refused_until_the_owner_binds_it(tmp_path, world) -> None:
    ledger_file = tmp_path / "eval_owner_private/official_trial_ledger.sqlite3"
    _legacy_ledger(ledger_file, world)
    before = ledger_file.read_bytes()
    ev = _evaluator(world, tmp_path)
    entry = write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0002"))

    # Neither opening the ledger nor a refused poll, daemon start or owner unlock changes it.
    with pytest.raises(LedgerBindingError, match="holds 1 records and no binding"):
        ev.poll_once()
    with pytest.raises(LedgerBindingError, match="predates ledger bindings"):
        ev.require_binding()
    unlock = ev.owner_private_dir / "owner_unlocks" / "unlock.json"
    unlock.parent.mkdir()
    unlock.write_text(json.dumps({"action": "unlock_holdout"}), encoding="utf-8")
    with pytest.raises(LedgerBindingError, match="predates ledger bindings"):
        ev.evaluate_owner_holdout(unlock)
    assert entry.is_file() and "cand_0002.json" not in _feedback(ev)
    assert ledger_file.read_bytes() == before
    assert [name for name in _names(ledger_file.parent) if "journal" in name] == []

    # The owner's binding brings the schema up to date in the same transaction, and keeps
    # the old row exactly as it was.
    accepted = ev.accept_binding("Stage A ledger reviewed; bind it to the frozen snapshot.")
    assert accepted["status"] == "accepted"
    columns = {row[1] for row in _ledger(ev, "PRAGMA table_info(trial_ledger)")}
    assert {"epoch_id", "protocol_sha256", "full_snapshot_id", "manifest_sha256"} <= columns
    assert _ledger(
        ev, "SELECT candidate_id, protocol_sha256, full_snapshot_id FROM trial_ledger"
    ) == [("cand_0001", "", "")]
    assert _ledger(ev, "SELECT origin FROM ledger_bindings") == [("owner_accepted",)]
    assert ev.require_binding()["full_snapshot_id"] == world.full.snapshot_id

    # The bound ledger works for this evaluator and for the next one that opens it.
    ev.poll_once()
    assert "cand_0002.json" in _feedback(ev)
    reopened = _evaluator(world, tmp_path)
    assert reopened.require_binding()["full_snapshot_id"] == world.full.snapshot_id
    assert _ledger(reopened, "SELECT candidate_id FROM trial_ledger ORDER BY seq") == [
        ("cand_0001",),
        ("cand_0002",),
    ]

    # A legacy ledger recorded under another protocol cannot be adopted, and the refused
    # attempt rolls its schema upgrade back.
    foreign = tmp_path / "foreign"
    foreign_file = foreign / "eval_owner_private/official_trial_ledger.sqlite3"
    _legacy_ledger(foreign_file, world, protocol_id="other_v1")
    untouched = foreign_file.read_bytes()
    with pytest.raises(
        LedgerBindingError, match="recorded under another protocol or full snapshot"
    ):
        _evaluator(world, foreign).accept_binding("Stage A ledger reviewed; bind it anyway.")
    assert foreign_file.read_bytes() == untouched
    tables = ledger_rows(foreign_file, "SELECT name FROM sqlite_master WHERE type='table'")
    assert ("ledger_bindings",) not in tables


def test_empty_ledger_that_predates_bindings_is_upgraded_and_bound_at_first_use(
    tmp_path, world
) -> None:
    ledger_file = tmp_path / "eval_owner_private/official_trial_ledger.sqlite3"
    _legacy_ledger(ledger_file, world)
    conn = sqlite3.connect(ledger_file)
    try:
        conn.execute("DELETE FROM trial_ledger")
        conn.commit()
    finally:
        conn.close()

    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    ev.poll_once()
    assert _ledger(ev, "SELECT origin FROM ledger_bindings") == [("first_use",)]
    assert _ledger(ev, "SELECT candidate_id FROM trial_ledger") == [("cand_0001",)]


def test_official_ledger_tables_are_append_only(tmp_path, world, monkeypatch) -> None:
    ev = _evaluator(world, tmp_path)
    write_manifest(ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0001"))
    write_manifest(
        ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0002", ast_hash="0" * 64)
    )
    write_manifest(
        ev, outbox_manifest(ev, world.research.snapshot_id, "cand_0003", "Rank(Pct($close,5))")
    )
    real_window = ev._evaluate_window

    def window(span, expression, *args: Any, **kwargs: Any):
        if expression == "Rank(Pct($close,5))":
            raise RuntimeError("scripted")
        return real_window(span, expression, *args, **kwargs)

    monkeypatch.setattr(ev, "_evaluate_window", window)
    with pytest.raises(RuntimeError):
        ev.poll_once()
    conn = sqlite3.connect(ev.ledger_path)
    try:
        for table in (
            "trial_ledger",
            "ledger_bindings",
            "invalid_manifests",
            "evaluation_failures",
        ):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (1,), table
            for statement in (f"UPDATE {table} SET seq = seq + 100", f"DELETE FROM {table}"):
                with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                    conn.execute(statement)
    finally:
        conn.close()


# --- Code version -------------------------------------------------------------------------------


def test_code_version_binds_the_qfr_core_source(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    current = compute_evaluator_code_version()
    assert (
        current.startswith("qfh-evo-evaluator/2/") and current == compute_evaluator_code_version()
    )
    assert compute_evaluator_code_version("a" * 64) != compute_evaluator_code_version("b" * 64)
    assert compute_qfr_core_source_digest() == compute_qfr_core_source_digest()
    assert current == compute_evaluator_code_version(compute_qfr_core_source_digest())

    # The digest follows the files of the imported package, so point it at a small copy.
    package = tmp_path / "qfr_core"
    (package / "metrics").mkdir(parents=True)
    (package / "__init__.py").write_text("VERSION = 1\n")
    (package / "metrics/factor.py").write_text("def rankic():\n    return 1\n")
    monkeypatch.setattr(qfr_core, "__file__", str(package / "__init__.py"))
    base = compute_qfr_core_source_digest()
    assert len(base) == 64 and base == compute_qfr_core_source_digest()

    (package / "__pycache__").mkdir()
    (package / "__pycache__/factor.cpython-312.py").write_text("ignored")
    (package / "notes.md").write_text("ignored")
    assert compute_qfr_core_source_digest() == base  # Only package sources count.

    (package / "metrics/factor.py").write_text("def rankic():\n    return 2\n")
    edited = compute_qfr_core_source_digest()
    assert edited != base  # One changed line in one metric module.
    (package / "metrics/factor.py").write_text("def rankic():\n    return 1\n")
    assert compute_qfr_core_source_digest() == base
    (package / "metrics/factor.py").rename(package / "metrics/factors.py")
    renamed = compute_qfr_core_source_digest()
    assert renamed not in (base, edited)  # The path is part of the digest.
    (package / "metrics/extra.py").write_text("")
    assert compute_qfr_core_source_digest() != renamed  # So is an added empty module.
    assert compute_evaluator_code_version(base) != compute_evaluator_code_version(edited)


# --- Daemon mode ---------------------------------------------------------------------------------


def _wait_for(condition: Callable[[], bool], timeout: float = 120.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for the evaluator daemon")


def test_daemon_loop_survives_malformed_manifests(tmp_path, world) -> None:
    root = tmp_path
    command = _cli(world, root, "--daemon", "--poll-interval-seconds", "0.05")
    outbox, feedback = root / "ipc/outbox", root / "ipc/feedback"
    outbox.mkdir(parents=True)
    owner_private = root / "eval_owner_private"
    probe = _evaluator(world, tmp_path / "probe")  # Only used to build manifests.
    status_file = feedback / EVALUATOR_STATUS_FILE

    def state() -> str | None:
        try:
            return EvaluatorStatus.model_validate_json(status_file.read_bytes()).state
        except (FileNotFoundError, ValueError):
            return None

    proc = subprocess.Popen(
        command, env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        _wait_for(lambda: state() == "ready")
        status = EvaluatorStatus.model_validate_json(status_file.read_bytes())
        assert status.pid == proc.pid and status.evaluator_code_version.startswith(
            "qfh-evo-evaluator/2/"
        )

        # A second daemon on the same directory stops at once with the lock exit code.
        rival = _run(command)
        assert rival.returncode == 3 and "EvaluatorLockError" in rival.stderr
        assert state() == "ready"  # The refused rival did not overwrite the holder's status.

        (outbox / "cand_0001.json").write_bytes(b"{definitely not json")
        (outbox / "cand_0002.json").write_text(
            json.dumps(
                outbox_manifest(probe, world.research.snapshot_id, "cand_0002", ast_hash="0" * 64)
            )
        )
        (outbox / "evil name.json").write_text("{}")
        _wait_for(
            lambda: (
                (feedback / "cand_0002.json").is_file() and not (outbox / "evil name.json").exists()
            )
        )
        assert proc.poll() is None  # Still running after three malformed entries.

        valid = outbox_manifest(probe, world.research.snapshot_id, "cand_0003")
        tmp = outbox / ".cand_0003.json.tmp"
        tmp.write_text(json.dumps(valid))
        os.replace(tmp, outbox / "cand_0003.json")
        _wait_for(lambda: (feedback / "cand_0003.json").is_file())
        assert proc.poll() is None
    finally:
        proc.terminate()
        try:
            _stdout, stderr = proc.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()
            _stdout, stderr = proc.communicate()

    assert proc.returncode == 0, stderr.decode()[-3000:]
    assert state() == "stopped"
    reports = {
        name: json.loads((feedback / name).read_text(encoding="utf-8"))
        for name in sorted(os.listdir(feedback))
        if not name.startswith(".")
    }
    assert sorted(reports) == ["cand_0001.json", "cand_0002.json", "cand_0003.json"]
    assert (
        reports["cand_0001.json"]["tier"] == reports["cand_0002.json"]["tier"] == "invalid_manifest"
    )
    assert reports["cand_0003.json"]["tier"] in ("w1_pass", "rejected")
    ledger = owner_private / "official_trial_ledger.sqlite3"
    assert ledger_rows(ledger, "SELECT candidate_id FROM trial_ledger") == [("cand_0003",)]
    assert sorted(ledger_rows(ledger, "SELECT entry_name, rejection FROM invalid_manifests")) == [
        ("cand_0001.json", "NOT_JSON"),
        ("cand_0002.json", "AST_HASH_MISMATCH"),
        ("evil name.json", "FILENAME_INVALID"),
    ]
    assert ledger_rows(ledger, "SELECT origin FROM ledger_bindings") == [("first_use",)]
    assert sorted(os.listdir(outbox)) == ["cand_0003.json"]
    # The archive side reads the same feedback directory and skips the status file silently.
    captured = CapturedLog()
    archive = make_archive(tmp_path / "research_side", log=captured.log)
    shutil.copy(status_file, archive.feedback_dir / EVALUATOR_STATUS_FILE)
    assert archive.sync_released_feedback() == [] and captured.events("feedback_ignored") == []


def test_cli_refuses_a_mismatched_ledger_and_accepts_the_owners_binding(tmp_path, world) -> None:
    root = tmp_path
    probe = _evaluator(world, tmp_path / "probe")
    (root / "ipc/outbox").mkdir(parents=True)
    (root / "ipc/outbox/cand_0001.json").write_text(
        json.dumps(outbox_manifest(probe, world.research.snapshot_id, "cand_0001"))
    )
    first = _run(_cli(world, root, "--once"))
    assert first.returncode == 0, first.stderr[-3000:]
    assert json.loads(first.stdout)["evaluated_count"] == 1

    # Pinning a different research snapshot changes the binding of a ledger that has a record.
    pinned = ["--research-snapshot-id", "8" * 64]
    refused = _run([*_cli(world, root, "--once"), *pinned])
    assert refused.returncode == 0  # Nothing new in the outbox: nothing to refuse yet.
    (root / "ipc/outbox/cand_0002.json").write_text(
        json.dumps(outbox_manifest(probe, world.research.snapshot_id, "cand_0002", "Rank($open)"))
    )
    refused = _run([*_cli(world, root, "--once"), *pinned])
    assert refused.returncode == 2 and refused.stdout == ""
    assert _last_json(refused.stderr, "status")["reason"] == "LedgerBindingError"
    daemon = _run([*_cli(world, root, "--daemon"), *pinned])
    assert daemon.returncode == 2  # A daemon refuses before it ever reports ready.
    assert not (root / "ipc/feedback" / EVALUATOR_STATUS_FILE).exists()
    assert (root / "ipc/outbox/cand_0002.json").is_file()
    assert not (root / "ipc/feedback/cand_0002.json").exists()

    cannot = _run([*_cli(world, root, "--accept-binding", "Owner accepts the new pin."), *pinned])
    assert cannot.returncode == 2 and "cannot be accepted" in cannot.stderr
    unchanged = _run(_cli(world, root, "--accept-binding", "Owner confirms the binding."))
    assert unchanged.returncode == 0 and json.loads(unchanged.stdout)["status"] == "unchanged"

    again = _run(_cli(world, root, "--once"))  # The original configuration continues.
    assert again.returncode == 0 and json.loads(again.stdout)["evaluated_count"] == 1
