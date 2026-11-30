"""Systems plumbing limits for the Stage A harness, read from configs/evo/systems.yaml.

Every guard, daemon, evaluator-boundary and launcher tunable lives in that file. The models
below carry no defaults on purpose, so a missing value fails at load time and is never
replaced by a number hidden in code.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from qfh_evo.datasets import REPO_ROOT

DEFAULT_SYSTEMS_PATH = REPO_ROOT / "configs/evo/systems.yaml"


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReservationSettings(_Frozen):
    input_tokens_per_byte: float = Field(ge=1.0)
    input_overhead_tokens: int = Field(ge=0)
    input_floor_tokens: int = Field(ge=1)
    output_floor_tokens: int = Field(ge=1)


class GuardSettings(_Frozen):
    max_request_bytes: int = Field(gt=0)
    upstream_timeout_seconds: float = Field(gt=0)
    upstream_connect_timeout_seconds: float = Field(gt=0)
    connect_retry_delays_seconds: tuple[float, ...] = Field(min_length=1, max_length=8)
    concurrency_wait_seconds: float = Field(ge=0)
    concurrency_wait_queue: int = Field(ge=0)
    concurrency_poll_seconds: float = Field(gt=0)
    stale_pending_seconds: float = Field(gt=0)
    error_body_bytes: int = Field(gt=0)
    reservation: ReservationSettings


class CampaignLimits(_Frozen):
    max_generations: int = Field(ge=1)
    max_subagents_per_generation: int = Field(ge=1)
    max_subagents_total: int = Field(ge=1)
    max_validate_calls_per_worker: int = Field(ge=1)
    max_validate_calls_per_generation: int = Field(ge=1)
    max_published_per_generation: int = Field(ge=1)
    max_published_total: int = Field(ge=1)
    stale_pending_w0_seconds: float = Field(gt=0)
    pending_w0_wait_seconds: float = Field(ge=0)
    pending_w0_poll_seconds: float = Field(gt=0)
    ui_root_session_claims: int = Field(ge=0)


class DaemonSettings(_Frozen):
    max_request_bytes: int = Field(gt=0)


class EvaluatorSettings(_Frozen):
    max_manifest_bytes: int = Field(gt=0)
    max_feedback_bytes: int = Field(gt=0)
    max_evaluation_attempts: int = Field(ge=1)
    poll_interval_seconds: float = Field(gt=0)
    min_poll_interval_seconds: float = Field(gt=0)
    poll_failure_backoff_seconds: float = Field(gt=0)
    max_consecutive_poll_failures: int = Field(ge=1)


class LauncherSettings(_Frozen):
    evaluator_ready_timeout_seconds: float = Field(gt=0)
    evaluator_ready_poll_seconds: float = Field(gt=0)
    evaluator_stop_timeout_seconds: float = Field(gt=0)
    evaluator_kill_timeout_seconds: float = Field(gt=0)
    final_drain_timeout_seconds: float = Field(gt=0)
    feedback_wait_seconds: float = Field(ge=0)
    feedback_poll_seconds: float = Field(gt=0)
    dsh_request_timeout_seconds: float = Field(gt=0)
    dsh_shutdown_timeout_seconds: float = Field(gt=0)


class SystemsConfig(_Frozen):
    version: str
    guard: GuardSettings
    campaign: CampaignLimits
    daemon: DaemonSettings
    evaluator: EvaluatorSettings
    launcher: LauncherSettings


@lru_cache(maxsize=8)
def _load(path: Path) -> SystemsConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"invalid systems config: {path}")
    return SystemsConfig.model_validate(raw)


def load_systems_config(path: Path | None = None) -> SystemsConfig:
    """Load and validate the systems limits (cached per resolved path)."""
    return _load((path or DEFAULT_SYSTEMS_PATH).resolve())
