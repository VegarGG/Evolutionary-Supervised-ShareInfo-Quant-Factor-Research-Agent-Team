"""Shared static dataset specifications for Stage A evolutionary campaigns."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

DATASET_SPECS: dict[str, dict[str, str]] = {
    "csi300_s1": {
        "label": "A-Share CSI300 Stratified 30-Stock Subset (Rung S1)",
        "dir": "datasets/csi300_s1",
        "protocol": "configs/protocols/cn_csi300_subset_v1.yaml",
        "epoch": "stage_a_2022_2026",
        "market_note": (
            "China A-share CSI300 equities (T+1 settlement, 10%/20% price limits, "
            "5 bps buy / 15 bps sell incl. stamp duty). Focus on cross-sectional momentum, "
            "mean-reversion, volume-price divergence, volatility-scaled trend, and VWAP/close flow."
        ),
    },
    "cn_etf_e1": {
        "label": "Chinese Industry-Level ETFs 20-Sector Universe (Rung E1)",
        "dir": "datasets/cn_etf_e1",
        "protocol": "configs/protocols/cn_industry_etf_daily_v1.yaml",
        "epoch": "stage_a_2022_2026",
        "market_note": (
            "20 liquid Chinese sector/industry ETFs (zero stamp duty: 3 bps buy / 3 bps sell). "
            "Focus on cross-industry rotation, medium-horizon smoothed trend, volume-surge "
            "confirmation, dispersion/volatility scaling, and overextension reversal."
        ),
    },
}
