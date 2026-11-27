"""Chinese Industry ETF ingest & live connector suite (Public Cache, RiceQuant, iFind).

Supports two operational modes sharing the exact same canonical SnapshotData contract:
1. Default Test/Evolution Mode ('public'): Downloads free public Chinese ETF daily bars
   (unadjusted + post-adjusted to compute exact cumulative split/dividend factor) ONCE,
   writes a SHA-256-pinned Parquet bundle to local cache, and builds full + research (W0)
   snapshots offline on every subsequent run with zero repeated downloads.
2. Exit-Gate / Deployment Mode ('rqdata' or 'ifind'): Connects to RiceQuant RQData or
   iFind HTTP API using DSH-stored credentials to fetch live/updated ETF daily bars and
   adjustment factors into the exact same canonical panel schema.
"""

from __future__ import annotations

import hashlib
import importlib
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from qfr_core.config import EpochConfig, canonical_json
from qfr_core.data.panel import (
    DATE,
    ETF_RAW_CLOSE_RANGE,
    INSTRUMENT,
    build_panel,
    equal_weight_benchmark,
    sanity_checks,
)
from qfr_core.data.snapshot import (
    SnapshotData,
    SnapshotSource,
    ZoneDirs,
    current_snapshot,
    file_sha256,
    read_snapshot,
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


class EtfIngestError(ValueError):
    """Failed to fetch, verify, or normalize Chinese ETF observations."""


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


def fetch_public_eastmoney_etf_bars(
    symbols: list[str],
    start: date,
    end: date,
    *,
    client: httpx.Client | None = None,
    pause_seconds: float = 0.08,
) -> pl.DataFrame:
    """Fetch unadjusted (fqt=0) and post-adjusted (fqt=2) daily bars from EastMoney public API.

    Computes exact cumulative split/dividend factor = close_post / close_raw and produces
    canonical adjusted open, high, low, close, volume, amount, factor rows.
    """
    own_client = client is None
    http = client or httpx.Client(
        timeout=30.0,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"},
        follow_redirects=True,
    )
    beg = start.strftime("%Y%m%d")
    end_s = end.strftime("%Y%m%d")
    records: list[dict[str, object]] = []
    try:
        for sym in symbols:
            secid = _to_eastmoney_secid(sym)
            by_mode: dict[int, dict[str, tuple[float, float, float, float, float, float]]] = {}
            for fqt in (0, 2):
                resp = http.get(
                    EASTMONEY_KLINE_URL,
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
                resp.raise_for_status()
                payload = resp.json()
                klines = (payload.get("data") or {}).get("klines") or []
                if not klines:
                    raise EtfIngestError(f"EastMoney returned empty klines for {sym} (fqt={fqt})")
                parsed: dict[str, tuple[float, float, float, float, float, float]] = {}
                for line in klines:
                    parts = str(line).split(",")
                    if len(parts) < 7:
                        continue
                    day_s = parts[0]
                    o, c, h, low_p, vol, amt = (
                        float(parts[1]),
                        float(parts[2]),
                        float(parts[3]),
                        float(parts[4]),
                        float(parts[5]),
                        float(parts[6]),
                    )
                    if c > 0 and o > 0 and h > 0 and low_p > 0:
                        parsed[day_s] = (o, h, low_p, c, vol, amt)
                by_mode[fqt] = parsed
                if pause_seconds > 0 and own_client:
                    time.sleep(pause_seconds)

            raw_map, post_map = by_mode[0], by_mode[2]
            for day_s in sorted(set(raw_map) & set(post_map)):
                ro, rh, rl, rc, rvol, ramt = raw_map[day_s]
                po, ph, pl_p, pc, _, _ = post_map[day_s]
                factor = pc / rc if rc > 0 else 1.0
                if factor <= 0:
                    factor = 1.0
                # Enforce exact close_raw = close / factor consistency while preserving OHLC ratios.
                adj_o = ro * factor if po <= 0 else po
                adj_h = rh * factor if ph <= 0 else ph
                adj_l = rl * factor if pl_p <= 0 else pl_p
                adj_c = rc * factor
                records.append(
                    {
                        "date": date.fromisoformat(day_s),
                        "instrument": sym,
                        "open": adj_o,
                        "high": max(adj_h, adj_o, adj_c),
                        "low": min(adj_l, adj_o, adj_c),
                        "close": adj_c,
                        "volume": rvol,
                        "amount": ramt,
                        "factor": factor,
                    }
                )
    finally:
        if own_client:
            http.close()

    if not records:
        raise EtfIngestError("no valid ETF daily records fetched")
    return pl.DataFrame(records).sort(INSTRUMENT, DATE)


class RiceQuantEtfConnector:
    """Exit-gate & deployment connector for Chinese ETFs via RiceQuant RQData."""

    def __init__(self, license_key: str | None = None, rq_module=None) -> None:
        self.license_key = license_key
        self._rq = rq_module

    def fetch(self, symbols: list[str], start: date, end: date) -> pl.DataFrame:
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
        post_df = rq.get_price(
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
        if raw_df is None or raw_df.empty or post_df is None or post_df.empty:
            raise EtfIngestError("RQData returned empty ETF bar data")
        raw_records = raw_df.reset_index().to_dict(orient="records")
        post_lookup = {
            (r["order_book_id"], str(r["date"])[:10]): float(r["close"])
            for r in post_df.reset_index().to_dict(orient="records")
            if r.get("close") is not None and float(r["close"]) > 0
        }
        rows: list[dict[str, object]] = []
        for r in raw_records:
            oid = str(r["order_book_id"])
            day_s = str(r["date"])[:10]
            rc = r.get("close")
            if rc is None or not (float(rc) > 0):
                continue
            rc_f = float(rc)
            pc_f = post_lookup.get((oid, day_s), rc_f)
            factor = pc_f / rc_f if pc_f > 0 else 1.0
            ro, rh, rl = float(r["open"]), float(r["high"]), float(r["low"])
            rows.append(
                {
                    "date": date.fromisoformat(day_s),
                    "instrument": id_map[oid],
                    "open": ro * factor,
                    "high": max(rh, ro, rc_f) * factor,
                    "low": min(rl, ro, rc_f) * factor,
                    "close": rc_f * factor,
                    "volume": float(r.get("volume") or 0.0),
                    "amount": float(r.get("total_turnover") or 0.0),
                    "factor": factor,
                }
            )
        if not rows:
            raise EtfIngestError("RQData ETF normalization produced zero valid rows")
        return pl.DataFrame(rows).sort(INSTRUMENT, DATE)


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
        resp = http.post(
            IFIND_BASE_URL + "get_access_token",
            json={},
            headers={"Content-Type": "application/json", "refresh_token": refresh},
        )
        resp.raise_for_status()
        body = resp.json()
        token = (body.get("data") or {}).get("access_token")
        if body.get("errorcode") != 0 or not isinstance(token, str) or not token:
            raise EtfIngestError(f"iFind token exchange failed: code={body.get('errorcode')}")
        return token

    def fetch(self, symbols: list[str], start: date, end: date) -> pl.DataFrame:
        own = self._client is None
        http = self._client or httpx.Client(timeout=self.timeout_seconds, follow_redirects=False)
        try:
            token = self._access_token(http)
            codes = [_to_ifind_code(s) for s in symbols]
            code_map = dict(zip(codes, symbols, strict=True))
            codes_arg = ",".join(codes)

            def query_cps(cps: str, indicators: str) -> dict[str, dict[str, dict[str, float]]]:
                resp = http.post(
                    IFIND_BASE_URL + "cmd_history_quotation",
                    json={
                        "codes": codes_arg,
                        "indicators": indicators,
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
                resp.raise_for_status()
                body = resp.json()
                if body.get("errorcode") != 0:
                    raise EtfIngestError(f"iFind quotation error: code={body.get('errorcode')}")
                out: dict[str, dict[str, dict[str, float]]] = {}
                for tbl in body.get("tables") or []:
                    thscode = tbl.get("thscode")
                    times = tbl.get("time") or []
                    cols = tbl.get("table") or {}
                    if thscode not in code_map:
                        continue
                    per_day: dict[str, dict[str, float]] = {}
                    for idx, raw_t in enumerate(times):
                        day_s = str(raw_t)[:10]
                        entry: dict[str, float] = {}
                        for ind in indicators.split(","):
                            vals = cols.get(ind) or []
                            if idx < len(vals) and vals[idx] is not None:
                                entry[ind] = float(vals[idx])
                        per_day[day_s] = entry
                    out[thscode] = per_day
                return out

            raw_tables = query_cps("no", "open,high,low,close,volume,amount")
            post_tables = query_cps("3", "close")
            rows: list[dict[str, object]] = []
            for code, sym in code_map.items():
                raw_days = raw_tables.get(code, {})
                post_days = post_tables.get(code, {})
                for day_s in sorted(raw_days):
                    entry = raw_days[day_s]
                    rc = entry.get("close", 0.0)
                    if rc <= 0:
                        continue
                    pc = post_days.get(day_s, {}).get("close", rc)
                    factor = pc / rc if pc > 0 else 1.0
                    ro = entry.get("open", rc)
                    rh = entry.get("high", rc)
                    rl = entry.get("low", rc)
                    rows.append(
                        {
                            "date": date.fromisoformat(day_s),
                            "instrument": sym,
                            "open": ro * factor,
                            "high": max(rh, ro, rc) * factor,
                            "low": min(rl, ro, rc) * factor,
                            "close": rc * factor,
                            "volume": entry.get("volume", 0.0),
                            "amount": entry.get("amount", 0.0),
                            "factor": factor,
                        }
                    )
            if not rows:
                raise EtfIngestError("iFind ETF connector returned zero valid rows")
            return pl.DataFrame(rows).sort(INSTRUMENT, DATE)
        finally:
            if own:
                http.close()


def fetch_public_tencent_etf_bars(
    symbols: list[str],
    start: date,
    end: date,
    *,
    client: httpx.Client | None = None,
    pause_seconds: float = 0.05,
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

    records: list[dict[str, object]] = []
    try:
        for sym in symbols:
            qsym = sym.lower()
            raw_map: dict[str, tuple[float, float, float, float, float]] = {}
            hfq_map: dict[str, tuple[float, float, float, float, float]] = {}
            for c_start, c_end in chunks:
                for adj_flag, target_map in (("", raw_map), ("hfq", hfq_map)):
                    param = f"{qsym},day,{c_start.isoformat()},{c_end.isoformat()},640,{adj_flag}"
                    resp = http.get(TENCENT_KLINE_URL, params={"param": param})
                    resp.raise_for_status()
                    body = resp.json()
                    sym_data = (body.get("data") or {}).get(qsym) or {}
                    rows = (
                        sym_data.get("hfqday") or sym_data.get("day") or []
                        if adj_flag == "hfq"
                        else sym_data.get("day") or []
                    )
                    for item in rows:
                        if len(item) < 6:
                            continue
                        day_s = str(item[0])[:10]
                        o, c, h, low_p, vol = (
                            float(item[1]),
                            float(item[2]),
                            float(item[3]),
                            float(item[4]),
                            float(item[5]),
                        )
                        if o > 0 and c > 0 and h > 0 and low_p > 0:
                            target_map[day_s] = (o, h, low_p, c, vol)
                    if pause_seconds > 0 and own_client:
                        time.sleep(pause_seconds)

            if not raw_map:
                raise EtfIngestError(f"Tencent returned empty klines for {sym}")
            for day_s in sorted(raw_map):
                ro, rh, rl, rc, rvol_lots = raw_map[day_s]
                po, ph, pl_p, pc, _ = hfq_map.get(day_s, (ro, rh, rl, rc, rvol_lots))
                factor = pc / rc if rc > 0 and pc > 0 else 1.0
                vol_shares = rvol_lots * 100.0
                typical_raw = (rh + rl + rc) / 3.0
                amt_cny = typical_raw * vol_shares
                adj_o = po if po > 0 else ro * factor
                adj_h = ph if ph > 0 else rh * factor
                adj_l = pl_p if pl_p > 0 else rl * factor
                adj_c = rc * factor
                records.append(
                    {
                        "date": date.fromisoformat(day_s),
                        "instrument": sym,
                        "open": adj_o,
                        "high": max(adj_h, adj_o, adj_c),
                        "low": min(adj_l, adj_o, adj_c),
                        "close": adj_c,
                        "volume": vol_shares,
                        "amount": amt_cny,
                        "factor": factor,
                    }
                )
    finally:
        if own_client:
            http.close()

    if not records:
        raise EtfIngestError("no valid ETF daily records fetched from Tencent")
    return pl.DataFrame(records).sort(INSTRUMENT, DATE)


def save_etf_bundle(
    observations: pl.DataFrame,
    cache_dir: Path,
    provider: Literal["public_eastmoney", "public_tencent", "rqdata", "ifind"],
    start: date,
    end: date,
    symbols: list[str],
) -> tuple[Path, EtfBundleManifest]:
    """Persist verified ETF observations once with a SHA-256 manifest."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    parquet_path = cache_dir / "etf_daily_bundle_v1.parquet"
    observations.sort(INSTRUMENT, DATE).write_parquet(parquet_path, compression="zstd")
    sha = file_sha256(parquet_path)
    manifest = EtfBundleManifest(
        provider=provider,
        fetched_at=datetime.now(UTC).isoformat(),
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        symbols=sorted(symbols),
        row_count=observations.height,
        parquet_file=parquet_path.name,
        parquet_sha256=sha,
    )
    manifest_path = cache_dir / "manifest.json"
    manifest_path.write_text(
        canonical_json(manifest.model_dump(mode="json")) + "\n", encoding="utf-8"
    )
    return parquet_path, manifest


def load_cached_etf_bundle(cache_dir: Path) -> tuple[pl.DataFrame, EtfBundleManifest]:
    """Load and SHA-256-verify the cached local ETF bundle with zero network access."""
    manifest_path = cache_dir / "manifest.json"
    if not manifest_path.is_file():
        raise EtfIngestError(f"no cached ETF bundle manifest at {manifest_path}")
    manifest = EtfBundleManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    parquet_path = cache_dir / manifest.parquet_file
    if not parquet_path.is_file():
        raise EtfIngestError(f"missing cached ETF parquet file {parquet_path}")
    actual_sha = file_sha256(parquet_path)
    if actual_sha != manifest.parquet_sha256:
        raise EtfIngestError(
            f"ETF bundle SHA-256 mismatch: {actual_sha} != {manifest.parquet_sha256}"
        )
    frame = pl.read_parquet(parquet_path)
    if frame.height != manifest.row_count:
        raise EtfIngestError("ETF bundle row count differs from manifest")
    return frame, manifest


def observations_to_snapshot_data(
    observations: pl.DataFrame,
    manifest_sha256: str,
    provider_label: str,
    symbols: list[str],
) -> tuple[SnapshotData, SnapshotSource]:
    """Convert normalized ETF observations into verified canonical SnapshotData + SnapshotSource."""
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

    panel = build_panel(observations, calendar, membership)
    checks = sanity_checks(panel, raw_close_range=ETF_RAW_CLOSE_RANGE)
    bench = equal_weight_benchmark(panel, "industry_etf")
    cal_df = (
        pl.DataFrame({DATE: pl.Series(calendar, dtype=pl.Date)})
        .join(bench, on=DATE, how="left")
        .with_columns(pl.col("benchmark_ret").cast(pl.Float64))
        .sort(DATE)
    )
    data = SnapshotData(panel=panel, membership=membership, calendar=cal_df)
    source = SnapshotSource(
        source="cn_etf",
        release_tag="stage_a_etf_v1",
        archive_sha256=manifest_sha256,
        source_details={
            "provider": provider_label,
            "universes": ["industry_etf"],
            "etf_count": len(symbols),
            "instruments": list[JsonValue](sorted(symbols)),
        },
        conventions={
            "prices": "post-adjusted; close_raw = close / factor",
            "raw_price_check": {
                "share_in_0.05_5000_cny": checks["raw_close_share_in_range"],
                "minimum": 0.99,
            },
            "costs_note": "Chinese ETFs have zero stamp duty; protocol sets commission/slippage.",
            "benchmark": "equal_weight_industry_etf",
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
) -> BuildResult:
    """Build or reuse full + research (W0) Chinese Industry ETF snapshots."""
    zones = ZoneDirs.under(work_dir / "snapshots")
    cache_dir = work_dir / "etf-raw-cache"
    target_symbols = sorted(symbols or [code for code, _ in DEFAULT_INDUSTRY_ETFS])
    start = epoch.W0.start - timedelta(days=warmup_calendar_days)
    end = epoch.W3.end or date(2026, 10, 30)

    if provider == "public_cache":
        observations, manifest = load_cached_etf_bundle(cache_dir)
    elif provider == "public_tencent":
        if (cache_dir / "manifest.json").is_file():
            observations, manifest = load_cached_etf_bundle(cache_dir)
            if manifest.provider != "public_tencent":
                raise EtfIngestError(
                    f"cached ETF bundle provider is {manifest.provider!r}, "
                    "cannot satisfy pinned provider 'public_tencent'"
                )
        else:
            obs = fetch_public_tencent_etf_bars(target_symbols, start, end)
            _, manifest = save_etf_bundle(
                obs, cache_dir, "public_tencent", start, end, target_symbols
            )
            observations = obs
    elif provider == "public_eastmoney":
        if (cache_dir / "manifest.json").is_file():
            observations, manifest = load_cached_etf_bundle(cache_dir)
            if manifest.provider != "public_eastmoney":
                raise EtfIngestError(
                    f"cached ETF bundle provider is {manifest.provider!r}, "
                    "cannot satisfy pinned provider 'public_eastmoney'"
                )
        else:
            obs = fetch_public_eastmoney_etf_bars(target_symbols, start, end)
            _, manifest = save_etf_bundle(
                obs, cache_dir, "public_eastmoney", start, end, target_symbols
            )
            observations = obs
    elif provider == "rqdata":
        lic = (credentials or {}).get("license")
        obs = RiceQuantEtfConnector(license_key=lic).fetch(target_symbols, start, end)
        _, manifest = save_etf_bundle(obs, cache_dir, "rqdata", start, end, target_symbols)
        observations = obs
    elif provider == "ifind":
        obs = IfindEtfConnector(credentials or {}).fetch(target_symbols, start, end)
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
    if date.fromisoformat(manifest.end_date) < epoch.W0.end:
        raise EtfIngestError(f"ETF bundle end {manifest.end_date} precedes W0.end {epoch.W0.end}")

    observations = observations.filter(
        pl.col(INSTRUMENT).is_in(target_symbols) & (pl.col(DATE) >= start) & (pl.col(DATE) <= end)
    )
    if observations.is_empty():
        raise EtfIngestError("no ETF observations match the requested symbols and epoch window")

    obs_min_date = observations.get_column(DATE).min()
    obs_max_date = observations.get_column(DATE).max()
    try:
        full_snap = read_snapshot(current_snapshot(zones.full), verify=True)
        res_snap = read_snapshot(current_snapshot(zones.research), verify=True)
        rw = res_snap.manifest.research_window
        if (
            full_snap.manifest.source == "cn_etf"
            and full_snap.manifest.source_details.get("provider") == manifest.provider
            and full_snap.manifest.source_details.get("instruments") == target_symbols
            and res_snap.manifest.research_cutoff == epoch.W0.end
            and rw is not None
            and rw.start == epoch.W0.start
            and rw.end == epoch.W0.end
            and full_snap.manifest.date_range.start == obs_min_date
            and full_snap.manifest.date_range.end == obs_max_date
        ):
            return BuildResult({"full": full_snap, "research": res_snap})
    except Exception:
        pass

    bundle_sha = hashlib.sha256(
        canonical_json(manifest.model_dump(mode="json")).encode()
    ).hexdigest()
    data, source = observations_to_snapshot_data(
        observations, bundle_sha, manifest.provider, target_symbols
    )
    return build_zones(zones, data, source, epoch, ["full", "research"])
