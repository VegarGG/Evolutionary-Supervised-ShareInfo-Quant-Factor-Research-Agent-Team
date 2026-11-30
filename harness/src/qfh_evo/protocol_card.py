"""Whitelist builder for public research protocol cards and private evaluator protocols."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

import yaml
from qfr_core.contracts import ReasonCode
from qfr_core.dsl import DslError
from qfr_core.dsl.catalog import FIELD_COLUMNS

CONFIG_ROOT = Path(__file__).resolve().parents[3] / "configs"


def load_screening_config() -> dict[str, Any]:
    return yaml.safe_load((CONFIG_ROOT / "evo/screening.yaml").read_text(encoding="utf-8"))


def allowed_factor_fields(protocol: dict[str, Any]) -> list[str]:
    metadata = protocol["eligibility"].get("field_metadata")
    # Old cards lack a provenance table. The historical ETF snapshot used proxy trade values.
    fields = set(FIELD_COLUMNS)
    if metadata is not None:
        fields &= {key for key, entry in metadata.items() if entry.get("factor_eligible") is True}
    elif protocol["universe"]["name"] == "industry_etf":
        fields -= {"vwap", "amount"}
    return sorted(fields)


def validate_factor_fields(fields: Iterable[str], protocol: dict[str, Any]) -> None:
    disallowed = sorted(set(fields).difference(allowed_factor_fields(protocol)))
    if disallowed:
        names = ", ".join(f"${name}" for name in disallowed)
        raise DslError(ReasonCode.FORBIDDEN_CONSTRUCT, f"Protocol excludes factor fields {names}")


PUBLIC_PROTOCOL_KEYS = (
    "protocol_id",
    "version",
    "universe",
    "eligibility",
    "label",
    "preprocessing",
    "quantiles",
    "costs",
    "reference_strategy",
    "strategy_bounds",
    "dsl",
    "fingerprint",
    "screening",
    "dedup",
)


def load_full_protocol(protocol_yaml: Path) -> dict[str, Any]:
    """Load the complete protocol configuration (Evaluator side only)."""
    raw = yaml.safe_load(protocol_yaml.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"invalid protocol YAML: {protocol_yaml}")
    return raw


def build_public_protocol_card(
    protocol_yaml: Path, policy_yaml: Path | None = None
) -> dict[str, Any]:
    """Build the research-visible protocol card (excludes holdout & acceptance thresholds)."""
    raw = load_full_protocol(protocol_yaml)
    public = {k: raw[k] for k in PUBLIC_PROTOCOL_KEYS if k in raw}
    public["gates"] = {
        k: raw["gates"][k] for k in ("w1_factor", "w1_strategy") if k in raw.get("gates", {})
    }
    policy_path = policy_yaml or CONFIG_ROOT / "release_policies/default_v1.yaml"
    policy = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
    return {"protocol": public, "policy": policy}
