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
            "5 bps buy / 15 bps sell including stamp duty)."
        ),
    },
    "cn_etf_e1": {
        "label": "Chinese Industry-Level ETFs 20-Sector Universe (Rung E1)",
        "dir": "datasets/cn_etf_e1",
        "protocol": "configs/protocols/cn_industry_etf_daily_v1.yaml",
        "epoch": "stage_a_2022_2026",
        "market_note": (
            "Historical 20-fund Chinese sector ETF snapshot. Reference costs are "
            "3 bps per side. The historical price adjustment is unreliable on dividend payers."
        ),
    },
    "csi300_s2": {
        "label": "CSI300 scheduled point-in-time subset (S2)",
        "dir": "datasets/csi300_s2",
        "protocol": "configs/protocols/cn_csi300_subset_v1.yaml",
        "epoch": "snapshot",
        "market_note": "Stock membership follows dated index selections and exits.",
    },
    "cn_etf_e2": {
        "label": "Point-in-time Chinese ETF universe (E2)",
        "dir": "datasets/cn_etf_e2",
        "protocol": "configs/protocols/cn_industry_etf_daily_v1.yaml",
        "epoch": "snapshot",
        "market_note": "ETF membership follows dated eligibility. Prices use a total-return chain.",
    },
}
