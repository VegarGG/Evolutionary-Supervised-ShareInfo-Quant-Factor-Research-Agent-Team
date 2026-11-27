"""Anti-overfitting Bounded W0 Research Workbench.

Provides two strictly separated capabilities over the W0 research snapshot (BND-06):
1. validate_dsl: Free, unlimited AST compilation, canonicalization, plain-English formula
   explanation, prefix-perturbation no-lookahead verification, coverage check, and
   40-date behavioral fingerprint deduplication against the ShareInfo Archive.
2. evaluate_w0_bounded: Protocol-locked, quota-capped W0 factor & reference-backtest
   diagnostics returning coarsened/banded metrics, chronological sub-period stability,
   structured DiagnosticFlags, and parent mutation deltas without exposing raw PnL curves
   or manipulable backtest settings.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import polars as pl
from qfr_core.backtest import BacktestSettings, run_backtest
from qfr_core.contracts import DiagnosticFlag, ReasonCode
from qfr_core.data.panel import DATE, MARKET_FIELDS
from qfr_core.dsl import DslError, ast_diff, compile_expression
from qfr_core.dsl.catalog import FIELD_COLUMNS, OPERATORS
from qfr_core.dsl.explain import explain
from qfr_core.metrics.factor import FactorMetrics, evaluate_factor
from qfr_core.metrics.fingerprint import Fingerprint, behavioral_similarity
from qfr_core.operators import evaluate
from qfr_core.workbench import Workbench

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


def _round_opt(val: float | None, digits: int) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(float(val), digits)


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
    split_consistent: bool,
    w1_gates: dict[str, Any],
    cov_min: float = 0.75,
) -> list[str]:
    """Derive deterministic DiagnosticFlags on W0 to guide targeted evolution."""
    flags: list[str] = []
    if metrics.coverage is not None and metrics.coverage < cov_min:
        flags.append(DiagnosticFlag.LOW_COVERAGE.value)
    if metrics.rankic_mean is not None:
        signed_ic = metrics.sign * metrics.rankic_mean
        if signed_ic < 0:
            flags.append(DiagnosticFlag.SIGN_MISMATCH.value)
        elif signed_ic < float(w1_gates.get("rankic_min", 0.015)):
            flags.append(DiagnosticFlag.WEAK_SIGNAL.value)
    else:
        flags.append(DiagnosticFlag.WEAK_SIGNAL.value)

    turnover_max = float(w1_gates.get("turnover_max", 0.65))
    max_turn = max(metrics.top_turnover or 0.0, metrics.bottom_turnover or 0.0)
    if max_turn > turnover_max:
        flags.append(DiagnosticFlag.HIGH_TURNOVER.value)

    if (
        metrics.ls_gross_mean is not None
        and metrics.ls_net_mean is not None
        and metrics.ls_gross_mean > 0
        and metrics.ls_net_mean <= 0
    ):
        flags.append(DiagnosticFlag.COST_DOMINATED.value)

    if metrics.monotonicity is not None and metrics.monotonicity < 0.50:
        flags.append(DiagnosticFlag.LOW_MONOTONICITY.value)

    d1 = metrics.decay.get("1")
    d10 = metrics.decay.get("10")
    if (
        d1 is not None
        and d10 is not None
        and abs(d1) > 0.01
        and (metrics.sign * d10) < 0.25 * (metrics.sign * d1)
    ):
        flags.append(DiagnosticFlag.DECAYS_FAST.value)

    corr_max = float(w1_gates.get("library_correlation_max", 0.75))
    if (
        not metrics.library_correlation.vacuous
        and metrics.library_correlation.max_abs is not None
        and metrics.library_correlation.max_abs > corr_max
    ):
        flags.append(DiagnosticFlag.CROWDED_WITH_LIBRARY.value)

    if not split_consistent:
        flags.append(DiagnosticFlag.UNSTABLE_YEARLY.value)

    if bt_drawdown > 0.30:
        flags.append(DiagnosticFlag.HIGH_DRAWDOWN.value)

    return flags


def compute_w0_fitness(
    signed_rankic: float,
    signed_ir: float,
    monotonicity: float,
    turnover: float,
    max_corr: float,
    complexity: int,
    split_consistent: bool,
) -> float:
    """Composite W0 fitness rewarding clean, low-turnover, orthogonal, parsimonious factors."""
    score = (
        10.0 * signed_rankic
        + 1.2 * signed_ir
        + 0.25 * max(0.0, monotonicity)
        - 0.45 * max(0.0, turnover - 0.35)
        - 0.80 * max(0.0, max_corr - 0.55)
        - 0.012 * max(0, complexity - 8)
    )
    if not split_consistent:
        score -= 0.25
    return round(float(score), 4)


class BoundedWorkbench:
    """Warm, quota-guarded W0 research engine over a verified research snapshot."""

    def __init__(
        self,
        research_snapshot_path: Path,
        public_card: dict[str, Any],
        ledger_db_path: Path,
        *,
        max_evals_per_worker: int = 6,
        max_evals_per_generation: int = 24,
    ) -> None:
        self.wb = Workbench(research_snapshot_path, public_card)
        self.protocol = public_card["protocol"]
        self.ledger_db_path = ledger_db_path
        self.max_evals_per_worker = max_evals_per_worker
        self.max_evals_per_generation = max_evals_per_generation
        self.ledger_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

        first, last = self.wb.market.window(self.wb.window.start, self.wb.window.end)
        self._w0_dates: list[date] = self.wb.market.dates[first : last + 1]
        mid = len(self._w0_dates) // 2
        self._early_bounds = (self._w0_dates[0], self._w0_dates[max(1, mid - 1)])
        self._late_bounds = (self._w0_dates[mid], self._w0_dates[-1])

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
            try:
                db.execute(
                    "ALTER TABLE w0_trial_ledger ADD COLUMN state TEXT NOT NULL DEFAULT 'completed'"
                )
            except sqlite3.OperationalError:
                pass
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_w0_worker ON w0_trial_ledger(worker_id, cache_key)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_w0_gen ON w0_trial_ledger(generation, ast_hash)"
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

    def quota_status(self, worker_id: str, generation: int) -> dict[str, int]:
        with self._db() as db:
            w_used = db.execute(
                "SELECT COUNT(DISTINCT cache_key) FROM w0_trial_ledger WHERE worker_id=?",
                (worker_id,),
            ).fetchone()[0]
            g_used = db.execute(
                "SELECT COUNT(DISTINCT ast_hash) FROM w0_trial_ledger WHERE generation=?",
                (generation,),
            ).fetchone()[0]
            total_trials = db.execute(
                "SELECT COUNT(DISTINCT ast_hash) FROM w0_trial_ledger"
            ).fetchone()[0]
        return {
            "worker_used": int(w_used),
            "worker_max": self.max_evals_per_worker,
            "worker_remaining": max(0, self.max_evals_per_worker - int(w_used)),
            "generation_used": int(g_used),
            "generation_max": self.max_evals_per_generation,
            "generation_remaining": max(0, self.max_evals_per_generation - int(g_used)),
            "cumulative_unique_w0_trials": int(total_trials),
        }

    def _prefix_no_lookahead_check(self, tree) -> tuple[bool, str | None]:
        """Perturb panel values after a probe date and verify earlier factor values never change."""
        screening = self.protocol.get("screening", {})
        tol = float(screening.get("prefix_tolerance", 1e-9))
        dates = self.wb.market.dates
        if len(dates) < 20:
            return True, None
        probe_date = dates[int(len(dates) * 0.7)]
        base_series = evaluate(self.wb.panel, tree, self.wb.eligibility)
        base_mat = self.wb.market.matrix(base_series)

        perturbed_panel = self.wb.panel.with_columns(
            *[
                pl.when(pl.col(DATE) > probe_date)
                .then(pl.col(col) * 1.37 + 0.5)
                .otherwise(pl.col(col))
                .alias(col)
                for col in MARKET_FIELDS
                if col in self.wb.panel.columns
            ]
        )
        pert_series = evaluate(perturbed_panel, tree, self.wb.eligibility)
        pert_mat = self.wb.market.matrix(pert_series)

        probe_idx = dates.index(probe_date)
        a = base_mat[: probe_idx + 1]
        b = pert_mat[: probe_idx + 1]
        both_nan = np.isnan(a) & np.isnan(b)
        both_fin = np.isfinite(a) & np.isfinite(b)
        if not np.array_equal(both_nan | both_fin, np.ones_like(both_nan, dtype=bool)):
            return False, ReasonCode.LOOKAHEAD_DETECTED.value
        if both_fin.any() and float(np.max(np.abs(a[both_fin] - b[both_fin]))) > tol:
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
        except DslError as exc:
            return {
                "valid": False,
                "reason_code": exc.code.value,
                "error": exc.message,
                "syntax_tip": "Fields start with $ (e.g. $close, $volume, $vwap, $ret, $adv20). "
                "Time-series windows must be allowed integers: "
                + str(list(self.wb.limits.windows)),
                "allowed_fields": [f"${f}" for f in sorted(FIELD_COLUMNS)],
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
                "error": "Expression failed prefix-perturbation no-lookahead check.",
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
                    f"Coverage {coverage:.2f} is below protocol minimum {cov_min:.2f}. "
                    "Reduce lookback window or avoid sparse conditionals."
                ),
                "canonical_expression": canonical_expr,
                "coverage": round(coverage, 3),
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
                    f"Factor has constant/degenerate cross-section on {degen_frac:.1%} "
                    f"of dates (max {degen_max:.1%})."
                ),
                "canonical_expression": canonical_expr,
            }

        fp = self.wb.fingerprint(canonical_expr)
        dedup_min = float(self.protocol.get("dedup", {}).get("behavioral_similarity_min", 0.95))
        max_sim = 0.0
        nearest_id: str | None = None
        for cid, raw_fp in (archive_fingerprints or {}).items():
            try:
                other_fp = deserialize_fingerprint(raw_fp)
                sim = behavioral_similarity(fp, other_fp)
                if sim is not None and math.isfinite(sim) and sim > max_sim:
                    max_sim = sim
                    nearest_id = cid
            except Exception:
                pass

        return {
            "valid": True,
            "canonical_expression": canonical_expr,
            "ast_hash": ast_hash,
            "explanation": explain(compiled.tree, analysis).summary,
            "analysis": analysis.model_dump(mode="json"),
            "coverage": round(coverage, 3),
            "is_near_duplicate": max_sim >= dedup_min,
            "nearest_candidate_id": nearest_id,
            "max_fingerprint_similarity": round(max_sim, 3),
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
        archive_expressions: dict[str, str] | None = None,
        archive_fingerprints: dict[str, dict[str, Any]] | None = None,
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

        cached_row = None
        trial_id: int | None = None
        with self._db() as db:
            cached = db.execute(
                "SELECT result_json FROM w0_trial_ledger "
                "WHERE worker_id=? AND cache_key=? AND state='completed'",
                (worker_id, cache_key),
            ).fetchone()
            if cached:
                cached_row = cached[0]
            else:
                w_pending = db.execute(
                    "SELECT 1 FROM w0_trial_ledger WHERE worker_id=? AND cache_key=?",
                    (worker_id, cache_key),
                ).fetchone()
                w_used = db.execute(
                    "SELECT COUNT(DISTINCT cache_key) FROM w0_trial_ledger WHERE worker_id=?",
                    (worker_id,),
                ).fetchone()[0]
                g_used = db.execute(
                    "SELECT COUNT(DISTINCT ast_hash) FROM w0_trial_ledger WHERE generation=?",
                    (generation,),
                ).fetchone()[0]
                g_already = db.execute(
                    "SELECT 1 FROM w0_trial_ledger WHERE generation=? AND ast_hash=?",
                    (generation, ast_hash),
                ).fetchone()

                if not w_pending and w_used >= self.max_evals_per_worker:
                    return {
                        "ok": False,
                        "reason_code": "W0_WORKER_QUOTA_EXHAUSTED",
                        "error": (
                            f"Worker {worker_id} exhausted its {self.max_evals_per_worker} W0 "
                            "evaluations. Submit your best evaluated candidate now."
                        ),
                    }
                if not g_already and g_used >= self.max_evals_per_generation:
                    max_g = self.max_evals_per_generation
                    return {
                        "ok": False,
                        "reason_code": "W0_GENERATION_QUOTA_EXHAUSTED",
                        "error": f"Generation {generation} exhausted its {max_g} W0 evaluations.",
                    }

                cur = db.execute(
                    "INSERT INTO w0_trial_ledger "
                    "(at, generation, worker_id, ast_hash, canonical_expression, expected_sign, "
                    "horizon_days, cache_key, state, result_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        datetime.now(UTC).isoformat(),
                        generation,
                        worker_id,
                        ast_hash,
                        canonical_expr,
                        expected_sign,
                        horizon_days,
                        cache_key,
                        "pending",
                        "",
                    ),
                )
                assert cur.lastrowid is not None
                trial_id = int(cur.lastrowid)

        if cached_row is not None:
            saved = json.loads(cached_row)
            out = {k: v for k, v in saved.items() if not k.startswith("_")}
            out["quota_reused"] = True
            out["quota"] = self.quota_status(worker_id, generation)
            return out

        assert trial_id is not None
        try:
            mat, analysis = self.wb.values(canonical_expr)
            other_mats: dict[str, np.ndarray] = {}
            for cid, expr in (archive_expressions or {}).items():
                if expr != canonical_expr:
                    try:
                        other_mats[cid] = self.wb.values(expr)[0]
                    except Exception:
                        pass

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

            early_m = evaluate_factor(
                mat,
                self.wb.market,
                self._early_bounds[0],
                self._early_bounds[1],
                expected_sign,
                settings,
            ).metrics
            late_m = evaluate_factor(
                mat,
                self.wb.market,
                self._late_bounds[0],
                self._late_bounds[1],
                expected_sign,
                settings,
            ).metrics
            e_ic = (expected_sign * early_m.rankic_mean) if early_m.rankic_mean is not None else 0.0
            l_ic = (expected_sign * late_m.rankic_mean) if late_m.rankic_mean is not None else 0.0
            split_consistent = bool(e_ic > 0.002 and l_ic > 0.002)

            ric_series = eval_res.series.rank_ic
            block_size = max(40, len(ric_series) // 4)
            pos_blocks, total_blocks = 0, 0
            for offset in range(0, len(ric_series), block_size):
                chunk = ric_series[offset : offset + block_size]
                fin = chunk[np.isfinite(chunk)]
                if fin.size >= 15:
                    total_blocks += 1
                    if float(expected_sign * np.mean(fin)) > 0:
                        pos_blocks += 1

            w1_gates = self.protocol.get("gates", {}).get("w1_factor", {})
            cov_min = float(self.protocol.get("screening", {}).get("coverage_min", 0.75))
            flags = compute_diagnostic_flags(
                m, bt.max_drawdown, split_consistent, w1_gates, cov_min
            )

            signed_ic = float(expected_sign * (m.rankic_mean or 0.0))
            signed_ir = float(expected_sign * (m.rankic_ir or 0.0))
            max_turn = float(max(m.top_turnover or 0.0, m.bottom_turnover or 0.0))
            max_corr = float(m.library_correlation.max_abs or 0.0)
            fitness = compute_w0_fitness(
                signed_ic,
                signed_ir,
                float(m.monotonicity or 0.0),
                max_turn,
                max_corr,
                analysis.complexity,
                split_consistent,
            )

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
                parent_delta = {
                    "parent_id": parent_record["candidate_id"],
                    "ast_diff": edits,
                    "delta_signed_rankic": _round_opt(
                        signed_ic - float(p_sig.get("signed_rankic_mean") or 0.0), 3
                    ),
                    "delta_turnover": _round_opt(
                        max_turn - float(p_exec.get("turnover") or 0.0), 2
                    ),
                    "delta_w0_fitness": round(
                        fitness - float(parent_record.get("w0_fitness", 0.0)), 4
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
                    "signed_rankic_mean": _round_opt(signed_ic, 3),
                    "signed_rankic_ir": _round_opt(signed_ir, 2),
                    "rankic_t_nw": _round_opt(
                        expected_sign * m.rankic_t_nw if m.rankic_t_nw is not None else None, 1
                    ),
                    "monotonicity": _round_opt(m.monotonicity, 2),
                    "hit_ratio": _round_opt(m.hit_ratio, 2),
                    "size_neutral_signed_rankic": _round_opt(
                        expected_sign * m.size_neutral_rankic
                        if m.size_neutral_rankic is not None
                        else None,
                        3,
                    ),
                    "coverage": _round_opt(m.coverage, 2),
                    "decay_signed_rankic": {
                        k: _round_opt(expected_sign * v if v is not None else None, 3)
                        for k, v in m.decay.items()
                    },
                },
                "stability": {
                    "w0_early_signed_rankic": _round_opt(e_ic, 3),
                    "w0_late_signed_rankic": _round_opt(l_ic, 3),
                    "subperiod_positive_blocks": f"{pos_blocks}/{total_blocks}",
                    "split_consistent": split_consistent,
                },
                "execution_banded": {
                    "turnover": _round_opt(max_turn, 2),
                    "avg_holding_days": _round_opt(bt.average_holding_days, 1),
                    "net_sharpe_band": _net_sharpe_band(bt.sharpe),
                    "ls_net_sharpe_band": _net_sharpe_band(m.ls_net_sharpe),
                    "max_drawdown_band": _drawdown_band(bt.max_drawdown),
                    "cost_drag_band": _cost_drag_band(m.ls_gross_mean, m.ls_net_mean),
                },
                "orthogonality": {
                    "max_archive_corr": _round_opt(max_corr, 2),
                    "most_correlated_id": m.library_correlation.argmax,
                    "max_fingerprint_similarity": val["max_fingerprint_similarity"],
                    "nearest_fingerprint_id": val["nearest_candidate_id"],
                    "is_near_duplicate": val["is_near_duplicate"],
                },
                "diagnostic_flags": flags,
                "w0_fitness": fitness,
                "parent_delta": parent_delta,
                "_fingerprint": val["_fingerprint"],
            }
        except BaseException:
            with self._db() as db:
                db.execute(
                    "DELETE FROM w0_trial_ledger WHERE id=? AND state='pending'", (trial_id,)
                )
            raise

        with self._db() as db:
            db.execute(
                "UPDATE w0_trial_ledger SET state='completed', result_json=? WHERE id=?",
                (json.dumps(payload, sort_keys=True), trial_id),
            )
        out = {k: v for k, v in payload.items() if not k.startswith("_")}
        out["quota"] = self.quota_status(worker_id, generation)
        return out


@contextmanager
def warnings_suppressed():
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        yield
