"""Atomic reservations shared by every request in a local experiment campaign."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BudgetRefused(RuntimeError):
    """Admission failed before a provider request was dispatched."""


class BudgetPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    total_micro_cny: int = Field(gt=0)
    carry_micro_cny: int = Field(ge=0)
    carry_requests: int = Field(ge=0)
    carry_source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    package_micro_cny: int = Field(gt=0)
    input_micro_cny_per_token: int = Field(gt=0)
    output_micro_cny_per_token: int = Field(gt=0)
    provider_context_tokens: int = Field(gt=0)
    provider_max_output_tokens: int = Field(gt=0)
    concurrency: int = Field(ge=1, le=500)
    max_requests_per_step: int = Field(ge=1)

    @property
    def reservation(self) -> int:
        # Reserve provider maxima, not the requested cap: compatibility layers
        # can raise max_tokens. This also covers every unreported completion.
        return (
            self.provider_context_tokens * self.input_micro_cny_per_token
            + self.provider_max_output_tokens * self.output_micro_cny_per_token
        )


class Usage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    input_uncached: int = Field(ge=0)
    input_cached: int = Field(ge=0)
    input_cache_write: int = Field(ge=0)
    output: int = Field(ge=0)

    @property
    def input_total(self) -> int:
        return self.input_uncached + self.input_cached + self.input_cache_write


class ProviderAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["provider_admission"] = "provider_admission"
    providers: list[Literal["deepseek", "glm_coding"]] = Field(max_length=2)
    authority: str = Field(min_length=20)


class CumulativeCeiling(BaseModel):
    """Owner-authorized increase to the shared cumulative ceiling."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["cumulative_ceiling"] = "cumulative_ceiling"
    total_micro_cny: int = Field(gt=0, strict=True)
    authority: str = Field(min_length=20)


class StageAAuthority(BaseModel):
    """Optional Stage A control, appended to the ledger's config table.

    The latest record identifies the exact call ids whose unknown charges or overruns
    the owner acknowledges. In strict authority mode its providers and sublimit further
    restrict dispatch. The current provider-admission record applies in all modes.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)
    kind: Literal["stage_a_authority"] = "stage_a_authority"
    providers: list[Literal["deepseek", "glm_coding"]] = Field(max_length=2)
    sublimit_micro_cny: int = Field(gt=0)
    acknowledged_call_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=256
    )
    authority: str = Field(min_length=20)

    @model_validator(mode="after")
    def _distinct(self) -> StageAAuthority:
        if len(set(self.providers)) != len(self.providers):
            raise ValueError("providers must be distinct")
        if len(set(self.acknowledged_call_ids)) != len(self.acknowledged_call_ids):
            raise ValueError("acknowledged_call_ids must be distinct")
        return self


def admission_open(now: datetime) -> bool:
    """Owner-authorized windows, deliberately narrower than weekend tariff hours."""
    if now.tzinfo is None:
        raise ValueError("timezone-aware timestamp required")
    hour = now.astimezone(ZoneInfo("Asia/Shanghai")).hour
    return 12 <= hour < 14 or 18 <= hour < 24


class Ledger:
    """One host-owned SQLite ledger; never share its files across host/VM kernels."""

    def __init__(self, path: Path, policy: BudgetPolicy):
        self.path, self.policy = path, policy
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS config (id INTEGER PRIMARY KEY, body TEXT)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS calls ("
                "id TEXT PRIMARY KEY, step TEXT NOT NULL, started TEXT NOT NULL, "
                "finished TEXT, state TEXT NOT NULL, reserved INTEGER NOT NULL, "
                "charged INTEGER, usage TEXT, detail TEXT)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS step_grants ("
                "step TEXT PRIMARY KEY, group_id TEXT NOT NULL, max_requests INTEGER NOT NULL, "
                "group_max_requests INTEGER NOT NULL, authority TEXT NOT NULL, at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS billing_baselines ("
                "id INTEGER PRIMARY KEY, at TEXT NOT NULL, actual INTEGER NOT NULL, "
                "covered_calls TEXT NOT NULL, calls_sha256 TEXT NOT NULL, authority TEXT NOT NULL)"
            )
            for table in ("config", "step_grants", "billing_baselines"):
                for action in ("UPDATE", "DELETE"):
                    db.execute(
                        f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} "
                        f"BEFORE {action} ON {table} "
                        "BEGIN SELECT RAISE(ABORT,'budget authority is append only'); END"
                    )
            saved = db.execute("SELECT body FROM config WHERE id=1").fetchone()
            body = policy.model_dump_json()
            if saved and saved[0] != body:
                raise ValueError("budget policy changed; explicit reconciliation required")
            db.execute("INSERT OR IGNORE INTO config VALUES (1, ?)", (body,))

    @staticmethod
    def _latest_control(db, kind: str):
        """Newest append-only control record of one kind (config rows with id > 1).

        Rows written before the `kind` field existed are provider admissions.
        """
        for ident, raw in db.execute("SELECT id,body FROM config WHERE id>1 ORDER BY id DESC"):
            body = json.loads(raw)
            if body.get("kind", "provider_admission") == kind:
                return {"revision": ident, **body}
        return None

    @staticmethod
    def _next_revision(db) -> int:
        return int(db.execute("SELECT COALESCE(MAX(id),1) FROM config").fetchone()[0]) + 1

    @staticmethod
    def provider_admission(db):
        return Ledger._latest_control(db, "provider_admission")

    @staticmethod
    def stage_a_authority(db):
        return Ledger._latest_control(db, "stage_a_authority")

    def cumulative_ceiling(self, db) -> tuple[int, int]:
        """Return the effective config revision and cap in the caller's transaction."""
        control = self._latest_control(db, "cumulative_ceiling")
        if control is None:
            return 1, self.policy.total_micro_cny
        return control["revision"], control["total_micro_cny"]

    def record_cumulative_ceiling(self, control: CumulativeCeiling, *, expected_revision: int):
        """Append an explicit increase while preserving the founding policy and all calls."""
        with self.transaction() as db:
            prior = self._latest_control(db, control.kind)
            if prior and all(prior[k] == v for k, v in control.model_dump().items()):
                return prior
            revision, current = self.cumulative_ceiling(db)
            if expected_revision != revision:
                raise ValueError("cumulative ceiling revision changed")
            if control.total_micro_cny <= current:
                raise ValueError("new cumulative ceiling must exceed the current ceiling")
            body = {
                **control.model_dump(),
                "previous_revision": revision,
                "previous_total_micro_cny": current,
                "at": datetime.now(UTC).isoformat(),
            }
            next_revision = self._next_revision(db)
            db.execute("INSERT INTO config VALUES (?, ?)", (next_revision, json.dumps(body)))
            return {"revision": next_revision, **body}

    def set_provider_admission(self, control: ProviderAdmission, *, expected_revision=None):
        """Operator-only cancellation/switch, atomic with dispatch; no ledger reset."""
        with self.transaction() as db:
            prior = self.provider_admission(db)
            if prior and all(prior[k] == v for k, v in control.model_dump().items()):
                return prior
            if (prior["revision"] if prior else None) != expected_revision:
                raise ValueError("campaign provider admission changed")
            revision = self._next_revision(db)
            body = {**control.model_dump(), "at": datetime.now(UTC).isoformat()}
            db.execute("INSERT INTO config VALUES (?,?)", (revision, json.dumps(body)))
            return {"revision": revision, **body}

    def record_stage_a_authority(self, control: StageAAuthority, *, expected_revision=None):
        """Append the owner's Stage A authority; nothing is updated, deleted or reset.

        `expected_revision` is the revision of the Stage A authority the operator read
        (None when there is none), so a concurrent change is refused. Every acknowledged
        call id must be an existing Stage A call. The record stores the provider-admission
        revision in force when it was written.
        """
        with self.transaction() as db:
            prior = self.stage_a_authority(db)
            if prior and all(prior[k] == v for k, v in control.model_dump().items()):
                return prior
            if (prior["revision"] if prior else None) != expected_revision:
                raise ValueError("Stage A authority changed")
            if control.sublimit_micro_cny > self.cumulative_ceiling(db)[1]:
                raise ValueError(
                    "Stage A sublimit must stay within the effective cumulative ceiling"
                )
            for call_id in control.acknowledged_call_ids:
                if not db.execute(
                    "SELECT 1 FROM calls WHERE id=? AND step LIKE 'evo:%'", (call_id,)
                ).fetchone():
                    raise ValueError(f"acknowledged call id is not a Stage A call: {call_id}")
            admission = self.provider_admission(db)
            revision = self._next_revision(db)
            body = {
                **control.model_dump(),
                "at": datetime.now(UTC).isoformat(),
                "admission_revision": admission["revision"] if admission else None,
            }
            db.execute("INSERT INTO config VALUES (?,?)", (revision, json.dumps(body)))
            return {"revision": revision, **body}

    def reconcile_official_total(self, actual: int, expected_calls_sha256: str, authority: str):
        """Record an owner-reported official cumulative bill, keeping every old call.

        All current calls must have known usage. The caller freezes the covered-id
        digest first, so an intervening dispatch cannot be silently folded in.
        Reconciliation includes the historical carry; it is not an extra budget.
        """
        if actual < 0 or not authority.strip():
            raise ValueError("invalid official billing baseline")
        with self.transaction() as db:
            rows = db.execute("SELECT id,charged FROM calls ORDER BY id").fetchall()
            if any(row[1] is None for row in rows):
                raise ValueError("reconcile unknown charges before recording an official baseline")
            covered = json.dumps([r[0] for r in rows], separators=(",", ":"))
            digest = hashlib.sha256(covered.encode()).hexdigest()
            if digest != expected_calls_sha256:
                raise ValueError("call history changed since billing observation")
            prior = db.execute(
                "SELECT actual,calls_sha256,authority FROM billing_baselines "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if prior == (actual, digest, authority):
                return
            db.execute(
                "INSERT INTO billing_baselines (at,actual,covered_calls,calls_sha256,authority) "
                "VALUES (?,?,?,?,?)",
                (datetime.now(UTC).isoformat(), actual, covered, digest, authority),
            )

    def _effective_total(self, db) -> int:
        baseline = db.execute(
            "SELECT actual,covered_calls FROM billing_baselines ORDER BY id DESC LIMIT 1"
        ).fetchone()
        covered = set(json.loads(baseline[1])) if baseline else set()
        return (baseline[0] if baseline else self.policy.carry_micro_cny) + sum(
            charged if charged is not None else reserved
            for ident, charged, reserved in db.execute("SELECT id,charged,reserved FROM calls")
            if ident not in covered
        )

    def grant_step(
        self, step: str, group_id: str, max_requests: int, group_max_requests: int, authority: str
    ) -> None:
        """An explicit, immutable host grant for a bounded tool conversation.

        This does not modify the saved policy, original cap, carry, prices or any
        call. Old ungranted diagnostic steps retain their one-request allowance.
        The host calls this before a new step's first wire request, never a model.
        """
        if not (
            step and group_id and authority.strip() and 1 <= max_requests <= group_max_requests
        ):
            raise ValueError("invalid conversation grant")
        expected = (group_id, max_requests, group_max_requests, authority)
        with self.transaction() as db:
            saved = db.execute(
                "SELECT group_id,max_requests,group_max_requests,authority "
                "FROM step_grants WHERE step=?",
                (step,),
            ).fetchone()
            if saved:
                if saved != expected:
                    raise ValueError("conversation grant is immutable")
                return
            if db.execute("SELECT 1 FROM calls WHERE step=?", (step,)).fetchone():
                raise ValueError("cannot expand an already used step")
            other = db.execute(
                "SELECT group_max_requests FROM step_grants WHERE group_id=?", (group_id,)
            ).fetchone()
            if other and other[0] != group_max_requests:
                raise ValueError("inconsistent group allowance")
            db.execute(
                "INSERT INTO step_grants VALUES (?,?,?,?,?,?)",
                (step, *expected, datetime.now(UTC).isoformat()),
            )

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def reserve(self, request_id: str, step: str, now: datetime) -> None:
        if not admission_open(now):
            raise BudgetRefused("outside authorized Beijing admission window")
        self._reserve(request_id, step, now, self.policy.reservation)

    def _reserve(
        self,
        request_id,
        step,
        now,
        reservation,
        *,
        detail=None,
        check=None,
        package_allowance=None,
        provider="deepseek",
    ):
        """Shared atomic cash/concurrency/request checks for trusted funding adapters."""
        package = self.policy.package_micro_cny if package_allowance is None else package_allowance
        with self.transaction() as db:
            ceiling_revision, ceiling = self.cumulative_ceiling(db)
            if type(package) is not int or not self.policy.package_micro_cny <= package <= ceiling:
                raise ValueError(
                    "package amendment must stay within the effective cumulative ceiling"
                )
            control = self.provider_admission(db)
            if control and provider not in control["providers"]:
                raise BudgetRefused("provider disabled by the owner's campaign instruction")
            if db.execute("SELECT 1 FROM calls WHERE id=?", (request_id,)).fetchone():
                raise BudgetRefused("request id already used; never redispatch")
            spent, pending = db.execute(
                "SELECT COALESCE(SUM(COALESCE(charged,reserved)),0), "
                "COALESCE(SUM(state='pending'),0) FROM calls"
            ).fetchone()
            count = db.execute("SELECT COUNT(*) FROM calls WHERE step=?", (step,)).fetchone()[0]
            if pending >= self.policy.concurrency:
                raise BudgetRefused("concurrency limit")
            grant = db.execute(
                "SELECT group_id,max_requests,group_max_requests FROM step_grants WHERE step=?",
                (step,),
            ).fetchone()
            limit = grant[1] if grant else self.policy.max_requests_per_step
            if count >= limit:
                raise BudgetRefused("step request allowance exhausted, including retries")
            if grant:
                group_count = db.execute(
                    "SELECT COUNT(*) FROM calls c JOIN step_grants g ON c.step=g.step "
                    "WHERE g.group_id=?",
                    (grant[0],),
                ).fetchone()[0]
                if group_count >= grant[2]:
                    raise BudgetRefused("research trial request allowance exhausted")
                if db.execute(
                    "SELECT 1 FROM calls c JOIN step_grants g ON c.step=g.step "
                    "WHERE g.group_id=? AND c.state='unknown'",
                    (grant[0],),
                ).fetchone():
                    raise BudgetRefused(
                        "research trial has an unknown charge; reconcile before continuing"
                    )
            if check:
                check(db)
            new = spent + reservation
            if new > package:
                raise BudgetRefused("work-package budget exhausted or reserved")
            if self._effective_total(db) + reservation > ceiling:
                which = "original" if ceiling_revision == 1 else "amended"
                raise BudgetRefused(f"{which} cumulative budget exhausted or reserved")
            db.execute(
                "INSERT INTO calls (id,step,started,state,reserved,detail) VALUES (?,?,?,?,?,?)",
                (request_id, step, now.isoformat(), "pending", reservation, detail),
            )

    def unknown(self, request_id: str, reason: str) -> None:
        with self.transaction() as db:
            db.execute(
                "UPDATE calls SET state='unknown',detail=?,finished=? "
                "WHERE id=? AND state='pending'",
                (reason, datetime.now(UTC).isoformat(), request_id),
            )

    def settle(self, request_id: str, usage: Usage) -> None:
        charge = (
            usage.input_total * self.policy.input_micro_cny_per_token
            + usage.output * self.policy.output_micro_cny_per_token
        )
        body = usage.model_dump_json()
        with self.transaction() as db:
            row = db.execute(
                "SELECT usage,reserved FROM calls WHERE id=?", (request_id,)
            ).fetchone()
            if row is None:
                raise ValueError("settlement without reservation")
            if row[0] is not None:
                if row[0] != body:
                    raise ValueError("conflicting settlement")
                return
            if charge > row[1]:
                raise ValueError("provider usage exceeds reserved maxima; retain reservation")
            db.execute(
                "UPDATE calls SET state='settled',charged=?,usage=?,finished=? WHERE id=?",
                (charge, body, datetime.now(UTC).isoformat(), request_id),
            )

    def snapshot(self) -> dict:
        with self.transaction() as db:
            db.row_factory = sqlite3.Row
            calls = [dict(row) for row in db.execute("SELECT * FROM calls ORDER BY started")]
            baseline_row = db.execute(
                "SELECT * FROM billing_baselines ORDER BY id DESC LIMIT 1"
            ).fetchone()
            baseline = dict(baseline_row) if baseline_row else None
            effective = self._effective_total(db)
            ceiling_revision, ceiling = self.cumulative_ceiling(db)
            provider_control = self.provider_admission(db)
            stage_a_control = self.stage_a_authority(db)
        settled = sum(c["charged"] or 0 for c in calls)
        reserved = sum(c["reserved"] for c in calls if c["charged"] is None)
        return {
            "carry_micro_cny": self.policy.carry_micro_cny,
            "new_settled_micro_cny": settled,
            "unresolved_micro_cny": reserved,
            "cumulative_micro_cny": effective - reserved,
            "conservative_unreconciled_cumulative_micro_cny": self.policy.carry_micro_cny + settled,
            "original_total_micro_cny": self.policy.total_micro_cny,
            "effective_total_micro_cny": ceiling,
            "cumulative_ceiling_revision": ceiling_revision,
            "remaining_unreserved_micro_cny": ceiling - effective,
            "invoice_verified": False,
            "provider_admission": provider_control,
            "stage_a_authority": stage_a_control,
            "billing_baseline": {k: v for k, v in baseline.items() if k != "covered_calls"}
            if baseline
            else None,
            "calls": [
                {**c, "usage": json.loads(c["usage"]) if c["usage"] else None} for c in calls
            ],
        }
