"""Stratified point-in-time CSI300 subset snapshot builder (Rung S1 / S2).

Selects N CSI300 constituents strictly from membership active on or before W0.start
(preventing future-constituent survivorship bias), slices date history from a warm-up
buffer before W0.start through W3.end, builds the canonical dense panel, and writes
verified full + research (W0) snapshots for instant offline reuse.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import uuid
from datetime import date, timedelta
from pathlib import Path

import polars as pl
from pydantic import JsonValue
from qfr_core.config import EpochConfig
from qfr_core.data.panel import (
    DATE,
    INSTRUMENT,
    MEMBERSHIP_SCHEMA,
    build_panel,
    equal_weight_benchmark,
    sanity_checks,
)
from qfr_core.data.qlib import QlibDirectory, QlibError
from qfr_core.data.snapshot import (
    Snapshot,
    SnapshotData,
    SnapshotSource,
    ZoneDirs,
    file_sha256,
)
from qfr_core.logging import JsonLogger

from qfr_eval.ingest.cn import safe_extract
from qfr_eval.ingest.integrity import calendar_coverage, coverage_error, reusable_snapshots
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


def scheduled_csi300_membership(
    membership: pl.DataFrame,
    available: set[str],
    calendar: list[date],
    subset_size: int,
    seed: int,
    schedule: list[date] | None = None,
) -> pl.DataFrame:
    """Default to the first trading session of each month. Honor intervening index exits."""
    if not calendar or subset_size < 1:
        raise ValueError("scheduled CSI selection needs a calendar and a positive subset size")
    if schedule is None:
        schedule = [
            day for i, day in enumerate(calendar) if not i or day.month != calendar[i - 1].month
        ]
    elif set(schedule) - set(calendar):
        raise ValueError("CSI rebalance dates must be trading sessions within the build window")
    dates = sorted({calendar[0], *schedule})
    selected_intervals = []
    for i, day in enumerate(dates):
        through = dates[i + 1] - timedelta(days=1) if i + 1 < len(dates) else calendar[-1]
        active = membership.filter(
            (pl.col("universe") == "csi300") & (pl.col("start") <= day) & (pl.col("end") >= day)
        )
        if active.is_empty():
            continue
        names = set(active.get_column(INSTRUMENT).to_list())
        if absent := names - available:
            raise ValueError(f"missing historical data for CSI members: {sorted(absent)}")
        chosen = select_asof_csi300_subset(
            active, available, day, min(subset_size, len(names)), seed
        )
        selected_intervals.append(
            active.filter(pl.col(INSTRUMENT).is_in(chosen)).select(
                "universe",
                INSTRUMENT,
                pl.lit(day).alias("start"),
                pl.min_horizontal(pl.col("end"), pl.lit(through)).alias("end"),
            )
        )
    if not selected_intervals:
        raise ValueError("no eligible constituents on the CSI rebalance schedule")
    return pl.concat(selected_intervals).select(list(MEMBERSHIP_SCHEMA)).sort(INSTRUMENT, "start")


def build_csi300_subset_snapshots(
    archive_path: Path,
    work_dir: Path,
    epoch: EpochConfig,
    subset_size: int = 30,
    warmup_calendar_days: int = 400,
    benchmark_symbol: str = "SH000300",
    seed: int = 20261126,
    *,
    dataset_id: str | None = None,
    rebalance_dates: list[date] | None = None,
    max_missing_sessions_per_symbol: int = 0,
    logger: JsonLogger | None = None,
) -> BuildResult:
    """Build a versioned CSI subset. Each scheduled selection uses that session's index members.

    The epoch must name its W3 end. Every selected stock must have data spanning its
    membership intervals between W0.start and W3.end; suspended sessions inside that span
    are recorded by the archive and flagged in the panel. `max_missing_sessions_per_symbol`
    is the explicit allowance for sessions outside the span, and it is written, with the
    gaps it admits, into the full snapshot manifest.
    """
    if work_dir.name == "csi300_s1" or dataset_id == "csi300_s1":
        raise ValueError("csi300_s1 is frozen; use a new CSI dataset ID")
    if epoch.W3.end is None:
        raise ValueError("resolve the epoch end against the trading calendar before a CSI build")
    if dataset_id is None and re.fullmatch(r"csi300_s\d+", work_dir.name):
        dataset_id = work_dir.name
    if dataset_id is not None:
        if not re.fullmatch(r"csi300_s(?:[2-9]|[1-9]\d+)", dataset_id):
            raise ValueError("expected versioned CSI dataset ID such as csi300_s2")
        if work_dir.name != dataset_id:
            work_dir = work_dir / dataset_id
    schedule = sorted(set(rebalance_dates)) if rebalance_dates is not None else None
    zones = ZoneDirs.under(work_dir / "snapshots")
    archive_sha = file_sha256(archive_path)
    end_bound = epoch.W3.end
    epoch_json = epoch.model_dump(mode="json") if dataset_id else None
    schedule_json = [d.isoformat() for d in schedule] if schedule is not None else None

    def identity(full: Snapshot, research: Snapshot) -> dict[str, bool]:
        details, rw = full.manifest.source_details, research.manifest.research_window
        recorded = full.manifest.checks.get("calendar_coverage")
        allowance = (
            recorded.get("max_missing_sessions_per_symbol") if isinstance(recorded, dict) else None
        )
        return {
            "source": full.manifest.source == "cn",
            "archive_sha256": full.manifest.archive_sha256 == archive_sha,
            "subset_size": details.get("subset_size") == subset_size,
            "seed": details.get("seed") == seed,
            "dataset_id": details.get("dataset_id") == dataset_id,
            "epoch_config": details.get("epoch_config") == epoch_json,
            "scheduled_rebalances": details.get("scheduled_rebalances") == schedule_json,
            "asof_selection_date": details.get("asof_selection_date") == epoch.W0.start.isoformat(),
            "warmup_calendar_days": details.get("warmup_calendar_days") == warmup_calendar_days,
            "benchmark_symbol": details.get("benchmark_symbol") == benchmark_symbol,
            "max_missing_sessions_per_symbol": allowance == max_missing_sessions_per_symbol,
            "research_cutoff": research.manifest.research_cutoff == epoch.W0.end,
            "research_window": rw is not None
            and (rw.start, rw.end) == (epoch.W0.start, epoch.W0.end),
            "w3_end": full.manifest.date_range.end == end_bound,
        }

    reused = reusable_snapshots(
        zones,
        identity,
        entity={
            "dataset": dataset_id or work_dir.name,
            "source": "cn",
            "archive_sha256": archive_sha,
        },
        logger=logger,
    )
    if reused is not None:
        return reused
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
    if all_calendar[0] > epoch.W0.start or all_calendar[-1] < end_bound:
        raise ValueError("the CSI archive calendar does not span the resolved epoch")
    calendar = [d for d in all_calendar if start_bound <= d <= end_bound]

    membership_all = qdir.membership("csi300")
    available = set(qdir.symbols())
    if dataset_id is not None or schedule is not None:
        membership = scheduled_csi300_membership(
            membership_all, available, calendar, subset_size, seed, schedule
        )
        selected = sorted(set(membership.get_column(INSTRUMENT).to_list()))
    else:
        selected = select_asof_csi300_subset(
            membership_all, available, epoch.W0.start, subset_size, seed=seed
        )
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
    # Per-symbol coverage of the trading calendar. A stock has panel rows only between its
    # first and last traded bar, so a required session outside that span is missing; a
    # session inside it without a close is a suspension the archive recorded.
    window = (epoch.W0.start, end_bound)
    covered: dict[str, list[date]] = {}
    for sym, frame in zip(selected, frames, strict=True):
        first_bar, last_bar = frame.get_column(DATE).min(), frame.get_column(DATE).max()
        covered[sym] = (
            [day for day in calendar if first_bar <= day <= last_bar]
            if isinstance(first_bar, date) and isinstance(last_bar, date)
            else []
        )
    coverage = calendar_coverage(
        calendar,
        membership.select(INSTRUMENT, "start", "end").iter_rows(),
        covered,
        window=window,
        max_missing_sessions_per_symbol=max_missing_sessions_per_symbol,
    )
    if coverage.violations:
        raise ValueError(coverage_error(coverage, window))
    observations = pl.concat([f for f in frames if not f.is_empty()], how="vertical_relaxed")
    panel = build_panel(observations, calendar, membership)
    if dataset_id is not None or schedule is not None:
        # Do not expose pre-entry rows of a name selected only by a later rebalance.
        first_selected = membership.group_by(INSTRUMENT).agg(pl.col("start").min())
        panel = (
            panel.join(first_selected, on=INSTRUMENT)
            .filter(pl.col(DATE) >= pl.col("start"))
            .drop("start")
        )
    checks = {**sanity_checks(panel), "calendar_coverage": coverage.summary}

    try:
        idx = qdir.frame(benchmark_symbol, ["close"], all_calendar, ["close"]).filter(
            (pl.col(DATE) >= calendar[0]) & (pl.col(DATE) <= calendar[-1])
        )
        bench = idx.sort(DATE).select(
            DATE, (pl.col("close") / pl.col("close").shift(1) - 1.0).alias("benchmark_ret")
        )
        bench_name = benchmark_symbol
    except QlibError:
        benchmark_panel = panel
        if dataset_id is not None or schedule is not None:
            benchmark_panel = panel.with_columns(
                pl.col("in_csi300").shift(1).over(INSTRUMENT).fill_null(False)
            )
        bench = equal_weight_benchmark(benchmark_panel, "csi300")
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
        release_tag=dataset_id or "local_qlib_subset",
        archive_sha256=archive_sha,
        source_details={
            "provider": "chenditc/investment_data",
            "dataset_id": dataset_id,
            "epoch_config": epoch_json,
            "scheduled_rebalances": list[JsonValue](schedule_json)
            if schedule_json is not None
            else None,
            "subset_size": subset_size,
            "asof_selection_date": epoch.W0.start.isoformat(),
            "seed": seed,
            "warmup_calendar_days": warmup_calendar_days,
            "benchmark_symbol": benchmark_symbol,
            "selected_instruments": list[JsonValue](selected),
        },
        conventions={
            "prices": "adjusted; close_raw = close / factor",
            "universe": (
                "scheduled stratified CSI300 selection, effective inclusive membership intervals"
                if dataset_id is not None or schedule is not None
                else "as-of W0.start stratified CSI300 subset with point-in-time intervals"
            ),
            "benchmark": bench_name,
        },
        checks=checks,
    )
    return build_zones(zones, data, source, epoch, ["full", "research"], logger=logger)
