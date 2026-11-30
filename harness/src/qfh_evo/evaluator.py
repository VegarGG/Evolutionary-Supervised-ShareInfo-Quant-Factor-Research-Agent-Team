"""Independent evaluator for official factor trials.

Routine polls apply W1 development gates and then sealed W2 confirmation.
Diagnostic feedback comes only from W1. An explicit, owner-private record
opens the holdout for one previously confirmed version. Trial counts come from
read-only W0 ledgers, official evaluations and pending outbox publications.
"""

from __future__ import annotations

import ast
import hashlib
import importlib.metadata
import json
import re
import sqlite3
from bisect import bisect_left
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

from qfh_evo.protocol_card import load_screening_config, validate_factor_fields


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


def compute_evaluator_code_version() -> str:
    """Return a deterministic identifier binding evaluator code + qfr-core package version."""
    qfr_ver = importlib.metadata.version("qfr-core")
    digest = hashlib.sha256()
    for source in (__file__, factor_module.__file__, stats_module.__file__):
        digest.update(Path(source).read_bytes())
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
    ) -> None:
        self.snapshot = read_snapshot(full_snapshot_path, verify=True)
        if self.snapshot.manifest.zone != "full":
            raise ValueError("IndependentEvaluator requires a full-zone snapshot")
        self.protocol = protocol
        self.protocol_version = str(protocol["version"])
        self.protocol_sha256 = hashlib.sha256(canonical_json(protocol).encode("utf-8")).hexdigest()
        self.evaluator_code_version = compute_evaluator_code_version()
        self.epoch = epoch
        self.outbox_dir = outbox_dir
        self.feedback_dir = feedback_dir
        self.owner_private_dir = owner_private_dir
        self.feedback_dir.mkdir(parents=True, exist_ok=True)
        (self.owner_private_dir / "owner_evidence").mkdir(parents=True, mode=0o700, exist_ok=True)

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
        self._init_ledger()

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        import os
        import uuid

        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp_path.write_bytes(data)
            os.replace(tmp_path, path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

    def _init_ledger(self) -> None:
        with self._db() as db:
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
            for col, ddl in (
                ("protocol_id", "TEXT NOT NULL DEFAULT ''"),
                ("protocol_version", "TEXT NOT NULL DEFAULT ''"),
                ("evaluator_code_version", "TEXT NOT NULL DEFAULT ''"),
                ("released_report_json", "TEXT NOT NULL DEFAULT ''"),
            ):
                try:
                    db.execute(f"ALTER TABLE trial_ledger ADD COLUMN {col} {ddl}")
                except sqlite3.OperationalError:
                    pass
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS trial_ledger_no_update "
                "BEFORE UPDATE ON trial_ledger "
                "BEGIN SELECT RAISE(ABORT, 'official trial ledger is append-only'); END"
            )
            db.execute(
                "CREATE TRIGGER IF NOT EXISTS trial_ledger_no_delete "
                "BEFORE DELETE ON trial_ledger "
                "BEGIN SELECT RAISE(ABORT, 'official trial ledger is append-only'); END"
            )

    @contextmanager
    def _db(self):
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
            ledger_outbox = (
                self.outbox_dir
                if path == self.ledger_path.resolve()
                else path.parent.parent / "ipc" / "outbox"
            ).resolve()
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
                if (directory, entry.stem) in accounted:
                    continue
                try:
                    announced = json.loads(entry.read_text(encoding="utf-8"))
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
                except (OSError, ValueError):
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
        """Pull published versions and release sequential development and confirmation verdicts."""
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

        for manifest_file in sorted(self.outbox_dir.glob("cand_*.json")):
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
            cid = manifest["candidate_id"]
            if cid in seen_rows:
                continue
            released = self._evaluate_one(manifest, trial_number=len(seen_rows) + 1)
            seen_rows[cid] = canonical_json(released)
            processed.append(released)
        return processed

    def _evaluate_one(self, manifest: dict[str, Any], trial_number: int) -> dict[str, Any]:
        cid = manifest["candidate_id"]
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
        released_json = canonical_json(released)

        # 3. Record in append-only Official Trial Ledger (including failures & released payload!)
        with self._db() as db:
            db.execute(
                "INSERT INTO trial_ledger (evaluated_at, candidate_id, ast_hash, "
                "canonical_expression, protocol_id, protocol_version, evaluator_code_version, "
                "tier, reason_codes_json, diagnostic_flags_json, "
                "owner_evidence_sha256, released_report_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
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
    """Standalone pull-only W1/W2/W3 evaluator CLI (--once or --daemon)."""
    import argparse
    import signal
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
    mode_group.add_argument("--once", action="store_true", help="Run one poll pass and exit.")
    mode_group.add_argument(
        "--daemon",
        action="store_true",
        help="Poll Outbox periodically until SIGINT/SIGTERM.",
    )
    parser.add_argument("--poll-interval-seconds", type=float, default=0.5)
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
            promoted_library=args.promoted_library,
            w0_trial_ledger=args.w0_trial_ledger,
            campaigns_root=args.campaigns_root,
        )

    if args.owner_unlock is not None:
        evaluator.evaluate_owner_holdout(args.owner_unlock)
        return 0

    if not args.daemon:
        reports = evaluator.poll_once()
        print(json.dumps({"evaluated_count": len(reports), "reports": reports}, indent=2))
        return 0

    stop_event = threading.Event()

    def _stop_handler(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, _stop_handler)
    signal.signal(signal.SIGTERM, _stop_handler)

    poll_interval = max(0.02, float(args.poll_interval_seconds))
    while not stop_event.is_set():
        evaluator.poll_once()
        stop_event.wait(poll_interval)
    evaluator.poll_once()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
