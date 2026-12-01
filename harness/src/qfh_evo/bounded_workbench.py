"""Anti-overfitting Bounded W0 Research Workbench.

Provides two strictly separated capabilities over the W0 research snapshot (BND-06):
1. validate_dsl: Free, unlimited AST compilation, canonicalization, plain-English formula
   explanation, historical-prefix no-lookahead verification, coverage check, and
   40-date behavioral fingerprint deduplication against the ShareInfo Archive.
2. evaluate_w0_bounded: Protocol-locked, quota-capped W0 factor & reference-backtest
   diagnostics returning coarsened/banded metrics, chronological sub-period stability,
   structured DiagnosticFlags, and parent mutation deltas without exposing raw PnL curves
   or manipulable backtest settings.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import yaml
from qfr_core.backtest import BacktestSettings, run_backtest
from qfr_core.contracts import DiagnosticFlag, ReasonCode
from qfr_core.data.panel import DATE
from qfr_core.dsl import DslError, ast_diff, compile_expression
from qfr_core.dsl.catalog import OPERATORS
from qfr_core.dsl.explain import explain
from qfr_core.metrics.factor import FactorMetrics, evaluate_factor
from qfr_core.metrics.fingerprint import Fingerprint, behavioral_similarity
from qfr_core.operators import evaluate
from qfr_core.workbench import Workbench

from qfh_evo.eventlog import EventLog, get_event_log
from qfh_evo.protocol_card import (
    CONFIG_ROOT,
    allowed_factor_fields,
    load_screening_config,
    validate_factor_fields,
)
from qfh_evo.systems import load_systems_config

_BARE_FIELD_RE = re.compile(
    r"(?<![\$A-Za-z0-9_])(close_raw|open|high|low|close|vwap|volume|amount|ret|adv20)\b(?!\s*\()"
)


def normalize_field_sigils(expression: str) -> str:
    """Auto-prefix bare field identifiers (e.g. close -> $close) before canonical parsing."""
    return _BARE_FIELD_RE.sub(r"$\1", expression.strip())


def serialize_fingerprint(fp: Fingerprint) -> dict[str, Any]:
    return {
        "dates": [d.isoformat() for d in fp.dates],
        "instruments": fp.instruments,
        "ranks": [
            [None if not math.isfinite(x) else round(float(x), 4) for x in row]
            for row in fp.ranks.tolist()
        ],
    }


def deserialize_fingerprint(raw: dict[str, Any]) -> Fingerprint:
    arr = np.array(
        [[np.nan if v is None else float(v) for v in row] for row in raw["ranks"]],
        dtype=np.float64,
    )
    return Fingerprint(
        dates=[date.fromisoformat(d) for d in raw["dates"]],
        instruments=list(raw["instruments"]),
        ranks=arr,
    )


def _round_step(val: float | None, step: float) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(round(float(val) / step) * step, 12)


def _net_sharpe_band(sharpe_val: float | None) -> str:
    if sharpe_val is None or not math.isfinite(sharpe_val):
        return "undefined"
    if sharpe_val < 0.0:
        return "<0.0"
    if sharpe_val < 0.5:
        return "0.0..0.5"
    if sharpe_val < 1.0:
        return "0.5..1.0"
    if sharpe_val < 1.5:
        return "1.0..1.5"
    return ">1.5"


def _drawdown_band(dd: float | None) -> str:
    if dd is None or not math.isfinite(dd):
        return "undefined"
    if dd < 0.10:
        return "<10%"
    if dd < 0.20:
        return "10..20%"
    if dd < 0.30:
        return "20..30%"
    return ">30%"


def _cost_drag_band(gross_mean: float | None, net_mean: float | None) -> str:
    if gross_mean is None or net_mean is None or abs(gross_mean) < 1e-9:
        return "undefined"
    if gross_mean <= 0:
        return "negative_gross"
    drag = (gross_mean - net_mean) / abs(gross_mean)
    if drag < 0.25:
        return "low (<25%)"
    if drag <= 0.60:
        return "moderate (25..60%)"
    return "cost_dominated (>60%)"


def compute_diagnostic_flags(
    metrics: FactorMetrics,
    bt_drawdown: float,
    w1_gates: dict[str, Any],
    cov_min: float,
    thresholds: dict[str, Any],
) -> list[str]:
    """Derive deterministic DiagnosticFlags on W0 to guide targeted evolution."""
    flags: list[str] = []
    if metrics.coverage is not None and metrics.coverage < cov_min:
        flags.append(DiagnosticFlag.LOW_COVERAGE.value)
    if metrics.rankic_mean is not None:
        signed_ic = metrics.sign * metrics.rankic_mean
        if signed_ic < 0:
            flags.append(DiagnosticFlag.SIGN_MISMATCH.value)
        elif signed_ic < float(w1_gates["rankic_min"]):
            flags.append(DiagnosticFlag.WEAK_SIGNAL.value)
    else:
        flags.append(DiagnosticFlag.WEAK_SIGNAL.value)

    turnover_max = float(w1_gates["turnover_max"])
    max_turn = max(metrics.top_turnover or 0.0, metrics.bottom_turnover or 0.0)
    if max_turn > turnover_max:
        flags.append(DiagnosticFlag.HIGH_TURNOVER.value)

    if (
        metrics.ls_gross_on_net_dates is not None
        and metrics.ls_net_mean is not None
        and metrics.ls_gross_on_net_dates > 0
        and metrics.ls_net_mean <= 0
    ):
        flags.append(DiagnosticFlag.COST_DOMINATED.value)

    if (
        metrics.min_quantile_size >= thresholds["min_quantile_size"]
        and metrics.monotonicity is not None
        and metrics.monotonicity < thresholds["monotonicity_min"]
    ):
        flags.append(DiagnosticFlag.LOW_MONOTONICITY.value)

    d1 = metrics.decay.get("1")
    d10 = metrics.decay.get("10")
    if (
        d1 is not None
        and d10 is not None
        and metrics.sign * d1 > thresholds["decay_initial_rankic_min"]
        and (metrics.sign * d10) < thresholds["decay_fraction_min"] * (metrics.sign * d1)
    ):
        flags.append(DiagnosticFlag.DECAYS_FAST.value)

    corr_max = float(w1_gates["library_correlation_max"])
    if (
        not metrics.library_correlation.vacuous
        and metrics.library_correlation.max_abs is not None
        and metrics.library_correlation.max_abs > corr_max
    ):
        flags.append(DiagnosticFlag.CROWDED_WITH_LIBRARY.value)

    annual = [metrics.sign * v for v in metrics.yearly_rankic.values() if v is not None]
    if len(annual) >= thresholds["min_years"] and min(annual) <= 0:
        flags.append(DiagnosticFlag.UNSTABLE_YEARLY.value)

    if bt_drawdown > thresholds["drawdown_max"]:
        flags.append(DiagnosticFlag.HIGH_DRAWDOWN.value)

    return flags


def compute_w0_fitness(
    *,
    oriented_t: float | None,
    fold_positive_share: float,
    net_sharpe: float | None,
    daily_turnover: float,
    daily_cost_bps: float,
    max_corr: float,
    complexity: int,
    weights: dict[str, Any],
) -> float:
    """Compare horizons on HAC significance, purged chronological folds and daily costs."""
    significance = math.tanh(oriented_t / weights["nw_t_scale"]) if oriented_t is not None else -1
    net = math.tanh(net_sharpe / weights["net_sharpe_scale"]) if net_sharpe is not None else -1
    return (
        weights["nw_t_weight"] * significance
        + weights["fold_weight"] * (2 * fold_positive_share - 1)
        + weights["net_sharpe_weight"] * net
        - weights["daily_turnover_weight"] * daily_turnover
        - weights["daily_cost_bps_weight"] * daily_cost_bps
        - weights["correlation_weight"] * max(0.0, max_corr - weights["correlation_free"])
        - weights["complexity_weight"] * max(0, complexity - weights["complexity_free"])
    )


def _fold_rankics(
    signed_rankic: np.ndarray,
    horizon: int,
    folds: int,
    min_observations: int,
    min_nonoverlapping_labels: int,
) -> list[float | None]:
    """Use only decisions whose full forward holding interval ends inside each fold."""
    means = []
    for block in np.array_split(signed_rankic, folds):
        purged = block[: max(len(block) - horizon - 1, 0)]
        indices = np.flatnonzero(np.isfinite(purged))
        next_start = nonoverlapping = 0
        for i in indices:
            if i >= next_start:
                nonoverlapping += 1
                next_start = i + horizon
        enough = len(indices) >= min_observations and nonoverlapping >= min_nonoverlapping_labels
        means.append(float(purged[indices].mean()) if enough else None)
    return means


def _pid_alive(pid: object) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class BoundedWorkbench:
    """Warm, quota-guarded W0 research engine over a verified research snapshot."""

    def __init__(
        self,
        research_snapshot_path: Path,
        public_card: dict[str, Any],
        ledger_db_path: Path,
        *,
        max_evals_per_worker: int | None = None,
        max_evals_per_generation: int | None = None,
        max_evals_per_campaign: int | None = None,
        max_validates_per_worker: int | None = None,
        max_validates_per_generation: int | None = None,
        stale_pending_seconds: float | None = None,
        pending_wait_seconds: float | None = None,
        log: EventLog | None = None,
    ) -> None:
        limits = load_systems_config().campaign
        self._log = log or get_event_log("qfh-evo-workbench", "research")
        self._instance_token = uuid.uuid4().hex
        self._compare_warned: set[tuple[str, str]] = set()
        self.max_validates_per_worker = (
            limits.max_validate_calls_per_worker
            if max_validates_per_worker is None
            else int(max_validates_per_worker)
        )
        self.max_validates_per_generation = (
            limits.max_validate_calls_per_generation
            if max_validates_per_generation is None
            else int(max_validates_per_generation)
        )
        self.stale_pending_seconds = (
            limits.stale_pending_w0_seconds
            if stale_pending_seconds is None
            else float(stale_pending_seconds)
        )
        self.pending_wait_seconds = (
            limits.pending_w0_wait_seconds
            if pending_wait_seconds is None
            else float(pending_wait_seconds)
        )
        self.pending_poll_seconds = limits.pending_w0_poll_seconds
        self.wb = Workbench(research_snapshot_path, public_card)
        self.protocol = public_card["protocol"]
        self.screening = load_screening_config()
        default_policy = yaml.safe_load(
            (CONFIG_ROOT / "release_policies/default_v1.yaml").read_text()
        )
        policy = public_card.get("policy", {})
        self.rounding = default_policy["rounding"] | policy.get("rounding", {})
        self.t_buckets = policy.get("t_buckets", default_policy["t_buckets"])
        if any(step <= 0 for step in self.rounding.values()):
            raise ValueError("release rounding steps must be positive")
        self.ledger_db_path = ledger_db_path
        budget = yaml.safe_load((CONFIG_ROOT / "evo/roles.yaml").read_text())["stage_a_budget"]
        self.max_evals_per_worker = (
            budget["worker_w0_eval_quota"] if max_evals_per_worker is None else max_evals_per_worker
        )
        self.max_evals_per_generation = (
            budget["generation_w0_eval_quota"]
            if max_evals_per_generation is None
            else max_evals_per_generation
        )
        self.max_evals_per_campaign = (
            budget["campaign_w0_eval_quota"]
            if max_evals_per_campaign is None
            else max_evals_per_campaign
        )
        self.ledger_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        # Claims left pending by a process that died are closed before any new claim is taken.
        self.sweep_stale_pending()

        first, last = self.wb.market.window(self.wb.window.start, self.wb.window.end)
        self._w0_dates: list[date] = self.wb.market.dates[first : last + 1]

    def _t_bucket(self, value: float | None) -> str:
        if value is None:
            return "undefined"
        for index, bound in enumerate(self.t_buckets):
            if value < bound:
                if index == 0:
                    return f"below_{bound:g}"
                return f"{self.t_buckets[index - 1]:g}_to_{bound:g}"
        return f"at_least_{self.t_buckets[-1]:g}"

    def _init_db(self) -> None:
        with self._db() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS w0_trial_ledger ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "at TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "worker_id TEXT NOT NULL, "
                "ast_hash TEXT NOT NULL, "
                "canonical_expression TEXT NOT NULL, "
                "expected_sign INTEGER NOT NULL, "
                "horizon_days INTEGER NOT NULL, "
                "cache_key TEXT NOT NULL, "
                "state TEXT NOT NULL DEFAULT 'completed', "
                "result_json TEXT NOT NULL)"
            )
            # Ledgers written before these columns existed gain them here. The column list is
            # read first, so no database error has to be swallowed to make this repeatable.
            columns = {row[1] for row in db.execute("PRAGMA table_info(w0_trial_ledger)")}
            if "state" not in columns:
                db.execute(
                    "ALTER TABLE w0_trial_ledger ADD COLUMN state TEXT NOT NULL DEFAULT 'completed'"
                )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_w0_worker ON w0_trial_ledger(worker_id, cache_key)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_w0_gen ON w0_trial_ledger(generation, ast_hash)"
            )
            # A pending claim holds its (worker, generation, cache key) identity in claim_key.
            # The unique index makes a second identical pending claim impossible. The column is
            # NULL on every finished row and on rows written before it existed.
            if "claim_key" not in columns:
                db.execute("ALTER TABLE w0_trial_ledger ADD COLUMN claim_key TEXT")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_w0_claim_key ON w0_trial_ledger(claim_key)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS validate_calls ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "at TEXT NOT NULL, "
                "generation INTEGER NOT NULL, "
                "worker_id TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_validate_calls "
                "ON validate_calls(generation, worker_id)"
            )

    @contextmanager
    def _db(self):
        conn = sqlite3.connect(self.ledger_db_path, timeout=30)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _pending_is_stale(self, at: str, result_json: str, now: datetime) -> bool | None:
        """True when a pending claim may be closed, False while it is live.

        None marks a reservation written before claims recorded their snapshot. Those rows are
        left exactly as they are: the evaluator counts an empty pending row as one W0 look.
        """
        try:
            doc = json.loads(result_json) if result_json else None
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or not doc.get("snapshot_id"):
            return None
        try:
            age = (now - datetime.fromisoformat(at)).total_seconds()
        except (TypeError, ValueError):
            return True
        if age >= self.stale_pending_seconds:
            return True
        claim = doc.get("_claim")
        if not isinstance(claim, dict):
            return False
        if claim.get("owner") == self._instance_token:
            return False
        return not _pid_alive(claim.get("pid"))

    @staticmethod
    def _abandon_claim(db: sqlite3.Connection, trial_id: int, result_json: str, at: str) -> None:
        try:
            doc = json.loads(result_json)
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            doc = {}
        doc["_abandoned"] = {"at": at, "reason": "stale_pending_claim"}
        db.execute(
            "UPDATE w0_trial_ledger SET state='abandoned', claim_key=NULL, result_json=? "
            "WHERE id=? AND state='pending'",
            (json.dumps(doc, sort_keys=True), trial_id),
        )

    def sweep_stale_pending(self) -> list[dict[str, Any]]:
        """Close pending W0 claims whose process is gone or that outlived the stale limit.

        A closed claim becomes `abandoned`. It keeps its snapshot id and keeps counting toward
        the worker, generation and campaign quotas, because the look may have happened.
        """
        now = datetime.now(UTC)
        swept: list[dict[str, Any]] = []
        legacy = 0
        with self._db() as db:
            rows = db.execute(
                "SELECT id, at, generation, worker_id, ast_hash, result_json "
                "FROM w0_trial_ledger WHERE state='pending' ORDER BY id"
            ).fetchall()
            for trial_id, at, generation, worker_id, ast_hash, raw in rows:
                stale = self._pending_is_stale(at, raw, now)
                if stale is None:
                    legacy += 1
                    continue
                if not stale:
                    continue
                self._abandon_claim(db, int(trial_id), raw, now.isoformat())
                swept.append(
                    {
                        "trial_id": int(trial_id),
                        "generation": int(generation),
                        "worker_id": str(worker_id),
                        "ast_hash": str(ast_hash),
                    }
                )
        for item in swept:
            self._log.warning(
                "w0_pending_claim_abandoned",
                generation_id=item["generation"],
                outcome="failed",
                state="abandoned",
                trial_id=item["trial_id"],
                worker_id=item["worker_id"],
                ast_hash=item["ast_hash"],
            )
        if legacy:
            self._log.info("w0_legacy_pending_reservations_kept", outcome="skipped", count=legacy)
        return swept

    def _wait_for_claim(self, trial_id: int, deadline: float) -> bool:
        """Wait until another request's identical pending claim is finished."""
        while True:
            with closing(sqlite3.connect(self.ledger_db_path, timeout=30)) as conn:
                row = conn.execute(
                    "SELECT state FROM w0_trial_ledger WHERE id=?", (trial_id,)
                ).fetchone()
            if row is None or row[0] != "pending":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.pending_poll_seconds)

    def validate_quota_status(self, worker_id: str, generation: int) -> dict[str, int]:
        with self._db() as db:
            worker_used, generation_used = self._validate_counts(db, worker_id, generation)
        return {
            "worker_used": worker_used,
            "worker_max": self.max_validates_per_worker,
            "generation_used": generation_used,
            "generation_max": self.max_validates_per_generation,
        }

    @staticmethod
    def _validate_counts(
        db: sqlite3.Connection, worker_id: str, generation: int
    ) -> tuple[int, int]:
        worker_used = db.execute(
            "SELECT COUNT(*) FROM validate_calls WHERE generation=? AND worker_id=?",
            (generation, worker_id),
        ).fetchone()[0]
        generation_used = db.execute(
            "SELECT COUNT(*) FROM validate_calls WHERE generation=?", (generation,)
        ).fetchone()[0]
        return int(worker_used), int(generation_used)

    def claim_validate_call(self, worker_id: str, generation: int) -> dict[str, Any] | None:
        """Count one free validate_dsl call. Returns None when admitted, else the refusal.

        validate_dsl charges no W0 quota, but every call still runs the expression over the W0
        panel and compares it with the archive, so it is rate limited per worker and per
        generation. The count and the insert share one transaction.
        """
        with self._db() as db:
            worker_used, generation_used = self._validate_counts(db, worker_id, generation)
            for scope, used, limit in (
                ("worker", worker_used, self.max_validates_per_worker),
                ("generation", generation_used, self.max_validates_per_generation),
            ):
                if used >= limit:
                    return {
                        "valid": False,
                        "reason_code": f"VALIDATE_{scope.upper()}_LIMIT_EXHAUSTED",
                        "error": (
                            f"The {scope} limit of {limit} validate_dsl calls in generation "
                            f"{generation} is used up."
                        ),
                    }
            db.execute(
                "INSERT INTO validate_calls (at, generation, worker_id) VALUES (?,?,?)",
                (datetime.now(UTC).isoformat(), generation, worker_id),
            )
        return None

    def has_worker_evaluated(
        self,
        worker_id: str,
        ast_hash: str,
        expected_sign: int | None = None,
        horizon_days: int | None = None,
    ) -> dict[str, Any] | None:
        with self._db() as db:
            if expected_sign is not None and horizon_days is not None:
                row = db.execute(
                    "SELECT result_json FROM w0_trial_ledger "
                    "WHERE worker_id=? AND ast_hash=? AND expected_sign=? AND horizon_days=? "
                    "AND state='completed' ORDER BY id DESC LIMIT 1",
                    (worker_id, ast_hash, expected_sign, horizon_days),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT result_json FROM w0_trial_ledger "
                    "WHERE worker_id=? AND ast_hash=? AND state='completed' "
                    "ORDER BY id DESC LIMIT 1",
                    (worker_id, ast_hash),
                ).fetchone()
            return json.loads(row[0]) if row else None

    def _quota_scopes(self, db, worker_id: str, generation: int, cache_key: str | None):
        scopes = (
            ("worker", self.max_evals_per_worker, "WHERE worker_id=?", (worker_id,)),
            ("generation", self.max_evals_per_generation, "WHERE generation=?", (generation,)),
            ("campaign", self.max_evals_per_campaign, "", ()),
        )
        for scope, limit, where, bindings in scopes:
            used, known = db.execute(
                f"SELECT COUNT(DISTINCT cache_key), MAX(cache_key=?) FROM w0_trial_ledger {where}",
                (cache_key, *bindings),
            ).fetchone()
            yield scope, limit, used, bool(known)

    def quota_status(self, worker_id: str, generation: int) -> dict[str, int]:
        result = {}
        with self._db() as db:
            for scope, limit, used, _ in self._quota_scopes(db, worker_id, generation, None):
                result[f"{scope}_used"] = used
                result[f"{scope}_max"] = limit
                result[f"{scope}_remaining"] = max(0, limit - used)
        result["cumulative_unique_w0_trials"] = result["campaign_used"]
        return result

    def _prefix_no_lookahead_check(self, tree) -> tuple[bool, str | None]:
        """Re-evaluate the actual historical panel at spaced cutoffs, including warmup rows."""
        screening = self.protocol.get("screening", {})
        tol = float(screening.get("prefix_tolerance", 1e-9))
        # Use interior W0 dates with a nonempty future suffix at every probe.
        dates = self._w0_dates
        count = min(int(screening["prefix_probe_dates"]), len(dates) - 1)
        if count < 1:
            raise ValueError("prefix checking requires at least one probe and two W0 dates")
        indices = np.linspace(0, len(dates) - 1, count + 2, dtype=int)[1:-1]
        base_series = evaluate(self.wb.panel, tree, self.wb.eligibility)
        for i in indices:
            prefix = self.wb.panel[DATE] <= dates[i]
            truncated = evaluate(self.wb.panel.filter(prefix), tree, self.wb.eligibility)
            if not np.allclose(
                base_series.filter(prefix).to_numpy(),
                truncated.to_numpy(),
                rtol=0,
                atol=tol,
                equal_nan=True,
            ):
                return False, ReasonCode.LOOKAHEAD_DETECTED.value
        return True, None

    def validate_dsl(
        self,
        expression: str,
        expected_sign: Literal[1, -1] = 1,
        horizon_days: int = 5,
        archive_fingerprints: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Free, unlimited syntax, complexity, lookahead, coverage & dedup check."""
        if expected_sign not in (-1, 1):
            return {
                "valid": False,
                "reason_code": "SCHEMA_INVALID",
                "error": "expected_sign must be 1 or -1",
            }
        if horizon_days not in (1, 5, 10, 20):
            return {
                "valid": False,
                "reason_code": "SCHEMA_INVALID",
                "error": "horizon_days must be one of [1, 5, 10, 20]",
            }
        normalized = normalize_field_sigils(expression)
        try:
            compiled = compile_expression(normalized, self.wb.limits)
            validate_factor_fields(compiled.analysis.fields, self.protocol)
        except DslError as exc:
            return {
                "valid": False,
                "reason_code": exc.code.value,
                "error": exc.message,
                "syntax_tip": "Fields start with $ and must be permitted by this protocol. "
                "Time-series windows must be allowed integers: "
                + str(list(self.wb.limits.windows)),
                "allowed_fields": [f"${f}" for f in sorted(allowed_factor_fields(self.protocol))],
                "operators": {
                    name: {"kind": spec.kind, "params": list(spec.params)}
                    for name, spec in sorted(OPERATORS.items())
                },
            }

        canonical_expr = compiled.analysis.canonical
        ast_hash = compiled.analysis.canonical_hash
        ok_lookahead, la_err = self._prefix_no_lookahead_check(compiled.tree)
        if not ok_lookahead:
            return {
                "valid": False,
                "reason_code": la_err,
                "error": "Expression changed when evaluated using only the historical prefix.",
            }

        mat, analysis = self.wb.values(canonical_expr)
        first, last = self.wb.market.window(self.wb.window.start, self.wb.window.end)
        w0_mat = mat[first : last + 1]
        w0_elig = self.wb.market.eligible[first : last + 1]
        elig_counts = w0_elig.sum(axis=1)
        valid_counts = (w0_elig & np.isfinite(w0_mat)).sum(axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            cov_rows = np.where(elig_counts > 0, valid_counts / elig_counts, np.nan)
        coverage = float(np.nanmean(cov_rows)) if np.isfinite(cov_rows).any() else 0.0

        cov_min = float(self.protocol.get("screening", {}).get("coverage_min", 0.75))
        if coverage < cov_min:
            return {
                "valid": False,
                "reason_code": ReasonCode.LOW_COVERAGE.value,
                "error": (
                    f"Coverage is below protocol minimum {cov_min:.2f}. "
                    "Reduce lookback window or avoid sparse conditionals."
                ),
                "canonical_expression": canonical_expr,
                "coverage": _round_step(coverage, self.rounding["shares"]),
            }

        with warnings_suppressed():
            spread = np.nanstd(np.where(w0_elig, w0_mat, np.nan), axis=1)
        degen_frac = float(np.mean(~(spread > 1e-12)))
        degen_max = float(
            self.protocol.get("screening", {}).get("degenerate_date_fraction_max", 0.15)
        )
        if degen_frac > degen_max:
            return {
                "valid": False,
                "reason_code": ReasonCode.DEGENERATE.value,
                "error": (
                    f"Fraction of dates with constant cross-sections exceeds {degen_max:.1%}."
                ),
                "canonical_expression": canonical_expr,
            }

        fp = self.wb.fingerprint(canonical_expr)
        dedup_min = float(self.protocol.get("dedup", {}).get("behavioral_similarity_min", 0.95))
        max_sim = 0.0
        nearest_id: str | None = None
        unverified: list[str] = []
        for cid, raw_fp in (archive_fingerprints or {}).items():
            try:
                other_fp = deserialize_fingerprint(raw_fp)
                sim = behavioral_similarity(fp, other_fp)
                if sim is not None and math.isfinite(sim) and sim > max_sim:
                    max_sim = sim
                    nearest_id = cid
            except Exception as exc:
                # The archive repeats this comparison inside its insert transaction and
                # refuses the candidate there. Here it is reported, not hidden.
                unverified.append(cid)
                key = (cid, type(exc).__name__)
                if key not in self._compare_warned:
                    self._compare_warned.add(key)
                    self._log.warning(
                        "w0_fingerprint_compare_failed",
                        candidate_id=cid,
                        outcome="skipped",
                        exc_info=True,
                        ast_hash=ast_hash,
                    )

        return {
            "valid": True,
            "canonical_expression": canonical_expr,
            "ast_hash": ast_hash,
            "explanation": explain(compiled.tree, analysis).summary,
            "analysis": analysis.model_dump(mode="json"),
            "coverage": _round_step(coverage, self.rounding["shares"]),
            "is_near_duplicate": max_sim >= dedup_min,
            "nearest_candidate_id": nearest_id,
            "max_fingerprint_similarity": _round_step(max_sim, self.rounding["correlations"]),
            "unverified_fingerprint_ids": sorted(unverified),
            "_fingerprint": serialize_fingerprint(fp),
        }

    def evaluate_w0_bounded(
        self,
        *,
        worker_id: str,
        generation: int,
        expression: str,
        expected_sign: Literal[1, -1] = 1,
        horizon_days: int = 5,
        parent_record: dict[str, Any] | None = None,
        parent_ids: tuple[str, ...] = (),
        archive_expressions: dict[str, str] | None = None,
        archive_fingerprints: dict[str, dict[str, Any]] | None = None,
        precritic_screen: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Quota-guarded, coarsened W0 factor + locked-backtest diagnostic evaluation."""
        val = self.validate_dsl(
            expression,
            expected_sign=expected_sign,
            horizon_days=horizon_days,
            archive_fingerprints=archive_fingerprints,
        )
        if not val["valid"]:
            return {"ok": False, "quota_charged": False, **val}

        canonical_expr = val["canonical_expression"]
        ast_hash = val["ast_hash"]
        cache_key = f"{ast_hash}:s{expected_sign}:h{horizon_days}"

        lineage = list(parent_ids) or ([parent_record["candidate_id"]] if parent_record else [])
        # A score depends on the archive, lineage and policy even when the statistical
        # trial is identical. Only reuse diagnostics under the same evaluation context.
        context = hashlib.sha256(
            json.dumps(
                [
                    lineage,
                    archive_expressions or {},
                    archive_fingerprints or {},
                    self.wb.snapshot.snapshot_id,
                    self.protocol,
                    self.screening,
                    self.rounding,
                    self.t_buckets,
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        claim_key = f"{worker_id}|{generation}|{cache_key}"
        deadline = time.monotonic() + self.pending_wait_seconds
        while True:
            cached_row = None
            trial_id: int | None = None
            wait_id: int | None = None
            with self._db() as db:
                cached = db.execute(
                    "SELECT result_json FROM w0_trial_ledger "
                    "WHERE worker_id=? AND cache_key=? AND generation=? AND state='completed' "
                    "ORDER BY id DESC LIMIT 1",
                    (worker_id, cache_key, generation),
                ).fetchone()
                if cached and json.loads(cached[0]).get("_context") == context:
                    cached_row = cached[0]
                else:
                    # One live pending claim per (worker, generation, cache key). A second
                    # identical request waits for the first instead of computing it again.
                    live = db.execute(
                        "SELECT id, at, result_json FROM w0_trial_ledger "
                        "WHERE claim_key=? AND state='pending'",
                        (claim_key,),
                    ).fetchone()
                    now = datetime.now(UTC)
                    stale = live is not None and (
                        self._pending_is_stale(live[1], live[2], now) is not False
                    )
                    if live is not None and stale:
                        self._abandon_claim(db, int(live[0]), live[2], now.isoformat())
                        self._log.warning(
                            "w0_pending_claim_abandoned",
                            generation_id=generation,
                            outcome="failed",
                            state="abandoned",
                            trial_id=int(live[0]),
                            worker_id=worker_id,
                            ast_hash=ast_hash,
                        )
                        live = None
                    if live is not None:
                        wait_id = int(live[0])
                    else:
                        for scope, limit, used, known in self._quota_scopes(
                            db, worker_id, generation, cache_key
                        ):
                            if not known and used >= limit:
                                return {
                                    "ok": False,
                                    "reason_code": f"W0_{scope.upper()}_QUOTA_EXHAUSTED",
                                    "error": (
                                        f"The {scope} quota of {limit} W0 trials is exhausted."
                                    ),
                                }

                        cur = db.execute(
                            "INSERT INTO w0_trial_ledger "
                            "(at, generation, worker_id, ast_hash, canonical_expression, "
                            "expected_sign, horizon_days, cache_key, state, result_json, "
                            "claim_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                now.isoformat(),
                                generation,
                                worker_id,
                                ast_hash,
                                canonical_expr,
                                expected_sign,
                                horizon_days,
                                cache_key,
                                "pending",
                                json.dumps(
                                    {
                                        "snapshot_id": self.wb.snapshot.snapshot_id,
                                        "_context": context,
                                        "_claim": {
                                            "owner": self._instance_token,
                                            "pid": os.getpid(),
                                        },
                                    },
                                    sort_keys=True,
                                ),
                                claim_key,
                            ),
                        )
                        assert cur.lastrowid is not None
                        trial_id = int(cur.lastrowid)
            if wait_id is None:
                break
            if not self._wait_for_claim(wait_id, deadline):
                self._log.warning(
                    "w0_pending_claim_wait_timeout",
                    generation_id=generation,
                    outcome="failed",
                    trial_id=wait_id,
                    worker_id=worker_id,
                    ast_hash=ast_hash,
                )
                return {
                    "ok": False,
                    "quota_charged": False,
                    "reason_code": "W0_EVALUATION_IN_PROGRESS",
                    "error": (
                        "An identical W0 evaluation by this worker is still running. "
                        "Wait for its result instead of repeating the call."
                    ),
                }
            # The first claim finished: the next pass reuses its result, or claims if it failed.

        def public_result(measured: dict[str, Any]) -> dict[str, Any]:
            out = {k: v for k, v in measured.items() if not k.startswith("_")}
            if precritic_screen is not None:
                out["precritic_screen"] = precritic_screen(measured)
            out["quota"] = self.quota_status(worker_id, generation)
            return out

        if cached_row is not None:
            return {**public_result(json.loads(cached_row)), "quota_reused": True}

        assert trial_id is not None
        try:
            mat, analysis = self.wb.values(canonical_expr)
            other_mats: dict[str, np.ndarray] = {}
            uncomputed: list[str] = []
            for cid, expr in (archive_expressions or {}).items():
                if cid not in lineage:
                    try:
                        other_mats[cid] = self.wb.values(expr)[0]
                    except Exception:
                        # The archive factor drops out of the correlation check. The result
                        # names it, so the gap is visible to the worker and the Critic.
                        uncomputed.append(cid)
                        self._log.warning(
                            "w0_archive_factor_uncomputable",
                            candidate_id=cid,
                            generation_id=generation,
                            outcome="skipped",
                            exc_info=True,
                            trial_id=trial_id,
                            worker_id=worker_id,
                        )

            settings = self.wb.settings.model_copy(update={"primary_horizon": horizon_days})
            eval_res = evaluate_factor(
                mat,
                self.wb.market,
                self.wb.window.start,
                self.wb.window.end,
                expected_sign,
                settings,
                other_mats,
            )
            m = eval_res.metrics

            bt_settings = BacktestSettings.from_protocol(self.protocol, None, None)
            bt = run_backtest(
                expected_sign * mat,
                self.wb.market,
                self.wb.window.start,
                self.wb.window.end,
                bt_settings,
            ).metrics

            weights = self.screening["fitness"]
            signed_series = expected_sign * eval_res.series.rank_ic
            folds = _fold_rankics(
                signed_series,
                horizon_days,
                weights["folds"],
                weights["fold_min_observations"],
                weights["fold_min_nonoverlapping_labels"],
            )
            pos_blocks = sum(v is not None and v > 0 for v in folds)
            total_blocks = len(folds)
            fold_positive_share = pos_blocks / total_blocks
            split_consistent = pos_blocks == total_blocks

            flags = compute_diagnostic_flags(
                m,
                bt.max_drawdown,
                self.protocol["gates"]["w1_factor"],
                self.protocol["screening"]["coverage_min"],
                self.screening["diagnostic_flags"],
            )

            signed_ic = expected_sign * m.rankic_mean if m.rankic_mean is not None else None
            signed_ir = expected_sign * m.rankic_ir if m.rankic_ir is not None else None
            signed_t = expected_sign * m.rankic_t_nw if m.rankic_t_nw is not None else None
            turns = (m.top_turnover, m.bottom_turnover)
            max_turn = max(turns) if None not in turns else None
            max_corr = m.library_correlation.max_abs
            # Both legs of the staggered cohort turn over once per holding interval.
            daily_turn = max_turn / horizon_days if max_turn is not None else 1.0
            daily_cost_bps = (
                2
                * settings.ls_cost_bps_per_side
                * sum(t if t is not None else 1.0 for t in turns)
                / horizon_days
            )
            fitness = compute_w0_fitness(
                oriented_t=signed_t,
                fold_positive_share=fold_positive_share,
                net_sharpe=m.ls_net_sharpe,
                daily_turnover=daily_turn,
                daily_cost_bps=daily_cost_bps,
                max_corr=max_corr if max_corr is not None else (0 if not other_mats else 1),
                complexity=analysis.complexity,
                weights=weights,
            )
            steps = self.rounding

            parent_delta: dict[str, Any] | None = None
            if parent_record is not None:
                p_diag = parent_record.get("w0_diagnostics", {})
                p_sig = p_diag.get("signal", {})
                p_exec = p_diag.get("execution_banded", {})
                p_flags = set(p_diag.get("diagnostic_flags", []))
                cur_flags = set(flags)
                try:
                    p_tree = compile_expression(
                        parent_record["canonical_expression"], self.wb.limits
                    ).tree
                    c_tree = compile_expression(canonical_expr, self.wb.limits).tree
                    edits = ast_diff(p_tree, c_tree)
                except Exception:
                    edits = None
                    self._log.warning(
                        "w0_parent_ast_diff_failed",
                        candidate_id=parent_record.get("candidate_id"),
                        generation_id=generation,
                        outcome="skipped",
                        exc_info=True,
                        trial_id=trial_id,
                        worker_id=worker_id,
                    )
                parent_delta = {
                    "parent_id": parent_record["candidate_id"],
                    "ast_diff": edits,
                    "delta_signed_rankic": _round_step(
                        signed_ic - p_sig["signed_rankic_mean"]
                        if signed_ic is not None and p_sig.get("signed_rankic_mean") is not None
                        else None,
                        steps["rankic"],
                    ),
                    "delta_turnover": _round_step(
                        max_turn - p_exec["turnover"]
                        if max_turn is not None and p_exec.get("turnover") is not None
                        else None,
                        steps["shares"],
                    ),
                    "delta_w0_fitness": _round_step(
                        fitness - float(parent_record["w0_fitness"]), steps["fitness"]
                    ),
                    "flags_resolved": sorted(p_flags - cur_flags),
                    "flags_added": sorted(cur_flags - p_flags),
                }

            payload: dict[str, Any] = {
                "ok": True,
                "visibility": "research_non_official",
                "window": "W0",
                "snapshot_id": self.wb.snapshot.snapshot_id,
                "canonical_expression": canonical_expr,
                "ast_hash": ast_hash,
                "explanation": val["explanation"],
                "expected_sign": expected_sign,
                "horizon_days": horizon_days,
                "complexity": {
                    "nodes": analysis.nodes,
                    "depth": analysis.depth,
                    "fields": list(analysis.fields),
                    "max_lookback_days": analysis.max_lookback_days,
                    "complexity": analysis.complexity,
                },
                "signal": {
                    "signed_rankic_mean": _round_step(signed_ic, steps["rankic"]),
                    "signed_rankic_ir": _round_step(signed_ir, steps["ir"]),
                    "rankic_t_bucket": self._t_bucket(signed_t),
                    "monotonicity": _round_step(m.monotonicity, steps["correlations"]),
                    "hit_ratio": _round_step(m.hit_ratio, steps["shares"]),
                    "size_neutral_signed_rankic": _round_step(
                        expected_sign * m.size_neutral_rankic
                        if m.size_neutral_rankic is not None
                        else None,
                        steps["rankic"],
                    ),
                    "coverage": _round_step(m.coverage, steps["shares"]),
                    "decay_signed_rankic": {
                        k: _round_step(
                            expected_sign * v if v is not None else None, steps["rankic"]
                        )
                        for k, v in m.decay.items()
                    },
                },
                "stability": {
                    "w0_early_signed_rankic": _round_step(folds[0], steps["rankic"]),
                    "w0_late_signed_rankic": _round_step(folds[-1], steps["rankic"]),
                    "subperiod_positive_blocks": f"{pos_blocks}/{total_blocks}",
                    "split_consistent": split_consistent,
                },
                "execution_banded": {
                    "turnover": _round_step(max_turn, steps["shares"]),
                    "avg_holding_days": _round_step(bt.average_holding_days, steps["holding_days"]),
                    "net_sharpe_band": _net_sharpe_band(_round_step(bt.sharpe, steps["sharpe"])),
                    "reference_information_ratio": _round_step(bt.information_ratio, steps["ir"]),
                    "horizon_top_net_excess_ir": _round_step(m.top_net_excess_ir, steps["ir"]),
                    "ls_net_sharpe_band": _net_sharpe_band(
                        _round_step(m.ls_net_sharpe, steps["sharpe"])
                    ),
                    "max_drawdown_band": _drawdown_band(bt.max_drawdown),
                    "cost_drag_band": _cost_drag_band(m.ls_gross_on_net_dates, m.ls_net_mean),
                },
                "orthogonality": {
                    "max_archive_corr": _round_step(max_corr, steps["correlations"]),
                    "most_correlated_id": m.library_correlation.argmax,
                    "max_fingerprint_similarity": val["max_fingerprint_similarity"],
                    "nearest_fingerprint_id": val["nearest_candidate_id"],
                    "is_near_duplicate": val["is_near_duplicate"],
                    "unverified_fingerprint_ids": val["unverified_fingerprint_ids"],
                    "uncomputed_archive_ids": sorted(uncomputed),
                },
                "diagnostic_flags": flags,
                "w0_fitness": _round_step(fitness, steps["fitness"]),
                "parent_ids": lineage,
                "_context": context,
                "_screening": {
                    "signed_rankic_mean": signed_ic,
                    "signed_rankic_ir": signed_ir,
                    "rankic_t_nw": signed_t,
                    "turnover": max_turn,
                    "coverage": m.coverage,
                    "split_consistent": split_consistent,
                    "fold_positive_share": fold_positive_share,
                    "reference_information_ratio": bt.information_ratio,
                    "horizon_top_net_excess_ir": m.top_net_excess_ir,
                    "ls_net_sharpe": m.ls_net_sharpe,
                    "w0_fitness": fitness,
                },
                "parent_delta": parent_delta,
                "_fingerprint": val["_fingerprint"],
            }
        except BaseException:
            with self._db() as db:
                db.execute(
                    "UPDATE w0_trial_ledger SET state='failed', claim_key=NULL "
                    "WHERE id=? AND state='pending'",
                    (trial_id,),
                )
            self._log.error(
                "w0_evaluation_failed",
                generation_id=generation,
                outcome="failed",
                exc_info=True,
                trial_id=trial_id,
                worker_id=worker_id,
                ast_hash=ast_hash,
            )
            raise

        with self._db() as db:
            db.execute(
                "UPDATE w0_trial_ledger SET state='completed', claim_key=NULL, result_json=? "
                "WHERE id=?",
                (json.dumps(payload, sort_keys=True), trial_id),
            )
        return public_result(payload)


@contextmanager
def warnings_suppressed():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        yield
