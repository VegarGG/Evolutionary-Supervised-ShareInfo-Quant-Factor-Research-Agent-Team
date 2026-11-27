"""Stratified point-in-time CSI300 subset snapshot builder (Rung S1 / S2).

Selects N CSI300 constituents strictly from membership active on or before W0.start
(preventing future-constituent survivorship bias), slices date history from a warm-up
buffer before W0.start through W3.end, builds the canonical dense panel, and writes
verified full + research (W0) snapshots for instant offline reuse.
"""

from __future__ import annotations

import hashlib
import shutil
import uuid
from datetime import date, timedelta
from pathlib import Path

import polars as pl
from pydantic import JsonValue
from qfr_core.config import EpochConfig
from qfr_core.data.panel import DATE, INSTRUMENT, build_panel, equal_weight_benchmark, sanity_checks
from qfr_core.data.qlib import QlibDirectory, QlibError
from qfr_core.data.snapshot import (
    SnapshotData,
    SnapshotSource,
    ZoneDirs,
    current_snapshot,
    file_sha256,
    read_snapshot,
)

from qfr_eval.ingest.cn import safe_extract
from qfr_eval.ingest.zones import BuildResult, build_zones


def select_asof_csi300_subset(
    membership: pl.DataFrame,
    available_symbols: set[str],
    asof_date: date,
    subset_size: int,
    seed: int = 20261126,
) -> list[str]:
    """Deterministically stratify active CSI300 constituents across SH, SZ, and ChiNext/STAR."""
    active = (
        membership.filter(
            (pl.col("universe") == "csi300")
            & (pl.col("start") <= asof_date)
            & (pl.col("end") >= asof_date)
        )
        .get_column(INSTRUMENT)
        .unique()
        .sort()
        .to_list()
    )
    eligible = [s for s in active if s in available_symbols]
    if len(eligible) < subset_size:
        raise ValueError(
            f"only {len(eligible)} CSI300 members active on {asof_date}; requested {subset_size}"
        )
    buckets: dict[str, list[str]] = {"sh_main": [], "sz_main": [], "growth": []}
    for sym in eligible:
        if sym.startswith(("SH688", "SH689", "SZ300", "SZ301")):
            buckets["growth"].append(sym)
        elif sym.startswith("SH"):
            buckets["sh_main"].append(sym)
        else:
            buckets["sz_main"].append(sym)

    def ranked(items: list[str]) -> list[str]:
        return sorted(
            items,
            key=lambda x: hashlib.sha256(f"{seed}:{x}".encode()).hexdigest(),
        )

    ordered_buckets = {k: ranked(v) for k, v in buckets.items() if v}
    total = len(eligible)
    selected: list[str] = []
    quotas = {k: max(1, round(subset_size * len(v) / total)) for k, v in ordered_buckets.items()}
    for k, items in ordered_buckets.items():
        selected.extend(items[: quotas[k]])
    if len(selected) > subset_size:
        selected = selected[:subset_size]
    elif len(selected) < subset_size:
        seen = set(selected)
        pool = ranked(eligible)
        for sym in pool:
            if sym not in seen:
                selected.append(sym)
                if len(selected) == subset_size:
                    break
    return sorted(selected)


def build_csi300_subset_snapshots(
    archive_path: Path,
    work_dir: Path,
    epoch: EpochConfig,
    subset_size: int = 30,
    warmup_calendar_days: int = 400,
    benchmark_symbol: str = "SH000300",
    seed: int = 20261126,
) -> BuildResult:
    """Build or reuse full + research (W0) snapshots for a CSI300 subset."""
    zones = ZoneDirs.under(work_dir / "snapshots")
    archive_sha = file_sha256(archive_path)
    start_bound = epoch.W0.start - timedelta(days=warmup_calendar_days)
    try:
        full_snap = read_snapshot(current_snapshot(zones.full), verify=True)
        res_snap = read_snapshot(current_snapshot(zones.research), verify=True)
        rw = res_snap.manifest.research_window
        w3_match = (
            full_snap.manifest.date_range.end == epoch.W3.end if epoch.W3.end is not None else True
        )
        if (
            full_snap.manifest.archive_sha256 == archive_sha
            and full_snap.manifest.source_details.get("subset_size") == subset_size
            and full_snap.manifest.source_details.get("seed") == seed
            and full_snap.manifest.source_details.get("asof_selection_date")
            == epoch.W0.start.isoformat()
            and res_snap.manifest.research_cutoff == epoch.W0.end
            and rw is not None
            and rw.start == epoch.W0.start
            and rw.end == epoch.W0.end
            and full_snap.manifest.date_range.start >= start_bound
            and w3_match
        ):
            return BuildResult({"full": full_snap, "research": res_snap})
    except Exception:
        pass
    extracted = work_dir / "extracted" / archive_sha
    if not extracted.is_dir():
        staging = extracted.with_name(f".{archive_sha}.{uuid.uuid4().hex}")
        try:
            safe_extract(archive_path, staging, limit=4 * (1 << 30))
            staging.parent.mkdir(parents=True, exist_ok=True)
            staging.replace(extracted)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    qdir = QlibDirectory.locate(extracted)
    all_calendar = qdir.calendar()
    start_bound = epoch.W0.start - timedelta(days=warmup_calendar_days)
    end_bound = epoch.W3.end or all_calendar[-1]
    calendar = [d for d in all_calendar if start_bound <= d <= end_bound]

    membership_all = qdir.membership("csi300")
    available = set(qdir.symbols())
    selected = select_asof_csi300_subset(
        membership_all, available, epoch.W0.start, subset_size, seed=seed
    )

    # Keep point-in-time csi300 intervals for selected names within [start_bound, end_bound].
    # Also ensure selected names remain eligible across the subset benchmark experiment if they were
    # selected as-of W0.start, while preserving suspensions and listing rules.
    membership = membership_all.filter(
        pl.col(INSTRUMENT).is_in(selected)
        & (pl.col("end") >= calendar[0])
        & (pl.col("start") <= calendar[-1])
    ).with_columns(
        pl.max_horizontal(pl.col("start"), pl.lit(calendar[0])).alias("start"),
        pl.min_horizontal(pl.col("end"), pl.lit(calendar[-1])).alias("end"),
    )

    required = ["open", "high", "low", "close", "volume", "amount", "factor"]
    optional = ["vwap"]
    frames = [
        qdir.frame(sym, [*required, *optional], all_calendar, required).filter(
            (pl.col(DATE) >= calendar[0]) & (pl.col(DATE) <= calendar[-1])
        )
        for sym in selected
    ]
    observations = pl.concat([f for f in frames if not f.is_empty()], how="vertical_relaxed")
    panel = build_panel(observations, calendar, membership)
    checks = sanity_checks(panel)

    try:
        idx = qdir.frame(benchmark_symbol, ["close"], all_calendar, ["close"]).filter(
            (pl.col(DATE) >= calendar[0]) & (pl.col(DATE) <= calendar[-1])
        )
        bench = idx.sort(DATE).select(
            DATE, (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("benchmark_ret")
        )
        bench_name = benchmark_symbol
    except QlibError:
        bench = equal_weight_benchmark(panel, "csi300")
        bench_name = "equal_weight_csi300_subset"

    first_day = panel.get_column(DATE).min()
    last_day = panel.get_column(DATE).max()
    cal_df = (
        pl.DataFrame({DATE: pl.Series(calendar, dtype=pl.Date)})
        .filter((pl.col(DATE) >= first_day) & (pl.col(DATE) <= last_day))
        .join(bench, on=DATE, how="left")
        .with_columns(pl.col("benchmark_ret").cast(pl.Float64))
        .sort(DATE)
    )
    data = SnapshotData(panel=panel, membership=membership, calendar=cal_df)
    source = SnapshotSource(
        source="cn",
        release_tag="local_qlib_subset",
        archive_sha256=archive_sha,
        source_details={
            "provider": "chenditc/investment_data",
            "subset_size": subset_size,
            "asof_selection_date": epoch.W0.start.isoformat(),
            "seed": seed,
            "selected_instruments": list[JsonValue](selected),
        },
        conventions={
            "prices": "adjusted; close_raw = close / factor",
            "universe": "as-of W0.start stratified CSI300 subset with point-in-time intervals",
            "benchmark": bench_name,
        },
        checks=checks,
    )
    return build_zones(zones, data, source, epoch, ["full", "research"])
