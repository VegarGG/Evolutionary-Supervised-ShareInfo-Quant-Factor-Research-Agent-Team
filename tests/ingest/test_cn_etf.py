"""Offline tests for Chinese Industry ETF connectors (Public, RQData, iFind) and CSI300 subset."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pandas as pd
import polars as pl
import pytest
import yaml
from qfr_core.config import EpochConfig, WindowConfig
from qfr_core.data.panel import INSTRUMENT
from qfr_core.data.snapshot import open_research_snapshot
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
from qfr_eval.ingest.subset import scheduled_csi300_membership, select_asof_csi300_subset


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
    days = _trading_days(date(2022, 1, 3), 340)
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
        dataset_id="cn_etf_e2", catalog=catalog, universe_rule=rule, warmup_calendar_days=50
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
    days = _trading_days(date(2022, 1, 3), 340)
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
