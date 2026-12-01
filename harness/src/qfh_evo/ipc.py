"""Wire contract for the research -> evaluator file IPC: outbox manifests and released feedback.

Both zones import this module. It holds no research state and no evaluator state, and it
imports only pydantic, the standard library and the shared qfr_core enums, so neither zone
pulls in the other's code through it.

A manifest is validated here before the archive persists it and again by the evaluator before
anything is evaluated. A released report is validated here before the evaluator records it and
again by the archive before a candidate is updated. Both models are strict: an unknown key is
an error, so nothing outside the enumerated fields crosses the boundary in either direction.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import uuid
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictInt,
    ValidationError,
)
from qfr_core.contracts import DiagnosticFlag, ReasonCode

OUTBOX_MANIFEST_SCHEMA = "qfh_evo.outbox_manifest.v2"
RELEASED_REPORT_SCHEMA = "qfh_evo.released_report.v1"
RELEASED_VISIBILITY = "research_released_enums_only"
EVALUATOR_STATUS_SCHEMA = "qfh_evo.evaluator_status.v1"
# Lives in the feedback directory. The name starts with a dot, so feedback readers skip it.
EVALUATOR_STATUS_FILE = ".evaluator.status.json"

CANDIDATE_ID_PATTERN = r"^cand_[0-9]{4,}$"
_CANDIDATE_ID_RE = re.compile(r"cand_[0-9]{4,}")
_CANDIDATE_FILE_RE = re.compile(r"(cand_[0-9]{4,})\.json")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{1,63}")

EvalTier = Literal["w2_pass", "w1_pass", "rejected", "invalid_manifest"]
INVALID_MANIFEST_TIER = "invalid_manifest"
TERMINAL_TIERS: tuple[str, ...] = ("w2_pass", "w1_pass", "rejected", "invalid_manifest")


def is_candidate_id(value: object) -> bool:
    """True for exactly `cand_` followed by four or more digits (no path parts, no suffix)."""
    return isinstance(value, str) and _CANDIDATE_ID_RE.fullmatch(value) is not None


def candidate_id_from_filename(name: str) -> str | None:
    """The candidate id a manifest or feedback file name stands for, or None."""
    match = _CANDIDATE_FILE_RE.fullmatch(name)
    return match.group(1) if match else None


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _candidate_id(value: str) -> str:
    if not is_candidate_id(value):
        raise ValueError("candidate id must be cand_ followed by at least four digits")
    return value


def _sha256(value: str) -> str:
    if _SHA256_RE.fullmatch(value) is None:
        raise ValueError("expected a lowercase SHA-256 hex digest")
    return value


def _token(value: str) -> str:
    if _TOKEN_RE.fullmatch(value) is None:
        raise ValueError("expected a lowercase identifier")
    return value


def _aware_timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("expected an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError("timestamp must carry a UTC offset")
    return value


def _sign(value: int) -> int:
    if value not in (1, -1):
        raise ValueError("expected_sign must be 1 or -1")
    return value


def _finite_json(value: Any) -> Any:
    def walk(node: Any) -> None:
        if isinstance(node, float) and not math.isfinite(node):
            raise ValueError("non-finite numbers are not valid JSON")
        if isinstance(node, dict):
            for item in node.values():
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(value)
    return value


CandidateId = Annotated[str, AfterValidator(_candidate_id)]
Sha256Hex = Annotated[str, AfterValidator(_sha256)]
Token = Annotated[str, AfterValidator(_token)]
IsoTimestamp = Annotated[str, Field(max_length=64), AfterValidator(_aware_timestamp)]
Sign = Annotated[StrictInt, AfterValidator(_sign)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class ManifestRationale(_Strict):
    hypothesis: str = Field(min_length=1, max_length=2000)
    mechanism: str = Field(min_length=1, max_length=2000)
    falsification: str = Field(min_length=1, max_length=1000)
    change_summary: str | None = Field(default=None, max_length=1000)


class ManifestCriticReview(_Strict):
    """The approving review a publication rests on, with the reviewer's identity."""

    review_id: StrictInt = Field(ge=1)
    candidate_id: CandidateId
    verdict: Literal["approve"]
    economic_plausibility: Literal["strong", "acceptable", "weak"]
    parsimony_assessment: Literal["parsimonious", "acceptable", "bloated_overfit"]
    critique_summary: str = Field(min_length=10, max_length=1500)
    reviewed_at: IsoTimestamp
    reviewer_session_id: str = Field(min_length=1, max_length=200)
    reviewer_actor: str = Field(min_length=1, max_length=200)
    reviewer_role: Literal["critic"]


class OutboxManifest(_Strict):
    """One published candidate, as the archive commits it and the evaluator reads it."""

    schema_id: Literal["qfh_evo.outbox_manifest.v2"] = Field(alias="schema")
    candidate_id: CandidateId
    published_at: IsoTimestamp
    generation: StrictInt = Field(ge=1)
    publish_generation: StrictInt = Field(ge=1)
    protocol_id: str = Field(min_length=1, max_length=200)
    protocol_version: str = Field(min_length=1, max_length=64)
    research_snapshot_id: Sha256Hex
    canonical_expression: str = Field(min_length=1, max_length=4000)
    ast_hash: Sha256Hex
    expected_sign: Sign
    horizon_days: StrictInt = Field(ge=1, le=260)
    economic_family: Token
    variation_op: Token
    parent_ids: list[CandidateId] = Field(max_length=2)
    rationale: ManifestRationale
    w0_self_assessment: Annotated[dict[str, JsonValue], AfterValidator(_finite_json)]
    critic_review: ManifestCriticReview


def _reason_code(value: str) -> str:
    if value not in {code.value for code in ReasonCode}:
        raise ValueError("reason code is not a released enum value")
    return value


def _diagnostic_flag(value: str) -> str:
    if value not in {flag.value for flag in DiagnosticFlag}:
        raise ValueError("diagnostic flag is not a released enum value")
    return value


class ReleasedReport(_Strict):
    """The only payload the evaluator releases to research: decisions and enum codes."""

    schema_id: Literal["qfh_evo.released_report.v1"] = Field(alias="schema")
    visibility: Literal["research_released_enums_only"]
    candidate_id: CandidateId
    ast_hash: Sha256Hex | None
    protocol_id: str = Field(min_length=1, max_length=200)
    protocol_version: str = Field(min_length=1, max_length=64)
    evaluator_code_version: str = Field(min_length=1, max_length=200)
    full_snapshot_id: Sha256Hex
    evaluated_at: IsoTimestamp
    tier: EvalTier
    reason_codes: list[Annotated[str, AfterValidator(_reason_code)]] = Field(max_length=32)
    diagnostic_flags: list[Annotated[str, AfterValidator(_diagnostic_flag)]] = Field(max_length=32)


class EvaluatorStatus(_Strict):
    """Daemon liveness the evaluator publishes for its launcher. No measurement content."""

    schema_id: Literal["qfh_evo.evaluator_status.v1"] = Field(alias="schema")
    state: Literal["ready", "stopped"]
    pid: StrictInt = Field(ge=1)
    updated_at: IsoTimestamp
    evaluator_code_version: str = Field(min_length=1, max_length=200)


class ManifestRejection(StrEnum):
    """Why the evaluator refused an outbox entry. Stored in the owner-private trial ledger."""

    NOT_A_REGULAR_FILE = "NOT_A_REGULAR_FILE"
    FILENAME_INVALID = "FILENAME_INVALID"
    TOO_LARGE = "TOO_LARGE"
    UNREADABLE = "UNREADABLE"
    NOT_JSON = "NOT_JSON"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    CANDIDATE_ID_MISMATCH = "CANDIDATE_ID_MISMATCH"
    PROTOCOL_MISMATCH = "PROTOCOL_MISMATCH"
    HORIZON_NOT_IN_PROTOCOL = "HORIZON_NOT_IN_PROTOCOL"
    EXPRESSION_INVALID = "EXPRESSION_INVALID"
    EXPRESSION_NOT_CANONICAL = "EXPRESSION_NOT_CANONICAL"
    AST_HASH_MISMATCH = "AST_HASH_MISMATCH"
    SNAPSHOT_LINEAGE_MISMATCH = "SNAPSHOT_LINEAGE_MISMATCH"
    CRITIC_REVIEW_MISMATCH = "CRITIC_REVIEW_MISMATCH"
    # A later entry for a candidate id that already received an `invalid_manifest` verdict.
    CANDIDATE_ALREADY_TERMINAL = "CANDIDATE_ALREADY_TERMINAL"
    # Validation itself kept failing on this entry with an unexpected error.
    VALIDATION_ERROR = "VALIDATION_ERROR"


# The released enum each rejection maps to. Research never sees the precise rejection.
_STRUCTURAL = frozenset(
    {
        ManifestRejection.NOT_A_REGULAR_FILE,
        ManifestRejection.FILENAME_INVALID,
        ManifestRejection.TOO_LARGE,
        ManifestRejection.UNREADABLE,
        ManifestRejection.NOT_JSON,
        ManifestRejection.SCHEMA_INVALID,
    }
)


class ManifestError(ValueError):
    """An outbox entry the evaluator must quarantine instead of evaluating."""

    def __init__(
        self,
        rejection: ManifestRejection,
        detail: str,
        *,
        reason_code: ReasonCode | None = None,
    ) -> None:
        super().__init__(f"{rejection.value}: {detail}")
        self.rejection = rejection
        self.detail = detail
        if reason_code is not None:
            self.reason_code = reason_code
        elif rejection in _STRUCTURAL:
            self.reason_code = ReasonCode.SCHEMA_INVALID
        elif rejection is ManifestRejection.VALIDATION_ERROR:
            self.reason_code = ReasonCode.INTERNAL_ERROR
        else:
            self.reason_code = ReasonCode.DECLARATION_MISMATCH


def _reject_constant(token: str) -> Any:
    raise ValueError(f"{token} is not valid JSON")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def parse_json_strict(raw: bytes) -> Any:
    """Parse UTF-8 JSON, refusing NaN/Infinity tokens and duplicate object keys."""
    text = raw.decode("utf-8", errors="strict")
    return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique_keys)


def encode_manifest(manifest: OutboxManifest) -> bytes:
    """The exact bytes of an outbox file. The archive stores them and their SHA-256."""
    doc = manifest.model_dump(mode="json", by_alias=True)
    return (json.dumps(doc, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def decode_manifest(raw: bytes) -> OutboxManifest:
    """Strict manifest parse. Raises ManifestError with the rejection category."""
    try:
        doc = parse_json_strict(raw)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ManifestError(ManifestRejection.NOT_JSON, type(exc).__name__) from exc
    if not isinstance(doc, dict):
        raise ManifestError(ManifestRejection.SCHEMA_INVALID, "manifest is not a JSON object")
    try:
        return OutboxManifest.model_validate(doc)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in err["loc"]) for err in exc.errors()})
        raise ManifestError(
            ManifestRejection.SCHEMA_INVALID, "invalid fields: " + ", ".join(fields[:12])
        ) from exc


def decode_released_report(raw: bytes) -> tuple[ReleasedReport, dict[str, Any]]:
    """Strict released-report parse. Returns the model and the document exactly as released."""
    try:
        doc = parse_json_strict(raw)
    except RecursionError as exc:
        raise ValueError("released report nesting exceeds JSON decoder limit") from exc
    if not isinstance(doc, dict):
        raise ValueError("released report is not a JSON object")
    return ReleasedReport.model_validate(doc), doc


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o640) -> None:
    """Write through a hidden temp file in the same directory, fsync, then rename into place.

    A reader sees the old file or the complete new file, never a partial one. Readers of an
    IPC directory skip names that start with a dot, which is where in-flight files live.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass  # The temp file was never created or is already renamed. The error is raised.
        raise
    try:
        dir_fd = os.open(path.parent, os.O_RDONLY)
    except OSError:
        return  # Not every platform opens a directory. The rename itself is still atomic.
    try:
        os.fsync(dir_fd)
    except OSError:
        pass  # Some file systems refuse to sync a directory handle.
    finally:
        os.close(dir_fd)


def read_regular_file(directory: Path, name: str, max_bytes: int) -> bytes:
    """Read one plain file directly inside `directory`, never following a link.

    Raises ManifestError for a name with path parts, a non-regular entry, an oversized file or
    an unreadable one, and FileNotFoundError when the entry no longer exists.
    """
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise ManifestError(ManifestRejection.FILENAME_INVALID, "name has path parts")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(directory / name, flags)
    except FileNotFoundError:
        raise  # The entry vanished between the listing and the read: not a rejection.
    except OSError as exc:
        raise ManifestError(ManifestRejection.NOT_A_REGULAR_FILE, type(exc).__name__) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ManifestError(ManifestRejection.NOT_A_REGULAR_FILE, "not a regular file")
        if info.st_size > max_bytes:
            raise ManifestError(ManifestRejection.TOO_LARGE, f"{info.st_size} bytes")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise ManifestError(ManifestRejection.TOO_LARGE, "grew past the size limit")
        return data
    except OSError as exc:
        raise ManifestError(ManifestRejection.UNREADABLE, type(exc).__name__) from exc
    finally:
        os.close(fd)
