"""Chinese Industry ETF ingest & live connector suite (Public Cache, RiceQuant, iFind).

Supports two operational modes sharing the exact same canonical SnapshotData contract:
1. Default Test/Evolution Mode ('public'): Downloads free public Chinese ETF daily bars
   with a dated action ledger or a validated constant-scale adjusted series ONCE,
   writes a SHA-256-pinned Parquet bundle to local cache, and builds full + research (W0)
   snapshots offline on every subsequent run with zero repeated downloads.
2. Exit-Gate / Deployment Mode ('rqdata' or 'ifind'): Connects to RiceQuant RQData or
   iFind HTTP API using DSH-stored credentials to fetch live/updated ETF daily bars and
   adjustment factors into the exact same canonical panel schema.
"""

from __future__ import annotations

import hashlib
import importlib
import math
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, Literal

import httpx
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError
from qfr_core.config import EpochConfig, canonical_json
from qfr_core.data.panel import (
    DATE,
    ETF_RAW_CLOSE_RANGE,
    INSTRUMENT,
    MEMBERSHIP_SCHEMA,
    build_panel,
    equal_weight_benchmark,
    sanity_checks,
)
from qfr_core.data.snapshot import (
    Snapshot,
    SnapshotData,
    SnapshotSource,
    ZoneDirs,
    file_sha256,
)
from qfr_core.logging import JsonLogger

from qfr_eval.ingest.integrity import (
    atomic_write_bytes,
    calendar_coverage,
    coverage_error,
    publish_file,
    reusable_snapshots,
)
from qfr_eval.ingest.zones import BuildResult, build_zones

# 20 liquid, non-overlapping Chinese Industry/Sector ETFs all listed on or before early 2021.
DEFAULT_INDUSTRY_ETFS: tuple[tuple[str, str], ...] = (
    ("SH512880", "Brokerage"),
    ("SH512800", "Banking"),
    ("SH512480", "Semiconductor"),
    ("SZ159995", "Chips"),
    ("SH515030", "NewEnergyVehicles"),
    ("SH515790", "Photovoltaics"),
    ("SH512010", "PharmaHealthcare"),
    ("SH512170", "MedicalServices"),
    ("SH512690", "LiquorBeverage"),
    ("SZ159928", "ConsumerStaples"),
    ("SH512660", "DefenseAerospace"),
    ("SH515220", "Coal"),
    ("SH512400", "NonFerrousMetals"),
    ("SH515210", "Steel"),
    ("SH518880", "Gold"),
    ("SH515880", "Telecom5G"),
    ("SH515000", "TechInnovation"),
    ("SH512980", "Media"),
    ("SH512200", "RealEstate"),
    ("SZ159825", "Agriculture"),
)

EASTMONEY_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
IFIND_BASE_URL = "https://quantapi.51ifind.com/api/v1/"
ETF_BENCHMARK: Final = "equal_weight_industry_etf"
BUNDLE_STEM: Final = "etf_daily_bundle_v1"
BUNDLE_MANIFEST: Final = "manifest.json"
# The fixed name older caches used, or the content-addressed name every new bundle gets.
_BUNDLE_FILE: Final = re.compile(rf"{BUNDLE_STEM}(?:-[0-9a-f]{{64}})?\.parquet")
_SHARES_PER_LOT: Final = 100.0  # EastMoney and Tencent quote ETF volume in 100-unit lots.
_PRICE_NAMES: Final = ("open", "high", "low", "close")


class EtfIngestError(ValueError):
    """Failed to fetch, verify, or normalize Chinese ETF observations."""


class EtfAction(BaseModel):
    """Entitlements per unit held at the preceding close, effective on the keyed ex-date."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    units_after: float = Field(default=1.0, gt=0)
    cash_cny: float = Field(default=0.0, ge=0)


type ActionLedger = dict[tuple[str, date], EtfAction]


def verify_total_returns(frame: pl.DataFrame) -> None:
    """Check consecutive close gross returns against independent raw closes and entitlements."""
    required = {"source_close", "cash_cny", "units_after", "close", "factor"}
    if missing := required.difference(frame.columns):
        raise EtfIngestError(f"ETF bundle lacks total-return evidence: {sorted(missing)}")
    ordered = frame.sort(INSTRUMENT, DATE)
    if ordered.select(pl.struct(INSTRUMENT, DATE).is_duplicated().any()).item():
        raise EtfIngestError("duplicate ETF adjustment observations")
    raw, adj = pl.col("source_close"), pl.col("close")
    units, cash, factor = pl.col("units_after"), pl.col("cash_cny"), pl.col("factor")
    invalid = (
        pl.any_horizontal([pl.col(key).is_null() | ~pl.col(key).is_finite() for key in required])
        | (raw <= 0)
        | (adj <= 0)
        | (factor <= 0)
        | (units <= 0)
        | (cash < 0)
    )
    expected = (raw * units + cash) / raw.shift(1).over(INSTRUMENT)
    actual = adj / adj.shift(1).over(INSTRUMENT)
    if ordered.filter(
        invalid
        | ((actual - expected).abs() > 1e-10 * expected)
        | ((adj - raw * factor).abs() > 1e-10 * adj)
    ).height:
        raise EtfIngestError(
            "ETF adjusted returns violate the multiplicative total-return invariant"
        )


def _link_bars(
    rows: list[dict[str, object]], actions: ActionLedger | None, *, trade_value: bool
) -> pl.DataFrame:
    """Raw OHLC in, split/dividend-reinvested OHLC out. Without actions require a stable scale."""
    raw = pl.DataFrame(rows).sort(INSTRUMENT, DATE)
    action_values = actions or {}
    observed = list(raw.select(INSTRUMENT, DATE).iter_rows())
    if action_values.keys() - set(observed):
        raise EtfIngestError("an ex-date or symbol in the action ledger has no corresponding bar")
    raw = raw.with_columns(
        pl.Series(
            "units_after",
            [action_values[k].units_after if k in action_values else 1.0 for k in observed],
        ),
        pl.Series(
            "cash_cny", [action_values[k].cash_cny if k in action_values else 0.0 for k in observed]
        ),
        pl.col("close").alias("source_close"),
    )
    if actions is None:
        # A moving post/raw ratio is not evidence of an ex-date. Never infer actions from it.
        raw = raw.with_columns((pl.col("post_close") / pl.col("source_close")).alias("factor"))
    else:
        # Reinvest cash at the ex-date close, expressed per original unit.
        step = pl.col("units_after") + pl.col("cash_cny") / pl.col("source_close")
        raw = raw.with_columns(step.cum_prod().over(INSTRUMENT).alias("factor"))
    linked = raw.with_columns(
        pl.col(name) * pl.col("factor") for name in ("open", "high", "low", "close")
    )
    verify_total_returns(linked)
    if trade_value:
        linked = linked.with_columns(
            pl.when(pl.col("volume") > 0)
            .then(pl.col("amount") / pl.col("volume") * pl.col("factor"))
            .alias("vwap")
        )
    return linked.drop("post_close", strict=False)


class EtfBundleManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    format: Literal["qfr-etf-bundle/1"] = "qfr-etf-bundle/1"
    provider: Literal["public_eastmoney", "public_tencent", "rqdata", "ifind"]
    fetched_at: str
    start_date: str
    end_date: str
    symbols: list[str]
    row_count: int = Field(gt=0)
    parquet_file: str
    parquet_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _to_eastmoney_secid(symbol: str) -> str:
    prefix, code = symbol[:2].upper(), symbol[2:]
    if prefix == "SH":
        return f"1.{code}"
    if prefix == "SZ":
        return f"0.{code}"
    raise EtfIngestError(f"unsupported ETF exchange prefix in {symbol}")


def _to_rqdata_id(symbol: str) -> str:
    prefix, code = symbol[:2].upper(), symbol[2:]
    return f"{code}.XSHG" if prefix == "SH" else f"{code}.XSHE"


def _to_ifind_code(symbol: str) -> str:
    prefix, code = symbol[:2].upper(), symbol[2:]
    return f"{code}.SH" if prefix == "SH" else f"{code}.SZ"


def _vendor_number(value: Any, where: str, name: str, *, positive: bool) -> float:
    """A finite number from a vendor payload, or a refusal that names the bar and the field."""
    if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
        raise EtfIngestError(f"{where}: {name} is missing")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise EtfIngestError(f"{where}: {name} is not a number") from None
    if not math.isfinite(number):
        raise EtfIngestError(f"{where}: {name} is not finite")
    if number < 0 or (positive and number == 0):
        raise EtfIngestError(
            f"{where}: {name} must be {'positive' if positive else 'zero or more'}"
        )
    return number


def _vendor_day(value: Any, where: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        raise EtfIngestError(f"{where}: the bar date is not a calendar date") from None


def _vendor_request(
    http: httpx.Client, method: str, url: str, where: str, **kwargs: Any
) -> dict[str, Any]:
    """The JSON object of a successful vendor response. Anything else stops the fetch.

    The transport error is not chained: a request object can carry a credential header.
    """
    try:
        response = http.request(method, url, **kwargs)
    except httpx.HTTPError as exc:
        raise EtfIngestError(f"{where}: request failed ({type(exc).__name__})") from None
    if not response.is_success:
        raise EtfIngestError(f"{where}: HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError:
        raise EtfIngestError(f"{where}: the response is not JSON") from None
    if not isinstance(body, dict):
        raise EtfIngestError(f"{where}: the response is not a JSON object")
    return body


def _requested(codes: dict[str, str], code: Any, provider: str) -> str:
    symbol = codes.get(code) if isinstance(code, str) else None
    if symbol is None:
        raise EtfIngestError(f"{provider} returned an instrument that was not requested")
    return symbol


class _VendorBars:
    """The validated raw bars of one fetch. Nothing is repaired, defaulted or skipped.

    A bar is complete or the fetch fails: finite positive open, high, low and close that
    are mutually consistent, finite volume and trade value of zero or more, one bar per
    symbol and date, inside the requested dates, for a requested symbol. With an adjusted
    series, every bar has exactly one finite positive adjusted close, and no adjusted close
    is left without a bar.
    """

    def __init__(self, provider: str, symbols: Sequence[str], start: date, end: date) -> None:
        self.provider = provider
        self._symbols = list(symbols)
        self._start, self._end = start, end
        self._bars: dict[tuple[str, date], dict[str, float]] = {}
        self._adjusted: dict[tuple[str, date], float] = {}

    def _locate(self, symbol: str, day: Any) -> tuple[tuple[str, date], str]:
        where = f"{self.provider} {symbol} {str(day)[:10]}"
        parsed = _vendor_day(day, where)
        if not self._start <= parsed <= self._end:
            raise EtfIngestError(f"{where}: the bar lies outside the requested dates")
        return (symbol, parsed), where

    def add(
        self, symbol: str, day: Any, values: Mapping[str, Any], *, trade_value: bool = True
    ) -> None:
        key, where = self._locate(symbol, day)
        if key in self._bars:
            raise EtfIngestError(f"{where}: duplicate bar")
        bar = {
            name: _vendor_number(values.get(name), where, name, positive=True)
            for name in _PRICE_NAMES
        }
        body_low, body_high = sorted((bar["open"], bar["close"]))
        if not bar["low"] <= body_low <= body_high <= bar["high"]:
            raise EtfIngestError(f"{where}: open, high, low and close are inconsistent")
        bar["volume"] = _vendor_number(values.get("volume"), where, "volume", positive=False)
        if trade_value:
            bar["amount"] = _vendor_number(
                values.get("amount"), where, "trade value", positive=False
            )
        self._bars[key] = bar

    def add_adjusted_close(self, symbol: str, day: Any, value: Any) -> None:
        key, where = self._locate(symbol, day)
        if key in self._adjusted:
            raise EtfIngestError(f"{where}: duplicate adjusted close")
        self._adjusted[key] = _vendor_number(value, where, "adjusted close", positive=True)

    def records(self, *, adjusted: bool, volume_scale: float = 1.0) -> list[dict[str, Any]]:
        """One record per bar in `_link_bars` layout, or a refusal for an incomplete fetch."""
        if not self._symbols:
            raise EtfIngestError("no ETF symbols were requested")
        present = {symbol for symbol, _ in self._bars}
        if absent := [symbol for symbol in self._symbols if symbol not in present]:
            raise EtfIngestError(f"{self.provider} returned no bars for {', '.join(absent)}")
        if adjusted and self._bars.keys() != self._adjusted.keys():
            lacking = sorted(self._bars.keys() - self._adjusted.keys())
            orphaned = sorted(self._adjusted.keys() - self._bars.keys())
            symbol, day = (lacking or orphaned)[0]
            problem = "has no adjusted close" if lacking else "has an adjusted close and no bar"
            raise EtfIngestError(
                f"{self.provider} {symbol} {day.isoformat()} {problem} "
                f"({len(lacking) + len(orphaned)} dates differ between the two series)"
            )
        out: list[dict[str, Any]] = []
        for (symbol, day), bar in sorted(self._bars.items()):
            record: dict[str, Any] = {"date": day, "instrument": symbol}
            record.update({name: bar[name] for name in _PRICE_NAMES})
            record["post_close"] = self._adjusted[(symbol, day)] if adjusted else None
            record["volume"] = bar["volume"] * volume_scale
            if "amount" in bar:
                record["amount"] = bar["amount"]
            out.append(record)
        return out


def fetch_public_eastmoney_etf_bars(
    symbols: list[str],
    start: date,
    end: date,
    *,
    client: httpx.Client | None = None,
    pause_seconds: float = 0.08,
    actions: ActionLedger | None = None,
) -> pl.DataFrame:
    """Fetch raw EastMoney OHLC, trade value in CNY and volume in 100-unit lots."""
    own_client = client is None
    http = client or httpx.Client(
        timeout=30.0,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        follow_redirects=True,
    )
    beg = start.strftime("%Y%m%d")
    end_s = end.strftime("%Y%m%d")
    bars = _VendorBars("EastMoney", symbols, start, end)
    try:
        for sym in symbols:
            secid = _to_eastmoney_secid(sym)
            for fqt in (0, 2) if actions is None else (0,):
                payload = _vendor_request(
                    http,
                    "GET",
                    EASTMONEY_KLINE_URL,
                    f"EastMoney {sym}",
                    params={
                        "secid": secid,
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56,f57",
                        "klt": "101",
                        "fqt": str(fqt),
                        "beg": beg,
                        "end": end_s,
                        "lmt": "10000",
                    },
                )
                data = payload.get("data")
                klines = data.get("klines") if isinstance(data, dict) else None
                if not isinstance(klines, list) or not klines:
                    raise EtfIngestError(f"EastMoney returned empty klines for {sym} (fqt={fqt})")
                for line in klines:
                    # f51..f57: date, open, close, high, low, volume in lots, trade value.
                    parts = str(line).split(",")
                    if len(parts) < 7:
                        raise EtfIngestError(
                            f"EastMoney {sym}: a kline row has {len(parts)} of 7 fields"
                        )
                    if fqt == 0:
                        bars.add(
                            sym,
                            parts[0],
                            {
                                "open": parts[1],
                                "close": parts[2],
                                "high": parts[3],
                                "low": parts[4],
                                "volume": parts[5],
                                "amount": parts[6],
                            },
                        )
                    else:
                        bars.add_adjusted_close(sym, parts[0], parts[2])
                if pause_seconds > 0 and own_client:
                    time.sleep(pause_seconds)
    finally:
        if own_client:
            http.close()

    records = bars.records(adjusted=actions is None, volume_scale=_SHARES_PER_LOT)
    return _link_bars(records, actions, trade_value=True)


class RiceQuantEtfConnector:
    """Exit-gate & deployment connector for Chinese ETFs via RiceQuant RQData."""

    def __init__(self, license_key: str | None = None, rq_module: Any = None) -> None:
        self.license_key = license_key
        self._rq = rq_module

    def fetch(
        self, symbols: list[str], start: date, end: date, *, actions: ActionLedger | None = None
    ) -> pl.DataFrame:
        rq = self._rq or importlib.import_module("rqdatac")
        if self._rq is None:
            if not self.license_key:
                raise EtfIngestError("RQData license key required for live ETF connector")
            rq.init("license", self.license_key)
        order_ids = [_to_rqdata_id(s) for s in symbols]
        id_map = dict(zip(order_ids, symbols, strict=True))
        fields = ["open", "high", "low", "close", "volume", "total_turnover"]
        raw_df = rq.get_price(
            order_book_ids=order_ids,
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            frequency="1d",
            fields=fields,
            adjust_type="none",
            skip_suspended=False,
            expect_df=True,
            market="cn",
        )
        post_df = (
            None
            if actions is not None
            else rq.get_price(
                order_book_ids=order_ids,
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency="1d",
                fields=["close"],
                adjust_type="post",
                skip_suspended=False,
                expect_df=True,
                market="cn",
            )
        )
        bars = _VendorBars("RQData", symbols, start, end)
        for row in self._records(raw_df, "raw bars"):
            bars.add(
                _requested(id_map, row.get("order_book_id"), "RQData"),
                row.get("date"),
                {
                    "open": row.get("open"),
                    "high": row.get("high"),
                    "low": row.get("low"),
                    "close": row.get("close"),
                    "volume": row.get("volume"),
                    "amount": row.get("total_turnover"),
                },
            )
        if actions is None:
            for row in self._records(post_df, "post-adjusted closes"):
                bars.add_adjusted_close(
                    _requested(id_map, row.get("order_book_id"), "RQData"),
                    row.get("date"),
                    row.get("close"),
                )
        return _link_bars(bars.records(adjusted=actions is None), actions, trade_value=True)

    @staticmethod
    def _records(frame: Any, what: str) -> list[dict[str, Any]]:
        if frame is None or bool(getattr(frame, "empty", True)):
            raise EtfIngestError(f"RQData returned empty ETF bar data ({what})")
        records: list[dict[str, Any]] = frame.reset_index().to_dict(orient="records")
        return records


class IfindEtfConnector:
    """Exit-gate & deployment connector for Chinese ETFs via iFind HTTP API."""

    def __init__(
        self,
        credentials: dict[str, str],
        *,
        client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.credentials = credentials
        self._client = client
        self.timeout_seconds = timeout_seconds

    def _access_token(self, http: httpx.Client) -> str:
        if self.credentials.get("access_token"):
            return self.credentials["access_token"]
        refresh = self.credentials.get("refresh_token")
        if not refresh:
            raise EtfIngestError("iFind ETF connector requires access_token or refresh_token")
        body = _vendor_request(
            http,
            "POST",
            IFIND_BASE_URL + "get_access_token",
            "iFind token exchange",
            json={},
            headers={"Content-Type": "application/json", "refresh_token": refresh},
        )
        data = body.get("data")
        token = data.get("access_token") if isinstance(data, dict) else None
        if body.get("errorcode") != 0 or not isinstance(token, str) or not token:
            raise EtfIngestError(f"iFind token exchange failed: code={body.get('errorcode')}")
        return token

    def fetch(
        self, symbols: list[str], start: date, end: date, *, actions: ActionLedger | None = None
    ) -> pl.DataFrame:
        own = self._client is None
        http = self._client or httpx.Client(timeout=self.timeout_seconds, follow_redirects=False)
        try:
            token = self._access_token(http)
            codes = [_to_ifind_code(s) for s in symbols]
            code_map = dict(zip(codes, symbols, strict=True))
            codes_arg = ",".join(codes)

            def query_cps(
                cps: str, indicators: tuple[str, ...]
            ) -> dict[str, list[tuple[Any, dict[str, Any]]]]:
                body = _vendor_request(
                    http,
                    "POST",
                    IFIND_BASE_URL + "cmd_history_quotation",
                    "iFind quotation",
                    json={
                        "codes": codes_arg,
                        "indicators": ",".join(indicators),
                        "startdate": start.isoformat(),
                        "enddate": end.isoformat(),
                        "functionpara": {"CPS": cps, "Fill": "Blank"},
                    },
                    headers={
                        "Content-Type": "application/json",
                        "ifindlang": "cn",
                        "access_token": token,
                    },
                )
                if body.get("errorcode") != 0:
                    raise EtfIngestError(f"iFind quotation error: code={body.get('errorcode')}")
                tables = body.get("tables")
                if not isinstance(tables, list) or not tables:
                    raise EtfIngestError("iFind returned no quotation tables")
                out: dict[str, list[tuple[Any, dict[str, Any]]]] = {}
                for tbl in tables:
                    code = tbl.get("thscode") if isinstance(tbl, dict) else None
                    if not isinstance(code, str) or code not in code_map:
                        raise EtfIngestError("iFind returned an instrument that was not requested")
                    sym = code_map[code]
                    if code in out:
                        raise EtfIngestError(f"iFind returned {sym} in two tables")
                    times, cols = tbl.get("time"), tbl.get("table")
                    if not isinstance(times, list) or not isinstance(cols, dict):
                        raise EtfIngestError(f"iFind {sym}: the quotation table is malformed")
                    for name in indicators:
                        values = cols.get(name)
                        if not isinstance(values, list) or len(values) != len(times):
                            raise EtfIngestError(
                                f"iFind {sym}: indicator {name} does not match the time axis"
                            )
                    out[code] = [
                        (day, {name: cols[name][index] for name in indicators})
                        for index, day in enumerate(times)
                    ]
                return out

            raw_tables = query_cps("no", (*_PRICE_NAMES, "volume", "amount"))
            post_tables = query_cps("3", ("close",)) if actions is None else {}
            bars = _VendorBars("iFind", symbols, start, end)
            for code, sym in code_map.items():
                for day, entry in raw_tables.get(code, []):
                    if not _ifind_blank_session(entry):
                        bars.add(sym, day, entry)
                for day, entry in post_tables.get(code, []):
                    if entry["close"] is not None:
                        bars.add_adjusted_close(sym, day, entry["close"])
            return _link_bars(bars.records(adjusted=actions is None), actions, trade_value=True)
        finally:
            if own:
                http.close()


def _ifind_blank_session(entry: Mapping[str, Any]) -> bool:
    """The request asks iFind for blank fill, so a session without trading has no bar.

    A row with no price at all and no turnover is that absence, exactly as the other
    vendors simply omit the row. The calendar coverage check of the build then decides
    whether the absence is acceptable. A row with only some of its fields is refused.
    """
    no_price = all(entry.get(name) is None for name in _PRICE_NAMES)
    no_turnover = all(entry.get(name) in (None, 0, 0.0) for name in ("volume", "amount"))
    return no_price and no_turnover


def _tencent_rows(body: dict[str, Any], query_symbol: str, key: str, symbol: str) -> list[Any]:
    """The kline rows of one Tencent response. A window before the listing date is empty."""
    data = body.get("data")
    if data is None or data == [] or data == {}:
        return []
    if not isinstance(data, dict):
        raise EtfIngestError(f"Tencent {symbol}: the response data is malformed")
    series = data.get(query_symbol)
    if series is None or series == [] or series == {}:
        return []
    if not isinstance(series, dict):
        raise EtfIngestError(f"Tencent {symbol}: the response data is malformed")
    rows = series.get(key)
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise EtfIngestError(f"Tencent {symbol}: the kline list is malformed")
    return rows


def fetch_public_tencent_etf_bars(
    symbols: list[str],
    start: date,
    end: date,
    *,
    client: httpx.Client | None = None,
    pause_seconds: float = 0.05,
    actions: ActionLedger | None = None,
) -> pl.DataFrame:
    """Fetch unadjusted and post-adjusted (hfq) daily ETF bars from Tencent Finance global API."""
    own_client = client is None
    http = client or httpx.Client(
        timeout=30.0,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        follow_redirects=True,
    )
    # Chunk into ~2-year windows (<= 640 trading days per call)
    chunks: list[tuple[date, date]] = []
    cur = start
    while cur <= end:
        nxt = min(end, date(cur.year + 1, 12, 31))
        chunks.append((cur, nxt))
        cur = nxt + timedelta(days=1)

    bars = _VendorBars("Tencent", symbols, start, end)
    try:
        for sym in symbols:
            qsym = sym.lower()
            for c_start, c_end in chunks:
                for adj_flag in ("", "hfq") if actions is None else ("",):
                    param = f"{qsym},day,{c_start.isoformat()},{c_end.isoformat()},640,{adj_flag}"
                    body = _vendor_request(
                        http, "GET", TENCENT_KLINE_URL, f"Tencent {sym}", params={"param": param}
                    )
                    for item in _tencent_rows(body, qsym, "hfqday" if adj_flag else "day", sym):
                        # date, open, close, high, low, volume in lots.
                        if not isinstance(item, list) or len(item) < 6:
                            raise EtfIngestError(f"Tencent {sym}: a kline row is malformed")
                        if adj_flag:
                            bars.add_adjusted_close(sym, item[0], item[2])
                        else:
                            bars.add(
                                sym,
                                item[0],
                                {
                                    "open": item[1],
                                    "close": item[2],
                                    "high": item[3],
                                    "low": item[4],
                                    "volume": item[5],
                                },
                                trade_value=False,
                            )
                    if pause_seconds > 0 and own_client:
                        time.sleep(pause_seconds)
    finally:
        if own_client:
            http.close()

    records = bars.records(adjusted=actions is None, volume_scale=_SHARES_PER_LOT)
    for record in records:
        # Tencent publishes no trade value. The typical price times volume stands in for it.
        typical_raw = (record["high"] + record["low"] + record["close"]) / 3.0
        record["amount"] = typical_raw * record["volume"]
    return _link_bars(records, actions, trade_value=False)


def _check_bundle(
    observations: pl.DataFrame, symbols: Sequence[str], start: date, end: date
) -> None:
    """A bundle holds exactly the symbols and the date range its manifest declares."""
    if observations.is_empty():
        raise EtfIngestError("an ETF bundle holds no observations")
    observed = set(observations.get_column(INSTRUMENT).unique().to_list())
    declared = set(symbols)
    if observed != declared:
        without = sorted(declared - observed)
        unlisted = sorted(observed - declared)
        raise EtfIngestError(
            "ETF bundle symbols differ from its observations: "
            f"declared without bars {without}, bars for undeclared symbols {unlisted}"
        )
    first, last = observations.get_column(DATE).min(), observations.get_column(DATE).max()
    if not isinstance(first, date) or not isinstance(last, date) or first < start or last > end:
        raise EtfIngestError("ETF bundle observations fall outside its declared date range")


def save_etf_bundle(
    observations: pl.DataFrame,
    cache_dir: Path,
    provider: Literal["public_eastmoney", "public_tencent", "rqdata", "ifind"],
    start: date,
    end: date,
    symbols: list[str],
) -> tuple[Path, EtfBundleManifest]:
    """Persist verified ETF observations under their content hash, then switch the manifest.

    The parquet file is written under a temporary name, renamed to a name that carries its
    SHA-256, and only then does the new manifest replace the old one. A fetch that fails, or
    a process that stops at any point, leaves the previous bundle and its manifest readable.
    Superseded parquet files stay on disk: snapshots built from them name them by hash.
    """
    ordered = observations.sort(INSTRUMENT, DATE)
    _check_bundle(ordered, symbols, start, end)
    cache_dir.mkdir(parents=True, exist_ok=True)
    staged = cache_dir / f".{BUNDLE_STEM}.{uuid.uuid4().hex}.tmp"
    try:
        ordered.write_parquet(staged, compression="zstd")
        sha = file_sha256(staged)
        parquet_path = cache_dir / f"{BUNDLE_STEM}-{sha}.parquet"
        publish_file(staged, parquet_path)
    finally:
        staged.unlink(missing_ok=True)
    manifest = EtfBundleManifest(
        provider=provider,
        fetched_at=datetime.now(UTC).isoformat(),
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        symbols=sorted(symbols),
        row_count=ordered.height,
        parquet_file=parquet_path.name,
        parquet_sha256=sha,
    )
    atomic_write_bytes(
        cache_dir / BUNDLE_MANIFEST,
        (canonical_json(manifest.model_dump(mode="json")) + "\n").encode("utf-8"),
    )
    return parquet_path, manifest


def load_cached_etf_bundle(cache_dir: Path) -> tuple[pl.DataFrame, EtfBundleManifest]:
    """Load and SHA-256-verify the cached local ETF bundle with zero network access."""
    manifest_path = cache_dir / BUNDLE_MANIFEST
    if not manifest_path.is_file():
        raise EtfIngestError(f"no cached ETF bundle manifest at {manifest_path}")
    try:
        manifest = EtfBundleManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except ValidationError as exc:
        raise EtfIngestError(
            f"the ETF bundle manifest at {manifest_path} is invalid ({exc.error_count()} errors)"
        ) from None
    if not _BUNDLE_FILE.fullmatch(manifest.parquet_file):
        raise EtfIngestError("the ETF bundle manifest names a file outside its cache directory")
    parquet_path = cache_dir / manifest.parquet_file
    if parquet_path.is_symlink() or not parquet_path.is_file():
        raise EtfIngestError(f"missing cached ETF parquet file {parquet_path}")
    actual_sha = file_sha256(parquet_path)
    if actual_sha != manifest.parquet_sha256:
        raise EtfIngestError(
            f"ETF bundle SHA-256 mismatch: {actual_sha} != {manifest.parquet_sha256}"
        )
    frame = pl.read_parquet(parquet_path)
    if frame.height != manifest.row_count:
        raise EtfIngestError("ETF bundle row count differs from manifest")
    try:
        declared = date.fromisoformat(manifest.start_date), date.fromisoformat(manifest.end_date)
    except ValueError:
        raise EtfIngestError("the ETF bundle manifest declares an invalid date range") from None
    _check_bundle(frame, manifest.symbols, *declared)
    return frame, manifest


class EtfUniverseRule(BaseModel):
    """Test membership at each close using the historical catalog and a trailing volume window."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    fund_types: tuple[str, ...] = Field(min_length=1)
    lookback_sessions: int = Field(ge=1)
    minimum_average_units: float = Field(gt=0)


def etf_membership(
    observations: pl.DataFrame, catalog: pl.DataFrame, rule: EtfUniverseRule
) -> pl.DataFrame:
    """Build inclusive PIT intervals. Catalog rows specify type and inclusive effective dates.

    A missing bar on a market session contributes zero traded units. A newly listed fund
    needs a complete trailing window within the effective catalog interval.
    """
    cal = observations.select(DATE).unique().sort(DATE).with_row_index("session")
    intervals: list[tuple[str, str, date, date]] = []
    for item in catalog.filter(pl.col("fund_type").is_in(rule.fund_types)).iter_rows(named=True):
        sym = item[INSTRUMENT]
        days = cal.filter(pl.col(DATE) >= item["start"])
        if item["end"] is not None:
            days = days.filter(pl.col(DATE) <= item["end"])
        volume = observations.filter(pl.col(INSTRUMENT) == sym).select(DATE, "volume")
        if volume.is_empty() and not days.is_empty():
            raise EtfIngestError(f"no historical observations for catalog ETF {sym}")
        eligible = (
            days.join(volume, on=DATE, how="left")
            .sort("session")
            .with_columns(
                pl.col("volume").fill_null(0.0).rolling_mean(rule.lookback_sessions).alias("mean")
            )
            .filter(pl.col("mean") >= rule.minimum_average_units)
            .with_columns((pl.col("session").cast(pl.Int64) - pl.int_range(pl.len())).alias("run"))
            .group_by("run")
            .agg(pl.col(DATE).min().alias("first"), pl.col(DATE).max().alias("last"))
        )
        intervals.extend(
            ("industry_etf", sym, first, last)
            for first, last in eligible.select("first", "last").iter_rows()
        )
    return pl.DataFrame(intervals, orient="row", schema=MEMBERSHIP_SCHEMA).sort(INSTRUMENT, "start")


def observations_to_snapshot_data(
    observations: pl.DataFrame,
    manifest_sha256: str,
    provider_label: str,
    symbols: list[str],
    *,
    dataset_id: str | None = None,
    catalog: pl.DataFrame | None = None,
    universe_rule: EtfUniverseRule | None = None,
    catalog_sha256: str | None = None,
    epoch: EpochConfig | None = None,
) -> tuple[SnapshotData, SnapshotSource]:
    """Convert normalized ETF observations into verified canonical SnapshotData + SnapshotSource."""
    verify_total_returns(observations)
    if catalog is not None:
        # The cached catalog may cover a later listing or reclassification. Publish its bars
        # only during an effective interval of a qualifying fund type.
        assert universe_rule is not None
        eligible_catalog = catalog.filter(pl.col("fund_type").is_in(universe_rule.fund_types))
        observations = (
            observations.join(eligible_catalog.select(INSTRUMENT, "start", "end"), on=INSTRUMENT)
            .filter(
                (pl.col(DATE) >= pl.col("start"))
                & (pl.col("end").is_null() | (pl.col(DATE) <= pl.col("end")))
            )
            .drop("start", "end")
        )
        if observations.is_empty():
            raise EtfIngestError("no ETF bars fall within the effective catalog intervals")
    calendar = observations.get_column(DATE).unique().sort().to_list()
    spans = observations.group_by(INSTRUMENT).agg(
        pl.col(DATE).min().alias("start"),
        pl.col(DATE).max().alias("end"),
    )
    membership = spans.select(
        pl.lit("industry_etf").alias("universe"),
        INSTRUMENT,
        "start",
        "end",
    ).sort("universe", INSTRUMENT, "start")
    if universe_rule is not None and catalog is not None:
        membership = etf_membership(observations, catalog, universe_rule)

    panel = build_panel(observations, calendar, membership)
    checks = sanity_checks(panel, raw_close_range=ETF_RAW_CLOSE_RANGE)
    if universe_rule is None:
        bench = equal_weight_benchmark(panel, "industry_etf")
    else:
        # At close t the day's volume first becomes known. Its eligibility decision can
        # contribute only to the next close-to-close benchmark return.
        bench = equal_weight_benchmark(
            panel.with_columns(
                pl.col("in_industry_etf").shift(1).over(INSTRUMENT).fill_null(False)
            ),
            "industry_etf",
        )
    cal_df = (
        pl.DataFrame({DATE: pl.Series(calendar, dtype=pl.Date)})
        .join(bench, on=DATE, how="left")
        .with_columns(pl.col("benchmark_ret").cast(pl.Float64))
        .sort(DATE)
    )
    data = SnapshotData(panel=panel, membership=membership, calendar=cal_df)
    source = SnapshotSource(
        source="cn_etf",
        release_tag=dataset_id or "etf_chain_linked",
        archive_sha256=manifest_sha256,
        source_details={
            "provider": provider_label,
            "dataset_id": dataset_id,
            "epoch_config": epoch.model_dump(mode="json") if epoch and dataset_id else None,
            "catalog_sha256": catalog_sha256,
            "universe_rule": universe_rule.model_dump(mode="json") if universe_rule else None,
            "universes": ["industry_etf"],
            "etf_count": len(symbols),
            "instruments": list[JsonValue](sorted(symbols)),
        },
        conventions={
            "prices": "multiplicative total returns; close_raw = close / factor",
            "volume": "ETF units/session",
            "trade_value": (
                "typical-price proxy in CNY"
                if provider_label == "public_tencent"
                else "vendor trade value in CNY"
            ),
            "raw_price_check": {
                "share_in_0.05_5000_cny": checks["raw_close_share_in_range"],
                "minimum": 0.99,
            },
            "costs_note": "Chinese ETFs have zero stamp duty; protocol sets commission/slippage.",
            "benchmark": ETF_BENCHMARK,
        },
        checks=checks,
    )
    return data, source


def build_cn_etf_snapshots(
    work_dir: Path,
    epoch: EpochConfig,
    *,
    provider: Literal[
        "public_cache", "public_tencent", "public_eastmoney", "rqdata", "ifind"
    ] = "public_cache",
    symbols: list[str] | None = None,
    warmup_calendar_days: int = 300,
    credentials: dict[str, str] | None = None,
    dataset_id: str | None = None,
    catalog: pl.DataFrame | None = None,
    universe_rule: EtfUniverseRule | None = None,
    actions: ActionLedger | None = None,
    trading_calendar: Sequence[date] | None = None,
    max_missing_sessions_per_symbol: int = 0,
    logger: JsonLogger | None = None,
) -> BuildResult:
    """Build a new version with a dated catalog of all eligible ETF types, including closed funds.

    Catalog columns: instrument, fund_type, start (inclusive), end (inclusive or null).
    The supplied work directory is the target dataset or its parent. An explicit action
    ledger must cover all entitlements for the requested symbols and dates.

    Every fund needs a bar on each trading session from W0.start to W3.end inside its
    effective catalog interval. `max_missing_sessions_per_symbol` is the explicit allowance
    for sessions without one; the allowance and the gaps it admits are written into the full
    snapshot manifest. An existing snapshot pair is reused only for the same bundle content,
    warm-up, universe, epoch, allowance and calendar source.

    `trading_calendar` is the exchange calendar, pinned independently of the bars: ascending
    session dates from the first warm-up bar to W3.end, for example `QlibDirectory.calendar()`
    of the pinned archive. A versioned build needs it. With it, a bar on a date that is not a
    session stops the build, and so does a session without a bar from any fund, whatever the
    allowance, because the snapshot calendar would silently omit that session. Without it the
    sessions are the dates that occur in the bars, so a session that every fund lacks cannot
    be seen; the manifest records which of the two was used.
    """
    start = epoch.W0.start - timedelta(days=warmup_calendar_days)
    end = epoch.W3.end
    if end is None:
        raise EtfIngestError(
            "resolve the epoch end against the trading calendar before an ETF build"
        )
    if work_dir.name == "cn_etf_e1" or dataset_id == "cn_etf_e1":
        raise EtfIngestError("cn_etf_e1 is frozen; use a new ETF dataset ID")
    if dataset_id is None and re.fullmatch(r"cn_etf_e\d+", work_dir.name):
        dataset_id = work_dir.name
    if dataset_id is not None:
        if not re.fullmatch(r"cn_etf_e(?:[2-9]|[1-9]\d+)", dataset_id):
            raise EtfIngestError("expected versioned ETF dataset ID such as cn_etf_e2")
        if catalog is None or universe_rule is None or symbols is not None:
            raise EtfIngestError(
                "versioned ETF builds require a historical catalog and eligibility rule"
            )
        if work_dir.name != dataset_id:
            work_dir = work_dir / dataset_id
    if (catalog is None) != (universe_rule is None):
        raise EtfIngestError("an ETF catalog and universe rule must be supplied together")
    exchange_sessions: list[date] | None = None
    if trading_calendar is not None:
        exchange_sessions = list(trading_calendar)
        if (
            not exchange_sessions
            or any(type(day) is not date for day in exchange_sessions)
            or any(a >= b for a, b in pairwise(exchange_sessions))
        ):
            raise EtfIngestError("the trading calendar must be strictly ascending dates")
        if exchange_sessions[0] > epoch.W0.start or exchange_sessions[-1] < end:
            raise EtfIngestError(
                f"the trading calendar does not span {epoch.W0.start.isoformat()} to "
                f"{end.isoformat()}"
            )
    elif dataset_id is not None:
        raise EtfIngestError("versioned ETF builds require an independent trading calendar")
    zones = ZoneDirs.under(work_dir / "snapshots")
    cache_dir = work_dir / "etf-raw-cache"
    target_symbols = sorted(symbols or [code for code, _ in DEFAULT_INDUSTRY_ETFS])
    if catalog is not None and universe_rule is not None:
        catalog = catalog.select(INSTRUMENT, "fund_type", "start", "end").sort(INSTRUMENT, "start")
        previous: dict[str, date] = {}
        for sym, fund_type, first, last in catalog.iter_rows():
            if not sym or not fund_type or first is None or (last is not None and last < first):
                raise EtfIngestError("invalid effective interval in the ETF catalog")
            if sym in previous and first <= previous[sym]:
                raise EtfIngestError(f"overlapping ETF catalog intervals for {sym}")
            previous[sym] = last or date.max
        catalog = catalog.filter(
            pl.col("fund_type").is_in(universe_rule.fund_types)
            & (pl.col("start") <= end)
            & ((pl.col("end") >= start) | pl.col("end").is_null())
        )
        target_symbols = sorted(set(catalog.get_column(INSTRUMENT).to_list()))
        if not target_symbols:
            raise EtfIngestError("ETF catalog contains no in-scope listings")

    if provider == "public_cache":
        observations, manifest = load_cached_etf_bundle(cache_dir)
    elif provider == "public_tencent":
        if (cache_dir / BUNDLE_MANIFEST).is_file():
            observations, manifest = load_cached_etf_bundle(cache_dir)
            if manifest.provider != "public_tencent":
                raise EtfIngestError(
                    f"cached ETF bundle provider is {manifest.provider!r}, "
                    "cannot satisfy pinned provider 'public_tencent'"
                )
        else:
            obs = fetch_public_tencent_etf_bars(target_symbols, start, end, actions=actions)
            _, manifest = save_etf_bundle(
                obs, cache_dir, "public_tencent", start, end, target_symbols
            )
            observations = obs
    elif provider == "public_eastmoney":
        if (cache_dir / BUNDLE_MANIFEST).is_file():
            observations, manifest = load_cached_etf_bundle(cache_dir)
            if manifest.provider != "public_eastmoney":
                raise EtfIngestError(
                    f"cached ETF bundle provider is {manifest.provider!r}, "
                    "cannot satisfy pinned provider 'public_eastmoney'"
                )
        else:
            obs = fetch_public_eastmoney_etf_bars(target_symbols, start, end, actions=actions)
            _, manifest = save_etf_bundle(
                obs, cache_dir, "public_eastmoney", start, end, target_symbols
            )
            observations = obs
    elif provider == "rqdata":
        lic = (credentials or {}).get("license")
        obs = RiceQuantEtfConnector(license_key=lic).fetch(
            target_symbols, start, end, actions=actions
        )
        _, manifest = save_etf_bundle(obs, cache_dir, "rqdata", start, end, target_symbols)
        observations = obs
    elif provider == "ifind":
        obs = IfindEtfConnector(credentials or {}).fetch(
            target_symbols, start, end, actions=actions
        )
        _, manifest = save_etf_bundle(obs, cache_dir, "ifind", start, end, target_symbols)
        observations = obs
    else:
        raise EtfIngestError(f"unsupported ETF provider mode: {provider}")

    missing_syms = sorted(set(target_symbols) - set(manifest.symbols))
    if missing_syms:
        raise EtfIngestError(f"ETF bundle is missing requested symbols: {missing_syms}")
    if date.fromisoformat(manifest.start_date) > epoch.W0.start:
        raise EtfIngestError(
            f"ETF bundle start {manifest.start_date} is after W0.start {epoch.W0.start}"
        )
    assert epoch.W0.end is not None
    if date.fromisoformat(manifest.end_date) < epoch.W0.end:
        raise EtfIngestError(f"ETF bundle end {manifest.end_date} precedes W0.end {epoch.W0.end}")
    if dataset_id is not None and (
        date.fromisoformat(manifest.start_date) > start
        or date.fromisoformat(manifest.end_date) < end
    ):
        raise EtfIngestError("ETF bundle date coverage does not span the warmup and resolved epoch")

    verify_total_returns(observations)
    observations = observations.filter(pl.col(INSTRUMENT).is_in(target_symbols))
    # The bars themselves must reach both ends of the epoch, for every kind of build. The
    # manifest only declares the dates that were asked for.
    if not observations.select(
        (pl.col(DATE) <= epoch.W0.start).any() & (pl.col(DATE) >= end).any()
    ).item():
        raise EtfIngestError("ETF observations do not span the resolved epoch")
    observations = observations.filter((pl.col(DATE) >= start) & (pl.col(DATE) <= end))
    if observations.is_empty():
        raise EtfIngestError("no ETF observations match the requested symbols and epoch window")

    # Per-symbol coverage of the trading calendar. The vendors record no suspension state,
    # so a session without a bar is missing, whatever the reason.
    window = (epoch.W0.start, end)
    if catalog is None:
        required = [(sym, *window) for sym in target_symbols]
    else:
        required = [(sym, first, last or end) for sym, _, first, last in catalog.iter_rows()]
    covered: dict[str, set[date]] = {sym: set() for sym in target_symbols}
    for sym, day in observations.select(INSTRUMENT, DATE).iter_rows():
        covered[sym].add(day)
    bar_days: list[date] = observations.get_column(DATE).unique().sort().to_list()
    calendar_record: dict[str, JsonValue]
    if exchange_sessions is None:
        # The sessions are the dates that occur in the bars. A session that every fund lacks
        # is invisible to this check, and the manifest says so.
        sessions = bar_days
        calendar_record = {"source": "bundle_dates"}
    else:
        if exchange_sessions[0] > bar_days[0]:
            raise EtfIngestError(
                f"the trading calendar starts on {exchange_sessions[0].isoformat()}, after the "
                f"first bar on {bar_days[0].isoformat()}; it must cover the warm-up bars too"
            )
        known = set(exchange_sessions)
        stray = [day for day in bar_days if day not in known]
        if stray:
            raise EtfIngestError(
                f"ETF bars exist on {len(stray)} dates that are not trading sessions "
                f"({stray[0].isoformat()}..{stray[-1].isoformat()})"
            )
        # The snapshot calendar is built from the bars, so a session without any bar inside
        # the snapshot's span would vanish from it. No allowance admits that.
        empty = sorted(
            {day for day in exchange_sessions if bar_days[0] <= day <= end}.difference(bar_days)
        )
        if empty:
            raise EtfIngestError(
                f"no fund has a bar on {len(empty)} trading sessions "
                f"({empty[0].isoformat()}..{empty[-1].isoformat()}); the snapshot calendar "
                "would omit them"
            )
        sessions = exchange_sessions
        in_window = [day.isoformat() for day in sessions if window[0] <= day <= window[1]]
        calendar_record = {
            "source": "independent",
            "sessions_sha256": hashlib.sha256("\n".join(in_window).encode()).hexdigest(),
        }
    coverage = calendar_coverage(
        sessions,
        required,
        covered,
        window=window,
        max_missing_sessions_per_symbol=max_missing_sessions_per_symbol,
    )
    coverage = replace(coverage, summary={**coverage.summary, "calendar": calendar_record})
    if coverage.violations:
        raise EtfIngestError(coverage_error(coverage, window))
    if actions is not None:
        expected = {k: v for k, v in actions.items() if v.units_after != 1.0 or v.cash_cny != 0.0}
        actual = {
            (sym, day): EtfAction(units_after=units, cash_cny=cash)
            for sym, day, units, cash in observations.filter(
                (pl.col("units_after") != 1.0) | (pl.col("cash_cny") != 0.0)
            )
            .select(INSTRUMENT, DATE, "units_after", "cash_cny")
            .iter_rows()
        }
        if actual != expected:
            raise EtfIngestError(
                "cached ETF adjustments differ from the supplied dated action ledger"
            )

    catalog_sha = (
        hashlib.sha256(catalog.write_csv().encode()).hexdigest() if catalog is not None else None
    )
    obs_min_date = observations.get_column(DATE).min()
    obs_max_date = observations.get_column(DATE).max()
    release_tag = dataset_id or "etf_chain_linked"
    epoch_json = epoch.model_dump(mode="json") if dataset_id else None
    rule_json = universe_rule.model_dump(mode="json") if universe_rule else None

    def identity(full: Snapshot, research: Snapshot) -> dict[str, bool]:
        # The bundle is identified by the hash of its parquet content, never by a manifest
        # that carries the fetch time, so fetching the same data again changes nothing.
        details, rw = full.manifest.source_details, research.manifest.research_window
        span = full.manifest.date_range
        return {
            "source": full.manifest.source == "cn_etf",
            "bundle_parquet_sha256": full.manifest.archive_sha256 == manifest.parquet_sha256,
            "provider": details.get("provider") == manifest.provider,
            "release_tag": full.manifest.release_tag == release_tag,
            "epoch_config": details.get("epoch_config") == epoch_json,
            "catalog_sha256": details.get("catalog_sha256") == catalog_sha,
            "universe_rule": details.get("universe_rule") == rule_json,
            "instruments": details.get("instruments") == target_symbols,
            "warmup_calendar_days": details.get("warmup_calendar_days") == warmup_calendar_days,
            "benchmark": full.manifest.conventions.get("benchmark") == ETF_BENCHMARK,
            "calendar_coverage": full.manifest.checks.get("calendar_coverage") == coverage.summary,
            "research_cutoff": research.manifest.research_cutoff == epoch.W0.end,
            "research_window": rw is not None
            and (rw.start, rw.end) == (epoch.W0.start, epoch.W0.end),
            "date_range": (span.start, span.end) == (obs_min_date, obs_max_date),
        }

    reused = reusable_snapshots(
        zones,
        identity,
        entity={
            "dataset": dataset_id or work_dir.name,
            "source": "cn_etf",
            "bundle_parquet_sha256": manifest.parquet_sha256,
        },
        logger=logger,
    )
    if reused is not None:
        return reused

    data, source = observations_to_snapshot_data(
        observations,
        manifest.parquet_sha256,
        manifest.provider,
        target_symbols,
        dataset_id=dataset_id,
        catalog=catalog,
        universe_rule=universe_rule,
        catalog_sha256=catalog_sha,
        epoch=epoch,
    )
    source = replace(
        source,
        source_details={**source.source_details, "warmup_calendar_days": warmup_calendar_days},
        checks={**source.checks, "calendar_coverage": coverage.summary},
    )
    return build_zones(zones, data, source, epoch, ["full", "research"], logger=logger)
