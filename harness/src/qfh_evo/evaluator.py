"""Independent evaluator for official factor trials.

Routine polls apply W1 development gates and then sealed W2 confirmation.
Diagnostic feedback comes only from W1. An explicit, owner-private record
opens the holdout for one previously confirmed version. Trial counts come from
read-only W0 ledgers, official evaluations and pending outbox publications.

Boundary plumbing. Every outbox entry is checked against the strict manifest contract before
anything is evaluated. An entry that fails is recorded in the owner-private ledger, answered
with an enum-only `invalid_manifest` report and moved to an owner-private quarantine folder.
One evaluator at a time holds the lock file of an owner-private directory. The official
ledger is bound to one snapshot pair, protocol, epoch and qfr_core source digest, and an
evaluator with a different binding refuses to continue it.
"""

from __future__ import annotations

import ast
import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import sqlite3
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import polars as pl
from qfr_core import backtest as backtest_module
from qfr_core import eligibility as eligibility_module
from qfr_core.backtest import BacktestSettings, run_backtest
from qfr_core.config import EpochConfig, WindowConfig, canonical_json
from qfr_core.contracts import DiagnosticFlag, ReasonCode
from qfr_core.data.panel import DATE, INSTRUMENT
from qfr_core.data.snapshot import read_snapshot
from qfr_core.dsl import DslError, DslLimits, compile_expression
from qfr_core.eligibility import Eligibility
from qfr_core.metrics import factor as factor_module
from qfr_core.metrics import matrix as matrix_module
from qfr_core.metrics import stats as stats_module
from qfr_core.metrics.factor import FactorMetrics, MetricSettings, evaluate_factor
from qfr_core.metrics.matrix import Market
from qfr_core.metrics.stats import (
    confirmation_cohort,
    nonoverlapping_net_returns,
    selection_statistics,
)
from qfr_core.operators import evaluate
from qfr_core.operators import kernels as operator_kernels
from qfr_core.operators import panel as operator_panel

from qfh_evo import ipc as ipc_module
from qfh_evo.eventlog import get_event_log
from qfh_evo.ipc import (
    EVALUATOR_STATUS_FILE,
    EVALUATOR_STATUS_SCHEMA,
    INVALID_MANIFEST_TIER,
    RELEASED_REPORT_SCHEMA,
    RELEASED_VISIBILITY,
    EvaluatorStatus,
    ManifestError,
    ManifestRejection,
    OutboxManifest,
    ReleasedReport,
    atomic_write_bytes,
    candidate_id_from_filename,
    decode_manifest,
    is_candidate_id,
    parse_json_strict,
    read_regular_file,
    sha256_hex,
)
from qfh_evo.protocol_card import load_screening_config, validate_factor_fields
from qfh_evo.systems import EvaluatorSettings, load_systems_config

# A binding field outside this set identifies the data, protocol or epoch a ledger belongs to.
# It can never be re-bound: a different value means a different campaign ledger.
_REBINDABLE_BINDING_FIELDS = frozenset({"qfr_core_source_sha256"})


class EvaluatorRefusal(RuntimeError):
    """The evaluator declines to run. Nothing in the outbox or the ledger was changed."""

    exit_code = 2


class EvaluatorLockError(EvaluatorRefusal):
    """Another evaluator process holds this owner-private directory."""

    exit_code = 3


class LedgerBindingError(EvaluatorRefusal):
    """The official trial ledger belongs to different data, protocol, epoch or metric code."""


class EvaluatorConfigError(EvaluatorRefusal):
    """The evaluator has no way to verify the research/full snapshot pairing."""


def _eval_flags_for_window(
    m: FactorMetrics,
    bt_drawdown: float,
    gates: dict[str, Any],
    sign: int,
    flags_cfg: dict[str, Any],
) -> list[str]:
    flags: list[str] = []
    if m.rankic_mean is None:
        flags.append(DiagnosticFlag.WEAK_SIGNAL.value)
    else:
        signed_ic = sign * m.rankic_mean
        if signed_ic < 0:
            flags.append(DiagnosticFlag.SIGN_MISMATCH.value)
        elif signed_ic < float(gates["rankic_min"]):
            flags.append(DiagnosticFlag.WEAK_SIGNAL.value)

    max_turn = max(m.top_turnover or 0.0, m.bottom_turnover or 0.0)
    if max_turn > float(gates["turnover_max"]):
        flags.append(DiagnosticFlag.HIGH_TURNOVER.value)
    if (
        m.ls_gross_on_net_dates is not None
        and m.ls_net_mean is not None
        and m.ls_gross_on_net_dates > 0
        and m.ls_net_mean <= 0
    ):
        flags.append(DiagnosticFlag.COST_DOMINATED.value)
    if (
        m.min_quantile_size >= flags_cfg["min_quantile_size"]
        and m.monotonicity is not None
        and m.monotonicity < flags_cfg["monotonicity_min"]
    ):
        flags.append(DiagnosticFlag.LOW_MONOTONICITY.value)
    if m.library_correlation.max_abs is not None and m.library_correlation.max_abs > float(
        gates["library_correlation_max"]
    ):
        flags.append(DiagnosticFlag.CROWDED_WITH_LIBRARY.value)
    yearly_vals = [sign * v for v in m.yearly_rankic.values() if v is not None]
    if len(yearly_vals) >= flags_cfg["min_years"] and any(v <= 0 for v in yearly_vals):
        flags.append(DiagnosticFlag.UNSTABLE_YEARLY.value)
    if bt_drawdown > flags_cfg["drawdown_max"]:
        flags.append(DiagnosticFlag.HIGH_DRAWDOWN.value)
    return flags


def _w1_factor_gate(metrics: FactorMetrics, gates: dict[str, Any], coverage_min: float) -> bool:
    return (
        metrics.coverage is not None
        and metrics.coverage >= coverage_min
        and metrics.top_net_excess_ir is not None
        and metrics.top_net_excess_ir >= gates.get("horizon_top_net_excess_ir_min", 0.0)
        and all(
            value is not None and metrics.sign * value >= gates[key]
            for value, key in (
                (metrics.rankic_mean, "rankic_min"),
                (metrics.rankic_ir, "ir_min"),
                (metrics.rankic_t_nw, "nw_t_min"),
            )
        )
        and all(
            value is not None and value <= gates["turnover_max"]
            for value in (metrics.top_turnover, metrics.bottom_turnover)
        )
        and (
            metrics.library_correlation.vacuous
            or (
                metrics.library_correlation.max_abs is not None
                and metrics.library_correlation.max_abs <= gates["library_correlation_max"]
            )
        )
    )


def _w2_factor_gate(metrics: FactorMetrics, gates: dict[str, Any]) -> bool:
    return (
        metrics.rankic_mean is not None
        and metrics.sign * metrics.rankic_mean >= gates["rankic_min"]
        and metrics.rankic_ir is not None
        and metrics.sign * metrics.rankic_ir >= gates["ir_min"]
        and metrics.ls_net_sharpe is not None
        and metrics.ls_net_sharpe >= gates["ls_net_sharpe_min"]
        and metrics.top_net_excess_ir is not None
        and metrics.top_net_excess_ir >= gates.get("horizon_top_net_excess_ir_min", 0.0)
    )


def _acceptance_gate(
    stats: dict, gates: dict, correlation: float | None, empty_library: bool
) -> bool:
    return (
        stats["trial_history_complete"]
        and stats["complete_share"] >= gates["complete_data_min"]
        and stats["dsr"] is not None
        and stats["dsr"] >= gates["dsr_min"]
        and stats["net_t_nw"] is not None
        and stats["net_t_nw"] >= gates["hlz_t_min"]
        and (
            stats["pbo_status"] == "single_strategy"
            or (stats["pbo"] is not None and stats["pbo"] <= gates["pbo_max"])
        )
        and (
            empty_library
            or (correlation is not None and correlation <= gates["library_correlation_max"])
        )
    )


def compute_qfr_core_source_digest() -> str:
    """SHA-256 over every Python source file of the qfr_core package that is imported here.

    qfr_core is installed editable, so its package version stays the same when a metric,
    operator, backtest or snapshot module is edited. This digest changes with any such edit.
    Each file contributes its package-relative path and its bytes, in sorted path order.
    """
    import qfr_core

    root = Path(qfr_core.__file__).resolve().parent
    digest = hashlib.sha256()
    sources = sorted(
        (path.relative_to(root).as_posix(), path)
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )
    for relative, path in sources:
        name = relative.encode("utf-8")
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big"))
        digest.update(name)
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def compute_evaluator_code_version(qfr_core_source_sha256: str | None = None) -> str:
    """Return a deterministic identifier binding evaluator code and the qfr_core source in use.

    The digest covers this module, the IPC wire contract, every qfr_core source file and the
    diagnostic-flag settings, so an edit to the editable qfr_core checkout changes the version
    even though the package version string does not.
    """
    qfr_ver = importlib.metadata.version("qfr-core")
    digest = hashlib.sha256()
    for source in (__file__, ipc_module.__file__):
        digest.update(hashlib.sha256(Path(source).read_bytes()).digest())
    digest.update((qfr_core_source_sha256 or compute_qfr_core_source_digest()).encode())
    digest.update(canonical_json(load_screening_config()["diagnostic_flags"]).encode())
    src_sha = digest.hexdigest()[:12]
    return f"qfh-evo-evaluator/2/{qfr_ver}+{src_sha}"


def compute_metric_kernel_version(
    eligibility: Eligibility, metrics: MetricSettings, backtest: BacktestSettings
) -> str:
    """Identify the numerical implementation and effective settings used to create peer series."""
    digest = hashlib.sha256()
    for module in (
        eligibility_module,
        operator_kernels,
        operator_panel,
        matrix_module,
        factor_module,
        backtest_module,
        stats_module,
    ):
        digest.update(hashlib.sha256(Path(module.__file__).read_bytes()).digest())
    # Only the numerical adapter in this module affects peer comparability.
    # ASTs ignore formatting and comments, including changes to source positions.
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    evaluator = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "IndependentEvaluator"
    )
    scorer = next(
        node
        for node in evaluator.body
        if isinstance(node, ast.FunctionDef) and node.name == "_evaluate_window"
    )
    for node in ast.walk(scorer):
        if isinstance(node, ast.FunctionDef) and ast.get_docstring(node) is not None:
            del node.body[0]
    digest.update(ast.dump(scorer).encode())
    settings = [model.model_dump(mode="json") for model in (eligibility, metrics, backtest)]
    digest.update(canonical_json(settings).encode())
    return f"qfh-evo-metric-kernel/1/{digest.hexdigest()}"


class IndependentEvaluator:
    """Pull-only deterministic evaluator completely isolated from research agents."""

    def __init__(
        self,
        *,
        full_snapshot_path: Path,
        protocol: dict[str, Any],
        epoch: EpochConfig,
        outbox_dir: Path,
        feedback_dir: Path,
        owner_private_dir: Path,
        research_snapshot_id: str | None = None,
        w0_trial_ledger: Path | None = None,
        campaigns_root: Path | None = None,
        promoted_library: Path | None = None,
        default_promoted_library: Path | None = None,
        settings: EvaluatorSettings | None = None,
    ) -> None:
        self.snapshot = read_snapshot(full_snapshot_path, verify=True)
        if self.snapshot.manifest.zone != "full":
            raise ValueError("IndependentEvaluator requires a full-zone snapshot")
        self.settings = settings or load_systems_config().evaluator
        self._log = get_event_log("qfh-evo-evaluator", "eval")
        self.protocol = protocol
        self.protocol_version = str(protocol["version"])
        self.protocol_sha256 = hashlib.sha256(canonical_json(protocol).encode("utf-8")).hexdigest()
        self.qfr_core_source_sha256 = compute_qfr_core_source_digest()
        self.evaluator_code_version = compute_evaluator_code_version(self.qfr_core_source_sha256)
        self.epoch = epoch
        self.outbox_dir = outbox_dir
        self.feedback_dir = feedback_dir
        self.owner_private_dir = owner_private_dir
        self.feedback_dir.mkdir(parents=True, exist_ok=True)
        (self.owner_private_dir / "owner_evidence").mkdir(parents=True, mode=0o700, exist_ok=True)
        self.quarantine_dir = self.owner_private_dir / "quarantine"
        self.lock_path = self.owner_private_dir / "evaluator.lock"
        self.status_path = self.feedback_dir / EVALUATOR_STATUS_FILE
        # The research zone that sits beside this full snapshot (<root>/full/<id> and
        # <root>/research/<id>). Used to verify lineage only when no research id is pinned.
        self._research_zone_dir = Path(full_snapshot_path).resolve().parent.parent / "research"
        self._paired_research: dict[str, bool] = {}
        self._lock_fd: int | None = None
        self._evaluation_attempts: dict[str, int] = {}
        self._warned: set[tuple[str, str]] = set()

        self.eligibility = Eligibility.from_protocol(protocol["universe"], protocol["eligibility"])
        self.limits = DslLimits.from_protocol(protocol["dsl"])
        self.metric_settings = MetricSettings.from_protocol(protocol)
        self.bt_settings = BacktestSettings.from_protocol(protocol, None, None)
        self.metric_kernel_version = compute_metric_kernel_version(
            self.eligibility, self.metric_settings, self.bt_settings
        )
        self.research_snapshot_id = research_snapshot_id
        self.epoch_sha256 = hashlib.sha256(
            canonical_json(epoch.model_dump(mode="json")).encode()
        ).hexdigest()
        self.w0_trial_ledger = w0_trial_ledger
        self.campaigns_root = campaigns_root
        self.promoted_library = promoted_library
        self.default_promoted_library = default_promoted_library
        self.flags_cfg = load_screening_config()["diagnostic_flags"]

        self.ledger_path = self.owner_private_dir / "official_trial_ledger.sqlite3"
        # A ledger that predates bindings and holds records stays exactly as it is until the
        # owner binds it. `accept_binding` then brings its schema up to date in the same
        # transaction as the binding, so a refused evaluator never changes that file.
        self._unbound_legacy_records = self._legacy_ledger_records()
        if not self._unbound_legacy_records:
            self._init_ledger()

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        # Hidden temp file in the same directory, fsync, then rename: a reader sees the old
        # file or the complete new one. Readers of an IPC directory skip dot-names.
        atomic_write_bytes(path, data)

    def _legacy_ledger_records(self) -> int:
        """Trials in a ledger that predates bindings, counted without writing to the file."""
        if not self.ledger_path.is_file():
            return 0
        with closing(sqlite3.connect(self.ledger_path, timeout=30)) as db:
            tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "trial_ledger" not in tables or "ledger_bindings" in tables:
                return 0
            return int(db.execute("SELECT COUNT(*) FROM trial_ledger").fetchone()[0])

    def _legacy_refusal(self) -> str:
        return (
            f"the official trial ledger holds {self._unbound_legacy_records} records and no "
            "binding; it predates ledger bindings. The owner can bind it to the active snapshot, "
            "protocol, epoch and metric code with --accept-binding"
        )

    def _init_ledger(self) -> None:
        with self._db() as db:
            self._apply_schema(db)

    @staticmethod
    def _apply_schema(db: sqlite3.Connection) -> None:
        """Create the ledger tables, or add what an older ledger lacks. Idempotent.

        These are per-campaign SQLite files that the evaluator creates on first use. It runs
        inside the caller's transaction, so a refusal there rolls the change back.
        """
        db.execute(
            "CREATE TABLE IF NOT EXISTS trial_ledger ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "evaluated_at TEXT NOT NULL, "
            "candidate_id TEXT UNIQUE NOT NULL, "
            "ast_hash TEXT NOT NULL, "
            "canonical_expression TEXT NOT NULL, "
            "protocol_id TEXT NOT NULL DEFAULT '', "
            "protocol_version TEXT NOT NULL DEFAULT '', "
            "evaluator_code_version TEXT NOT NULL DEFAULT '', "
            "tier TEXT NOT NULL, "
            "reason_codes_json TEXT NOT NULL, "
            "diagnostic_flags_json TEXT NOT NULL, "
            "owner_evidence_sha256 TEXT NOT NULL, "
            "released_report_json TEXT NOT NULL DEFAULT '')"
        )
        # Columns added after the first schema. Every row of a ledger written by this
        # version records what it was measured against; older rows keep the empty default.
        existing = {r[1] for r in db.execute("PRAGMA table_info(trial_ledger)")}
        for col in (
            "protocol_id",
            "protocol_version",
            "evaluator_code_version",
            "released_report_json",
            "epoch_id",
            "epoch_sha256",
            "protocol_sha256",
            "full_snapshot_id",
            "research_snapshot_id",
            "qfr_core_source_sha256",
            "metric_kernel_version",
            "manifest_sha256",
        ):
            if col not in existing:
                db.execute(f"ALTER TABLE trial_ledger ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        # What this ledger is bound to. The latest row is the binding in force.
        db.execute(
            "CREATE TABLE IF NOT EXISTS ledger_bindings ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "bound_at TEXT NOT NULL, "
            "origin TEXT NOT NULL CHECK (origin IN ('first_use', 'owner_accepted')), "
            "note TEXT NOT NULL DEFAULT '', "
            "binding_sha256 TEXT NOT NULL, "
            "binding_json TEXT NOT NULL, "
            "evaluator_code_version TEXT NOT NULL)"
        )
        # Outbox entries that failed the manifest contract. They are not official trials:
        # nothing was measured, so they never enter the trial counts.
        db.execute(
            "CREATE TABLE IF NOT EXISTS invalid_manifests ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "recorded_at TEXT NOT NULL, "
            "entry_name TEXT NOT NULL, "
            "candidate_id TEXT, "
            f"tier TEXT NOT NULL DEFAULT '{INVALID_MANIFEST_TIER}' "
            f"CHECK (tier = '{INVALID_MANIFEST_TIER}'), "
            "rejection TEXT NOT NULL, "
            "detail TEXT NOT NULL, "
            "reason_codes_json TEXT NOT NULL, "
            "manifest_sha256 TEXT NOT NULL, "
            "manifest_bytes INTEGER NOT NULL, "
            "quarantine_file TEXT NOT NULL, "
            "protocol_id TEXT NOT NULL, "
            "protocol_version TEXT NOT NULL, "
            "protocol_sha256 TEXT NOT NULL, "
            "epoch_id TEXT NOT NULL, "
            "full_snapshot_id TEXT NOT NULL, "
            "evaluator_code_version TEXT NOT NULL, "
            "released_report_json TEXT NOT NULL DEFAULT '', "
            "UNIQUE (entry_name, manifest_sha256))"
        )
        # Evaluations that stopped on an unexpected error before a verdict was committed.
        db.execute(
            "CREATE TABLE IF NOT EXISTS evaluation_failures ("
            "seq INTEGER PRIMARY KEY AUTOINCREMENT, "
            "failed_at TEXT NOT NULL, "
            "candidate_id TEXT NOT NULL, "
            "manifest_sha256 TEXT NOT NULL, "
            "error_type TEXT NOT NULL, "
            "attempt INTEGER NOT NULL, "
            "evaluator_code_version TEXT NOT NULL)"
        )
        for table in (
            "trial_ledger",
            "ledger_bindings",
            "invalid_manifests",
            "evaluation_failures",
        ):
            for verb in ("UPDATE", "DELETE"):
                db.execute(
                    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} "
                    f"BEFORE {verb} ON {table} "
                    "BEGIN SELECT RAISE(ABORT, 'official trial ledger is append-only'); END"
                )

    @contextmanager
    def _db(self, *, binding_legacy: bool = False):
        if self._unbound_legacy_records and not binding_legacy:
            raise LedgerBindingError(self._legacy_refusal())
        conn = sqlite3.connect(self.ledger_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ------------------------------------------------------------------ lock and binding

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold this owner-private directory's lock file. Re-entrant within one evaluator.

        A second evaluator on the same directory gets `EvaluatorLockError` at once instead of
        racing the first one on the ledger, the evidence files and the feedback store. The
        kernel releases the lock when the holding process exits, however it exits.
        """
        if self._lock_fd is not None:
            yield
            return
        self.owner_private_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise EvaluatorLockError(
                    f"another evaluator holds {self.lock_path.name} in this owner-private "
                    "directory; stop it before starting a second one"
                ) from exc
            holder = {"pid": os.getpid(), "acquired_at": datetime.now(UTC).isoformat()}
            os.ftruncate(fd, 0)
            os.write(fd, (canonical_json(holder) + "\n").encode("utf-8"))
            self._lock_fd = fd
            try:
                yield
            finally:
                self._lock_fd = None
        finally:
            os.close(fd)

    def _binding(self) -> dict[str, str]:
        """What every official trial in this ledger is measured against."""
        return {
            "full_snapshot_id": self.snapshot.snapshot_id,
            "research_snapshot_id": self.research_snapshot_id or "",
            "protocol_id": str(self.protocol["protocol_id"]),
            "protocol_version": self.protocol_version,
            "protocol_sha256": self.protocol_sha256,
            "epoch_id": str(self.epoch.epoch_id),
            "epoch_sha256": self.epoch_sha256,
            "qfr_core_source_sha256": self.qfr_core_source_sha256,
        }

    def _insert_binding(self, db: sqlite3.Connection, origin: str, note: str) -> dict[str, Any]:
        binding = self._binding()
        binding_json = canonical_json(binding)
        record = {
            "bound_at": datetime.now(UTC).isoformat(),
            "origin": origin,
            "note": note,
            "binding_sha256": sha256_hex(binding_json.encode("utf-8")),
            "binding": binding,
        }
        db.execute(
            "INSERT INTO ledger_bindings (bound_at, origin, note, binding_sha256, binding_json, "
            "evaluator_code_version) VALUES (?,?,?,?,?,?)",
            (
                record["bound_at"],
                origin,
                note,
                record["binding_sha256"],
                binding_json,
                self.evaluator_code_version,
            ),
        )
        return record

    @staticmethod
    def _ledger_in_use(db: sqlite3.Connection) -> int:
        trials = int(db.execute("SELECT COUNT(*) FROM trial_ledger").fetchone()[0])
        invalid = int(db.execute("SELECT COUNT(*) FROM invalid_manifests").fetchone()[0])
        return trials + invalid

    def require_binding(self) -> dict[str, str]:
        """Refuse to continue a ledger bound to something else, or a used ledger bound to nothing.

        Called with the lock held, before any new outbox entry is touched, so a refused
        evaluator changes neither the ledger nor the outbox. That includes the schema: a
        ledger that predates bindings and holds records is refused before it is opened for
        writing. A ledger is bound at its first use. While it holds no record, nothing was
        measured under its binding, so a different active configuration simply replaces that
        binding (the earlier row stays on file).
        """
        active = self._binding()
        replaced: list[str] = []
        with self._db() as db:
            row = db.execute(
                "SELECT binding_json FROM ledger_bindings ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            records = self._ledger_in_use(db)
            if row is None:
                if records == 0:
                    self._insert_binding(db, "first_use", "")
                    return active
                raise LedgerBindingError(
                    f"the official trial ledger holds {records} records and no binding; it "
                    "predates ledger bindings. The owner can bind it to the active snapshot, "
                    "protocol, epoch and metric code with --accept-binding"
                )
            recorded = json.loads(row["binding_json"])
            changed = sorted(key for key, value in active.items() if recorded.get(key) != value)
            if not changed:
                return active
            if records == 0:
                self._insert_binding(
                    db, "first_use", "replaces the binding of a ledger that held no record"
                )
                replaced = changed
        if replaced:
            self._log.warning(
                "ledger_binding_replaced_while_empty", outcome="ok", changed_fields=replaced
            )
            return active
        if set(changed) <= _REBINDABLE_BINDING_FIELDS:
            advice = "the owner can accept the changed metric code with --accept-binding"
        else:
            advice = "different data, protocol or epoch needs a new campaign folder"
        raise LedgerBindingError(
            "the official trial ledger is bound to a different "
            + ", ".join(changed)
            + f"; {advice}"
        )

    def accept_binding(self, note: str) -> dict[str, Any]:
        """Owner action: append a binding for the active metric code, with the owner's reason.

        Only the qfr_core source digest can change on a bound ledger. A ledger without any
        binding can be bound when none of its rows names another protocol or full snapshot.
        """
        note = note.strip()
        if len(note) < 10:
            raise ValueError("--accept-binding needs the owner's reason (at least 10 characters)")
        active = self._binding()
        with self._db(binding_legacy=True) as db:
            if self._unbound_legacy_records:
                # One transaction with the binding: a refusal below rolls the upgrade back.
                self._apply_schema(db)
            row = db.execute(
                "SELECT binding_json FROM ledger_bindings ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                recorded = json.loads(row["binding_json"])
                changed = sorted(k for k, value in active.items() if recorded.get(k) != value)
                if not changed:
                    return {"status": "unchanged", "binding": active}
                frozen = sorted(set(changed) - _REBINDABLE_BINDING_FIELDS)
                if frozen:
                    raise LedgerBindingError(
                        "the official trial ledger is bound to a different "
                        + ", ".join(frozen)
                        + "; that cannot be accepted, start a new campaign folder"
                    )
            else:
                for trial in db.execute(
                    "SELECT candidate_id, protocol_id, protocol_version, released_report_json "
                    "FROM trial_ledger ORDER BY seq"
                ):
                    released = (
                        json.loads(trial["released_report_json"])
                        if trial["released_report_json"]
                        else {}
                    )
                    named_protocol = (trial["protocol_id"], trial["protocol_version"])
                    active_protocol = (active["protocol_id"], active["protocol_version"])
                    if (trial["protocol_id"] and named_protocol != active_protocol) or (
                        released.get("full_snapshot_id")
                        and released["full_snapshot_id"] != active["full_snapshot_id"]
                    ):
                        raise LedgerBindingError(
                            f"trial {trial['candidate_id']} was recorded under another protocol "
                            "or full snapshot; this ledger cannot be bound to the active ones"
                        )
            record = self._insert_binding(db, "owner_accepted", note)
        self._unbound_legacy_records = 0
        self._log.warning(
            "ledger_binding_accepted",
            outcome="ok",
            binding_sha256=record["binding_sha256"],
        )
        return {"status": "accepted", **record}

    def write_status(self, state: str) -> None:
        """Publish daemon liveness for the launcher: process id, state and code version only."""
        status = EvaluatorStatus(
            schema=EVALUATOR_STATUS_SCHEMA,
            state=state,
            pid=os.getpid(),
            updated_at=datetime.now(UTC).isoformat(),
            evaluator_code_version=self.evaluator_code_version,
        ).model_dump(mode="json", by_alias=True)
        atomic_write_bytes(self.status_path, (canonical_json(status) + "\n").encode("utf-8"))

    # ------------------------------------------------------------------ manifest boundary

    def _warn_once(self, key: tuple[str, str], event: str, **fields: Any) -> None:
        if key in self._warned:
            return
        self._warned.add(key)
        self._log.error(event, **fields)

    def _outbox_entries(self, seen: dict[str, Any]) -> list[str]:
        """Outbox entry names that still need a decision, in name order.

        Names that start with a dot are in-flight temp files of an atomic write. A manifest
        whose candidate already has an official trial stays where it is.
        """
        try:
            with os.scandir(self.outbox_dir) as entries:
                names = sorted(entry.name for entry in entries)
        except FileNotFoundError:
            return []
        pending: list[str] = []
        for name in names:
            if name.startswith("."):
                continue
            cid = candidate_id_from_filename(name)
            if cid is not None and cid in seen:
                continue
            pending.append(name)
        return pending

    def _lineage_ok(self, research_snapshot_id: str) -> bool:
        """Is this research snapshot the one cut from the evaluator's full snapshot?"""
        if self.research_snapshot_id is not None:
            return research_snapshot_id == self.research_snapshot_id
        if self._paired_research.get(research_snapshot_id):
            return True
        try:
            research = read_snapshot(self._research_zone_dir / research_snapshot_id, verify=False)
        except (FileNotFoundError, NotADirectoryError, ValueError):
            return False
        paired = (
            research.manifest.zone == "research"
            and research.manifest.parent_snapshot_id == self.snapshot.snapshot_id
        )
        if paired:
            self._paired_research[research_snapshot_id] = True
        return paired

    def _require_lineage_source(self) -> None:
        if self.research_snapshot_id is None and not self._research_zone_dir.is_dir():
            raise EvaluatorConfigError(
                "cannot verify research/full snapshot lineage: no research snapshot id is "
                "pinned and the full snapshot has no research zone beside it. Pass "
                "--research-snapshot-id, or use --dataset with --campaign-id"
            )

    def _admit_manifest(self, cid: str, raw: bytes) -> OutboxManifest:
        """Every check a manifest must pass before it is evaluated. Raises ManifestError."""
        manifest = decode_manifest(raw)
        if manifest.candidate_id != cid:
            raise ManifestError(
                ManifestRejection.CANDIDATE_ID_MISMATCH,
                "the manifest names a different candidate than its file",
            )
        if manifest.critic_review.candidate_id != cid:
            raise ManifestError(
                ManifestRejection.CRITIC_REVIEW_MISMATCH,
                "the approving review belongs to another candidate",
            )
        if (manifest.protocol_id, manifest.protocol_version) != (
            self.protocol["protocol_id"],
            self.protocol_version,
        ):
            raise ManifestError(
                ManifestRejection.PROTOCOL_MISMATCH,
                "the manifest protocol differs from the evaluator protocol",
            )
        if manifest.horizon_days not in self.metric_settings.horizons:
            raise ManifestError(
                ManifestRejection.HORIZON_NOT_IN_PROTOCOL,
                f"horizon {manifest.horizon_days} is not a protocol horizon",
            )
        try:
            compiled = compile_expression(manifest.canonical_expression, self.limits)
            validate_factor_fields(compiled.analysis.fields, self.protocol)
        except DslError as exc:
            raise ManifestError(
                ManifestRejection.EXPRESSION_INVALID, exc.code.value, reason_code=exc.code
            ) from exc
        except RecursionError as exc:
            raise ManifestError(
                ManifestRejection.EXPRESSION_INVALID,
                "expression nesting exceeds the parser depth",
                reason_code=ReasonCode.COMPLEXITY_LIMIT,
            ) from exc
        if compiled.analysis.canonical != manifest.canonical_expression:
            raise ManifestError(
                ManifestRejection.EXPRESSION_NOT_CANONICAL,
                "the expression text is not in canonical form",
            )
        if compiled.analysis.canonical_hash != manifest.ast_hash:
            raise ManifestError(
                ManifestRejection.AST_HASH_MISMATCH,
                "the recomputed AST hash differs from the manifest",
            )
        if not self._lineage_ok(manifest.research_snapshot_id):
            raise ManifestError(
                ManifestRejection.SNAPSHOT_LINEAGE_MISMATCH,
                "the research snapshot is not paired with the evaluator's full snapshot",
            )
        return manifest

    def _terminal_invalid_ids(self) -> set[str]:
        with self._db() as db:
            rows = db.execute(
                "SELECT DISTINCT candidate_id FROM invalid_manifests "
                "WHERE candidate_id IS NOT NULL AND released_report_json != ''"
            ).fetchall()
        return {str(row["candidate_id"]) for row in rows}

    def _screen_entry(self, name: str, terminal: set[str]) -> tuple[OutboxManifest, str] | None:
        """Validate one outbox entry. Returns the manifest and its SHA-256, or None.

        None means the entry was quarantined or has vanished. Unexpected errors propagate.
        """
        raw: bytes | None = None
        try:
            cid = candidate_id_from_filename(name)
            try:
                raw = read_regular_file(self.outbox_dir, name, self.settings.max_manifest_bytes)
            except ManifestError:
                if cid is not None:
                    raise  # A well-named entry that is not a readable plain file.
            if cid is None:
                raise ManifestError(
                    ManifestRejection.FILENAME_INVALID, "entry name is not cand_NNNN.json"
                )
            if cid in terminal:
                raise ManifestError(
                    ManifestRejection.CANDIDATE_ALREADY_TERMINAL,
                    "this candidate id already received an invalid_manifest verdict",
                )
            assert raw is not None
            manifest = self._admit_manifest(cid, raw)
        except FileNotFoundError:
            return None
        except ManifestError as exc:
            self._reject_entry(name, exc, raw)
            return None
        return manifest, sha256_hex(raw)

    @staticmethod
    def _quarantine_basename(name: str, digest: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80].lstrip(".") or "entry"
        if digest:
            return f"{digest[:12]}-{safe}"
        # No content was read (a link, a directory, an oversized or unreadable file).
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        return f"noread-{stamp}-{safe}"

    def _move_to_quarantine(self, name: str, basename: str, raw: bytes | None) -> str:
        """Take the entry out of the outbox. Returns where it went (a label, not a path)."""
        source = self.outbox_dir / name
        target = self.quarantine_dir / basename
        self.quarantine_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            if raw is not None:
                # Keep exactly the bytes that were judged, then remove the outbox entry.
                atomic_write_bytes(target, raw, mode=0o600)
                os.unlink(source)
            else:
                os.replace(source, target)
            return "quarantine"
        except FileNotFoundError:
            return "quarantine" if raw is not None else "vanished"
        except OSError:
            pass  # Not silent: the fallback below runs, and the caller logs where it ended.
        try:
            # Different filesystem or an entry that cannot be unlinked as a file: hide it in
            # place. Outbox readers skip dot-names.
            os.replace(source, self.outbox_dir / f".quarantined-{basename}")
            return "outbox_hidden"
        except FileNotFoundError:
            return "vanished"
        except OSError:
            return "left_in_outbox"

    def _reject_entry(
        self, name: str, error: ManifestError, raw: bytes | None
    ) -> dict[str, Any] | None:
        """Record, answer and quarantine an entry that failed the manifest contract.

        Order: the ledger record first, then the enum-only report, then the move, so a crash
        at any point is finished by the next poll. Research sees a tier and one reason code.
        The precise rejection stays in the owner-private ledger.
        """
        cid = candidate_id_from_filename(name)
        digest = sha256_hex(raw) if raw is not None else ""
        basename = self._quarantine_basename(name, digest)
        now = datetime.now(UTC).isoformat()
        released: dict[str, Any] | None = None
        with self._db() as db:
            answered = cid is not None and (
                db.execute(
                    "SELECT 1 FROM invalid_manifests WHERE candidate_id=? "
                    "AND released_report_json != '' LIMIT 1",
                    (cid,),
                ).fetchone()
                is not None
            )
            if cid is not None and not answered:
                released = ReleasedReport(
                    schema=RELEASED_REPORT_SCHEMA,
                    visibility=RELEASED_VISIBILITY,
                    candidate_id=cid,
                    ast_hash=None,
                    protocol_id=str(self.protocol["protocol_id"]),
                    protocol_version=self.protocol_version,
                    evaluator_code_version=self.evaluator_code_version,
                    full_snapshot_id=self.snapshot.snapshot_id,
                    evaluated_at=now,
                    tier=INVALID_MANIFEST_TIER,
                    reason_codes=[error.reason_code.value],
                    diagnostic_flags=[],
                ).model_dump(mode="json", by_alias=True)
            inserted = db.execute(
                "INSERT OR IGNORE INTO invalid_manifests (recorded_at, entry_name, candidate_id, "
                "rejection, detail, reason_codes_json, manifest_sha256, manifest_bytes, "
                "quarantine_file, protocol_id, protocol_version, protocol_sha256, epoch_id, "
                "full_snapshot_id, evaluator_code_version, released_report_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    name,
                    cid,
                    error.rejection.value,
                    error.detail[:500],
                    json.dumps([error.reason_code.value]),
                    digest,
                    len(raw) if raw is not None else 0,
                    basename,
                    str(self.protocol["protocol_id"]),
                    self.protocol_version,
                    self.protocol_sha256,
                    str(self.epoch.epoch_id),
                    self.snapshot.snapshot_id,
                    self.evaluator_code_version,
                    canonical_json(released) if released is not None else "",
                ),
            ).rowcount
            if not inserted:
                released = None  # The same entry was recorded before; only the move is left.
        if released is not None:
            self._atomic_write_bytes(
                self.feedback_dir / f"{cid}.json",
                (canonical_json(released) + "\n").encode("utf-8"),
            )
        location = self._move_to_quarantine(name, basename, raw)
        fields = {
            "candidate_id": cid,
            "entry_name": name[:120],
            "rejection": error.rejection.value,
            "manifest_sha256": digest,
            "quarantine": location,
            "quarantine_file": basename,
        }
        if location == "left_in_outbox":
            self._warn_once(
                (name, digest), "manifest_quarantine_failed", outcome="failed", **fields
            )
        elif location != "vanished" or inserted:
            self._log.warning("manifest_quarantined", outcome="skipped", **fields)
        return released

    def _rerelease_invalid(self, seen: dict[str, Any]) -> list[dict[str, Any]]:
        """Restore the report of a recorded invalid manifest whose feedback file is missing."""
        with self._db() as db:
            rows = db.execute(
                "SELECT candidate_id, released_report_json FROM invalid_manifests "
                "WHERE candidate_id IS NOT NULL AND released_report_json != '' ORDER BY seq"
            ).fetchall()
        restored: list[dict[str, Any]] = []
        for row in rows:
            cid = str(row["candidate_id"])
            if cid in seen:
                continue
            payload = (row["released_report_json"] + "\n").encode("utf-8")
            feedback_file = self.feedback_dir / f"{cid}.json"
            if not feedback_file.is_file() or feedback_file.read_bytes() != payload:
                self._atomic_write_bytes(feedback_file, payload)
                restored.append(json.loads(row["released_report_json"]))
        return restored

    def _record_evaluation_failure(self, cid: str, digest: str, error: BaseException) -> int:
        attempt = self._evaluation_attempts.get(cid, 0) + 1
        self._evaluation_attempts[cid] = attempt
        self._log.error(
            "evaluation_failed",
            candidate_id=cid,
            outcome="failed",
            error_type=type(error).__name__,
            attempt=attempt,
            manifest_sha256=digest,
            exc_info=True,
        )
        try:
            with self._db() as db:
                db.execute(
                    "INSERT INTO evaluation_failures (failed_at, candidate_id, manifest_sha256, "
                    "error_type, attempt, evaluator_code_version) VALUES (?,?,?,?,?,?)",
                    (
                        datetime.now(UTC).isoformat(),
                        cid,
                        digest,
                        type(error).__name__,
                        attempt,
                        self.evaluator_code_version,
                    ),
                )
        except sqlite3.Error:
            self._log.error(
                "evaluation_failure_not_recorded", candidate_id=cid, outcome="failed", exc_info=True
            )
        return attempt

    def _process_outbox(
        self, seen_rows: dict[str, Any], processed: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Validate every new outbox entry, then evaluate the ones that passed.

        All rejections happen before the first evaluation, so an invalid entry is never still
        in the outbox while a valid candidate's trial history is being counted.
        """
        names = self._outbox_entries(seen_rows)
        if not names:
            return processed
        self.require_binding()
        self._require_lineage_source()
        terminal = self._terminal_invalid_ids()
        first_error: BaseException | None = None
        admitted: list[tuple[OutboxManifest, str]] = []
        for name in names:
            key = f"entry:{name}"
            try:
                screened = self._screen_entry(name, terminal)
            except Exception as exc:
                # Not a contract failure: the evaluator itself could not finish the check.
                attempt = self._record_evaluation_failure(key[:200], "", exc)
                if attempt >= self.settings.max_evaluation_attempts:
                    self._reject_entry(
                        name,
                        ManifestError(ManifestRejection.VALIDATION_ERROR, type(exc).__name__),
                        None,
                    )
                elif first_error is None:
                    first_error = exc
                continue
            if screened is not None:
                admitted.append(screened)
        for manifest, digest in admitted:
            cid = manifest.candidate_id
            if self._evaluation_attempts.get(cid, 0) >= self.settings.max_evaluation_attempts:
                # Left in the outbox for the next evaluator start; other candidates continue.
                self._warn_once(
                    (cid, "deferred"),
                    "evaluation_deferred_to_restart",
                    candidate_id=cid,
                    outcome="deferred",
                    attempts=self._evaluation_attempts[cid],
                )
                continue
            try:
                released = self._evaluate_one(
                    manifest.model_dump(mode="json", by_alias=True),
                    trial_number=len(seen_rows) + 1,
                    manifest_sha256=digest,
                )
            except Exception as exc:
                self._record_evaluation_failure(cid, digest, exc)
                if first_error is None:
                    first_error = exc
                continue
            seen_rows[cid] = canonical_json(released)
            processed.append(released)
            self._log.info(
                "candidate_evaluated",
                candidate_id=cid,
                outcome="ok",
                released_tier=released["tier"],
                manifest_sha256=digest,
            )
        if first_error is not None:
            raise first_error
        return processed

    def _library_expressions(self) -> dict[str, str]:
        """Only owner-promoted factors can influence future research-visible W1 flags."""
        path = self.promoted_library
        if path is None:
            path = self.default_promoted_library
            if path is None or not path.is_file():
                return {}
        record = json.loads(path.read_text(encoding="utf-8"))
        if (record["protocol_id"], str(record["protocol_version"])) != (
            self.protocol["protocol_id"],
            self.protocol_version,
        ) or not isinstance(record["factors"], dict):
            raise ValueError("promoted library is incompatible with evaluator protocol")
        return {f"promoted:{key}": expr for key, expr in record["factors"].items()}

    def _evaluate_window(
        self,
        window: WindowConfig,
        expression: str,
        sign: int,
        horizon: int,
        library: dict[str, str],
    ):
        # The DSL only receives historical rows through this specific window's endpoint.
        if window.end is None:
            raise ValueError("window end must be resolved")
        prefix = pl.col(DATE) <= window.end
        panel = self.snapshot.scan_panel().filter(prefix).sort(INSTRUMENT, DATE).collect()
        market = Market.from_panel(panel, self.eligibility, self.snapshot.calendar().filter(prefix))

        def matrix(expr: str):
            compiled = compile_expression(expr, self.limits)
            validate_factor_fields(compiled.analysis.fields, self.protocol)
            return market.matrix(evaluate(panel, compiled.tree, self.eligibility))

        mat = matrix(expression)
        lib = {key: matrix(expr) for key, expr in library.items()}
        settings = self.metric_settings.model_copy(update={"primary_horizon": horizon})
        factor = evaluate_factor(mat, market, window.start, window.end, sign, settings, lib)
        bt = run_backtest(sign * mat, market, window.start, window.end, self.bt_settings)
        return factor, bt.metrics

    def _selection_evidence(
        self, manifest: dict, returns: np.ndarray, cohort_dates: list[str]
    ) -> dict:
        """Read owner-configured ledgers, counting W0 tuples per campaign and all official looks."""
        paths = {self.w0_trial_ledger} if self.w0_trial_ledger else set()
        official = {self.ledger_path}
        outboxes = {self.outbox_dir.resolve()}
        if self.campaigns_root is not None:
            paths.update(self.campaigns_root.glob("*/research/w0_trials.sqlite3"))
            outboxes.update(path.resolve() for path in self.campaigns_root.glob("*/ipc/outbox"))
            official.update(
                self.campaigns_root.glob("*/eval_owner_private/official_trial_ledger.sqlite3")
            )
        campaign_look_sum = 0
        w0_tuples = set()
        tuple_observed = False
        unidentified_w0 = False
        candidate = (manifest["ast_hash"], manifest["expected_sign"], manifest["horizon_days"])
        active_w0 = (
            self.w0_trial_ledger or self.owner_private_dir.parent / "research/w0_trials.sqlite3"
        ).resolve()
        for path in sorted({p.resolve() for p in paths}):
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                columns = {r[1] for r in db.execute("PRAGMA table_info(w0_trial_ledger)")}
                state = "state" if "state" in columns else "'completed'"
                rows = db.execute(
                    "SELECT DISTINCT ast_hash, expected_sign, horizon_days, "
                    "CASE WHEN json_valid(result_json) THEN "
                    "json_extract(result_json, '$.snapshot_id') END, "
                    f"{state}, CASE WHEN json_valid(result_json) THEN json(result_json)='{{}}' "
                    "ELSE coalesce(trim(result_json),'')='' END "
                    "FROM w0_trial_ledger"
                ).fetchall()
            matched = {tuple(row[:3]) for row in rows if row[3] == manifest["research_snapshot_id"]}
            if self.w0_trial_ledger is None or path == active_w0:
                tuple_observed |= candidate in matched
            if path == active_w0 or matched or not any(row[3] for row in rows):
                for ast_hash, sign, horizon, snapshot_id, status, empty in rows:
                    if snapshot_id is None:
                        if status == "pending" and empty:
                            # An interrupted legacy reservation is a look, but cannot
                            # supply the evaluated candidate's own snapshot provenance.
                            matched.add((ast_hash, sign, horizon))
                        else:
                            unidentified_w0 = True
            campaign_look_sum += len(matched)
            w0_tuples.update(matched)

        w0_count = len(w0_tuples)
        official_count = 1
        accounted = {(self.outbox_dir.resolve(), manifest["candidate_id"])}
        prior_protocol_looks = 0
        prior_kernel_looks = 0
        peers = {}
        history_complete = tuple_observed and not unidentified_w0
        for path in sorted({p.resolve() for p in official}):
            ledger_outbox = (
                self.outbox_dir
                if path == self.ledger_path.resolve()
                else path.parent.parent / "ipc" / "outbox"
            ).resolve()
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                # Older official ledgers have neither the released projection nor its
                # binding columns. The digest-bound owner evidence identifies their scope.
                columns = {r[1] for r in db.execute("PRAGMA table_info(trial_ledger)")}
                released_column = (
                    "released_report_json" if "released_report_json" in columns else "NULL"
                )
                records = db.execute(
                    "SELECT candidate_id, ast_hash, owner_evidence_sha256, "
                    + released_column
                    + " FROM trial_ledger"
                ).fetchall()
                if db.execute("PRAGMA table_info(invalid_manifests)").fetchone():
                    # A recovered outbox can re-create an already refused publication.
                    # It cannot enter the numerical evaluator or consume another look.
                    accounted.update(
                        (ledger_outbox, cid)
                        for (cid,) in db.execute(
                            "SELECT DISTINCT candidate_id FROM invalid_manifests "
                            "WHERE candidate_id IS NOT NULL AND released_report_json != ''"
                        )
                    )
            for cid, ast_hash, digest, released_json in records:
                accounted.add((ledger_outbox, cid))
                released = json.loads(released_json) if released_json else {}
                if released and released.get("full_snapshot_id") != self.snapshot.snapshot_id:
                    continue
                raw = (path.parent / "owner_evidence" / f"{cid}.json").read_bytes()
                if hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError("official trial evidence digest mismatch")
                doc = json.loads(raw)
                if doc["full_snapshot_id"] != self.snapshot.snapshot_id:
                    continue
                official_count += 1
                if doc.get("protocol_sha256") != self.protocol_sha256:
                    prior_protocol_looks += 1
                    continue  # Count the look but never pool incompatible protocols.
                if doc.get("metric_kernel_version") != self.metric_kernel_version:
                    # Legacy and differently measured trials still contribute to DSR.
                    prior_kernel_looks += 1
                    continue
                if doc.get("epoch_sha256") != self.epoch_sha256:
                    continue
                spec = (ast_hash, doc["expected_sign"], doc["horizon_days"])
                if spec == candidate or spec[2] != candidate[2]:
                    continue
                window = doc["windows"].get("W2")
                if window is None:
                    continue  # The candidate never reached confirmation.
                sample = np.asarray(window.get("net_return_sample"), dtype=float)
                if (
                    sample.shape != returns.shape
                    or window.get("cohort_dates") != cohort_dates
                    or sample.shape != (len(cohort_dates),)
                ):
                    history_complete = False
                    continue
                peers[spec] = sample
        # Publication precedes evaluation, so simultaneous pollers can both account
        # for the other look before either official result is committed. Only
        # completed, aligned confirmation series can enter the CSCV cohort.
        pending = 0
        for directory in sorted(outboxes):
            for entry in directory.glob("cand_*.json"):
                cid = candidate_id_from_filename(entry.name)
                if cid is None or (directory, cid) in accounted:
                    continue
                try:
                    raw = read_regular_file(directory, entry.name, self.settings.max_manifest_bytes)
                    announced = parse_json_strict(raw)
                    if (
                        not isinstance(announced, dict)
                        or announced.get("candidate_id") != entry.stem
                        or not isinstance(announced.get("research_snapshot_id"), str)
                        or not re.fullmatch(r"[a-f0-9]{64}", announced["research_snapshot_id"])
                    ):
                        history_complete = False
                        continue
                    if announced["research_snapshot_id"] == manifest["research_snapshot_id"]:
                        if (
                            not announced.get("protocol_id")
                            or not isinstance(announced.get("ast_hash"), str)
                            or not re.fullmatch(r"[a-f0-9]{64}", announced["ast_hash"])
                            or type(announced.get("expected_sign")) is not int
                            or announced["expected_sign"] not in (-1, 1)
                            or type(announced.get("horizon_days")) is not int
                            or announced["horizon_days"] < 1
                        ):
                            history_complete = False
                        pending += 1
                except FileNotFoundError:
                    continue  # The publishing campaign quarantined the entry during the scan.
                except (OSError, ValueError, RecursionError):
                    history_complete = False
        gates = self.protocol["gates"]["acceptance"]
        stats = selection_statistics(
            returns,
            list(peers.values()),
            w0_count + official_count + pending,
            gates["pbo_blocks"],
            fold_boundary=bisect_left(cohort_dates, self.epoch.W2.start.isoformat()),
        )
        stats.update(
            w0_trials=w0_count,
            w0_sum_across_campaigns=campaign_look_sum,
            prior_protocol_official_trials=prior_protocol_looks,
            prior_kernel_official_trials=prior_kernel_looks,
            official_trials=official_count,
            pending_official_looks=pending,
            trial_history_complete=history_complete,
        )
        return stats

    def evaluate_owner_holdout(self, record_path: Path) -> Path:
        """One-shot owner action for an already confirmed, digest-bound official version.

        Supply a JSON file inside owner_private_dir/owner_unlocks with action
        "unlock_holdout", candidate_id, and the official owner_evidence_sha256.
        Polling never calls this operation. Its artifact remains owner-private.
        """
        if record_path.resolve().parent != (self.owner_private_dir / "owner_unlocks").resolve():
            raise ValueError("unlock record must be in the owner-private owner_unlocks directory")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        if record.get("action") != "unlock_holdout":
            raise ValueError("missing explicit owner unlock action")
        with self._db() as db:
            row = db.execute(
                "SELECT canonical_expression, owner_evidence_sha256 FROM trial_ledger "
                "WHERE candidate_id=? AND tier='w2_pass' AND owner_evidence_sha256=?",
                (record["candidate_id"], record["owner_evidence_sha256"]),
            ).fetchone()
            if row is None:
                raise ValueError("unlock requires a matching W2-confirmed trial")
            directory = self.owner_private_dir / "owner_evidence"
            evidence = (directory / f"{record['candidate_id']}.json").read_bytes()
            if hashlib.sha256(evidence).hexdigest() != row["owner_evidence_sha256"]:
                raise ValueError("official trial evidence digest mismatch")
            bound = json.loads(evidence)
            if (
                bound["full_snapshot_id"] != self.snapshot.snapshot_id
                or bound["protocol_sha256"] != self.protocol_sha256
                or bound["epoch_sha256"] != self.epoch_sha256
                or bound["evaluator_code_version"] != self.evaluator_code_version
                or bound.get("metric_kernel_version") != self.metric_kernel_version
            ):
                raise ValueError(
                    "unlock does not match the active snapshot, protocol and evaluator"
                )
            output = directory / f"holdout-{row['owner_evidence_sha256']}.json"
            if not output.exists():
                factor, bt = self._evaluate_window(
                    self.epoch.W3,
                    row["canonical_expression"],
                    bound["expected_sign"],
                    bound["horizon_days"],
                    bound["library_expressions"],
                )
                artifact = {
                    "visibility": "owner_only",
                    "unlock": record,
                    "factor": factor.metrics.model_dump(mode="json"),
                    "reference_strategy": bt.model_dump(mode="json"),
                }
                self._atomic_write_bytes(output, (canonical_json(artifact) + "\n").encode("utf-8"))
            return output

    def poll_once(self) -> list[dict[str, Any]]:
        """Pull published versions and release sequential development and confirmation verdicts.

        Holds the owner-private lock for the whole pass. Raises `EvaluatorRefusal` when another
        evaluator holds the lock or the ledger is bound to something else. An unexpected error
        while one candidate is evaluated is recorded and re-raised after the others are done.
        """
        with self.exclusive():
            return self._poll_locked()

    def _poll_locked(self) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        with self._db() as db:
            seen_rows = {
                r["candidate_id"]: r["released_report_json"]
                for r in db.execute(
                    "SELECT candidate_id, released_report_json FROM trial_ledger ORDER BY seq ASC"
                ).fetchall()
            }

        for cid, released_raw in seen_rows.items():
            feedback_file = self.feedback_dir / f"{cid}.json"
            if not released_raw and feedback_file.is_file():
                # The original ledger schema had no stored release projection.
                released_raw = feedback_file.read_text(encoding="utf-8")
            if released_raw:
                report = json.loads(released_raw)
                if report["tier"] == "w2_pass":
                    report["tier"] = "w1_pass"
                if not str(report.get("evaluator_code_version", "")).startswith(
                    "qfh-evo-evaluator/2/"
                ):
                    # Historical diagnostic flags mixed both windows.
                    report["diagnostic_flags"] = []
                public_json = canonical_json(report)
                payload = (public_json + "\n").encode("utf-8")
                if not feedback_file.is_file() or (
                    public_json != released_raw and feedback_file.read_bytes() != payload
                ):
                    self._atomic_write_bytes(feedback_file, payload)
                    processed.append(report)

        processed.extend(self._rerelease_invalid(seen_rows))
        return self._process_outbox(seen_rows, processed)

    def _evaluate_one(
        self, manifest: dict[str, Any], trial_number: int, manifest_sha256: str = ""
    ) -> dict[str, Any]:
        cid = manifest["candidate_id"]
        if not is_candidate_id(cid):
            # The id names the evidence and feedback files, so it must be a plain basename.
            raise ManifestError(ManifestRejection.FILENAME_INVALID, "candidate id is not cand_NNNN")
        expr = manifest["canonical_expression"]
        sign = int(manifest["expected_sign"])
        horizon = int(manifest["horizon_days"])
        now = datetime.now(UTC).isoformat()

        reasons: list[str] = []
        flags: list[str] = []
        tier = "rejected"
        owner_metrics: dict[str, Any] = {}

        try:
            compiled = compile_expression(expr, self.limits)
            validate_factor_fields(compiled.analysis.fields, self.protocol)
            if (
                compiled.analysis.canonical_hash != manifest["ast_hash"]
                or sign not in (-1, 1)
                or horizon not in self.metric_settings.horizons
            ):
                reasons.append(ReasonCode.DECLARATION_MISMATCH.value)
        except DslError as exc:
            reasons.append(exc.code.value)

        if (
            self.research_snapshot_id is not None
            and manifest.get("research_snapshot_id") != self.research_snapshot_id
        ):
            reasons.append(ReasonCode.DECLARATION_MISMATCH.value)
        library = {}
        if not reasons:
            library = self._library_expressions()
            w1, bt = self._evaluate_window(self.epoch.W1, expr, sign, horizon, library)
            m = w1.metrics
            gates = self.protocol["gates"]
            coverage_min = self.protocol["screening"]["coverage_min"]
            if m.coverage is None or m.coverage < coverage_min:
                reasons.append(ReasonCode.LOW_COVERAGE.value)
            flags = sorted(
                _eval_flags_for_window(m, bt.max_drawdown, gates["w1_factor"], sign, self.flags_cfg)
            )
            # Disjoint holding periods avoid counting overlapping labels as independent.
            sample = nonoverlapping_net_returns(w1.series.ls_net, horizon)
            owner_metrics["W1"] = {
                "factor": m.model_dump(mode="json"),
                "reference_strategy": bt.model_dump(mode="json"),
                "net_return_sample": [float(x) if np.isfinite(x) else None for x in sample],
            }
            if _w1_factor_gate(m, gates["w1_factor"], coverage_min):
                tier = "w1_pass"
                w2, bt2 = self._evaluate_window(self.epoch.W2, expr, sign, horizon, library)
                # Each window starts a fresh sleeve. Neither holdings nor exits
                # cross the embargo. Peers must match these exact decision dates.
                combined, dates = confirmation_cohort(w1.series, w2.series, horizon)
                stats = self._selection_evidence(manifest, combined, dates)
                owner_metrics["W2"] = {
                    "factor": w2.metrics.model_dump(mode="json"),
                    "reference_strategy": bt2.model_dump(mode="json"),
                    "selection_statistics": stats,
                    "cohort_dates": dates,
                    "net_return_sample": [float(x) if np.isfinite(x) else None for x in combined],
                }
                # A promoted library must be comparable in both windows. Taking
                # the worse maximum prevents cancellation between the windows.
                correlations = [
                    m.library_correlation.max_abs,
                    w2.metrics.library_correlation.max_abs,
                ]
                worst = None if None in correlations else max(correlations)
                if _w2_factor_gate(w2.metrics, gates["w2_factor"]) and _acceptance_gate(
                    stats, gates["acceptance"], worst, not library
                ):
                    tier = "w2_pass"

        owner_doc = {
            "schema": "qfh_evo.owner_evidence.v1",
            "expected_sign": sign,
            "horizon_days": horizon,
            "library_expressions": library,
            "visibility": "owner_only",
            "hygiene_warning": "Never copy owner-only W3 evidence into research prompts.",
            "candidate_id": cid,
            "ast_hash": manifest["ast_hash"],
            "protocol_id": self.protocol["protocol_id"],
            "protocol_version": self.protocol_version,
            "protocol_sha256": self.protocol_sha256,
            "epoch_sha256": self.epoch_sha256,
            "evaluator_code_version": self.evaluator_code_version,
            "metric_kernel_version": self.metric_kernel_version,
            "full_snapshot_id": self.snapshot.snapshot_id,
            "evaluated_at": now,
            "tier": tier,
            "reason_codes": reasons,
            "diagnostic_flags": flags,
            "windows": owner_metrics,
        }
        owner_bytes = (canonical_json(owner_doc) + "\n").encode("utf-8")
        owner_sha = hashlib.sha256(owner_bytes).hexdigest()
        owner_file = self.owner_private_dir / "owner_evidence" / f"{cid}.json"
        self._atomic_write_bytes(owner_file, owner_bytes)

        # 2. Build Enum Verdict & DiagnosticFlags payload before committing ledger
        released = {
            "schema": "qfh_evo.released_report.v1",
            "visibility": "research_released_enums_only",
            "candidate_id": cid,
            "ast_hash": manifest["ast_hash"],
            "protocol_id": self.protocol["protocol_id"],
            "protocol_version": self.protocol_version,
            "evaluator_code_version": self.evaluator_code_version,
            "full_snapshot_id": self.snapshot.snapshot_id,
            "evaluated_at": now,
            "tier": "w1_pass" if tier == "w2_pass" else tier,
            "reason_codes": reasons,
            "diagnostic_flags": flags,
        }
        # The enum-only contract is checked before anything is committed or released.
        ReleasedReport.model_validate(released)
        released_json = canonical_json(released)

        # 3. Record in append-only Official Trial Ledger (including failures & released payload!)
        with self._db() as db:
            db.execute(
                "INSERT INTO trial_ledger (evaluated_at, candidate_id, ast_hash, "
                "canonical_expression, protocol_id, protocol_version, evaluator_code_version, "
                "tier, reason_codes_json, diagnostic_flags_json, "
                "owner_evidence_sha256, released_report_json, epoch_id, epoch_sha256, "
                "protocol_sha256, full_snapshot_id, research_snapshot_id, "
                "qfr_core_source_sha256, metric_kernel_version, manifest_sha256) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now,
                    cid,
                    manifest["ast_hash"],
                    expr,
                    self.protocol["protocol_id"],
                    self.protocol_version,
                    self.evaluator_code_version,
                    tier,
                    json.dumps(reasons),
                    json.dumps(flags),
                    owner_sha,
                    released_json,
                    str(self.epoch.epoch_id),
                    self.epoch_sha256,
                    self.protocol_sha256,
                    self.snapshot.snapshot_id,
                    str(manifest.get("research_snapshot_id") or ""),
                    self.qfr_core_source_sha256,
                    self.metric_kernel_version,
                    manifest_sha256,
                ),
            )

        # 4. Release ONLY Enum Verdict & DiagnosticFlags to Feedback Store atomically
        feedback_file = self.feedback_dir / f"{cid}.json"
        self._atomic_write_bytes(feedback_file, (released_json + "\n").encode("utf-8"))
        return released


def build_campaign_evaluator(
    *,
    private_dir: Path,
    dataset_key: str,
    campaign_id: str,
    outbox_dir: Path | None = None,
    feedback_dir: Path | None = None,
    owner_private_dir: Path | None = None,
    promoted_library: Path | None = None,
    w0_trial_ledger: Path | None = None,
    campaigns_root: Path | None = None,
) -> IndependentEvaluator:
    """Construct an IndependentEvaluator for a configured Stage A dataset and campaign."""
    from qfr_core.data.snapshot import ZoneDirs, current_snapshot
    from qfr_eval.ingest.config import load_epoch

    from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
    from qfh_evo.protocol_card import load_full_protocol

    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    full_proto = load_full_protocol(REPO_ROOT / dspec["protocol"])
    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    full_snap_path = current_snapshot(zones.full)
    research = read_snapshot(current_snapshot(zones.research), verify=False)
    if research.manifest.parent_snapshot_id != full_snap_path.name:
        raise ValueError("research and full snapshot pointers disagree")
    if dspec["epoch"] == "snapshot":
        metadata = read_snapshot(full_snap_path, verify=False).manifest.source_details
        epoch = EpochConfig.model_validate(metadata["epoch_config"])
    else:
        epoch = load_epoch(REPO_ROOT / "configs", dspec["epoch"])
    camp_root = private_dir / "evo-campaigns" / campaign_id
    default_library = private_dir / "promoted_library" / f"{dataset_key}.json"
    return IndependentEvaluator(
        full_snapshot_path=full_snap_path,
        research_snapshot_id=research.snapshot_id,
        protocol=full_proto,
        epoch=epoch,
        outbox_dir=outbox_dir or (camp_root / "ipc" / "outbox"),
        feedback_dir=feedback_dir or (camp_root / "ipc" / "feedback"),
        owner_private_dir=owner_private_dir or (camp_root / "eval_owner_private"),
        campaigns_root=campaigns_root or camp_root.parent,
        w0_trial_ledger=w0_trial_ledger or (camp_root / "research" / "w0_trials.sqlite3"),
        promoted_library=promoted_library,
        default_promoted_library=default_library,
    )


def main(argv: list[str] | None = None) -> int:
    """Standalone pull-only W1/W2 evaluator CLI (--once or --daemon) and the owner actions.

    Exit codes: 0 done, 1 an evaluation or the daemon loop failed, 2 the ledger binding or the
    configuration refuses this run, 3 another evaluator holds the owner-private directory.
    """
    import argparse
    import signal
    import sys
    import threading

    from qfr_eval.ingest.config import load_epoch

    from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
    from qfh_evo.protocol_card import load_full_protocol

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private", type=Path, default=REPO_ROOT / ".qfh-private")
    parser.add_argument("--dataset", choices=sorted(DATASET_SPECS), default=None)
    parser.add_argument("--campaign-id", default=None)
    parser.add_argument("--full-snapshot", type=Path, default=None)
    parser.add_argument("--protocol-file", type=Path, default=None)
    parser.add_argument("--configs-dir", type=Path, default=REPO_ROOT / "configs")
    parser.add_argument("--epoch-name", default=None)
    parser.add_argument("--outbox-dir", type=Path, default=None)
    parser.add_argument("--feedback-dir", type=Path, default=None)
    parser.add_argument("--owner-private-dir", type=Path, default=None)
    parser.add_argument(
        "--research-snapshot-id",
        default=None,
        help="With explicit paths: the research snapshot every manifest must be bound to.",
    )
    parser.add_argument(
        "--promoted-library",
        type=Path,
        help="Owner JSON with protocol_id, protocol_version and factors mapping IDs to DSL.",
    )
    parser.add_argument(
        "--w0-trial-ledger", type=Path, help="Read-only W0 trial source for this campaign."
    )
    parser.add_argument(
        "--campaigns-root", type=Path, help="Include W0 and official trials from peer campaigns."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--owner-unlock",
        type=Path,
        help="Evaluate one previously confirmed version with a bound owner-private record.",
    )
    mode_group.add_argument(
        "--accept-binding",
        metavar="OWNER_NOTE",
        default=None,
        help=(
            "Owner action: bind this ledger to the active metric code (or bind a ledger that "
            "predates bindings), recording the reason given here."
        ),
    )
    mode_group.add_argument("--once", action="store_true", help="Run one poll pass and exit.")
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        help="Poll Outbox periodically until SIGINT/SIGTERM.",
    )
    parser.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=None,
        help="Daemon poll interval. Default: evaluator.poll_interval_seconds in systems.yaml.",
    )
    args = parser.parse_args(argv)

    if args.dataset and args.campaign_id:
        evaluator = build_campaign_evaluator(
            private_dir=args.private.resolve(),
            dataset_key=args.dataset,
            campaign_id=args.campaign_id,
            promoted_library=args.promoted_library,
            w0_trial_ledger=args.w0_trial_ledger,
            campaigns_root=args.campaigns_root,
            outbox_dir=args.outbox_dir.resolve() if args.outbox_dir else None,
            feedback_dir=args.feedback_dir.resolve() if args.feedback_dir else None,
            owner_private_dir=(
                args.owner_private_dir.resolve() if args.owner_private_dir else None
            ),
        )
    else:
        missing = [
            flag
            for flag, val in (
                ("--full-snapshot", args.full_snapshot),
                ("--protocol-file", args.protocol_file),
                ("--epoch-name", args.epoch_name),
                ("--outbox-dir", args.outbox_dir),
                ("--feedback-dir", args.feedback_dir),
                ("--owner-private-dir", args.owner_private_dir),
            )
            if val is None
        ]
        if missing:
            parser.error(
                "provide (--dataset and --campaign-id) or explicit paths: missing "
                + ", ".join(missing)
            )
        evaluator = IndependentEvaluator(
            full_snapshot_path=args.full_snapshot.resolve(),
            protocol=load_full_protocol(args.protocol_file.resolve()),
            epoch=load_epoch(args.configs_dir.resolve(), args.epoch_name),
            outbox_dir=args.outbox_dir.resolve(),
            feedback_dir=args.feedback_dir.resolve(),
            owner_private_dir=args.owner_private_dir.resolve(),
            research_snapshot_id=args.research_snapshot_id,
            promoted_library=args.promoted_library,
            w0_trial_ledger=args.w0_trial_ledger,
            campaigns_root=args.campaigns_root,
        )

    log = get_event_log("qfh-evo-evaluator", "eval")

    def refused(exc: EvaluatorRefusal) -> int:
        log.error("evaluator_refused", outcome="failed", error_type=type(exc).__name__)
        print(
            json.dumps({"status": "refused", "reason": type(exc).__name__, "error": str(exc)}),
            file=sys.stderr,
        )
        return exc.exit_code

    try:
        if args.owner_unlock is not None:
            with evaluator.exclusive():
                evaluator.evaluate_owner_holdout(args.owner_unlock)
            return 0

        if args.accept_binding is not None:
            with evaluator.exclusive():
                record = evaluator.accept_binding(args.accept_binding)
            print(json.dumps(record, indent=2, sort_keys=True))
            return 0

        if not args.daemon:
            try:
                reports = evaluator.poll_once()
            except EvaluatorRefusal:
                raise
            except Exception as exc:
                # Recorded per candidate in the ledger's evaluation_failures table.
                log.error("evaluator_poll_failed", outcome="failed", exc_info=True)
                print(
                    json.dumps({"status": "failed", "error_type": type(exc).__name__}),
                    file=sys.stderr,
                )
                return 1
            print(json.dumps({"evaluated_count": len(reports), "reports": reports}, indent=2))
            return 0

        stop_event = threading.Event()

        def _stop_handler(_signum: int, _frame: Any) -> None:
            stop_event.set()

        signal.signal(signal.SIGINT, _stop_handler)
        signal.signal(signal.SIGTERM, _stop_handler)

        settings = evaluator.settings
        poll_interval = max(
            settings.min_poll_interval_seconds,
            float(
                settings.poll_interval_seconds
                if args.poll_interval_seconds is None
                else args.poll_interval_seconds
            ),
        )
        exit_code = 0
        # The lock is held for the daemon's whole life, and a ledger bound to something else
        # stops the daemon before it reports ready.
        with evaluator.exclusive():
            evaluator.require_binding()
            evaluator.write_status("ready")
            log.info("evaluator_ready", outcome="ok")
            failures = 0
            try:
                while not stop_event.is_set():
                    try:
                        evaluator.poll_once()
                        failures = 0
                    except EvaluatorRefusal:
                        raise  # Retrying cannot repair a binding or configuration refusal.
                    except Exception:
                        failures += 1
                        log.error(
                            "evaluator_poll_failed",
                            outcome="failed",
                            consecutive_failures=failures,
                            exc_info=True,
                        )
                        if failures >= settings.max_consecutive_poll_failures:
                            exit_code = 1
                            break
                        stop_event.wait(settings.poll_failure_backoff_seconds)
                        continue
                    stop_event.wait(poll_interval)
                if exit_code == 0:
                    try:
                        evaluator.poll_once()
                    except EvaluatorRefusal:
                        raise
                    except Exception:
                        log.error("evaluator_final_poll_failed", outcome="failed", exc_info=True)
                        exit_code = 1
            finally:
                try:
                    evaluator.write_status("stopped")
                except OSError:
                    log.error("evaluator_status_not_written", outcome="failed", exc_info=True)
                log.info("evaluator_stopped", outcome="ok" if exit_code == 0 else "failed")
        return exit_code
    except EvaluatorRefusal as exc:
        return refused(exc)


if __name__ == "__main__":
    raise SystemExit(main())
