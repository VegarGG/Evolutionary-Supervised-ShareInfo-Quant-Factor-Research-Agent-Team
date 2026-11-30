"""ShareInfo archive plumbing: lineage, transactional dedup, reviews, publication, feedback.

Everything here runs on hand-built archive rows. No workbench, no model and no network.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest
from evo_fixtures import (
    PROTOCOL_ID,
    PROTOCOL_VERSION,
    SNAPSHOT_ID,
    CapturedLog,
    add_candidate,
    fingerprint,
    make_archive,
    publish,
    released_report,
    review,
    submission,
    w0_result,
    write_feedback,
)

import qfh_evo.archive as archive_module
from qfh_evo.archive import ShareInfoArchive
from qfh_evo.ipc import OUTBOX_MANIFEST_SCHEMA, decode_manifest, sha256_hex


def _rows(archive: ShareInfoArchive, sql: str, *args: object) -> list[tuple]:
    conn = sqlite3.connect(archive.db_path)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _approved(archive: ShareInfoArchive, count: int) -> list[str]:
    ids = []
    for index in range(count):
        cid = add_candidate(archive, f"Rank(Pct($close,{index + 2}))", seed=100 + index)[
            "candidate_id"
        ]
        review(archive, cid)
        ids.append(cid)
    return ids


# --- Lineage and parent arity ------------------------------------------------------------


def test_parent_arity_is_enforced_for_every_variation_op(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    first = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]
    second = add_candidate(archive, "Rank($volume)", seed=2)["candidate_id"]
    assert (first, second) == ("cand_0001", "cand_0002")

    def attempt(op: str, parents: list[str], expression: str = "Rank($open)") -> None:
        archive.add_candidate(
            generation=1,
            worker_id="worker-a",
            submission=submission(
                expression, op=op, parents=parents, change_summary="Fixture change."
            ),
            w0_result=w0_result(expression, parents=parents),
            fingerprint=fingerprint(50),
            near_duplicate_min=0.95,
        )

    with pytest.raises(ValueError, match="explore takes no parent_ids"):
        attempt("explore", [first])
    for op in ("llm_mutation", "repair", "simplify"):
        with pytest.raises(ValueError, match=f"{op} requires exactly 1 parent_id"):
            attempt(op, [])
        with pytest.raises(ValueError, match=f"{op} requires exactly 1 parent_id"):
            attempt(op, [first, second])
    for parents in ([], [first], [first, first]):
        with pytest.raises(ValueError, match="crossover requires 2 distinct parent_ids"):
            attempt("crossover", parents)
    for bad in ("../cand_0001", "cand_1", "cand_0001.json", "CAND_0001", ""):
        with pytest.raises(ValueError, match="parent_ids must be candidate ids"):
            attempt("llm_mutation", [bad])
    with pytest.raises(ValueError, match="unknown parent_id cand_0099"):
        attempt("llm_mutation", ["cand_0099"])
    assert archive.frontier_summary()["total_candidates"] == 2  # No refusal left a row.

    child = add_candidate(archive, "Rank($open)", seed=3, op="llm_mutation", parents=[first])
    cross = add_candidate(archive, "Rank($high)", seed=4, op="crossover", parents=[first, second])
    assert child["parent_ids"] == [first] and cross["parent_ids"] == [first, second]


def test_parent_provenance_must_match_the_w0_evaluation(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    first = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]
    second = add_candidate(archive, "Rank($volume)", seed=2)["candidate_id"]

    def attempt(op, declared, evaluated, expression="Rank($open)", change="Fixture change."):
        return archive.add_candidate(
            generation=1,
            worker_id="worker-a",
            submission=submission(expression, op=op, parents=declared, change_summary=change),
            w0_result=evaluated,
            fingerprint=fingerprint(60),
            near_duplicate_min=0.95,
        )

    # The W0 evaluation was run against another parent, or against none.
    with pytest.raises(ValueError, match="W0 evaluation of this candidate declared parents"):
        attempt("llm_mutation", [first], w0_result("Rank($open)", parents=[second]))
    with pytest.raises(ValueError, match="W0 evaluation of this candidate declared parents"):
        attempt("llm_mutation", [first], w0_result("Rank($open)", parents=[]))
    # Crossover parents must come in the evaluated order.
    with pytest.raises(ValueError, match="same parent_ids in the same order"):
        attempt("crossover", [second, first], w0_result("Rank($open)", parents=[first, second]))
    with pytest.raises(ValueError, match="change_summary is required"):
        attempt("llm_mutation", [first], w0_result("Rank($open)", parents=[first]), change=" ")
    # A child that compiles to its parent's AST is not a new candidate.
    with pytest.raises(ValueError, match="child AST is identical to parent AST"):
        attempt(
            "llm_mutation",
            [first],
            w0_result("Rank($close)", parents=[first]),
            expression="Rank($close)",
        )

    # A result recorded before parent_ids existed carries its single parent in parent_delta.
    legacy = w0_result("Rank($open)")
    legacy["parent_delta"] = {"parent_id": first}
    assert attempt("repair", [first], legacy)["parent_ids"] == [first]


# --- Behavioural dedup inside the insert transaction -------------------------------------


def test_near_duplicate_is_rechecked_inside_the_insert_transaction(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    add_candidate(archive, "Rank($close)", seed=1)

    def attempt(expression: str, fp: dict, near_duplicate_min: float | None = 0.95):
        return archive.add_candidate(
            generation=1,
            worker_id="worker-b",
            submission=submission(expression),
            w0_result=w0_result(expression, parents=[]),
            fingerprint=fp,
            near_duplicate_min=near_duplicate_min,
        )

    # The W0 result carries no near-duplicate flag (it was computed before cand_0001 was
    # committed), so only the in-transaction re-check can refuse this.
    with pytest.raises(ValueError, match="near-duplicate .* of cand_0001"):
        attempt("Rank($volume)", fingerprint(1))
    reversed_ranks = fingerprint(1)
    reversed_ranks["ranks"] = [[11.0 - v for v in row] for row in reversed_ranks["ranks"]]
    with pytest.raises(ValueError, match="near-duplicate"):
        attempt("Rank($volume)", reversed_ranks)  # The mirrored factor is the same behaviour.
    with pytest.raises(ValueError, match="exact AST already exists as cand_0001"):
        attempt("Rank($close)", fingerprint(2))
    with pytest.raises(ValueError, match="candidate fingerprint is malformed"):
        attempt("Rank($volume)", {"dates": ["2022-01-03"]})
    other_days = fingerprint(2, dates=("2023-01-03", "2023-01-04"))
    with pytest.raises(ValueError, match="cannot verify behavioural uniqueness against cand_0001"):
        attempt("Rank($volume)", other_days)
    for bad in (0.0, 1.5, -0.2):
        with pytest.raises(ValueError, match="near_duplicate_min must be in"):
            attempt("Rank($volume)", fingerprint(2), near_duplicate_min=bad)
    assert archive.frontier_summary()["total_candidates"] == 1

    assert attempt("Rank($volume)", fingerprint(2))["candidate_id"] == "cand_0002"


@pytest.mark.parametrize("workers", [2, 8])
def test_concurrent_near_duplicates_admit_exactly_one(tmp_path: Path, workers: int) -> None:
    archive = make_archive(tmp_path)
    barrier = threading.Barrier(workers)
    accepted: list[str] = []
    refused: list[str] = []

    def submit(index: int) -> None:
        expression = f"Rank(Pct($close,{index + 2}))"  # Distinct ASTs, one behaviour.
        barrier.wait(timeout=30)
        try:
            row = archive.add_candidate(
                generation=1,
                worker_id=f"worker-{index}",
                submission=submission(expression),
                w0_result=w0_result(expression, parents=[]),
                fingerprint=fingerprint(7),
                near_duplicate_min=0.95,
            )
            accepted.append(row["candidate_id"])
        except ValueError as exc:
            refused.append(str(exc))

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert accepted == ["cand_0001"]
    assert len(refused) == workers - 1
    assert all("near-duplicate" in message for message in refused)
    assert archive.frontier_summary()["total_candidates"] == 1


def test_concurrent_identical_asts_admit_exactly_one(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    barrier = threading.Barrier(6)
    outcomes: list[str] = []

    def submit(index: int) -> None:
        barrier.wait(timeout=30)
        try:
            archive.add_candidate(
                generation=1,
                worker_id=f"worker-{index}",
                submission=submission("Rank($close)"),
                w0_result=w0_result("Rank($close)", parents=[]),
                fingerprint=fingerprint(index),
                near_duplicate_min=None,
            )
            outcomes.append("accepted")
        except ValueError as exc:
            outcomes.append(str(exc))

    threads = [threading.Thread(target=submit, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert outcomes.count("accepted") == 1
    assert sum("exact AST already exists" in o for o in outcomes) == 5


# --- Attributed, append-only reviews ------------------------------------------------------


def test_critic_reviews_are_append_only_and_attributed(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    cid = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]

    first = review(archive, cid, "reject", session_id="critic-session-1", actor="critic-g1-aaaa")
    second = review(archive, cid, "approve", session_id="critic-session-2", actor="critic-g1-bbbb")
    assert first["critic_status"] == "rejected" and second["critic_status"] == "approved"
    assert second["review_id"] == first["review_id"] + 1

    history = archive.critic_reviews(cid)
    assert [(r["verdict"], r["reviewer_session_id"], r["reviewer_actor"]) for r in history] == [
        ("reject", "critic-session-1", "critic-g1-aaaa"),
        ("approve", "critic-session-2", "critic-g1-bbbb"),
    ]
    assert all(r["reviewer_role"] == "critic" and r["reviewed_at"] for r in history)

    # The candidate row carries the latest verdict. The copy agents read names the reviewing
    # actor and never the reviewer's session id.
    candidate = archive.get_candidate(cid)
    assert candidate["critic_status"] == "approved"
    assert candidate["critic_review"]["review_id"] == second["review_id"]
    assert candidate["critic_review"]["reviewer_actor"] == "critic-g1-bbbb"
    assert "reviewer_session_id" not in candidate["critic_review"]

    conn = sqlite3.connect(archive.db_path)
    try:
        for statement in (
            "UPDATE critic_reviews SET verdict='approve'",
            "DELETE FROM critic_reviews",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="critic_reviews is append-only"):
                conn.execute(statement)
    finally:
        conn.close()
    assert len(archive.critic_reviews(cid)) == 2

    for missing in ("reviewer_session_id", "reviewer_actor", "reviewer_role"):
        identity = {
            "reviewer_session_id": "critic-session-3",
            "reviewer_actor": "critic-g1-cccc",
            "reviewer_role": "critic",
        }
        identity[missing] = ""
        with pytest.raises(ValueError, match="needs the reviewer's session id, actor and role"):
            archive.record_critic_review(
                archive_module.CriticDecision(**_decision(cid)), **identity
            )
    with pytest.raises(ValueError, match="unknown candidate_id cand_0042"):
        review(archive, "cand_0042")
    assert len(archive.critic_reviews(cid)) == 2


def _decision(cid: str) -> dict:
    return {
        "candidate_id": cid,
        "verdict": "approve",
        "economic_plausibility": "acceptable",
        "parsimony_assessment": "acceptable",
        "critique_summary": "Fixture review for the plumbing tests.",
    }


def test_review_cannot_change_after_publication_and_no_self_review(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    cid = add_candidate(archive, "Rank($close)", seed=1, worker_id="factor-worker-g1-aaaa")[
        "candidate_id"
    ]
    # The submitting actor cannot review its own candidate, whatever role it claims.
    with pytest.raises(ValueError, match="cannot review a candidate it submitted"):
        review(archive, cid, actor="factor-worker-g1-aaaa")
    assert archive.critic_reviews(cid) == []
    assert archive.get_candidate(cid)["critic_status"] == "pending"

    review(archive, cid)
    publish(archive, [cid])
    for verdict in ("reject", "approve"):
        with pytest.raises(ValueError, match="already published; its review cannot change"):
            review(archive, cid, verdict, session_id="critic-session-9", actor="critic-g1-zzzz")
    assert len(archive.critic_reviews(cid)) == 1
    assert archive.get_candidate(cid)["critic_status"] == "approved"


# --- Two-phase publication ------------------------------------------------------------------


def test_publish_is_all_or_nothing(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    approved = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]
    pending = add_candidate(archive, "Rank($volume)", seed=2)["candidate_id"]
    rejected = add_candidate(archive, "Rank($open)", seed=3)["candidate_id"]
    review(archive, approved)
    review(archive, rejected, "reject")

    def nothing_published() -> None:
        assert sorted(os.listdir(archive.outbox_dir)) == []
        assert _rows(archive, "SELECT COUNT(*) FROM publications") == [(0,)]
        assert _rows(archive, "SELECT COUNT(*) FROM candidates WHERE published_at IS NOT NULL") == [
            (0,)
        ]
        assert archive.pending_publications() == []

    with pytest.raises(ValueError, match="cand_0002 is not critic-approved"):
        publish(archive, [approved, pending])
    nothing_published()
    with pytest.raises(ValueError, match="cand_0003 is not critic-approved"):
        publish(archive, [approved, rejected])
    nothing_published()
    with pytest.raises(ValueError, match="unknown candidate_id cand_0077"):
        publish(archive, [approved, "cand_0077"])
    nothing_published()
    for bad in ("../../etc/passwd", "cand_0001.json", "cand_1", "cand_0001/../cand_0002"):
        with pytest.raises(ValueError, match="not a candidate id"):
            publish(archive, [approved, bad])
        nothing_published()
    for missing in ("publisher_session_id", "publisher_actor"):
        with pytest.raises(ValueError, match="needs the publisher's session id and actor"):
            publish(archive, [approved], **{missing: ""})
    nothing_published()

    assert publish(archive, [approved, approved]) == [
        {"candidate_id": approved, "outbox_file": "cand_0001.json"}
    ]
    assert archive.pending_publications() == [approved]
    # Publishing the same id again is a no-op: no second manifest, no second record.
    assert publish(archive, [approved]) == []
    assert _rows(archive, "SELECT COUNT(*) FROM publications") == [(1,)]


def test_publish_caps_refuse_the_whole_batch(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    one, two, three, four = _approved(archive, 4)

    with pytest.raises(
        ValueError, match="publish cap reached: generation 1 .* nothing was published"
    ):
        publish(archive, [one, two, three], publish_generation=1, max_per_generation=2)
    assert os.listdir(archive.outbox_dir) == []
    assert archive.publication_counts(1) == {"published_in_generation": 0, "published_total": 0}

    assert len(publish(archive, [one, two], publish_generation=1, max_per_generation=2)) == 2
    with pytest.raises(ValueError, match="publish cap reached: generation 1"):
        publish(archive, [three], publish_generation=1, max_per_generation=2)
    # Ids that are already published do not count as new publications.
    assert publish(archive, [one, two], publish_generation=1, max_per_generation=2) == []

    with pytest.raises(ValueError, match="publish cap reached: the campaign has 2 published"):
        publish(archive, [three, four], publish_generation=2, max_per_generation=2, max_total=3)
    assert archive.publication_counts(2) == {"published_in_generation": 0, "published_total": 2}
    assert len(publish(archive, [three], publish_generation=2, max_total=3)) == 1
    with pytest.raises(ValueError, match="publish cap reached: the campaign has 3 published"):
        publish(archive, [four], publish_generation=3, max_total=3)
    assert sorted(os.listdir(archive.outbox_dir)) == [
        "cand_0001.json",
        "cand_0002.json",
        "cand_0003.json",
    ]
    assert archive.publication_counts(2) == {"published_in_generation": 1, "published_total": 3}


def test_published_file_is_the_committed_manifest(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    cid = add_candidate(archive, "Rank($close)", seed=1)["candidate_id"]
    accepted = review(archive, cid, session_id="critic-session-7", actor="critic-g1-abcd")
    publish(archive, [cid], publish_generation=1)

    raw = (archive.outbox_dir / f"{cid}.json").read_bytes()
    ((sha, committed, publisher, review_id),) = _rows(
        archive,
        "SELECT manifest_sha256, manifest_json, publisher_session_id, review_id "
        "FROM publications WHERE candidate_id=?",
        cid,
    )
    assert raw == committed.encode("utf-8") and sha256_hex(raw) == sha
    assert publisher == "orch-session-1" and review_id == accepted["review_id"]

    manifest = decode_manifest(raw)
    assert manifest.schema_id == OUTBOX_MANIFEST_SCHEMA
    assert (manifest.candidate_id, manifest.publish_generation) == (cid, 1)
    assert (manifest.protocol_id, manifest.protocol_version) == (PROTOCOL_ID, PROTOCOL_VERSION)
    assert manifest.research_snapshot_id == SNAPSHOT_ID
    assert manifest.ast_hash == archive.get_candidate(cid)["ast_hash"]
    assert manifest.critic_review.reviewer_session_id == "critic-session-7"
    assert manifest.critic_review.reviewer_actor == "critic-g1-abcd"
    assert manifest.critic_review.review_id == accepted["review_id"]
    # No temp file is left beside the manifest, and the record cannot be edited afterwards.
    assert os.listdir(archive.outbox_dir) == [f"{cid}.json"]
    conn = sqlite3.connect(archive.db_path)
    try:
        for statement in ("UPDATE publications SET ast_hash='x'", "DELETE FROM publications"):
            with pytest.raises(sqlite3.IntegrityError, match="publications is append-only"):
                conn.execute(statement)
    finally:
        conn.close()


def test_crash_between_commit_and_rename_is_reconciled_on_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = make_archive(tmp_path)
    one, two = _approved(archive, 2)
    real_write = archive_module.atomic_write_bytes
    calls: list[str] = []

    def dies_on_second_file(path: Path, data: bytes, **kwargs: object) -> None:
        calls.append(path.name)
        if len(calls) == 2:
            raise OSError("simulated crash between the SQLite commit and the outbox rename")
        real_write(path, data, **kwargs)

    monkeypatch.setattr(archive_module, "atomic_write_bytes", dies_on_second_file)
    with pytest.raises(OSError, match="simulated crash"):
        publish(archive, [one, two])
    monkeypatch.setattr(archive_module, "atomic_write_bytes", real_write)

    # The commit holds: both candidates are published and pending, one file is missing.
    assert archive.pending_publications() == [one, two]
    assert os.listdir(archive.outbox_dir) == [f"{one}.json"]

    captured = CapturedLog()
    restarted = make_archive(tmp_path, log=captured.log)
    assert sorted(os.listdir(restarted.outbox_dir)) == [f"{one}.json", f"{two}.json"]
    ((committed,),) = _rows(
        restarted, "SELECT manifest_json FROM publications WHERE candidate_id=?", two
    )
    assert (restarted.outbox_dir / f"{two}.json").read_bytes() == committed.encode("utf-8")
    (restored,) = captured.events("outbox_manifest_restored")
    assert restored["candidate_id"] == two and restored["payload"]["previous"] == "missing"
    assert restarted.reconcile_outbox() == []  # Nothing left to repair.


def test_tampered_or_replaced_outbox_file_is_restored(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    (cid,) = _approved(archive, 1)
    publish(archive, [cid])
    path = archive.outbox_dir / f"{cid}.json"
    committed = path.read_bytes()

    path.write_text('{"candidate_id": "cand_0001", "canonical_expression": "Rank($volume)"}')
    assert archive.reconcile_outbox() == [{"candidate_id": cid, "previous": "differed"}]
    assert path.read_bytes() == committed

    # A link planted in place of the manifest is replaced. Its target is never written.
    outside = tmp_path / "outside.json"
    outside.write_text("owner file")
    path.unlink()
    path.symlink_to(outside)
    assert archive.reconcile_outbox() == [{"candidate_id": cid, "previous": "differed"}]
    assert not path.is_symlink() and path.read_bytes() == committed
    assert outside.read_text() == "owner file"

    path.unlink()
    assert archive.reconcile_outbox() == [{"candidate_id": cid, "previous": "missing"}]
    assert path.read_bytes() == committed

    # Once the evaluator has answered, the manifest it consumed is not put back.
    path.unlink()
    write_feedback(
        archive, f"{cid}.json", released_report(cid, archive.get_candidate(cid)["ast_hash"])
    )
    assert archive.reconcile_outbox() == []
    assert not path.exists()
    archive.sync_released_feedback()
    assert archive.get_candidate(cid)["eval_tier"] == "w1_pass"
    assert archive.reconcile_outbox() == [] and not path.exists()


# --- Verified feedback sync ---------------------------------------------------------------


def test_feedback_sync_verifies_bindings_before_updating(tmp_path: Path) -> None:
    captured = CapturedLog()
    archive = make_archive(tmp_path, max_feedback_bytes=4096, log=captured.log)
    cid, unpublished = _approved(archive, 2)
    publish(archive, [cid])
    ast_hash = archive.get_candidate(cid)["ast_hash"]
    name = f"{cid}.json"
    target = archive.feedback_dir / name

    def still_pending(reason: str) -> None:
        assert archive.sync_released_feedback() == []
        assert archive.get_candidate(cid)["eval_tier"] == "pending"
        assert captured.events("feedback_ignored")[-1]["payload"]["reason"] == reason

    good = released_report(cid, ast_hash, diagnostic_flags=["HIGH_TURNOVER"])
    for field, value in (
        ("ast_hash", "0" * 64),
        ("protocol_id", "another_protocol_v1"),
        ("protocol_version", "2"),
    ):
        write_feedback(archive, name, {**good, field: value})
        still_pending("binding_mismatch")
    write_feedback(archive, name, {**good, "candidate_id": "cand_0002"})
    still_pending("candidate_id_mismatch")
    for bad in (
        {**good, "w3_net_sharpe": 1.7},  # A number outside the released contract.
        {**good, "reason_codes": ["the holdout looked strong"]},  # Free text is not an enum.
        {**good, "diagnostic_flags": ["NOT_A_FLAG"]},
        {**good, "tier": "w3_pass"},
        {**good, "visibility": "owner_private"},
        {**good, "schema": "qfh_evo.released_report.v0"},
        {k: v for k, v in good.items() if k != "full_snapshot_id"},
        [good],
    ):
        write_feedback(archive, name, bad)
        still_pending("schema_invalid")
    for raw in (
        b"not json",
        b'{"candidate_id": NaN}',
        json.dumps(good).encode()[:-1] + b', "tier": "rejected"}',  # Duplicate key.
        b"\xff\xfe",
    ):
        write_feedback(archive, name, raw)
        still_pending("schema_invalid")
    write_feedback(archive, name, json.dumps(good).encode() + b" " * 5000)
    still_pending("too_large")

    # A link or a directory in place of the report is never followed or read.
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(json.dumps(good))
    target.unlink()
    target.symlink_to(elsewhere)
    still_pending("not_a_regular_file")
    target.unlink()
    target.mkdir()
    still_pending("not_a_regular_file")
    target.rmdir()

    # Files that are not named after a candidate, and reports for unknown or unpublished
    # candidates, change nothing.
    for stray in ("cand_0001.json.bak", "notes.json", "cand_1.json", "cand_0001.JSON"):
        write_feedback(archive, stray, good)
    write_feedback(archive, "cand_0099.json", released_report("cand_0099", ast_hash))
    write_feedback(
        archive,
        f"{unpublished}.json",
        released_report(unpublished, archive.get_candidate(unpublished)["ast_hash"]),
    )
    write_feedback(archive, ".cand_0001.json.deadbeef.tmp", good)  # In-flight temp file.
    assert archive.sync_released_feedback() == []
    assert archive.get_candidate(cid)["eval_tier"] == "pending"
    assert archive.get_candidate(unpublished)["eval_tier"] == "not_published"
    reasons = {e["payload"]["reason"] for e in captured.events("feedback_ignored")}
    assert {"filename_invalid", "unknown_candidate"} <= reasons

    # The matching report updates the candidate, once.
    write_feedback(archive, name, good)
    assert archive.sync_released_feedback() == [good]
    settled = archive.get_candidate(cid)
    assert (settled["eval_tier"], settled["eval_flags"]) == ("w1_pass", ["HIGH_TURNOVER"])
    write_feedback(archive, name, {**good, "tier": "rejected", "reason_codes": ["DEGENERATE"]})
    assert archive.sync_released_feedback() == []
    assert archive.get_candidate(cid)["eval_tier"] == "w1_pass"  # The first verdict stands.


def test_feedback_ignored_is_logged_once_per_file_content(tmp_path: Path) -> None:
    captured = CapturedLog()
    archive = make_archive(tmp_path, log=captured.log)
    (cid,) = _approved(archive, 1)
    publish(archive, [cid])
    bad = released_report(cid, "0" * 64)
    write_feedback(archive, f"{cid}.json", bad)
    for _ in range(5):  # The runner polls: the same bad file must not flood the log.
        archive.sync_released_feedback()
    (line,) = captured.events("feedback_ignored")
    assert line["candidate_id"] == cid and line["level"] == "WARNING"
    assert line["payload"] == {"feedback_file": f"{cid}.json", "reason": "binding_mismatch"}

    write_feedback(archive, f"{cid}.json", {**bad, "ast_hash": "1" * 64})  # New content.
    archive.sync_released_feedback()
    assert len(captured.events("feedback_ignored")) == 2


def test_invalid_manifest_verdict_closes_a_candidate(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    one, two = _approved(archive, 2)
    publish(archive, [one, two])

    # The evaluator refused the manifest itself. Its verdict names the evaluator's own
    # protocol and carries no AST hash, so it is accepted without the protocol match.
    refusal = released_report(
        one,
        None,
        tier="invalid_manifest",
        protocol_id="the_evaluators_protocol_v9",
        protocol_version="9",
        reason_codes=["DECLARATION_MISMATCH"],
    )
    write_feedback(archive, f"{one}.json", refusal)
    # A refusal that names a different AST is not about this publication.
    write_feedback(
        archive,
        f"{two}.json",
        released_report(two, "0" * 64, tier="invalid_manifest", reason_codes=["SCHEMA_INVALID"]),
    )
    assert archive.sync_released_feedback() == [refusal]
    closed = archive.get_candidate(one)
    assert closed["eval_tier"] == "invalid_manifest"
    assert closed["eval_reason_codes"] == ["DECLARATION_MISMATCH"]
    assert archive.get_candidate(two)["eval_tier"] == "pending"
    counts = archive.frontier_summary()["tier_counts"]
    assert (counts["invalid_manifest"], counts["pending"]) == (1, 1)
    assert archive.pending_publications() == [two]
    # A closed candidate's manifest is not put back in the outbox.
    (archive.outbox_dir / f"{one}.json").unlink()
    assert archive.reconcile_outbox() == []


# --- Generation attempts and the session registry ----------------------------------------


def test_generation_attempts_never_reuse_a_session_id(tmp_path: Path) -> None:
    captured = CapturedLog()
    archive = make_archive(tmp_path, log=captured.log)

    first = archive.begin_generation_attempt(1, "camp-gen1")
    assert (first["attempt"], first["session_id"], first["interrupted_attempts"]) == (
        1,
        "camp-gen1",
        [],
    )
    assert archive.finish_generation_attempt(1, 1, "incomplete", {"reason": "no_publish"}) == (
        "incomplete"
    )
    assert archive.generation_status(1) == "incomplete"

    second = archive.begin_generation_attempt(1, "camp-gen1")
    assert (second["attempt"], second["session_id"]) == (2, "camp-gen1-a2")
    assert archive.generation_status(1) == "running"
    assert archive.finish_generation_attempt(1, 2, "failed", {"error_type": "RuntimeError"}) == (
        "failed"
    )

    # A process that died mid-generation leaves an open attempt. The next start closes it.
    third = archive.begin_generation_attempt(1, "camp-gen1")
    assert third["session_id"] == "camp-gen1-a3"
    restarted = make_archive(tmp_path, log=captured.log)
    fourth = restarted.begin_generation_attempt(1, "camp-gen1")
    assert (fourth["attempt"], fourth["session_id"]) == (4, "camp-gen1-a4")
    assert [(r["attempt"], r["session_id"]) for r in fourth["interrupted_attempts"]] == [
        (3, "camp-gen1-a3")
    ]
    (interrupted,) = captured.events("generation_attempt_interrupted")
    assert interrupted["run_id"] == "camp-gen1-a3" and interrupted["outcome"] == "failed"

    assert restarted.finish_generation_attempt(1, 4, "completed") == "completed"
    with pytest.raises(ValueError, match="generation 1 is already completed"):
        restarted.begin_generation_attempt(1, "camp-gen1")

    journal = restarted.generation_attempts(1)
    assert [(r["attempt"], r["event"], r["status"]) for r in journal] == [
        (1, "started", "running"),
        (1, "finished", "incomplete"),
        (2, "started", "running"),
        (2, "finished", "failed"),
        (3, "started", "running"),
        (3, "finished", "failed"),
        (4, "started", "running"),
        (4, "finished", "completed"),
    ]
    assert journal[2]["detail"] == {"reopened_from": "incomplete"}
    assert journal[5]["detail"] == {"reason": "interrupted_before_finish"}
    sessions = [r["session_id"] for r in journal if r["event"] == "started"]
    assert len(set(sessions)) == 4

    with pytest.raises(ValueError, match="attempt 9 was never started"):
        restarted.finish_generation_attempt(1, 9, "failed")
    with pytest.raises(ValueError, match="a finished attempt cannot be running"):
        restarted.finish_generation_attempt(1, 4, "running")  # type: ignore[arg-type]
    with pytest.raises(sqlite3.IntegrityError):
        restarted.finish_generation_attempt(1, 4, "failed")  # One finish per attempt.
    assert restarted.generation_status(1) == "completed"
    conn = sqlite3.connect(restarted.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="generation_attempts is append-only"):
            conn.execute("DELETE FROM generation_attempts")
    finally:
        conn.close()


def test_session_registry_enforces_subagent_caps(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)

    def spawn(session_id: str, generation: int = 1, **caps: int) -> dict:
        return archive.register_session(
            session_id=session_id,
            role="factor_worker",
            actor=f"actor-{session_id}",
            generation=generation,
            origin="subagent",
            parent_session_id="root",
            **caps,
        )

    root = archive.register_session(
        session_id="root",
        role="orchestrator",
        actor="orchestrator",
        generation=1,
        origin="root_registered",
    )
    assert root["already_registered"] is False
    again = archive.register_session(
        session_id="root",
        role="orchestrator",
        actor="orchestrator",
        generation=2,
        origin="root_registered",
    )
    assert again["already_registered"] is True  # A restarted runner registers its root again.

    caps = {"max_subagents_per_generation": 2, "max_subagents_total": 3}
    spawn("w1", **caps)
    spawn("w2", **caps)
    with pytest.raises(ValueError, match="subagent cap reached: generation 1 already has 2 of 2"):
        spawn("w3", **caps)
    spawn("w3", generation=2, **caps)
    with pytest.raises(ValueError, match="subagent cap reached: the campaign already has 3 of 3"):
        spawn("w4", generation=2, **caps)
    assert archive.session_counts(1) == {
        "subagents_in_generation": 2,
        "subagents_total": 3,
        "root_claims_total": 0,
    }

    # An id is registered once. A subagent id can never come back as a root session.
    with pytest.raises(ValueError, match="session id w1 is already registered"):
        spawn("w1", generation=5)
    with pytest.raises(ValueError, match="session id w1 is already registered"):
        archive.register_session(
            session_id="w1",
            role="orchestrator",
            actor="orchestrator",
            generation=1,
            origin="root_registered",
        )
    with pytest.raises(ValueError, match="session id root is already registered"):
        spawn("root", generation=5)
    for bad in ("", "x" * 201):
        with pytest.raises(ValueError, match="session id must be 1 to 200 characters"):
            spawn(bad)
    conn = sqlite3.connect(archive.db_path)
    try:
        for statement in ("UPDATE sessions SET role='orchestrator'", "DELETE FROM sessions"):
            with pytest.raises(sqlite3.IntegrityError, match="sessions is append-only"):
                conn.execute(statement)
    finally:
        conn.close()


def test_parallel_spawns_cannot_share_the_last_subagent_slot(tmp_path: Path) -> None:
    archive = make_archive(tmp_path)
    barrier = threading.Barrier(10)
    outcomes: list[str] = []

    def spawn(index: int) -> None:
        barrier.wait(timeout=30)
        try:
            archive.register_session(
                session_id=f"child-{index}",
                role="factor_worker",
                actor=f"actor-{index}",
                generation=1,
                origin="subagent",
                max_subagents_per_generation=3,
                max_subagents_total=24,
            )
            outcomes.append("registered")
        except ValueError as exc:
            outcomes.append(str(exc))

    threads = [threading.Thread(target=spawn, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert outcomes.count("registered") == 3
    assert sum("subagent cap reached" in o for o in outcomes) == 7
    assert archive.session_counts(1)["subagents_in_generation"] == 3
