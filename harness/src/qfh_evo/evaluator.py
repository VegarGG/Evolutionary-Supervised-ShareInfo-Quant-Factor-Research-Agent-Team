"""Independent Pull-Only Evaluator Zone (W1 / W2 / W3 + Multiple-Testing Trial Ledger).

Enforces Non-Negotiable Invariants 1-9 and 12:
- Reads ONLY the full snapshot in the evaluation zone; zero LLM, zero network, deterministic.
- Polls published candidate manifests from the append-only Outbox on its own schedule.
- Evaluates W1 (screening/dev gate), W2 (validation gate), and W3 (untouched holdout).
- Records EVERY evaluated version (including failures) in the Official Trial Ledger.
- Stores W3 holdout numbers ONLY in owner_private_dir; NEVER releases W3 numbers or any
  free text to the Feedback directory—only tier decisions, ReasonCodes, and DiagnosticFlags.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from qfr_core.backtest import BacktestSettings, run_backtest
from qfr_core.config import EpochConfig, canonical_json
from qfr_core.contracts import DiagnosticFlag, ReasonCode
from qfr_core.data.snapshot import read_snapshot
from qfr_core.dsl import DslError, DslLimits, compile_expression
from qfr_core.eligibility import Eligibility
from qfr_core.metrics.factor import MetricSettings, evaluate_factor
from qfr_core.metrics.matrix import Market
from qfr_core.operators import evaluate


def _eval_flags_for_window(m, bt_drawdown: float, gates: dict[str, Any], sign: int) -> list[str]:
    flags: list[str] = []
    if m.rankic_mean is None:
        flags.append(DiagnosticFlag.WEAK_SIGNAL.value)
    else:
        signed_ic = sign * m.rankic_mean
        if signed_ic < 0:
            flags.append(DiagnosticFlag.SIGN_MISMATCH.value)
        elif signed_ic < float(gates.get("rankic_min", 0.015)):
            flags.append(DiagnosticFlag.WEAK_SIGNAL.value)

    max_turn = max(m.top_turnover or 0.0, m.bottom_turnover or 0.0)
    if max_turn > float(gates.get("turnover_max", 0.65)):
        flags.append(DiagnosticFlag.HIGH_TURNOVER.value)

    if (
        m.ls_gross_mean is not None
        and m.ls_net_mean is not None
        and m.ls_gross_mean > 0
        and m.ls_net_mean <= 0
    ):
        flags.append(DiagnosticFlag.COST_DOMINATED.value)

    if m.monotonicity is not None and m.monotonicity < 0.45:
        flags.append(DiagnosticFlag.LOW_MONOTONICITY.value)

    if (
        not m.library_correlation.vacuous
        and m.library_correlation.max_abs is not None
        and m.library_correlation.max_abs > float(gates.get("library_correlation_max", 0.75))
    ):
        flags.append(DiagnosticFlag.CROWDED_WITH_LIBRARY.value)

    yearly_vals = [sign * v for v in m.yearly_rankic.values() if v is not None]
    if len(yearly_vals) >= 2 and any(v < 0 for v in yearly_vals):
        flags.append(DiagnosticFlag.UNSTABLE_YEARLY.value)

    if bt_drawdown > float(gates.get("drawdown_max", 0.30)):
        flags.append(DiagnosticFlag.HIGH_DRAWDOWN.value)
    return flags


def _deflated_sharpe_proxy(sharpe_obs: float | None, n_trials: int, days: int) -> float | None:
    """Multiple-testing adjusted Sharpe probability proxy (Bailey & Lopez de Prado style)."""
    if sharpe_obs is None or not math.isfinite(sharpe_obs) or days < 20:
        return None
    eff_n = max(1, n_trials)
    # Expected max annualized Sharpe under null across eff_n trials
    euler_gamma = 0.5772156649
    if eff_n == 1:
        sr0 = 0.0
    else:
        z1 = math.sqrt(2.0 * math.log(eff_n))
        sr0 = (1.0 - euler_gamma) * z1 + euler_gamma * math.sqrt(2.0 * math.log(eff_n * math.e))
        # Scale standard normal max to annualized Sharpe standard error ~ sqrt(252 / days)
        sr0 *= math.sqrt(252.0 / days) * 0.5
    se = math.sqrt((1.0 + 0.5 * (sharpe_obs**2) / 252.0) * (252.0 / days))
    if se <= 1e-12:
        return None
    z = (sharpe_obs - sr0) / se
    return round(0.5 * (1.0 + math.erf(z / math.sqrt(2.0))), 4)


def compute_evaluator_code_version() -> str:
    """Return a deterministic identifier binding evaluator code + qfr-core package version."""
    qfr_ver = importlib.metadata.version("qfr-core")
    src_sha = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
    return f"qfh-evo-evaluator/{qfr_ver}+{src_sha}"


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
        self.panel = self.snapshot.panel()
        self.market = Market.from_panel(self.panel, self.eligibility, self.snapshot.calendar())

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

    def _library_matrices(self) -> dict[str, np.ndarray]:
        """Load expressions of previously accepted w2_pass library factors."""
        lib: dict[str, np.ndarray] = {}
        with self._db() as db:
            rows = db.execute(
                "SELECT candidate_id, canonical_expression FROM trial_ledger WHERE tier='w2_pass'"
            ).fetchall()
        for r in rows:
            try:
                comp = compile_expression(r["canonical_expression"], self.limits)
                lib[r["candidate_id"]] = self.market.matrix(
                    evaluate(self.panel, comp.tree, self.eligibility)
                )
            except Exception:
                pass
        return lib

    def poll_once(self) -> list[dict[str, Any]]:
        """Pull all unevaluated manifests from Outbox, evaluate W1/W2/W3, release enum feedback."""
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
            if not feedback_file.is_file() and released_raw:
                self._atomic_write_bytes(feedback_file, (released_raw + "\n").encode("utf-8"))
                processed.append(json.loads(released_raw))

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
        import hashlib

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
            mat = self.market.matrix(evaluate(self.panel, compiled.tree, self.eligibility))
        except DslError as exc:
            reasons.append(exc.code.value)
            mat = None

        if mat is not None:
            settings = self.metric_settings.model_copy(update={"primary_horizon": horizon})
            lib = self._library_matrices()

            # W1 Evaluation (Out-of-W0 Development Gate)
            w1_eval = evaluate_factor(
                mat, self.market, self.epoch.W1.start, self.epoch.W1.end, sign, settings, lib
            ).metrics
            w1_bt = run_backtest(
                sign * mat, self.market, self.epoch.W1.start, self.epoch.W1.end, self.bt_settings
            ).metrics

            # W2 Evaluation (Validation Gate)
            w2_eval = evaluate_factor(
                mat, self.market, self.epoch.W2.start, self.epoch.W2.end, sign, settings, lib
            ).metrics
            w2_bt = run_backtest(
                sign * mat, self.market, self.epoch.W2.start, self.epoch.W2.end, self.bt_settings
            ).metrics

            # W3 Holdout Evaluation (STRICTLY PRIVATE TO OWNER — NEVER USED IN RELEASED FLAGS!)
            assert self.epoch.W3.end is not None
            w3_eval = evaluate_factor(
                mat, self.market, self.epoch.W3.start, self.epoch.W3.end, sign, settings, lib
            ).metrics
            w3_bt = run_backtest(
                sign * mat, self.market, self.epoch.W3.start, self.epoch.W3.end, self.bt_settings
            ).metrics

            w1_gates = self.protocol["gates"]["w1_factor"]
            w2_gates = self.protocol["gates"]["w2_factor"]

            cov_min = float(self.protocol.get("screening", {}).get("coverage_min", 0.75))
            if (w1_eval.coverage or 0.0) < cov_min:
                reasons.append(ReasonCode.LOW_COVERAGE.value)

            # Collect diagnostic flags ONLY from W1 and W2 (never W3!)
            flags = sorted(
                set(
                    _eval_flags_for_window(w1_eval, w1_bt.max_drawdown, w1_gates, sign)
                    + _eval_flags_for_window(w2_eval, w2_bt.max_drawdown, w1_gates, sign)
                )
            )

            w1_signed_ic = sign * (w1_eval.rankic_mean or 0.0)
            w1_signed_ir = sign * (w1_eval.rankic_ir or 0.0)
            w1_signed_t = sign * (w1_eval.rankic_t_nw or 0.0)
            w1_turn = max(w1_eval.top_turnover or 0.0, w1_eval.bottom_turnover or 0.0)
            w1_corr = w1_eval.library_correlation.max_abs or 0.0

            w1_ok = (
                not reasons
                and w1_signed_ic >= float(w1_gates["rankic_min"])
                and w1_signed_ir >= float(w1_gates["ir_min"])
                and w1_signed_t >= float(w1_gates["nw_t_min"])
                and w1_turn <= float(w1_gates["turnover_max"])
                and (
                    w1_eval.library_correlation.vacuous
                    or w1_corr <= float(w1_gates["library_correlation_max"])
                )
            )

            w2_signed_ic = sign * (w2_eval.rankic_mean or 0.0)
            w2_signed_ir = sign * (w2_eval.rankic_ir or 0.0)
            w2_net_sr = w2_eval.ls_net_sharpe or -999.0
            w2_ok = (
                w1_ok
                and w2_signed_ic >= float(w2_gates["rankic_min"])
                and w2_signed_ir >= float(w2_gates["ir_min"])
                and w2_net_sr >= float(w2_gates["ls_net_sharpe_min"])
            )

            if w2_ok:
                tier = "w2_pass"
            elif w1_ok:
                tier = "w1_pass"
            else:
                tier = "rejected"

            owner_metrics = {
                "W1": {
                    "factor": w1_eval.model_dump(mode="json"),
                    "reference_strategy": w1_bt.model_dump(mode="json"),
                },
                "W2": {
                    "factor": w2_eval.model_dump(mode="json"),
                    "reference_strategy": w2_bt.model_dump(mode="json"),
                },
                "W3_HOLDOUT_OWNER_ONLY": {
                    "factor": w3_eval.model_dump(mode="json"),
                    "reference_strategy": w3_bt.model_dump(mode="json"),
                    "dsr_proxy": _deflated_sharpe_proxy(
                        w3_eval.ls_net_sharpe, trial_number, w3_bt.days
                    ),
                    "trial_number": trial_number,
                },
            }

        # 1. Write Owner-Private Evidence (contains W1, W2, and W3 holdout numbers)
        owner_doc = {
            "schema": "qfh_evo.owner_evidence.v1",
            "visibility": "owner_only",
            "hygiene_warning": "Never copy owner-only W3 evidence into research prompts.",
            "candidate_id": cid,
            "ast_hash": manifest["ast_hash"],
            "protocol_id": self.protocol["protocol_id"],
            "protocol_version": self.protocol_version,
            "protocol_sha256": self.protocol_sha256,
            "evaluator_code_version": self.evaluator_code_version,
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
            "tier": tier,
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
) -> IndependentEvaluator:
    """Construct an IndependentEvaluator for a configured Stage A dataset and campaign."""
    from qfr_core.data.snapshot import ZoneDirs, current_snapshot
    from qfr_eval.ingest.config import load_epoch

    from qfh_evo.datasets import DATASET_SPECS, REPO_ROOT
    from qfh_evo.protocol_card import load_full_protocol

    if dataset_key not in DATASET_SPECS:
        raise ValueError(f"unknown dataset {dataset_key}; choose from {sorted(DATASET_SPECS)}")
    dspec = DATASET_SPECS[dataset_key]
    epoch = load_epoch(REPO_ROOT / "configs", dspec["epoch"])
    full_proto = load_full_protocol(REPO_ROOT / dspec["protocol"])
    zones = ZoneDirs.under(private_dir / dspec["dir"] / "snapshots")
    full_snap_path = current_snapshot(zones.full)
    camp_root = private_dir / "evo-campaigns" / campaign_id
    return IndependentEvaluator(
        full_snapshot_path=full_snap_path,
        protocol=full_proto,
        epoch=epoch,
        outbox_dir=outbox_dir or (camp_root / "ipc" / "outbox"),
        feedback_dir=feedback_dir or (camp_root / "ipc" / "feedback"),
        owner_private_dir=owner_private_dir or (camp_root / "eval_owner_private"),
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
    mode_group = parser.add_mutually_exclusive_group()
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
        )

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
