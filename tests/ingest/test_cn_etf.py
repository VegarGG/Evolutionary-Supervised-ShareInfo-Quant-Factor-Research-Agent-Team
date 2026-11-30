"""Offline tests for Chinese Industry ETF connectors (Public, RQData, iFind) and CSI300 subset."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import tarfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pandas as pd
import polars as pl
import pytest
import qfr_eval.ingest.cn_etf as cn_etf_module
import yaml
from qfr_core.config import EpochConfig, WindowConfig, logging_config
from qfr_core.data.panel import INSTRUMENT
from qfr_core.data.snapshot import (
    SnapshotError,
    ZoneDirs,
    current_snapshot,
    open_research_snapshot,
    set_current,
)
from qfr_core.logging import JsonLogger
from qfr_core.workbench import Workbench
from qfr_eval.ingest.cn_etf import (
    EtfAction,
    EtfIngestError,
    EtfUniverseRule,
    IfindEtfConnector,
    RiceQuantEtfConnector,
    build_cn_etf_snapshots,
    fetch_public_eastmoney_etf_bars,
    fetch_public_tencent_etf_bars,
    load_cached_etf_bundle,
    save_etf_bundle,
    verify_total_returns,
)
from qfr_eval.ingest.integrity import calendar_coverage
from qfr_eval.ingest.subset import (
    build_csi300_subset_snapshots,
    scheduled_csi300_membership,
    select_asof_csi300_subset,
)


def _trading_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def _epoch() -> EpochConfig:
    return EpochConfig(
        epoch_id="test_etf_epoch",
        version="1",
        W0=WindowConfig(start=date(2022, 3, 1), end=date(2022, 7, 29)),
        W1=WindowConfig(start=date(2022, 8, 15), end=date(2022, 10, 28)),
        W2=WindowConfig(start=date(2022, 11, 14), end=date(2023, 1, 20)),
        W3=WindowConfig(start=date(2023, 2, 6), end=date(2023, 4, 28)),
        embargo_trading_days=10,
    )


def test_public_eastmoney_etf_connector_and_split_factor_offline(tmp_path: Path) -> None:
    # 345 sessions end on 2023-04-28, the W3 end: the bars must reach it.
    days = _trading_days(date(2022, 1, 3), 345)
    symbols = [f"SH5128{i:02d}" for i in range(16)]

    def handler(request: httpx.Request) -> httpx.Response:
        secid = request.url.params["secid"]
        fqt = int(request.url.params["fqt"])
        idx = int(secid[-2:])
        klines = []
        for t, d in enumerate(days):
            # Include sub-0.50 CNY split-adjusted raw prices (e.g. 0.42 CNY) to verify ETF floor!
            factor = 2.0 if t >= 100 else 1.0
            adj_c = round(0.84 * (1.0 + 0.001 * ((t + idx) % 9 - 4)), 4)
            raw_c = round(adj_c / factor, 4)
            c = raw_c if fqt == 0 else adj_c
            klines.append(f"{d.isoformat()},{c},{c},{c * 1.01:.4f},{c * 0.99:.4f},100000,84000")
        return httpx.Response(200, json={"data": {"klines": klines}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    obs = fetch_public_eastmoney_etf_bars(
        symbols,
        days[0],
        days[-1],
        client=client,
        pause_seconds=0,
        actions={(sym, days[100]): EtfAction(units_after=2.0) for sym in symbols},
    )
    assert obs.height == len(days) * len(symbols)
    assert obs["volume"][0] == pytest.approx(100000 * 100)
    assert obs["vwap"][0] == pytest.approx(84000 / 10000000)

    cache_dir = tmp_path / "work" / "etf-raw-cache"
    save_etf_bundle(obs, cache_dir, "public_eastmoney", days[0], days[-1], symbols)
    reloaded, manifest = load_cached_etf_bundle(cache_dir)
    assert reloaded.height == obs.height
    assert manifest.provider == "public_eastmoney"

    epoch = _epoch()
    built = build_cn_etf_snapshots(
        tmp_path / "work", epoch, provider="public_cache", symbols=symbols
    )
    res_snap = open_research_snapshot(built.snapshots["research"].path)
    assert res_snap.manifest.research_cutoff == epoch.W0.end
    assert res_snap.panel().get_column("date").max() <= epoch.W0.end

    # Verify qfr_core Workbench evaluates a real qfr-dsl/1 factor on the Industry ETF W0 snapshot!
    proto_raw = yaml.safe_load(
        Path("configs/protocols/cn_industry_etf_daily_v1.yaml").read_text(encoding="utf-8")
    )
    card = {"protocol": proto_raw}
    wb = Workbench(res_snap.path, card)
    report = wb.factor("Rank(Pct($close, 5))", 1)
    assert report.window == "W0"
    assert report.metrics.dates_evaluated > 50
    assert report.reference_strategy.days > 50


def test_ricequant_etf_connector_offline() -> None:
    days = _trading_days(date(2023, 1, 2), 10)
    symbols = ["SH512880", "SZ159995"]

    def fake_get_price(order_book_ids, adjust_type, **_kwargs):
        rows = []
        for oid in order_book_ids:
            for t, d in enumerate(days):
                factor = 1.5 if t >= 5 else 1.0
                raw_c = 0.45 + 0.01 * t
                c = raw_c * factor if adjust_type == "post" else raw_c
                rows.append(
                    {
                        "order_book_id": oid,
                        "date": d.isoformat(),
                        "open": c,
                        "high": c * 1.01,
                        "low": c * 0.99,
                        "close": c,
                        "volume": 50000.0,
                        "total_turnover": 25000.0,
                    }
                )
        return pd.DataFrame(rows).set_index(["order_book_id", "date"])

    fake_rq = SimpleNamespace(get_price=fake_get_price)
    conn = RiceQuantEtfConnector(rq_module=fake_rq)
    df = conn.fetch(
        symbols,
        days[0],
        days[-1],
        actions={(sym, days[5]): EtfAction(units_after=1.5) for sym in symbols},
    )
    assert df.height == 20
    split_row = df.filter((pl.col("instrument") == "SH512880") & (pl.col("date") == days[6]))
    assert split_row["factor"].item() == pytest.approx(1.5)


def test_tencent_rejects_additive_adjustments_and_links_dated_entitlements() -> None:
    days = _trading_days(date(2024, 1, 2), 5)
    closes = [1.0, 1.1, 1.0, 0.5, 0.55]
    sym = "SH512880"

    def handler(request: httpx.Request) -> httpx.Response:
        adjusted = request.url.params["param"].endswith("hfq")
        rows = []
        for day, raw in zip(days, closes, strict=True):
            value = raw + 0.1 if adjusted else raw
            rows.append([day.isoformat(), value, value, value, value, 30.0])
        key = "hfqday" if adjusted else "day"
        return httpx.Response(200, json={"data": {sym.lower(): {key: rows}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(EtfIngestError, match="invariant"):
            fetch_public_tencent_etf_bars([sym], days[0], days[-1], client=client)
        linked = fetch_public_tencent_etf_bars(
            [sym],
            days[0],
            days[-1],
            client=client,
            actions={
                (sym, days[2]): EtfAction(cash_cny=0.1),
                (sym, days[3]): EtfAction(units_after=2),
            },
        )
    # At the dividend and split the investor's entitlement offsets the raw drop.
    assert linked["close"].to_list() == pytest.approx([1.0, 1.1, 1.1, 1.1, 1.21], rel=1e-12)
    assert linked["volume"][0] == 3000
    for i in (1, 4):
        assert linked["close"][i] / linked["close"][i - 1] == pytest.approx(
            closes[i] / closes[i - 1], rel=1e-12
        )
    with pytest.raises(EtfIngestError, match="invariant"):
        verify_total_returns(linked.with_columns(pl.col("close") + 0.1))
    with pytest.raises(EtfIngestError, match="lacks total-return evidence"):
        verify_total_returns(linked.drop("source_close"))


def test_versioned_etf_universe_requires_dated_catalog_and_prior_liquidity(tmp_path: Path) -> None:
    days = _trading_days(date(2022, 1, 3), 350)
    symbols = ["SH512800", "SH512801", "SH512802"]

    def handler(request: httpx.Request) -> httpx.Response:
        sym_idx = int(request.url.params["secid"][-1])
        klines = []
        for t, day in enumerate(days):
            lots = 10 if sym_idx != 1 or t >= 65 else 1
            klines.append(f"{day.isoformat()},1,1,1,1,{lots},{lots * 100}")
        return httpx.Response(200, json={"data": {"klines": klines}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        obs = fetch_public_eastmoney_etf_bars(symbols, days[0], days[-1], client=client)
    cache = tmp_path / "cn_etf_e2/etf-raw-cache"
    save_etf_bundle(obs, cache, "public_eastmoney", days[0], days[-1], symbols)
    rule = EtfUniverseRule(fund_types=("industry",), lookback_sessions=3, minimum_average_units=800)
    catalog = pl.DataFrame(
        {
            INSTRUMENT: symbols,
            "fund_type": ["industry", "industry", "bond"],
            "start": [days[0], days[60], days[0]],
            "end": [days[62], None, None],
        }
    )
    epoch = _epoch()
    with pytest.raises(EtfIngestError, match="historical catalog"):
        build_cn_etf_snapshots(tmp_path, epoch, dataset_id="cn_etf_e2")
    with pytest.raises(EtfIngestError, match="frozen"):
        build_cn_etf_snapshots(tmp_path / "cn_etf_e1", epoch)
    build_args = dict(
        dataset_id="cn_etf_e2",
        catalog=catalog,
        universe_rule=rule,
        warmup_calendar_days=50,
        trading_calendar=days,
    )
    unresolved = epoch.model_copy(
        update={
            "W3": WindowConfig(
                start=epoch.W3.start, end=None, end_rule="last_full_month_before_epoch_activation"
            )
        }
    )
    with pytest.raises(EtfIngestError, match="resolve the epoch end"):
        build_cn_etf_snapshots(tmp_path, unresolved, **build_args)
    with pytest.raises(EtfIngestError, match="date coverage"):
        build_cn_etf_snapshots(tmp_path, epoch, **(build_args | {"warmup_calendar_days": 100}))
    built = build_cn_etf_snapshots(tmp_path, epoch, **build_args)
    with pytest.raises(EtfIngestError, match="supplied dated action ledger"):
        build_cn_etf_snapshots(
            tmp_path, epoch, actions={(symbols[0], days[60]): EtfAction(cash_cny=1)}, **build_args
        )
    full = built.snapshots["full"]
    assert full.manifest.source_details["epoch_config"] == epoch.model_dump(mode="json")
    panel = full.panel()

    def eligible_names(day: date) -> set[str]:
        return set(panel.filter((pl.col("date") == day) & pl.col("in_industry_etf"))["instrument"])

    assert eligible_names(days[61]) == {symbols[0]}
    assert eligible_names(days[64]) == set()
    assert eligible_names(days[66]) == set()
    assert eligible_names(days[67]) == {symbols[1]}
    returns = full.calendar()
    assert returns.filter(pl.col("date") == days[67])["benchmark_ret"].item() is None
    assert returns.filter(pl.col("date") == days[68])["benchmark_ret"].item() == 0.0
    assert set(panel["instrument"]) == set(symbols[:2])
    assert built.snapshots["research"].manifest.source_details == {}


def test_csi_schedule_observes_exits_and_admits_entrants_at_rebalance() -> None:
    days = _trading_days(date(2022, 1, 3), 10)
    members = pl.DataFrame(
        {
            "instrument": ["SH600001", "SH600002"],
            "universe": ["csi300", "csi300"],
            "start": [days[0], days[4]],
            "end": [days[2], days[-1]],
        }
    )
    picked = scheduled_csi300_membership(
        members, set(members["instrument"]), days, 1, 11, [days[6]]
    )
    assert picked.select("instrument", "start", "end").rows() == [
        ("SH600001", days[0], days[2]),
        ("SH600002", days[6], days[-1]),
    ]
    with pytest.raises(ValueError, match="missing historical"):
        scheduled_csi300_membership(members, {"SH600002"}, days, 1, 11)


def test_ifind_etf_connector_offline() -> None:
    days = _trading_days(date(2023, 1, 2), 8)
    symbols = ["SH512480", "SZ159928"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("get_access_token"):
            return httpx.Response(200, json={"errorcode": 0, "data": {"access_token": "tok-123"}})
        import json as _json

        body = _json.loads(request.content)
        cps = body["functionpara"]["CPS"]
        tables = []
        for code in body["codes"].split(","):
            mult = 2.0 if cps == "3" else 1.0
            closes = [round((0.40 + 0.01 * i) * mult, 4) for i in range(len(days))]
            tables.append(
                {
                    "thscode": code,
                    "time": [d.isoformat() for d in days],
                    "table": {
                        "open": closes,
                        "high": closes,
                        "low": closes,
                        "close": closes,
                        "volume": [10000.0] * len(days),
                        "amount": [4200.0] * len(days),
                    },
                }
            )
        return httpx.Response(200, json={"errorcode": 0, "tables": tables})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    conn = IfindEtfConnector({"refresh_token": "ref-xyz"}, client=client)
    df = conn.fetch(symbols, days[0], days[-1])
    assert df.height == 16
    assert df["factor"].to_list()[0] == pytest.approx(2.0)


def test_asof_csi300_subset_prevents_future_lookahead() -> None:
    membership = pl.DataFrame(
        {
            "universe": ["csi300"] * 12,
            "instrument": [
                *(f"SH60000{i}" for i in range(5)),
                *(f"SZ00000{i}" for i in range(4)),
                "SZ300750",
                "SH688981",
                "SH609999",  # Future entrant AFTER asof_date!
            ],
            "start": [date(2020, 1, 1)] * 11 + [date(2023, 6, 1)],
            "end": [date(2026, 12, 31)] * 12,
        }
    )
    avail = set(membership["instrument"].to_list())
    picked = select_asof_csi300_subset(membership, avail, date(2022, 1, 4), subset_size=6)
    assert len(picked) == 6
    assert "SH609999" not in picked


def test_cn_etf_requires_pinned_public_provider_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import qfr_eval.ingest.cn_etf as cn_etf_mod

    epoch = _epoch()
    symbols = [f"SH5128{i:02d}" for i in range(16)]

    # Unpinned "public_download" mode is no longer accepted.
    with pytest.raises(EtfIngestError, match="unsupported ETF provider"):
        build_cn_etf_snapshots(
            tmp_path / "w1",
            epoch,
            provider="public_download",  # type: ignore[arg-type]
            symbols=symbols,
        )

    # Pinned "public_tencent" must fail closed without falling back to EastMoney.
    eastmoney_called = {"n": 0}

    def fail_tencent(*_args, **_kwargs):
        raise EtfIngestError("simulated Tencent failure")

    def spy_eastmoney(*_args, **_kwargs):
        eastmoney_called["n"] += 1
        raise AssertionError("EastMoney fallback must not be called")

    monkeypatch.setattr(cn_etf_mod, "fetch_public_tencent_etf_bars", fail_tencent)
    monkeypatch.setattr(cn_etf_mod, "fetch_public_eastmoney_etf_bars", spy_eastmoney)

    with pytest.raises(EtfIngestError, match="simulated Tencent failure"):
        build_cn_etf_snapshots(tmp_path / "w2", epoch, provider="public_tencent", symbols=symbols)
    assert eastmoney_called["n"] == 0


def test_cn_etf_rebuilds_when_epoch_cutoff_or_symbols_change(tmp_path: Path) -> None:
    # 345 sessions end on 2023-04-28, the W3 end: the bars must reach it.
    days = _trading_days(date(2022, 1, 3), 345)
    symbols = [f"SH5128{i:02d}" for i in range(18)]

    def handler(_request: httpx.Request) -> httpx.Response:
        klines = [f"{d.isoformat()},1.0,1.0,1.01,0.99,100000,100000" for d in days]
        return httpx.Response(200, json={"data": {"klines": klines}})

    obs = fetch_public_eastmoney_etf_bars(
        symbols,
        days[0],
        days[-1],
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        pause_seconds=0,
    )
    work_dir = tmp_path / "etf_work"
    save_etf_bundle(obs, work_dir / "etf-raw-cache", "public_eastmoney", days[0], days[-1], symbols)

    ep1 = _epoch()
    built1 = build_cn_etf_snapshots(
        work_dir, ep1, provider="public_cache", symbols=symbols, warmup_calendar_days=60
    )
    res1 = open_research_snapshot(built1.snapshots["research"].path)
    assert res1.manifest.research_cutoff == ep1.W0.end
    assert built1.snapshots["full"].manifest.source_details["etf_count"] == 18
    assert res1.panel().get_column("instrument").n_unique() == 18

    # Calling again with unchanged epoch/symbols reuses exact snapshot ID.
    built_same = build_cn_etf_snapshots(
        work_dir, ep1, provider="public_cache", symbols=symbols, warmup_calendar_days=60
    )
    assert built_same.snapshots["research"].snapshot_id == built1.snapshots["research"].snapshot_id

    # Moving W0 cutoff earlier and narrowing symbols MUST rebuild (never leak old W0 cutoff!).
    ep2 = EpochConfig(
        epoch_id="test_etf_epoch_earlier",
        version="1",
        W0=WindowConfig(start=date(2022, 3, 1), end=date(2022, 5, 20)),
        W1=WindowConfig(start=date(2022, 6, 10), end=date(2022, 9, 30)),
        W2=WindowConfig(start=date(2022, 10, 20), end=date(2023, 1, 20)),
        W3=WindowConfig(start=date(2023, 2, 6), end=date(2023, 4, 28)),
        embargo_trading_days=10,
    )
    sub_symbols = symbols[:15]
    built2 = build_cn_etf_snapshots(
        work_dir, ep2, provider="public_cache", symbols=sub_symbols, warmup_calendar_days=60
    )
    res2 = open_research_snapshot(built2.snapshots["research"].path)
    assert res2.snapshot_id != res1.snapshot_id
    assert res2.manifest.research_cutoff == date(2022, 5, 20)
    assert res2.panel().get_column("date").max() <= date(2022, 5, 20)
    assert built2.snapshots["full"].manifest.source_details["etf_count"] == 15
    assert res2.panel().get_column("instrument").n_unique() == 15


# --- Fail-closed vendor payloads ---------------------------------------------------------------
#
# Every connector either returns complete bars or stops with EtfIngestError. Nothing below
# reaches a network: the HTTP vendors answer through httpx.MockTransport and RQData is a fake
# module.

VENDOR_DAYS = _trading_days(date(2024, 1, 2), 4)
Damage = Callable[[Any, list[Any]], Any]


def _unchanged(_series: Any, rows: list[Any]) -> list[Any]:
    return rows


def _replace(index: int, value: Any, *, only: Any = None) -> Damage:
    """Replace one row of the series named `only` (every series when `only` is None)."""

    def damage(series: Any, rows: list[Any]) -> list[Any]:
        if only is not None and series != only:
            return rows
        return [value if i == index else row for i, row in enumerate(rows)]

    return damage


def _eastmoney_fetch(damage: Damage = _unchanged, symbols: tuple[str, ...] = ("SH512880",)):
    """EastMoney klines are `date,open,close,high,low,lots,trade value`; fqt 0 raw, 2 adjusted."""

    def handler(request: httpx.Request) -> httpx.Response:
        rows = [f"{d.isoformat()},1.0,1.0,1.01,0.99,1000,100000" for d in VENDOR_DAYS]
        klines = damage(int(request.url.params["fqt"]), rows)
        return httpx.Response(200, json={"data": {"klines": klines}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return fetch_public_eastmoney_etf_bars(
            list(symbols), VENDOR_DAYS[0], VENDOR_DAYS[-1], client=client, pause_seconds=0
        )


def _em(fields: str, day: date = VENDOR_DAYS[1]) -> str:
    return f"{day.isoformat()},{fields}"


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_replace(1, _em("1.0,1.0"), only=0), "a kline row has 3 of 7 fields"),
        (_replace(1, _em("-,1.0,1.01,0.99,1000,100000"), only=0), "open is not a number"),
        (_replace(1, _em("1.0,nan,1.01,0.99,1000,100000"), only=0), "close is not finite"),
        (_replace(1, _em("1.0,1.0,inf,0.99,1000,100000"), only=0), "high is not finite"),
        (_replace(1, _em("1.0,1.0,1.01,0,1000,100000"), only=0), "low must be positive"),
        (_replace(1, _em("1.0,1.0,1.01,0.99,-5,100000"), only=0), "volume must be zero or more"),
        (_replace(1, _em("1.0,1.0,1.01,0.99,,100000"), only=0), "volume is missing"),
        (_replace(1, _em("1.0,1.0,1.01,0.99,1000,"), only=0), "trade value is missing"),
        (_replace(1, _em("1.0,1.0,0.98,0.99,1000,100000"), only=0), "are inconsistent"),
        (
            _replace(1, _em("1.0,1.0,1.01,0.99,1000,100000", VENDOR_DAYS[0]), only=0),
            "duplicate bar",
        ),
        (
            _replace(1, _em("1.0,1.0,1.01,0.99,1000,100000", date(2023, 12, 29)), only=0),
            "outside the requested dates",
        ),
        (
            _replace(1, "2024-13-45,1.0,1.0,1.01,0.99,1000,100000", only=0),
            "not a calendar date",
        ),
        (lambda fqt, rows: rows[:-1] if fqt == 2 else rows, "has no adjusted close"),
        (lambda fqt, rows: rows[:-1] if fqt == 0 else rows, "has an adjusted close and no bar"),
        (
            _replace(1, _em("1.0,nan,1.01,0.99,1000,100000"), only=2),
            "adjusted close is not finite",
        ),
        (lambda _fqt, _rows: [], "EastMoney returned empty klines for SH512880"),
        (lambda _fqt, _rows: "busy", "EastMoney returned empty klines for SH512880"),
    ],
)
def test_eastmoney_refuses_malformed_and_partial_payloads(damage: Damage, message: str) -> None:
    assert _eastmoney_fetch().height == len(VENDOR_DAYS)  # The undamaged payload is accepted.
    with pytest.raises(EtfIngestError, match=message):
        _eastmoney_fetch(damage)


def _tencent_fetch(
    damage: Damage = _unchanged,
    *,
    start: date = VENDOR_DAYS[0],
    actions: dict | None = None,
    wrap: Callable[[str, Any], Any] = lambda key, rows: {"sh512880": {key: rows}},
):
    """Tencent rows are `[date, open, close, high, low, lots]`; `hfqday` is the adjusted list."""

    def handler(request: httpx.Request) -> httpx.Response:
        _, _, first, last, _, flag = request.url.params["param"].split(",")
        days = [d for d in VENDOR_DAYS if first <= d.isoformat() <= last]
        rows = damage(flag, [[d.isoformat(), 1.0, 1.0, 1.01, 0.99, 30.0] for d in days])
        return httpx.Response(200, json={"data": wrap("hfqday" if flag else "day", rows)})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return fetch_public_tencent_etf_bars(
            ["SH512880"], start, VENDOR_DAYS[-1], client=client, pause_seconds=0, actions=actions
        )


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_replace(1, [VENDOR_DAYS[1].isoformat(), 1.0, 1.0, 1.01, 0.99]), "kline row is malformed"),
        (_replace(1, "2024-01-03 1.0 1.0"), "kline row is malformed"),
        (
            _replace(1, [VENDOR_DAYS[1].isoformat(), 1.0, 1.0, 1.01, 0.99, "nan"], only=""),
            "volume is not finite",
        ),
        (
            _replace(1, [VENDOR_DAYS[1].isoformat(), 1.0, None, 1.01, 0.99, 30.0], only=""),
            "close is missing",
        ),
        (
            _replace(1, [VENDOR_DAYS[0].isoformat(), 1.0, 1.0, 1.01, 0.99, 30.0], only=""),
            "duplicate bar",
        ),
        (lambda flag, rows: rows[1:] if flag else rows, "has no adjusted close"),
        (lambda flag, rows: rows if flag else {"rows": rows}, "kline list is malformed"),
        (lambda _flag, _rows: [], "Tencent returned no bars for SH512880"),
    ],
)
def test_tencent_refuses_malformed_and_partial_payloads(damage: Damage, message: str) -> None:
    assert _tencent_fetch().height == len(VENDOR_DAYS)
    with pytest.raises(EtfIngestError, match=message):
        _tencent_fetch(damage)


def test_tencent_malformed_envelope_and_empty_window() -> None:
    with pytest.raises(EtfIngestError, match="response data is malformed"):
        _tencent_fetch(wrap=lambda _key, _rows: "busy")
    with pytest.raises(EtfIngestError, match="response data is malformed"):
        _tencent_fetch(wrap=lambda _key, rows: {"sh512880": rows})

    # A window before the listing date holds no bar. That is not an error, and the bars of
    # the later window keep their units: lots times 100, and the typical-price trade value.
    listed_later = _tencent_fetch(start=date(2022, 6, 1), actions={})
    assert listed_later.height == len(VENDOR_DAYS)
    assert listed_later["volume"].to_list() == [3000.0] * 4
    assert listed_later["amount"][0] == pytest.approx((1.01 + 0.99 + 1.0) / 3.0 * 3000.0)


def _rq_fetch(damage: Damage = _unchanged, symbols: tuple[str, ...] = ("SH512880", "SZ159995")):
    def get_price(order_book_ids, adjust_type, **_kwargs):
        rows = [
            {
                "order_book_id": oid,
                "date": pd.Timestamp(d),
                "open": 1.0,
                "high": 1.01,
                "low": 0.99,
                "close": 1.0,
                "volume": 50000.0,
                "total_turnover": 50000.0,
            }
            for oid in order_book_ids
            for d in VENDOR_DAYS
        ]
        out = damage(adjust_type, rows)
        if out is None or isinstance(out, pd.DataFrame):
            return out
        return pd.DataFrame(out).set_index(["order_book_id", "date"])

    connector = RiceQuantEtfConnector(rq_module=SimpleNamespace(get_price=get_price))
    return connector.fetch(list(symbols), VENDOR_DAYS[0], VENDOR_DAYS[-1])


def _rq_row(rows: list[dict], index: int, **changes: Any) -> list[dict]:
    return [{**row, **changes} if i == index else row for i, row in enumerate(rows)]


def _rq_only(series: str, change: Callable[[list[dict]], Any]) -> Damage:
    return lambda adjust_type, rows: change(rows) if adjust_type == series else rows


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_rq_only("none", lambda _rows: None), "RQData returned empty ETF bar data"),
        (_rq_only("none", lambda _rows: pd.DataFrame()), "RQData returned empty ETF bar data"),
        (_rq_only("post", lambda _rows: None), "RQData returned empty ETF bar data"),
        (
            _rq_only("none", lambda rows: _rq_row(rows, 1, close=float("nan"))),
            "close is not finite",
        ),
        (
            _rq_only("none", lambda rows: _rq_row(rows, 1, volume=None)),
            "volume is (missing|not finite)",
        ),
        (
            _rq_only("none", lambda rows: [{**r, "total_turnover": None} for r in rows]),
            "trade value is (missing|not finite)",
        ),
        (
            _rq_only("none", lambda rows: pd.DataFrame(rows).drop(columns="total_turnover")),
            "trade value is missing",
        ),
        (
            _rq_only("none", lambda rows: _rq_row(rows, 1, order_book_id="510300.XSHG")),
            "an instrument that was not requested",
        ),
        (
            _rq_only("none", lambda rows: rows[: len(VENDOR_DAYS)]),
            "RQData returned no bars for SZ159995",
        ),
        (_rq_only("none", lambda rows: [*rows, rows[0]]), "duplicate bar"),
        (_rq_only("post", lambda rows: rows[1:]), "has no adjusted close"),
        (
            _rq_only("post", lambda rows: _rq_row(rows, 2, close=float("nan"))),
            "adjusted close is not finite",
        ),
    ],
)
def test_ricequant_refuses_malformed_and_partial_payloads(damage: Damage, message: str) -> None:
    assert _rq_fetch().height == 2 * len(VENDOR_DAYS)
    with pytest.raises(EtfIngestError, match=message):
        _rq_fetch(damage)


IFIND_CODES = ("512480.SH", "159928.SZ")
IFIND_FIELDS = ("open", "high", "low", "close", "volume", "amount")


def _ifind_fetch(
    damage: Damage = _unchanged,
    *,
    errorcode: int = 0,
    credentials: dict[str, str] | None = None,
    token_reply: Callable[[], httpx.Response] | None = None,
):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("get_access_token"):
            assert token_reply is not None
            return token_reply()
        body = json.loads(request.content)
        adjusted = body["functionpara"]["CPS"] == "3"
        tables = [
            {
                "thscode": code,
                "time": [d.isoformat() for d in VENDOR_DAYS],
                "table": {
                    name: [1000.0 if name in ("volume", "amount") else 1.0] * len(VENDOR_DAYS)
                    for name in (("close",) if adjusted else IFIND_FIELDS)
                },
            }
            for code in body["codes"].split(",")
        ]
        return httpx.Response(
            200, json={"errorcode": errorcode, "tables": damage("3" if adjusted else "no", tables)}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        connector = IfindEtfConnector(credentials or {"access_token": "tok-123"}, client=client)
        return connector.fetch(["SH512480", "SZ159928"], VENDOR_DAYS[0], VENDOR_DAYS[-1])


def _ifind_cell(tables: list[dict], field: str, day: int, value: Any, table: int = 0) -> list[dict]:
    """One cell of one table replaced."""
    out = json.loads(json.dumps(tables))
    out[table]["table"][field][day] = value
    return out


def _ifind_only(series: str, change: Callable[[list[dict]], Any]) -> Damage:
    return lambda cps, tables: change(tables) if cps == series else tables


def _ifind_without(tables: list[dict], field: str) -> list[dict]:
    out = json.loads(json.dumps(tables))
    del out[0]["table"][field]
    return out


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_ifind_only("no", lambda _t: []), "iFind returned no quotation tables"),
        (_ifind_only("no", lambda _t: "busy"), "iFind returned no quotation tables"),
        (
            _ifind_only("no", lambda t: [{**t[0], "thscode": "510300.SH"}, t[1]]),
            "an instrument that was not requested",
        ),
        (_ifind_only("no", lambda t: [t[0], t[0]]), "iFind returned SH512480 in two tables"),
        (
            _ifind_only("no", lambda t: [{**t[0], "time": t[0]["time"][:-1]}, t[1]]),
            "indicator open does not match the time axis",
        ),
        (
            _ifind_only("no", lambda t: _ifind_without(t, "amount")),
            "indicator amount does not match the time axis",
        ),
        (
            _ifind_only("no", lambda t: [{**t[0], "table": "busy"}, t[1]]),
            "the quotation table is malformed",
        ),
        # Fields the connector used to invent: a missing open was the close, a missing
        # volume or trade value was zero.
        (_ifind_only("no", lambda t: _ifind_cell(t, "open", 1, None)), "open is missing"),
        (_ifind_only("no", lambda t: _ifind_cell(t, "close", 1, None)), "close is missing"),
        (_ifind_only("no", lambda t: _ifind_cell(t, "volume", 1, None)), "volume is missing"),
        (_ifind_only("no", lambda t: _ifind_cell(t, "amount", 1, None)), "trade value is missing"),
        (_ifind_only("no", lambda t: _ifind_cell(t, "high", 1, "n/a")), "high is not a number"),
        (_ifind_only("3", lambda t: _ifind_cell(t, "close", 1, None)), "has no adjusted close"),
        (_ifind_only("3", lambda t: t[:1]), "SZ159928 2024-01-02 has no adjusted close"),
        (lambda _cps, t: t[:1], "iFind returned no bars for SZ159928"),
    ],
)
def test_ifind_refuses_malformed_and_partial_payloads(damage: Damage, message: str) -> None:
    assert _ifind_fetch().height == 2 * len(VENDOR_DAYS)
    with pytest.raises(EtfIngestError, match=message):
        _ifind_fetch(damage)


def test_ifind_blank_session_is_an_absent_bar_and_errors_never_show_a_token() -> None:
    def blank(cps: str, tables: list[dict]) -> list[dict]:
        out = json.loads(json.dumps(tables))
        for field in out[0]["table"]:
            out[0]["table"][field][2] = None
        if cps == "no":  # Zero turnover without a price is the same absence.
            out[1]["table"].update(
                {name: [*out[1]["table"][name][:3], None] for name in ("open", "high", "low")}
            )
            out[1]["table"]["close"][3] = None
            out[1]["table"]["volume"][3] = 0
            out[1]["table"]["amount"][3] = 0.0
        else:
            out[1]["table"]["close"][3] = None
        return out

    frame = _ifind_fetch(blank)
    assert frame.height == 2 * len(VENDOR_DAYS) - 2
    held = set(zip(frame["instrument"], frame["date"], strict=True))
    assert ("SH512480", VENDOR_DAYS[2]) not in held and ("SZ159928", VENDOR_DAYS[3]) not in held
    # A blank raw bar whose adjusted close is present is a partial payload, not an absence.
    with pytest.raises(EtfIngestError, match="has an adjusted close and no bar"):
        _ifind_fetch(lambda cps, t: blank("no", t) if cps == "no" else t)

    with pytest.raises(EtfIngestError, match="iFind quotation error: code=-4001"):
        _ifind_fetch(errorcode=-4001)
    refresh = {"refresh_token": "ref-SECRET-0001"}
    for reply, message in (
        (lambda: httpx.Response(200, json={"errorcode": -1301}), "token exchange failed"),
        (lambda: httpx.Response(200, json={"errorcode": 0, "data": "x"}), "token exchange failed"),
        (lambda: httpx.Response(500, text="oops"), "iFind token exchange: HTTP 500"),
    ):
        with pytest.raises(EtfIngestError, match=message) as refused:
            _ifind_fetch(credentials=refresh, token_reply=reply)
        assert "ref-SECRET-0001" not in str(refused.value)
    with pytest.raises(EtfIngestError, match="requires access_token or refresh_token"):
        _ifind_fetch(credentials={"user": "nobody"})


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    ("respond", "message"),
    [
        (lambda _request: httpx.Response(503, json={}), "HTTP 503"),
        (lambda _request: httpx.Response(200, text="<html>busy</html>"), "is not JSON"),
        (lambda _request: httpx.Response(200, json=[1, 2]), "is not a JSON object"),
        (_refuse_connection, r"request failed \(ConnectError\)"),
    ],
)
def test_vendor_http_failures_stop_every_fetch(respond, message: str) -> None:
    first, last = VENDOR_DAYS[0], VENDOR_DAYS[-1]
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(EtfIngestError, match=f"EastMoney SH512880: .*{message}"):
            fetch_public_eastmoney_etf_bars(["SH512880"], first, last, client=client)
        with pytest.raises(EtfIngestError, match=f"Tencent SH512880: .*{message}"):
            fetch_public_tencent_etf_bars(["SH512880"], first, last, client=client)
        connector = IfindEtfConnector({"access_token": "tok-SECRET-0002"}, client=client)
        with pytest.raises(EtfIngestError, match=f"iFind quotation: .*{message}") as refused:
            connector.fetch(["SH512480"], first, last)
    # The transport error is not chained: its request object carries the access token.
    error = refused.value
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
    assert "tok-SECRET-0002" not in str(refused.value)


# --- The cached bundle ---------------------------------------------------------------------------

BUNDLE_SYMBOLS = ["SH512800", "SH512801", "SH512802", "SH512803"]


def _flat_observations(
    bars: dict[str, list[date]], declared: tuple[date, date], *, price: float = 1.0
) -> pl.DataFrame:
    """Flat-priced bars without a corporate action, on each symbol's own dates."""

    def handler(request: httpx.Request) -> httpx.Response:
        code = request.url.params["secid"].split(".")[1]
        days = next(days for symbol, days in bars.items() if symbol[2:] == code)
        klines = [f"{d.isoformat()},{price},{price},{price},{price},1000,100000" for d in days]
        return httpx.Response(200, json={"data": {"klines": klines}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return fetch_public_eastmoney_etf_bars(
            sorted(bars), *declared, client=client, pause_seconds=0
        )


def _flat_bundle(
    work_dir: Path, bars: dict[str, list[date]], declared: tuple[date, date], *, price: float = 1.0
) -> pl.DataFrame:
    observations = _flat_observations(bars, declared, price=price)
    save_etf_bundle(
        observations, work_dir / "etf-raw-cache", "public_eastmoney", *declared, sorted(bars)
    )
    return observations


def _edit_manifest(cache: Path, **changes: Any) -> None:
    path = cache / "manifest.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def test_bundle_cache_is_content_addressed_and_switched_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days = _trading_days(date(2022, 1, 3), 20)
    span, cache = (days[0], days[-1]), tmp_path / "work/etf-raw-cache"
    first = _flat_bundle(tmp_path / "work", dict.fromkeys(BUNDLE_SYMBOLS, days), span)
    frame1, manifest1 = load_cached_etf_bundle(cache)
    assert manifest1.parquet_file == f"etf_daily_bundle_v1-{manifest1.parquet_sha256}.parquet"
    assert sorted(p.name for p in cache.iterdir()) == [manifest1.parquet_file, "manifest.json"]

    # The same data fetched again is the same bundle: only the fetch time moves.
    _, again = save_etf_bundle(first, cache, "public_eastmoney", *span, BUNDLE_SYMBOLS)
    assert again.parquet_sha256 == manifest1.parquet_sha256
    assert again.parquet_file == manifest1.parquet_file and again.fetched_at != manifest1.fetched_at
    assert len(list(cache.iterdir())) == 2

    second = _flat_observations(dict.fromkeys(BUNDLE_SYMBOLS, days), span, price=2.0)

    def disk_full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    # A refetch that dies before the new parquet file is in place, or between that and the
    # manifest switch, leaves the last good bundle readable and no temporary file behind.
    for step in ("publish_file", "atomic_write_bytes"):
        with monkeypatch.context() as patch:
            patch.setattr(cn_etf_module, step, disk_full)
            with pytest.raises(OSError, match="no space left"):
                save_etf_bundle(second, cache, "public_eastmoney", *span, BUNDLE_SYMBOLS)
        frame, manifest = load_cached_etf_bundle(cache)
        assert manifest.parquet_sha256 == manifest1.parquet_sha256 and frame.equals(frame1)
        assert not [p.name for p in cache.iterdir() if p.name.endswith(".tmp")]

    # A completed refetch switches the manifest. The superseded file stays for audit.
    _, manifest2 = save_etf_bundle(second, cache, "public_eastmoney", *span, BUNDLE_SYMBOLS)
    assert manifest2.parquet_sha256 != manifest1.parquet_sha256
    assert load_cached_etf_bundle(cache)[1] == manifest2
    assert (cache / manifest1.parquet_file).is_file()


def test_bundle_manifest_and_content_must_agree(tmp_path: Path) -> None:
    days = _trading_days(date(2022, 1, 3), 20)
    span, cache = (days[0], days[-1]), tmp_path / "work/etf-raw-cache"
    observations = _flat_bundle(tmp_path / "work", dict.fromkeys(BUNDLE_SYMBOLS, days), span)
    good = (cache / "manifest.json").read_text()
    manifest = json.loads(good)
    parquet = cache / manifest["parquet_file"]

    with pytest.raises(EtfIngestError, match="declared without bars .'SH512899'."):
        save_etf_bundle(
            observations, cache, "public_eastmoney", *span, [*BUNDLE_SYMBOLS, "SH512899"]
        )
    with pytest.raises(EtfIngestError, match="bars for undeclared symbols .'SH512803'."):
        save_etf_bundle(observations, cache, "public_eastmoney", *span, BUNDLE_SYMBOLS[:3])
    with pytest.raises(EtfIngestError, match="outside its declared date range"):
        save_etf_bundle(observations, cache, "public_eastmoney", days[0], days[-2], BUNDLE_SYMBOLS)
    with pytest.raises(EtfIngestError, match="holds no observations"):
        save_etf_bundle(observations.clear(), cache, "public_eastmoney", *span, BUNDLE_SYMBOLS)
    assert (cache / "manifest.json").read_text() == good  # No refused save touched the cache.

    for changes, message in (
        ({"parquet_file": "../outside.parquet"}, "outside its cache directory"),
        ({"parquet_file": "other.parquet"}, "outside its cache directory"),
        ({"parquet_sha256": "0" * 64}, "SHA-256 mismatch"),
        ({"row_count": manifest["row_count"] - 1}, "row count differs"),
        ({"symbols": [*BUNDLE_SYMBOLS, "SH512899"]}, "symbols differ from its observations"),
        ({"end_date": days[-2].isoformat()}, "outside its declared date range"),
        ({"start_date": "not-a-date"}, "declares an invalid date range"),
        ({"provider": "somewhere_else"}, r"is invalid \(1 errors\)"),
        ({"unexpected": True}, r"is invalid \(1 errors\)"),
    ):
        _edit_manifest(cache, **changes)
        with pytest.raises(EtfIngestError, match=message):
            load_cached_etf_bundle(cache)
        (cache / "manifest.json").write_text(good)

    # A symlink is not a cached file, and a changed byte is not the cached content.
    moved = tmp_path / "elsewhere.parquet"
    parquet.rename(moved)
    parquet.symlink_to(moved)
    with pytest.raises(EtfIngestError, match="missing cached ETF parquet file"):
        load_cached_etf_bundle(cache)
    parquet.unlink()
    parquet.write_bytes(moved.read_bytes() + b"\0")
    with pytest.raises(EtfIngestError, match="SHA-256 mismatch"):
        load_cached_etf_bundle(cache)
    parquet.unlink()

    # A cache written before content-addressed names keeps loading under its fixed name.
    moved.rename(cache / "etf_daily_bundle_v1.parquet")
    _edit_manifest(cache, parquet_file="etf_daily_bundle_v1.parquet")
    assert load_cached_etf_bundle(cache)[0].height == observations.height


# --- Calendar coverage and snapshot identity -----------------------------------------------------

BUILD_DAYS = _trading_days(date(2022, 1, 3), 345)  # Through 2023-04-28, the W3 end of _epoch().
BUILD_SPAN = (BUILD_DAYS[0], BUILD_DAYS[-1])
W0_START_INDEX = BUILD_DAYS.index(date(2022, 3, 1))


def _ingest_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """What a build reports through stdlib logging when it has no JsonLogger."""
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "qfr_eval.ingest"]


def test_calendar_coverage_counts_required_sessions_per_symbol() -> None:
    days = _trading_days(date(2024, 1, 1), 10)
    report = calendar_coverage(
        days,
        [
            ("A", days[0], days[9]),  # Clipped to the window.
            ("B", days[2], days[3]),  # Two intervals of one symbol.
            ("B", days[6], date(2099, 1, 1)),
            ("C", days[4], days[5]),  # No record at all.
            ("D", date(2000, 1, 1), days[1]),  # Entirely before the window: nothing required.
        ],
        {"A": days, "B": [days[2], days[6], days[8]]},
        window=(days[2], days[8]),
        max_missing_sessions_per_symbol=2,
    )
    assert report.summary == {
        "window": [days[2].isoformat(), days[8].isoformat()],
        "sessions": 7,
        "symbols": 4,
        "max_missing_sessions_per_symbol": 2,
        "missing_sessions": {"B": 2, "C": 2},
        "missing_ranges": {
            "B": [days[3].isoformat(), days[7].isoformat()],
            "C": [days[4].isoformat(), days[5].isoformat()],
        },
    }
    assert report.violations == ()
    strict = calendar_coverage(
        days,
        [("B", days[2], days[3]), ("B", days[6], days[9])],
        {"B": [days[2], days[6], days[8]]},
        window=(days[2], days[8]),
        max_missing_sessions_per_symbol=1,
    )
    assert strict.violations == (
        f"B lacks 2 of 5 required sessions ({days[3].isoformat()}..{days[7].isoformat()})",
    )
    with pytest.raises(ValueError, match="cannot be negative"):
        calendar_coverage(
            days, [], {}, window=(days[0], days[1]), max_missing_sessions_per_symbol=-1
        )


def test_bars_must_reach_the_w3_end_for_every_build(tmp_path: Path) -> None:
    # The manifest declares the dates that were asked for. The bars stop a week earlier.
    _flat_bundle(tmp_path / "work", dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS[:340]), BUILD_SPAN)
    with pytest.raises(EtfIngestError, match="do not span the resolved epoch"):
        build_cn_etf_snapshots(
            tmp_path / "work", _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS
        )
    # The same holds at the other end: no bar on or before W0.start.
    late = dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS[W0_START_INDEX + 1 :])
    _flat_bundle(tmp_path / "late", late, BUILD_SPAN)
    with pytest.raises(EtfIngestError, match="do not span the resolved epoch"):
        build_cn_etf_snapshots(
            tmp_path / "late", _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS
        )


def test_each_fund_must_cover_the_calendar_from_w0_start_to_w3_end(tmp_path: Path) -> None:
    a, b, c, d = BUNDLE_SYMBOLS
    bars = {
        a: BUILD_DAYS,
        b: BUILD_DAYS[10:],  # A gap in the warm-up only: nothing is required before W0.start.
        c: [day for i, day in enumerate(BUILD_DAYS) if i not in (170, 171)],  # Two W1 sessions.
        d: BUILD_DAYS[:339],  # Stops six sessions before the W3 end.
    }
    _flat_bundle(tmp_path / "work", bars, BUILD_SPAN)

    def build(**kwargs: Any):
        return build_cn_etf_snapshots(
            tmp_path / "work", _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS, **kwargs
        )

    sessions = len(BUILD_DAYS) - W0_START_INDEX
    c_gap = f"{c} lacks 2 of {sessions} required sessions (2022-08-29..2022-08-30)"
    d_gap = f"{d} lacks 6 of {sessions} required sessions (2023-04-21..2023-04-28)"
    with pytest.raises(EtfIngestError, match="incomplete trading-calendar coverage") as refused:
        build()
    assert c_gap in str(refused.value) and d_gap in str(refused.value)
    assert a not in str(refused.value) and b not in str(refused.value)
    assert "max_missing_sessions_per_symbol" in str(refused.value)
    assert not (tmp_path / "work/snapshots").exists()  # Refused before anything was written.

    with pytest.raises(EtfIngestError, match="incomplete trading-calendar coverage") as refused:
        build(max_missing_sessions_per_symbol=2)
    assert d_gap in str(refused.value) and c not in str(refused.value)
    with pytest.raises(ValueError, match="cannot be negative"):
        build(max_missing_sessions_per_symbol=-1)

    # An explicit allowance admits the gaps, and the manifest says which ones.
    built = build(max_missing_sessions_per_symbol=6)
    full, research = built.snapshots["full"], built.snapshots["research"]
    assert full.manifest.checks["calendar_coverage"] == {
        "window": ["2022-03-01", "2023-04-28"],
        "sessions": sessions,
        "symbols": 4,
        "max_missing_sessions_per_symbol": 6,
        "missing_sessions": {c: 2, d: 6},
        "missing_ranges": {c: ["2022-08-29", "2022-08-30"], d: ["2023-04-21", "2023-04-28"]},
        "calendar": {"source": "bundle_dates"},
    }
    assert full.manifest.checks["suspended_rows"] == 2  # The two interior sessions, flagged.
    # Nothing about later windows reaches the research zone.
    assert "calendar_coverage" not in research.manifest.checks
    assert research.manifest.source_details == {}
    assert research.manifest.parent_snapshot_id == full.snapshot_id


def test_catalog_intervals_define_the_sessions_a_fund_must_cover(tmp_path: Path) -> None:
    days = _trading_days(date(2022, 1, 3), 350)
    early, late = BUNDLE_SYMBOLS[:2]
    rule = EtfUniverseRule(fund_types=("industry",), lookback_sessions=3, minimum_average_units=800)
    catalog = pl.DataFrame(
        {
            INSTRUMENT: [early, late],
            "fund_type": ["industry", "industry"],
            "start": [days[0], days[100]],
            "end": [None, None],
        },
        schema_overrides={"end": pl.Date},
    )
    arguments = dict(
        dataset_id="cn_etf_e2",
        catalog=catalog,
        universe_rule=rule,
        warmup_calendar_days=50,
        trading_calendar=days,
    )

    # A fund owes nothing before its catalog interval begins.
    listed = tmp_path / "listed"
    _flat_bundle(listed / "cn_etf_e2", {early: days, late: days[100:]}, (days[0], days[-1]))
    built = build_cn_etf_snapshots(listed, _epoch(), **arguments)
    coverage = built.snapshots["full"].manifest.checks["calendar_coverage"]
    assert coverage["symbols"] == 2 and coverage["missing_sessions"] == {}

    # Inside the interval every session counts.
    short = tmp_path / "short"
    _flat_bundle(short / "cn_etf_e2", {early: days, late: days[103:]}, (days[0], days[-1]))
    with pytest.raises(EtfIngestError, match=f"{late} lacks 3 of 245 required sessions"):
        build_cn_etf_snapshots(short, _epoch(), **arguments)
    accepted = build_cn_etf_snapshots(
        short, _epoch(), max_missing_sessions_per_symbol=3, **arguments
    )
    assert accepted.snapshots["full"].manifest.checks["calendar_coverage"]["missing_sessions"] == {
        late: 3
    }


def test_independent_calendar_sees_the_session_that_every_fund_lacks(tmp_path: Path) -> None:
    gap = BUILD_DAYS[200]
    bars = dict.fromkeys(BUNDLE_SYMBOLS, [day for day in BUILD_DAYS if day != gap])
    _flat_bundle(tmp_path / "work", bars, BUILD_SPAN)

    def build(**kwargs: Any):
        return build_cn_etf_snapshots(
            tmp_path / "work", _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS, **kwargs
        )

    # The exchange calendar shows the session, and no allowance admits one that the snapshot
    # calendar would omit.
    refusal = re.escape(f"no fund has a bar on 1 trading sessions ({gap.isoformat()}..")
    for allowance in (0, 5):
        with pytest.raises(EtfIngestError, match=refusal):
            build(trading_calendar=BUILD_DAYS, max_missing_sessions_per_symbol=allowance)
    assert not (tmp_path / "work/snapshots").exists()

    # The dates that occur in the bars cannot show it. The build passes with one session
    # fewer, and its manifest says that the bars were their own calendar.
    blind = build().snapshots["full"]
    summary = blind.manifest.checks["calendar_coverage"]
    assert summary["calendar"] == {"source": "bundle_dates"}
    assert summary["missing_sessions"] == {}
    assert summary["sessions"] == len(BUILD_DAYS) - W0_START_INDEX - 1
    assert gap not in blind.calendar()["date"].to_list()


def test_independent_calendar_checks_the_warm_up_and_every_bar_date(tmp_path: Path) -> None:
    def build(work: str, **kwargs: Any):
        return build_cn_etf_snapshots(
            tmp_path / work, _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS, **kwargs
        )

    # A session without any bar in the warm-up is a hole in the snapshot calendar too.
    warm_gap = BUILD_DAYS[20]
    assert warm_gap < _epoch().W0.start
    holed = dict.fromkeys(BUNDLE_SYMBOLS, [day for day in BUILD_DAYS if day != warm_gap])
    _flat_bundle(tmp_path / "holed", holed, BUILD_SPAN)
    with pytest.raises(EtfIngestError, match="no fund has a bar on 1 trading sessions"):
        build("holed", trading_calendar=BUILD_DAYS)

    _flat_bundle(tmp_path / "work", dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS), BUILD_SPAN)
    # A bar on a date that is not a session.
    closed = BUILD_DAYS[150]
    without = [day for day in BUILD_DAYS if day != closed]
    stray = re.escape(f"bars exist on 1 dates that are not trading sessions ({closed.isoformat()}")
    with pytest.raises(EtfIngestError, match=stray):
        build("work", trading_calendar=without)
    # A calendar that begins after the first warm-up bar, or does not span the epoch.
    with pytest.raises(EtfIngestError, match="must cover the warm-up bars too"):
        build("work", trading_calendar=BUILD_DAYS[5:])
    for short in (BUILD_DAYS[:-1], BUILD_DAYS[W0_START_INDEX + 1 :]):
        with pytest.raises(EtfIngestError, match="does not span 2022-03-01 to 2023-04-28"):
            build("work", trading_calendar=short)
    # A calendar that is not strictly ascending calendar dates.
    as_datetimes = [pd.Timestamp(day).to_pydatetime() for day in BUILD_DAYS]
    for malformed in ([], BUILD_DAYS[::-1], [*BUILD_DAYS[:3], *BUILD_DAYS[2:]], as_datetimes):
        with pytest.raises(EtfIngestError, match="strictly ascending dates"):
            build("work", trading_calendar=malformed)
    assert not (tmp_path / "work/snapshots").exists()

    # A versioned build cannot fall back to the dates in its bars.
    rule = EtfUniverseRule(fund_types=("industry",), lookback_sessions=3, minimum_average_units=800)
    catalog = pl.DataFrame(
        {
            INSTRUMENT: BUNDLE_SYMBOLS,
            "fund_type": ["industry"] * 4,
            "start": [BUILD_DAYS[0]] * 4,
            "end": [None] * 4,
        },
        schema_overrides={"end": pl.Date},
    )
    with pytest.raises(EtfIngestError, match="require an independent trading calendar"):
        build_cn_etf_snapshots(
            tmp_path, _epoch(), dataset_id="cn_etf_e2", catalog=catalog, universe_rule=rule
        )


def test_independent_calendar_is_recorded_and_part_of_the_snapshot_identity(
    tmp_path: Path,
) -> None:
    a, b, *_ = BUNDLE_SYMBOLS
    late = BUILD_DAYS[260]
    bars = dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS) | {b: [d for d in BUILD_DAYS if d != late]}
    _flat_bundle(tmp_path / "work", bars, BUILD_SPAN)

    def build(**kwargs: Any):
        built = build_cn_etf_snapshots(
            tmp_path / "work", _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS, **kwargs
        )
        return built.snapshots["full"]

    # One fund's own gap is still counted per symbol against the exchange calendar.
    sessions = BUILD_DAYS[W0_START_INDEX:]
    with pytest.raises(EtfIngestError, match=f"{b} lacks 1 of {len(sessions)} required sessions"):
        build(trading_calendar=BUILD_DAYS)

    # A longer pinned calendar is fine: only its sessions inside the window are recorded.
    longer = _trading_days(date(2021, 6, 1), 600)
    assert longer[0] < BUILD_DAYS[0] and longer[-1] > BUILD_DAYS[-1]
    pinned = build(trading_calendar=longer, max_missing_sessions_per_symbol=1)
    summary = pinned.manifest.checks["calendar_coverage"]
    joined = "\n".join(day.isoformat() for day in sessions)
    assert summary["calendar"] == {
        "source": "independent",
        "sessions_sha256": hashlib.sha256(joined.encode()).hexdigest(),
    }
    assert summary["sessions"] == len(sessions) and summary["missing_sessions"] == {b: 1}
    assert late in pinned.calendar()["date"].to_list()

    # The same request is the same snapshot. Without the calendar it is another one.
    again = build(trading_calendar=BUILD_DAYS, max_missing_sessions_per_symbol=1)
    assert again.snapshot_id == pinned.snapshot_id
    blind = build(max_missing_sessions_per_symbol=1)
    assert blind.snapshot_id != pinned.snapshot_id
    assert blind.manifest.checks["calendar_coverage"]["calendar"] == {"source": "bundle_dates"}


def test_snapshot_identity_is_the_bundle_content_not_the_fetch_time(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="qfr_eval.ingest")
    work, cache = tmp_path / "etf_work", tmp_path / "etf_work/etf-raw-cache"
    observations = _flat_bundle(work, dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS), BUILD_SPAN)

    def build(**kwargs: Any):
        options = {"warmup_calendar_days": 60, **kwargs}
        built = build_cn_etf_snapshots(
            work, _epoch(), provider="public_cache", symbols=BUNDLE_SYMBOLS, **options
        )
        return built.snapshots["full"], built.snapshots["research"]

    full, research = build()
    manifest = load_cached_etf_bundle(cache)[1]
    assert full.manifest.archive_sha256 == manifest.parquet_sha256
    assert research.manifest.archive_sha256 == manifest.parquet_sha256
    assert full.manifest.source_details["warmup_calendar_days"] == 60
    assert research.manifest.parent_snapshot_id == full.snapshot_id
    assert [e["event"] for e in _ingest_events(caplog)] == []  # A first build reuses nothing.

    # The same bars fetched again, at another time, are the same dataset.
    _, refetched = save_etf_bundle(
        observations, cache, "public_eastmoney", *BUILD_SPAN, BUNDLE_SYMBOLS
    )
    assert refetched.fetched_at != manifest.fetched_at
    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    (reused,) = _ingest_events(caplog)
    assert reused["event"] == "snapshot_reused" and reused["outcome"] == "skipped"
    assert reused["payload"] == {
        "dataset": "etf_work",
        "source": "cn_etf",
        "bundle_parquet_sha256": manifest.parquet_sha256,
        "full_snapshot_id": full.snapshot_id,
        "research_snapshot_id": research.snapshot_id,
    }

    # Another warm-up or another allowance is another request, even over the same bars.
    caplog.clear()
    warm_full, warm_research = build(warmup_calendar_days=80)
    assert warm_full.manifest.source_details["warmup_calendar_days"] == 80
    assert warm_full.snapshot_id != full.snapshot_id
    assert warm_research.manifest.parent_snapshot_id == warm_full.snapshot_id
    (rebuild,) = _ingest_events(caplog)
    assert rebuild["event"] == "snapshot_rebuild_required"
    assert rebuild["payload"]["differs"] == ["warmup_calendar_days"]
    loose_full, _ = build(max_missing_sessions_per_symbol=3)
    assert loose_full.snapshot_id not in (full.snapshot_id, warm_full.snapshot_id)

    # Other bars are another dataset.
    _flat_bundle(work, dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS), BUILD_SPAN, price=2.0)
    changed_full, changed_research = build()
    assert changed_full.manifest.archive_sha256 != manifest.parquet_sha256
    assert changed_full.snapshot_id != full.snapshot_id
    assert changed_research.snapshot_id != research.snapshot_id


def test_unpaired_or_unreadable_snapshots_are_reported_and_rebuilt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="qfr_eval.ingest")
    work = tmp_path / "etf_work"
    zones = ZoneDirs.under(work / "snapshots")
    _flat_bundle(work, dict.fromkeys(BUNDLE_SYMBOLS, BUILD_DAYS), BUILD_SPAN)

    def build(warmup: int = 80, **kwargs: Any):
        built = build_cn_etf_snapshots(
            work,
            _epoch(),
            provider="public_cache",
            symbols=BUNDLE_SYMBOLS,
            warmup_calendar_days=warmup,
            **kwargs,
        )
        return built.snapshots["full"], built.snapshots["research"]

    _, other_research = build(60)
    full, research = build()
    assert other_research.snapshot_id != research.snapshot_id

    # The research zone points at a snapshot derived from another full snapshot. Every
    # recorded property of the two still matches the request, except that they are no pair.
    set_current(zones.research, other_research)
    caplog.clear()
    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    (event,) = _ingest_events(caplog)
    assert event["event"] == "snapshot_rebuild_required"
    assert event["payload"]["differs"] == ["paired_parent"]
    assert current_snapshot(zones.research).name == research.snapshot_id

    # A pointer that cannot be read is a warning with the dataset's name, never silence.
    (zones.full / "current.json").write_text("{not json")
    caplog.clear()
    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    (record,) = [r for r in caplog.records if r.name == "qfr_eval.ingest"]
    failed = json.loads(record.getMessage())
    assert record.levelno == logging.WARNING
    assert failed["event"] == "snapshot_reuse_check_failed" and failed["outcome"] == "fallback"
    assert failed["error_type"] == "JSONDecodeError"
    assert failed["payload"]["dataset"] == "etf_work" and failed["payload"]["source"] == "cn_etf"
    assert current_snapshot(zones.full).name == full.snapshot_id  # Repaired by the rebuild.

    # With the shared logger the same line goes through it, and so do the build's own lines.
    output = io.StringIO()
    logger = JsonLogger(
        "ingest-test", "eval", tmp_path / "logs", logging_config(Path("configs")), stdout=output
    )
    (zones.research / "current.json").unlink()
    build(logger=logger)
    lines = [json.loads(line) for line in output.getvalue().splitlines()]
    assert [line["event"] for line in lines] == [
        "snapshot_reuse_check_failed",
        "snapshot_written",
        "research_truncated",
    ]
    assert lines[0]["level"] == "WARNING" and lines[0]["error_type"] == "SnapshotError"
    assert lines[0]["payload"]["dataset"] == "etf_work"

    # A snapshot whose files no longer match its manifest is reported and then refused.
    with (full.path / "calendar.parquet").open("ab") as handle:
        handle.write(b"\0")
    caplog.clear()
    with pytest.raises(SnapshotError, match="snapshot files differ from the manifest"):
        build()
    (tampered,) = _ingest_events(caplog)
    assert tampered["event"] == "snapshot_reuse_check_failed"
    assert tampered["error_type"] == "SnapshotError"


# --- The CSI300 subset builder -------------------------------------------------------------------

Q_CALENDAR = _trading_days(date(2019, 1, 1), 60)
Q_STOCKS = ("SH600001", "SH600002", "SZ000003")


def _qlib_archive(
    root: Path,
    *,
    sessions: int = 60,
    last: dict[str, int] | None = None,
    suspended: dict[str, list[int]] | None = None,
) -> Path:
    """A Qlib archive of three CSI300 stocks and the index.

    `last[symbol]` cuts that stock's data short; `suspended[symbol]` blanks sessions inside it.
    """
    base, calendar = root / "qlib_bin", Q_CALENDAR[:sessions]
    (base / "calendars").mkdir(parents=True)
    (base / "calendars/day.txt").write_text("\n".join(d.isoformat() for d in calendar) + "\n")
    (base / "instruments").mkdir()
    (base / "instruments/csi300.txt").write_text(
        "".join(f"{symbol}\t{calendar[0]}\t2099-12-31\n" for symbol in Q_STOCKS)
    )

    def write(symbol: str, field: str, values: list[float]) -> None:
        path = base / "features" / symbol.lower() / f"{field}.day.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        np.array([0.0, *values], dtype="<f4").tofile(path)

    for position, symbol in enumerate(Q_STOCKS):
        count = (last or {}).get(symbol, len(calendar))
        close = [10.0 * (position + 1) * (1 + 0.01 * ((i % 3) - 1)) for i in range(count)]
        for index in (suspended or {}).get(symbol, []):
            close[index] = float("nan")
        fields = {
            "open": close,
            "high": [c * 1.01 for c in close],
            "low": [c * 0.99 for c in close],
            "close": close,
            "volume": [1e6] * count,
            "amount": [1e6 * c for c in close],
            "factor": [1.0] * count,
            "vwap": close,
        }
        for field, values in fields.items():
            write(symbol, field, values)
    write("SH000300", "close", [1000.0 * (1.001**i) for i in range(len(calendar))])
    target = root / "qlib_bin.tar.gz"
    with tarfile.open(target, "w:gz") as tar:
        tar.add(base, arcname="qlib_bin")
    return target


def _q_epoch(w3_end: date | None = Q_CALENDAR[59]) -> EpochConfig:
    rule = None if w3_end is not None else "last_full_month_before_epoch_activation"
    return EpochConfig(
        epoch_id="subset_unit",
        version="1",
        embargo_trading_days=1,
        W0=WindowConfig(start=Q_CALENDAR[5], end=Q_CALENDAR[20]),
        W1=WindowConfig(start=Q_CALENDAR[24], end=Q_CALENDAR[32]),
        W2=WindowConfig(start=Q_CALENDAR[36], end=Q_CALENDAR[44]),
        W3=WindowConfig(start=Q_CALENDAR[48], end=w3_end, end_rule=rule),
    )


def test_subset_build_needs_an_explicit_w3_end_and_full_per_stock_coverage(tmp_path: Path) -> None:
    def build(archive: Path, name: str, epoch: EpochConfig | None = None, **kwargs: Any):
        return build_csi300_subset_snapshots(
            archive, tmp_path / name, epoch or _q_epoch(), subset_size=3, **kwargs
        )

    whole = _qlib_archive(tmp_path / "whole")
    with pytest.raises(ValueError, match="resolve the epoch end"):
        build(whole, "unresolved", _q_epoch(None))
    assert not (tmp_path / "unresolved").exists()

    # An archive whose calendar stops before the W3 end is refused for every kind of build.
    with pytest.raises(ValueError, match="does not span the resolved epoch"):
        build(_qlib_archive(tmp_path / "stops_early", sessions=55), "stops_early_work")

    # One stock's data stops ten sessions before the W3 end; another has a suspended session
    # that the archive records.
    cut = _qlib_archive(tmp_path / "cut", last={"SZ000003": 50}, suspended={"SH600001": [30]})
    with pytest.raises(ValueError, match="incomplete trading-calendar coverage") as refused:
        build(cut, "cut_work")
    assert "SZ000003 lacks 10 of 55 required sessions (2019-03-12..2019-03-25)" in str(
        refused.value
    )
    assert "SH600001" not in str(refused.value)
    assert not (tmp_path / "cut_work/snapshots").exists()

    built = build(cut, "cut_work", max_missing_sessions_per_symbol=10)
    full, research = built.snapshots["full"], built.snapshots["research"]
    coverage = full.manifest.checks["calendar_coverage"]
    assert coverage["missing_sessions"] == {"SZ000003": 10}
    assert coverage["max_missing_sessions_per_symbol"] == 10 and coverage["symbols"] == 3
    assert full.manifest.checks["suspended_rows"] == 1  # Recorded, flagged, and not a gap.
    assert "calendar_coverage" not in research.manifest.checks
    assert research.manifest.parent_snapshot_id == full.snapshot_id


def test_subset_snapshot_reuse_binds_warmup_benchmark_and_pairing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="qfr_eval.ingest")
    archive = _qlib_archive(tmp_path / "source")
    work = tmp_path / "subset_work"
    zones = ZoneDirs.under(work / "snapshots")

    def build(**kwargs: Any):
        built = build_csi300_subset_snapshots(archive, work, _q_epoch(), subset_size=3, **kwargs)
        return built.snapshots["full"], built.snapshots["research"]

    full, research = build()
    details = full.manifest.source_details
    assert details["warmup_calendar_days"] == 400 and details["benchmark_symbol"] == "SH000300"
    assert full.manifest.conventions["benchmark"] == "SH000300"
    assert full.manifest.checks["calendar_coverage"]["missing_sessions"] == {}
    assert _ingest_events(caplog) == []

    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    (reused,) = _ingest_events(caplog)
    assert reused["event"] == "snapshot_reused"
    assert reused["payload"]["dataset"] == "subset_work" and reused["payload"]["source"] == "cn"

    # Another benchmark, warm-up or allowance was silently answered with the old snapshots.
    caplog.clear()
    other_full, _ = build(benchmark_symbol="SH000905")
    assert other_full.snapshot_id != full.snapshot_id
    assert other_full.manifest.conventions["benchmark"] == "equal_weight_csi300_subset"
    assert _ingest_events(caplog)[0]["payload"]["differs"] == ["benchmark_symbol"]
    warm_full, _ = build(warmup_calendar_days=300)
    assert warm_full.snapshot_id not in (full.snapshot_id, other_full.snapshot_id)
    assert warm_full.manifest.source_details["warmup_calendar_days"] == 300
    loose_full, _ = build(max_missing_sessions_per_symbol=2)
    assert loose_full.snapshot_id not in (full.snapshot_id, warm_full.snapshot_id)

    # Back to the first request: a research pointer left on another build is no pair.
    full_again, research_again = build()
    assert (full_again.snapshot_id, research_again.snapshot_id) == (
        full.snapshot_id,
        research.snapshot_id,
    )
    _, loose_research = build(max_missing_sessions_per_symbol=2)
    build()
    set_current(zones.research, loose_research)
    caplog.clear()
    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    assert _ingest_events(caplog)[0]["payload"]["differs"] == ["paired_parent"]
    assert current_snapshot(zones.research).name == research.snapshot_id

    # An unreadable pointer is reported with the dataset's name, and the build repairs it.
    (zones.research / "current.json").write_text("[]")
    caplog.clear()
    assert [s.snapshot_id for s in build()] == [full.snapshot_id, research.snapshot_id]
    (record,) = [r for r in caplog.records if r.name == "qfr_eval.ingest"]
    failed = json.loads(record.getMessage())
    assert record.levelno == logging.WARNING
    assert failed["event"] == "snapshot_reuse_check_failed"
    assert failed["payload"]["dataset"] == "subset_work"
    assert failed["payload"]["archive_sha256"] == full.manifest.archive_sha256
    assert current_snapshot(zones.research).name == research.snapshot_id
