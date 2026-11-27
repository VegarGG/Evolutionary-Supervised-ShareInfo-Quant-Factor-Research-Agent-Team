"""Whitelist builder for public research protocol cards and private evaluator protocols."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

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
        k: raw["gates"][k]
        for k in ("w1_factor", "w1_strategy", "w2_factor", "w2_strategy")
        if k in raw.get("gates", {})
    }
    policy = (
        yaml.safe_load(policy_yaml.read_text(encoding="utf-8"))
        if policy_yaml and policy_yaml.is_file()
        else {"release_w3_metrics": False}
    )
    return {"protocol": public, "policy": policy}
