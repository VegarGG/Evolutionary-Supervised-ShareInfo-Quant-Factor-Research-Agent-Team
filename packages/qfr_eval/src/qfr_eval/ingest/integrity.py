"""Fail-closed plumbing shared by the dataset builders.

The builders decide what the data means. This module only makes sure that a build either
finishes on complete, identified inputs or stops with a reason:

- files are written through a temporary name and renamed, so a failed fetch never damages
  the last good cache;
- every symbol must cover the trading calendar from W0.start to W3.end, less an explicit,
  recorded allowance;
- an existing pair of snapshots is reused only when it is a verified pair with exactly the
  requested identity, and a pair that cannot be read is reported, never ignored.
"""

from __future__ import annotations

import logging
import os
import uuid
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import JsonValue
from qfr_core.config import canonical_json
from qfr_core.data.snapshot import CURRENT, Snapshot, ZoneDirs, current_snapshot, read_snapshot
from qfr_core.logging import JsonLogger

from qfr_eval.ingest.zones import BuildResult

_STDLIB = logging.getLogger("qfr_eval.ingest")
_ERROR_TEXT_LIMIT = 500


def log_event(
    logger: JsonLogger | None,
    level: Literal["info", "warning"],
    event: str,
    *,
    outcome: Literal["ok", "failed", "skipped", "fallback"],
    payload: dict[str, JsonValue],
    error_type: str | None = None,
) -> None:
    """One structured line through the shared logger, or through stdlib logging without one.

    A build that was started without a JsonLogger still reports: the stdlib record carries
    the same fields as canonical JSON, and a service that installs the bridge forwards it.
    """
    if logger is not None:
        fields: dict[str, Any] = {"outcome": outcome, "payload": payload}
        if error_type is not None:
            fields["error_type"] = error_type
        getattr(logger.logger, level)(event, **fields)
        return
    record: dict[str, JsonValue] = {"event": event, "outcome": outcome, "payload": payload}
    if error_type is not None:
        record["error_type"] = error_type
    _STDLIB.log(
        logging.WARNING if level == "warning" else logging.INFO, "%s", canonical_json(record)
    )


def _fsync_directory(directory: Path) -> None:
    try:
        handle = os.open(directory, os.O_RDONLY)
    except OSError:
        return  # Not every platform opens a directory. The rename itself is still atomic.
    try:
        os.fsync(handle)
    except OSError:
        pass  # Same: some file systems refuse to sync a directory handle.
    finally:
        os.close(handle)


def publish_file(staged: Path, final: Path) -> None:
    """Flush a finished temporary file to disk and rename it into place."""
    with staged.open("rb") as handle:
        os.fsync(handle.fileno())
    os.replace(staged, final)
    _fsync_directory(final.parent)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Replace `path` with `data`. A reader sees the old content or the new, never a part."""
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with staged.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    _fsync_directory(path.parent)


@dataclass(frozen=True)
class CoverageReport:
    """`summary` goes into the full snapshot manifest. `violations` stop the build."""

    summary: dict[str, JsonValue]
    violations: tuple[str, ...]


def calendar_coverage(
    calendar: Sequence[date],
    required: Iterable[tuple[str, date, date]],
    covered: Mapping[str, Collection[date]],
    *,
    window: tuple[date, date],
    max_missing_sessions_per_symbol: int,
) -> CoverageReport:
    """Check that each symbol covers the trading calendar inside its required intervals.

    `calendar` is ascending. `required` holds inclusive (symbol, start, end) intervals,
    clipped here to `window`, which is (W0.start, W3.end). `covered` holds, per symbol, the
    sessions for which the source has a record. A required session that is not covered is
    missing. The allowance is per symbol and defaults to none at the call sites, so a build
    stops unless the operator accepts the gaps, and accepted gaps are written down.
    """
    if max_missing_sessions_per_symbol < 0:
        raise ValueError("max_missing_sessions_per_symbol cannot be negative")
    first, last = window
    sessions = list(calendar[bisect_left(calendar, first) : bisect_right(calendar, last)])
    needed: dict[str, set[date]] = {}
    for symbol, start, end in required:
        bucket = needed.setdefault(symbol, set())
        low, high = max(start, first), min(end, last)
        if low <= high:
            bucket.update(sessions[bisect_left(sessions, low) : bisect_right(sessions, high)])
    gaps: dict[str, list[date]] = {}
    for symbol in sorted(needed):
        absent = sorted(needed[symbol].difference(covered.get(symbol, ())))
        if absent:
            gaps[symbol] = absent
    summary: dict[str, JsonValue] = {
        "window": [first.isoformat(), last.isoformat()],
        "sessions": len(sessions),
        "symbols": len(needed),
        "max_missing_sessions_per_symbol": max_missing_sessions_per_symbol,
        "missing_sessions": {symbol: len(days) for symbol, days in gaps.items()},
        "missing_ranges": {
            symbol: [days[0].isoformat(), days[-1].isoformat()] for symbol, days in gaps.items()
        },
    }
    violations = tuple(
        f"{symbol} lacks {len(days)} of {len(needed[symbol])} required sessions "
        f"({days[0].isoformat()}..{days[-1].isoformat()})"
        for symbol, days in gaps.items()
        if len(days) > max_missing_sessions_per_symbol
    )
    return CoverageReport(summary, violations)


def coverage_error(report: CoverageReport, window: tuple[date, date]) -> str:
    """The refusal text for a failed coverage check."""
    shown, total = report.violations[:10], len(report.violations)
    more = f" and {total - len(shown)} more" if total > len(shown) else ""
    return (
        f"incomplete trading-calendar coverage from {window[0].isoformat()} to "
        f"{window[1].isoformat()}: {'; '.join(shown)}{more}. Fix the source, or accept the "
        "gaps explicitly with max_missing_sessions_per_symbol (recorded in the manifest)"
    )


def reusable_snapshots(
    zones: ZoneDirs,
    identity: Callable[[Snapshot, Snapshot], Mapping[str, bool]],
    *,
    entity: dict[str, JsonValue],
    logger: JsonLogger | None = None,
) -> BuildResult | None:
    """The current full and research snapshots, if they are a verified pair with this identity.

    `identity` names each property the request fixes and says whether the pair has it. The
    research snapshot must also be the one derived from that full snapshot. There is nothing
    to reuse on a first build. A pointer or snapshot that cannot be read or verified is
    logged with the dataset it belongs to, and the build goes on to write a fresh pair.
    """
    if not (zones.full / CURRENT).is_file() and not (zones.research / CURRENT).is_file():
        return None
    try:
        full = read_snapshot(current_snapshot(zones.full), verify=True)
        research = read_snapshot(current_snapshot(zones.research), verify=True)
        checks: dict[str, bool] = {
            "full_zone": full.manifest.zone == "full",
            "research_zone": research.manifest.zone == "research",
            "paired_parent": research.manifest.parent_snapshot_id == full.snapshot_id,
            "paired_source": (
                research.manifest.source,
                research.manifest.release_tag,
                research.manifest.archive_sha256,
            )
            == (full.manifest.source, full.manifest.release_tag, full.manifest.archive_sha256),
            **identity(full, research),
        }
    except Exception as exc:
        log_event(
            logger,
            "warning",
            "snapshot_reuse_check_failed",
            outcome="fallback",
            payload={**entity, "error": str(exc)[:_ERROR_TEXT_LIMIT]},
            error_type=type(exc).__name__,
        )
        return None
    ids: dict[str, JsonValue] = {
        "full_snapshot_id": full.snapshot_id,
        "research_snapshot_id": research.snapshot_id,
    }
    differing = sorted(name for name, same in checks.items() if not same)
    if differing:
        log_event(
            logger,
            "info",
            "snapshot_rebuild_required",
            outcome="ok",
            payload={**entity, **ids, "differs": list[JsonValue](differing)},
        )
        return None
    log_event(logger, "info", "snapshot_reused", outcome="skipped", payload={**entity, **ids})
    return BuildResult({"full": full, "research": research})
