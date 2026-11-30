"""Offline tests for Stage A qfh_evo (Bounded W0, Archive, Evaluator, Daemon, Guard)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import httpx
import polars as pl
import pytest
from qfr_core.config import EpochConfig, WindowConfig
from qfr_core.data.panel import DATE
from qfr_core.data.snapshot import ZoneDirs
from qfr_eval.ingest.cn_etf import observations_to_snapshot_data
from qfr_eval.ingest.zones import build_zones

from qfh.budget import BudgetPolicy, Ledger
from qfh_evo.archive import (
    ShareInfoArchive,
)
from qfh_evo.bounded_workbench import BoundedWorkbench
from qfh_evo.daemon import ResearchDaemonState
from qfh_evo.evaluator import IndependentEvaluator
from qfh_evo.guard import MultiRouteGuardProxy, StageASpendLedger, load_evo_roles_config
from qfh_evo.protocol_card import build_public_protocol_card, load_full_protocol


def _make_fixture_world(tmp_path: Path, *, w0_days: int = 141):
    """Build deterministic full + research (W0) snapshots with a planted momentum signal."""
    import numpy as np

    rng = np.random.default_rng(42)
    days = []
    cur = date(2022, 1, 3)
    from datetime import timedelta

    extension = w0_days - 141
    while len(days) < 420 + extension:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)

    epoch = EpochConfig(
        epoch_id="evo_test_epoch",
        version="1",
        W0=WindowConfig(start=days[60], end=days[200 + extension]),
        W1=WindowConfig(start=days[215 + extension], end=days[290 + extension]),
        W2=WindowConfig(start=days[305 + extension], end=days[360 + extension]),
        W3=WindowConfig(start=days[375 + extension], end=days[415 + extension]),
        embargo_trading_days=10,
    )

    symbols = [f"SH5128{i:02d}" for i in range(16)]
    prices = {s: 1.0 + 0.1 * i for i, s in enumerate(symbols)}
    drifts = {s: 0.0 for s in symbols}
    rows = []
    for d in days:
        for s in symbols:
            # Persistent AR(1) drift so 5-day momentum has positive RankIC across W0/W1/W2!
            shock = float(rng.normal(0.0, 0.012))
            drifts[s] = 0.92 * drifts[s] + 0.35 * shock
            ret = drifts[s] + float(rng.normal(0.0, 0.006))
            prices[s] = max(0.20, prices[s] * (1.0 + ret))
            c = round(prices[s], 4)
            v = float(round(100_000 * (1.0 + abs(ret) * 10.0), 1))
            rows.append(
                {
                    "date": d,
                    "instrument": s,
                    "open": round(c * 0.998, 4),
                    "high": round(c * 1.006, 4),
                    "low": round(c * 0.994, 4),
                    "close": c,
                    "source_close": c,
                    "cash_cny": 0.0,
                    "units_after": 1.0,
                    "volume": v,
                    "amount": round(c * v, 2),
                    "factor": 1.0,
                }
            )
    obs = pl.DataFrame(rows)
    data, source = observations_to_snapshot_data(obs, "a" * 64, "synthetic_etf", symbols)
    zones = ZoneDirs.under(tmp_path / "snapshots")
    built = build_zones(zones, data, source, epoch, ["full", "research"])

    proto_yaml = Path("configs/protocols/cn_industry_etf_daily_v1.yaml")
    if not proto_yaml.exists():
        proto_yaml = (
            Path(__file__).resolve().parents[2] / "configs/protocols/cn_industry_etf_daily_v1.yaml"
        )
    full_proto = load_full_protocol(proto_yaml)
    pub_card = build_public_protocol_card(proto_yaml)
    return built, epoch, full_proto, pub_card, data, source


def test_bounded_workbench_quotas_normalization_and_parent_delta(tmp_path: Path) -> None:
    built, _epoch, _full_proto, pub_card, _, _ = _make_fixture_world(tmp_path)
    bwb = BoundedWorkbench(
        built.snapshots["research"].path,
        pub_card,
        tmp_path / "w0_ledger.sqlite3",
        max_evals_per_worker=2,
        max_evals_per_generation=4,
    )

    # 1. Bare field names (close instead of $close) normalize automatically!
    v_ok = bwb.validate_dsl("Rank(Pct(close, 5))", expected_sign=1, horizon_days=5)
    assert v_ok["valid"] is True
    assert v_ok["canonical_expression"] == "Rank(Pct($close,5))"
    assert "Uses $close" in v_ok["explanation"]

    # 2. Invalid DSL returns structured guidance WITHOUT charging W0 quota.
    v_bad = bwb.validate_dsl("UnknownOp($close, 999)", expected_sign=1)
    assert v_bad["valid"] is False
    assert "allowed_fields" in v_bad
    assert bwb.quota_status("w1", 1)["worker_used"] == 0

    # 3. First W0 evaluation charges 1 slot; exact repeat reuses cache for 0 extra charge.
    r1 = bwb.evaluate_w0_bounded(
        worker_id="w1",
        generation=1,
        expression="Rank(Pct(close, 5))",
        expected_sign=1,
        horizon_days=5,
    )
    assert r1["ok"] is True
    assert r1["quota"]["worker_used"] == 1
    assert "net_sharpe_band" in r1["execution_banded"]
    assert "final_nav" not in json.dumps(r1)  # Coarsened: never leaks raw final_nav!

    r1_repeat = bwb.evaluate_w0_bounded(
        worker_id="w1",
        generation=1,
        expression="Rank(Pct($close, 5))",
        expected_sign=1,
        horizon_days=5,
    )
    assert r1_repeat["quota_reused"] is True
    assert r1_repeat["quota"]["worker_used"] == 1

    # 4. Mutate parent and check parent_delta; exhaust worker quota (2/2) -> 3rd distinct blocked!
    parent_rec = {
        "candidate_id": "cand_0001",
        "canonical_expression": r1["canonical_expression"],
        "w0_diagnostics": r1,
        "w0_fitness": r1["w0_fitness"],
    }
    r2 = bwb.evaluate_w0_bounded(
        worker_id="w1",
        generation=1,
        expression="Rank(EMA(Pct($close, 5), 5))",
        expected_sign=1,
        horizon_days=5,
        parent_record=parent_rec,
    )
    assert r2["ok"] is True
    assert r2["parent_delta"]["parent_id"] == "cand_0001"
    assert r2["quota"]["worker_remaining"] == 0

    r3_blocked = bwb.evaluate_w0_bounded(
        worker_id="w1",
        generation=1,
        expression="Rank(Std($ret, 10))",
        expected_sign=-1,
        horizon_days=5,
    )
    assert r3_blocked["ok"] is False
    assert r3_blocked["reason_code"] == "W0_WORKER_QUOTA_EXHAUSTED"


def test_daemon_archive_evaluator_e2e_and_w3_zero_leak_invariant(tmp_path: Path) -> None:
    built, epoch, full_proto, pub_card, full_data, full_source = _make_fixture_world(tmp_path)
    ipc = tmp_path / "ipc"
    bwb = BoundedWorkbench(
        built.snapshots["research"].path, pub_card, tmp_path / "research/w0.sqlite3"
    )
    archive = ShareInfoArchive(
        tmp_path / "research/archive.sqlite3", ipc / "outbox", ipc / "feedback"
    )
    state = ResearchDaemonState(
        workbench=bwb,
        archive=archive,
        protocol_id=full_proto["protocol_id"],
        dataset_label="test_etf",
    )
    state.register_root_session("orch-1")

    def call(op: str, sid: str, args: dict | None = None) -> dict:
        return state.handle(op, sid, args or {})

    if True:
        status0 = call("archive_status", "orch-1")
        assert status0["research_window"]["name"] == "W0"

        w_sub = call("begin_subagent", "orch-1", {"role": "factor_worker"})
        wid = w_sub["child_id"]

        ev = call(
            "evaluate_w0_bounded",
            wid,
            {"expression": "Rank(EMA(Pct($close, 5), 5))", "expected_sign": 1, "horizon_days": 5},
        )
        assert ev["ok"] is True

        sub_res = call(
            "submit_candidate",
            wid,
            {
                "expression": "Rank(EMA(Pct($close, 5), 5))",
                "expected_sign": 1,
                "horizon_days": 5,
                "economic_family": "momentum_trend",
                "variation_op": "explore",
                "parent_ids": [],
                "hypothesis": "Smoothed 5-day sector momentum captures persistent industry drift.",
                "mechanism": "Gradual sector rotation creates multi-day return autocorrelation.",
                "falsification": "Sharp macro policy reversals cause momentum crashes.",
            },
        )
        cid = sub_res["candidate_id"]
        assert cid == "cand_0001"

        # Near-duplicate submission is blocked deterministically!
        with pytest.raises(ValueError, match="near-duplicate|already exists"):
            call(
                "submit_candidate",
                wid,
                {
                    "expression": "Rank(EMA(Pct($close, 5), 5))",
                    "expected_sign": 1,
                    "horizon_days": 5,
                    "economic_family": "momentum_trend",
                    "variation_op": "explore",
                    "parent_ids": [],
                    "hypothesis": "Duplicate attempt.",
                    "mechanism": "Duplicate mechanism.",
                    "falsification": "Duplicate falsification.",
                },
            )

        # Dead-end lesson recording works
        call(
            "record_dead_end",
            wid,
            {
                "attempted_expression": "Rank(-$ret)",
                "failure_mode": "HIGH_TURNOVER",
                "lesson": "Raw 1-day reversal has excessive daily turnover without smoothing.",
            },
        )

        # Critic approves cand_0001
        c_sub = call("begin_subagent", "orch-1", {"role": "critic"})
        assert len(c_sub["frontier_snapshot"]["pending_critic_candidates"]) == 1
        call(
            "submit_critic_review",
            c_sub["child_id"],
            {
                "candidate_id": cid,
                "verdict": "approve",
                "economic_plausibility": "strong",
                "parsimony_assessment": "parsimonious",
                "critique_summary": "6-node smoothed momentum with low turnover and stability.",
            },
        )

        # Orchestrator publishes cand_0001 to Outbox
        pub = call("publish_generation_survivors", "orch-1", {"candidate_ids": [cid]})
        assert len(pub["published"]) == 1

        # Independent Evaluator runs on full snapshot
        ev_zone1 = IndependentEvaluator(
            full_snapshot_path=built.snapshots["full"].path,
            protocol=full_proto,
            epoch=epoch,
            outbox_dir=ipc / "outbox",
            feedback_dir=ipc / "feedback",
            owner_private_dir=tmp_path / "eval_private_1",
        )
        released_1 = ev_zone1.poll_once()
        assert len(released_1) == 1
        rep1 = released_1[0]
        assert set(rep1.keys()) == {
            "schema",
            "visibility",
            "candidate_id",
            "ast_hash",
            "protocol_id",
            "protocol_version",
            "evaluator_code_version",
            "full_snapshot_id",
            "evaluated_at",
            "tier",
            "reason_codes",
            "diagnostic_flags",
        }
        assert rep1["protocol_version"] == str(full_proto["version"])
        assert rep1["evaluator_code_version"].startswith("qfh-evo-evaluator/")

        # STRICT W3 ZERO-LEAK AUDIT (Invariant 6):
        # Perturb ALL W3 holdout prices drastically in a second full snapshot and re-evaluate!
        perturbed_panel = full_data.panel.with_columns(
            pl.when(pl.col(DATE) >= epoch.W3.start)
            .then(pl.col("close") * 0.35)
            .otherwise(pl.col("close"))
            .alias("close")
        )
        # The perturbed world is a paired full + research build, as a real dataset is. The
        # evaluator only accepts a manifest bound to the research snapshot cut from its own
        # full snapshot, so the copied manifest is re-bound to the perturbed pair.
        pert_built = build_zones(
            ZoneDirs.under(tmp_path / "snapshots_pert"),
            full_data.__class__(
                panel=perturbed_panel,
                membership=full_data.membership,
                calendar=full_data.calendar,
            ),
            full_source,
            epoch,
            ["full", "research"],
        )
        pert_snap = pert_built.snapshots["full"]
        ipc2 = tmp_path / "ipc2"
        (ipc2 / "outbox").mkdir(parents=True)
        rebound = json.loads((ipc / "outbox" / f"{cid}.json").read_text(encoding="utf-8"))
        assert rebound["research_snapshot_id"] == built.snapshots["research"].snapshot_id
        rebound["research_snapshot_id"] = pert_built.snapshots["research"].snapshot_id
        (ipc2 / "outbox" / f"{cid}.json").write_text(json.dumps(rebound), encoding="utf-8")
        ev_zone2 = IndependentEvaluator(
            full_snapshot_path=pert_snap.path,
            protocol=full_proto,
            epoch=epoch,
            outbox_dir=ipc2 / "outbox",
            feedback_dir=ipc2 / "feedback",
            owner_private_dir=tmp_path / "eval_private_2",
        )
        rep2 = ev_zone2.poll_once()[0]

        # Released tier, reason_codes, and diagnostic_flags are 100% IDENTICAL despite W3 crash!
        assert rep1["tier"] == rep2["tier"]
        assert rep1["reason_codes"] == rep2["reason_codes"]
        assert rep1["diagnostic_flags"] == rep2["diagnostic_flags"]
        # Polling never opens the holdout, even for a confirmed version.
        own1 = json.loads((tmp_path / f"eval_private_1/owner_evidence/{cid}.json").read_text())
        own2 = json.loads((tmp_path / f"eval_private_2/owner_evidence/{cid}.json").read_text())
        assert own1["protocol_version"] == str(full_proto["version"])
        assert own1["evaluator_code_version"] == rep1["evaluator_code_version"]
        assert len(own1["protocol_sha256"]) == 64
        assert set(own1["windows"]) <= {"W1", "W2"}
        assert set(own2["windows"]) <= {"W1", "W2"}

        # Sync feedback back into ShareInfo Archive for Generation 2!
        status1 = call("archive_status", "orch-1")
        assert (
            status1["frontier"]["niche_elites"][sub_res["niche_key"]]["eval_tier"] == rep1["tier"]
        )


def test_multi_route_guard_pre_http_timeout_recovery_and_sublimit(tmp_path: Path) -> None:
    roles_yaml = Path("configs/evo/roles.yaml")
    if not roles_yaml.exists():
        roles_yaml = Path(__file__).resolve().parents[2] / "configs/evo/roles.yaml"
    roles_cfg = load_evo_roles_config(roles_yaml)

    policy = BudgetPolicy(
        total_micro_cny=200_000_000,
        carry_micro_cny=100_000_000,
        carry_requests=500,
        carry_source_sha256="0" * 64,
        package_micro_cny=100_000_000,
        input_micro_cny_per_token=2,
        output_micro_cny_per_token=3,
        provider_context_tokens=131072,
        provider_max_output_tokens=16384,
        concurrency=4,
        max_requests_per_step=20,
    )
    base_ledger = Ledger(tmp_path / "spend.sqlite3", policy)
    evo_ledger = StageASpendLedger(
        base_ledger, roles_cfg, "unit-test-camp", sublimit_micro_cny=5_000_000
    )

    attempts = {"n": 0}

    def transport_handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        # Simulate transient ConnectTimeout on attempt 1, then succeed on attempt 2!
        if attempts["n"] == 1:
            raise httpx.ConnectTimeout("simulated transient TCP timeout")
        req_body = json.loads(request.content)
        model = req_body["model"]
        if "/anthropic/" in str(request.url):
            events = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg-1",
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "usage": {
                            "input_tokens": 400,
                            "cache_read_input_tokens": 600,
                            "cache_creation_input_tokens": 0,
                            "output_tokens": 0,
                        },
                    },
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "ok"},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 200},
                },
                {"type": "message_stop"},
            ]
            sse_lines = []
            for ev in events:
                sse_lines.append("event: " + ev["type"])
                sse_lines.append("data: " + json.dumps(ev))
                sse_lines.append("")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=("\n".join(sse_lines)).encode("utf-8"),
            )

        sse_lines = [
            "data: "
            + json.dumps(
                {
                    "id": "chat-1",
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                }
            ),
            "",
            "data: "
            + json.dumps(
                {
                    "id": "chat-1",
                    "model": model,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 200,
                        "total_tokens": 1200,
                        "prompt_tokens_details": {"cached_tokens": 600},
                    },
                }
            ),
            "",
            "data: [DONE]",
            "",
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=("\n".join(sse_lines)).encode("utf-8"),
        )

    proxy = MultiRouteGuardProxy(
        ledger=evo_ledger,
        wire_dir=tmp_path / "wire",
        allowed_models={"glm-5.4", "glm-5.3-flash", "deepseek-flash"},
        allowed_tools={"archive_status"},
        credentials={"ZAI_CODING_CN_API_KEY": "fake-glm-key", "DEEPSEEK_API_KEY": "fake-ds-key"},
        http_client_factory=lambda: httpx.Client(transport=httpx.MockTransport(transport_handler)),
        bind_server=False,
    )
    if True:
        # 1. GLM-5.4 call recovers from transient ConnectTimeout and settles cleanly!
        st_54, body_54 = proxy.dispatch_inprocess(
            json.dumps(
                {"model": "glm-5.4", "messages": [{"role": "user", "content": "hi"}]}
            ).encode(),
            relay_key=proxy.local_key,
            session_id="orch",
        )
        assert st_54 == 200
        assert b"[DONE]" in body_54

        # 2. GLM-5.3-Flash call in the SAME session/campaign also routes & settles cleanly!
        st_fl, _ = proxy.dispatch_inprocess(
            json.dumps(
                {"model": "glm-5.3-flash", "messages": [{"role": "user", "content": "mutate"}]}
            ).encode(),
            relay_key=proxy.local_key,
            session_id="worker-1",
        )
        assert st_fl == 200

        # 3. DeepSeek Flash (Anthropic Messages transport) also routes & settles cleanly!
        st_ds, body_ds = proxy.dispatch_inprocess(
            json.dumps(
                {"model": "deepseek-flash", "messages": [{"role": "user", "content": "mutate"}]}
            ).encode(),
            relay_key=proxy.local_key,
            session_id="worker-2",
            path="/anthropic/v1/messages",
        )
        assert st_ds == 200
        assert b"message_stop" in body_ds

        # 4. Unauthorized model is refused cleanly with 409 and 0 charge!
        st_bad, _ = proxy.dispatch_inprocess(
            json.dumps(
                {"model": "gpt-4o", "messages": [{"role": "user", "content": "nope"}]}
            ).encode(),
            relay_key=proxy.local_key,
            session_id="rogue",
        )
        assert st_bad == 409

    summary = evo_ledger.stage_a_spend_summary()
    assert summary["campaign_calls"] == 3
    assert set(summary["by_model"].keys()) == {"glm-5.4", "glm-5.3-flash", "deepseek-flash"}
    assert summary["campaign_cache_hit_rate"] == pytest.approx(0.6)


def test_sanitize_lossless_json_eliminates_negative_zero() -> None:
    import math

    from qfh_evo.daemon import sanitize_lossless_json

    payload = {"decay": {"10": -0.0, "5": -0.015}, "arr": [-0.0, float("nan"), float("inf"), 1.5]}
    cleaned = sanitize_lossless_json(payload)
    dumped = json.dumps(cleaned)
    assert '"10": 0.0' in dumped
    assert math.copysign(1.0, cleaned["decay"]["10"]) == 1.0
    assert cleaned["arr"] == [0.0, None, None, 1.5]


def test_guard_retains_reservation_on_post_dispatch_header_timeout(tmp_path: Path) -> None:
    roles_yaml = Path("configs/evo/roles.yaml")
    if not roles_yaml.exists():
        roles_yaml = Path(__file__).resolve().parents[2] / "configs/evo/roles.yaml"
    roles_cfg = load_evo_roles_config(roles_yaml)

    policy = BudgetPolicy(
        total_micro_cny=200_000_000,
        carry_micro_cny=0,
        carry_requests=0,
        carry_source_sha256="0" * 64,
        package_micro_cny=50_000_000,
        input_micro_cny_per_token=2,
        output_micro_cny_per_token=3,
        provider_context_tokens=131072,
        provider_max_output_tokens=16384,
        concurrency=4,
        max_requests_per_step=20,
    )
    base_ledger = Ledger(tmp_path / "spend.sqlite3", policy)
    evo_ledger = StageASpendLedger(
        base_ledger, roles_cfg, "timeout-camp", sublimit_micro_cny=5_000_000
    )

    def header_timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out waiting for upstream response headers")

    proxy = MultiRouteGuardProxy(
        ledger=evo_ledger,
        wire_dir=tmp_path / "wire",
        allowed_models={"glm-5.4"},
        allowed_tools={"archive_status"},
        credentials={"ZAI_CODING_CN_API_KEY": "fake-glm-key"},
        http_client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(header_timeout_handler)
        ),
        bind_server=False,
    )
    status, _ = proxy.dispatch_inprocess(
        json.dumps({"model": "glm-5.4", "messages": [{"role": "user", "content": "hi"}]}).encode(),
        relay_key=proxy.local_key,
        session_id="orch",
    )
    assert status == 502
    snap = base_ledger.snapshot()
    assert len(snap["calls"]) == 1
    assert snap["calls"][0]["state"] == "unknown"
    assert snap["unresolved_micro_cny"] > 0


def test_bounded_workbench_atomic_concurrent_generation_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import qfh_evo.bounded_workbench as bwb_mod

    built, _epoch, _full_proto, pub_card, _, _ = _make_fixture_world(tmp_path)
    bwb = BoundedWorkbench(
        built.snapshots["research"].path,
        pub_card,
        tmp_path / "w0_concurrent.sqlite3",
        max_evals_per_worker=6,
        max_evals_per_generation=1,
    )

    real_eval = bwb_mod.evaluate_factor
    entered = threading.Event()
    release = threading.Event()
    eval_calls = {"n": 0}
    eval_lock = threading.Lock()

    def gated_eval(*args, **kwargs):
        with eval_lock:
            eval_calls["n"] += 1
        entered.set()
        release.wait(timeout=5.0)
        return real_eval(*args, **kwargs)

    monkeypatch.setattr(bwb_mod, "evaluate_factor", gated_eval)

    results: list[dict] = []

    def worker_one() -> None:
        results.append(
            bwb.evaluate_w0_bounded(
                worker_id="w1",
                generation=1,
                expression="Rank(Pct($close, 5))",
                expected_sign=1,
                horizon_days=5,
            )
        )

    def worker_two() -> None:
        entered.wait(timeout=5.0)
        try:
            results.append(
                bwb.evaluate_w0_bounded(
                    worker_id="w2",
                    generation=1,
                    expression="Rank(-Std($ret, 20))",
                    expected_sign=1,
                    horizon_days=5,
                )
            )
        finally:
            release.set()

    t1 = threading.Thread(target=worker_one)
    t2 = threading.Thread(target=worker_two)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(results) == 2
    ok_res = [r for r in results if r.get("ok")]
    denied = [r for r in results if not r.get("ok")]
    assert len(ok_res) == 1
    assert len(denied) == 1
    assert denied[0]["reason_code"] == "W0_GENERATION_QUOTA_EXHAUSTED"
    # Worker 2 was rejected atomically before evaluate_factor was ever invoked for its expression!
    assert bwb.quota_status("w1", 1)["generation_used"] == 1
    # Purged folds reuse the full-window daily series. The denied worker runs no evaluation.
    assert eval_calls["n"] == 1


def test_evaluator_recovers_unreleased_feedback_after_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    built, epoch, full_proto, pub_card, _full_data, _full_source = _make_fixture_world(tmp_path)
    ipc = tmp_path / "ipc"
    bwb = BoundedWorkbench(
        built.snapshots["research"].path, pub_card, tmp_path / "research/w0.sqlite3"
    )
    archive = ShareInfoArchive(
        tmp_path / "research/archive.sqlite3", ipc / "outbox", ipc / "feedback"
    )
    state = ResearchDaemonState(
        workbench=bwb,
        archive=archive,
        protocol_id=pub_card["protocol"]["protocol_id"],
        dataset_label="test_etf",
    )
    state.register_root_session("orch-1")
    wid = state.handle("begin_subagent", "orch-1", {"role": "factor_worker"})["child_id"]
    ev_w0 = state.handle(
        "evaluate_w0_bounded",
        wid,
        {"expression": "Rank(EMA(Pct($close, 5), 5))", "expected_sign": 1, "horizon_days": 5},
    )
    assert ev_w0["ok"] is True
    sub_res = state.handle(
        "submit_candidate",
        wid,
        {
            "expression": "Rank(EMA(Pct($close, 5), 5))",
            "expected_sign": 1,
            "horizon_days": 5,
            "economic_family": "momentum_trend",
            "variation_op": "explore",
            "parent_ids": [],
            "hypothesis": "Smoothed 5-day sector momentum captures persistent drift.",
            "mechanism": "Slow sector rotation sustains return autocorrelation.",
            "falsification": "Sudden macro reversals erase medium-term drift.",
        },
    )
    cid = sub_res["candidate_id"]
    critic_id = state.handle("begin_subagent", "orch-1", {"role": "critic"})["child_id"]
    state.handle(
        "submit_critic_review",
        critic_id,
        {
            "candidate_id": cid,
            "verdict": "approve",
            "economic_plausibility": "strong",
            "parsimony_assessment": "parsimonious",
            "critique_summary": "Parsimonious sector trend signal with clean horizon.",
        },
    )
    state.handle("publish_generation_survivors", "orch-1", {"candidate_ids": [cid]})

    owner_dir = tmp_path / "owner_private"
    ev1 = IndependentEvaluator(
        full_snapshot_path=built.snapshots["full"].path,
        protocol=full_proto,
        epoch=epoch,
        outbox_dir=ipc / "outbox",
        feedback_dir=ipc / "feedback",
        owner_private_dir=owner_dir,
    )

    real_atomic_write = IndependentEvaluator._atomic_write_bytes

    def flaky_atomic_write(path: Path, data: bytes) -> None:
        if path.parent == ipc / "feedback":
            raise RuntimeError("simulated crash before feedback publish")
        real_atomic_write(path, data)

    monkeypatch.setattr(
        IndependentEvaluator, "_atomic_write_bytes", staticmethod(flaky_atomic_write)
    )
    with pytest.raises(RuntimeError, match="simulated crash before feedback publish"):
        ev1.poll_once()

    assert (owner_dir / "owner_evidence" / f"{cid}.json").is_file()
    assert not (ipc / "feedback" / f"{cid}.json").exists()

    # Restarted evaluator recovers the committed released payload without re-evaluating or failing.
    monkeypatch.setattr(
        IndependentEvaluator, "_atomic_write_bytes", staticmethod(real_atomic_write)
    )
    ev2 = IndependentEvaluator(
        full_snapshot_path=built.snapshots["full"].path,
        protocol=full_proto,
        epoch=epoch,
        outbox_dir=ipc / "outbox",
        feedback_dir=ipc / "feedback",
        owner_private_dir=owner_dir,
    )
    recovered = ev2.poll_once()
    assert len(recovered) == 1
    assert recovered[0]["candidate_id"] == cid
    assert (ipc / "feedback" / f"{cid}.json").is_file()
    assert (
        json.loads((ipc / "feedback" / f"{cid}.json").read_text(encoding="utf-8")) == recovered[0]
    )

    # Subsequent poll is idempotent and archive sync ingests the recovered feedback.
    assert ev2.poll_once() == []
    assert [row["candidate_id"] for row in archive.sync_released_feedback()] == [cid]


def test_research_runner_and_daemon_never_import_evaluator_or_full_zone() -> None:
    import ast
    import os
    import subprocess
    import sys

    repo = Path(__file__).resolve().parents[2]
    runner_path = repo / "harness/src/qfh_evo/runner.py"
    tree = ast.parse(runner_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "qfh_evo.evaluator":
            raise AssertionError("runner.py must not import qfh_evo.evaluator")
        if isinstance(node, ast.ImportFrom):
            imported = {alias.name for alias in node.names}
            assert not (imported & {"IndependentEvaluator", "load_full_protocol"})
        if isinstance(node, ast.Import):
            imported = {alias.name for alias in node.names}
            assert "qfh_evo.evaluator" not in imported
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "zones" and node.attr == "full":
                raise AssertionError("runner.py must never access zones.full")

    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [
                str(repo / "harness/src"),
                str(repo / "packages/qfr_core/src"),
                str(repo / "packages/qfr_eval/src"),
            ]
        ),
    }
    probe = (
        "import sys, qfh_evo.runner, qfh_evo.daemon, qfh_evo.bounded_workbench, qfh_evo.archive; "
        "assert 'qfh_evo.evaluator' not in sys.modules, 'evaluator must remain out-of-process'"
    )
    proc = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_evaluator_standalone_cli_once(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    import yaml

    built, epoch, full_proto, pub_card, _full_data, _full_source = _make_fixture_world(tmp_path)
    ipc = tmp_path / "ipc"
    bwb = BoundedWorkbench(
        built.snapshots["research"].path, pub_card, tmp_path / "research/w0.sqlite3"
    )
    archive = ShareInfoArchive(
        tmp_path / "research/archive.sqlite3", ipc / "outbox", ipc / "feedback"
    )
    state = ResearchDaemonState(
        workbench=bwb,
        archive=archive,
        protocol_id=pub_card["protocol"]["protocol_id"],
        dataset_label="test_etf",
    )
    state.register_root_session("orch-1")
    wid = state.handle("begin_subagent", "orch-1", {"role": "factor_worker"})["child_id"]
    assert (
        state.handle(
            "evaluate_w0_bounded",
            wid,
            {"expression": "Rank(EMA(Pct($close, 5), 5))", "expected_sign": 1, "horizon_days": 5},
        )["ok"]
        is True
    )
    cid = state.handle(
        "submit_candidate",
        wid,
        {
            "expression": "Rank(EMA(Pct($close, 5), 5))",
            "expected_sign": 1,
            "horizon_days": 5,
            "economic_family": "momentum_trend",
            "variation_op": "explore",
            "parent_ids": [],
            "hypothesis": "Smoothed 5-day sector momentum captures persistent drift.",
            "mechanism": "Slow sector rotation sustains return autocorrelation.",
            "falsification": "Sudden macro reversals erase medium-term drift.",
        },
    )["candidate_id"]
    critic_id = state.handle("begin_subagent", "orch-1", {"role": "critic"})["child_id"]
    state.handle(
        "submit_critic_review",
        critic_id,
        {
            "candidate_id": cid,
            "verdict": "approve",
            "economic_plausibility": "strong",
            "parsimony_assessment": "parsimonious",
            "critique_summary": "Parsimonious momentum signal.",
        },
    )
    state.handle("publish_generation_survivors", "orch-1", {"candidate_ids": [cid]})

    proto_file = tmp_path / "protocol.yaml"
    proto_file.write_text(yaml.safe_dump(full_proto), encoding="utf-8")
    epoch_dir = tmp_path / "configs" / "epochs"
    epoch_dir.mkdir(parents=True, exist_ok=True)
    (epoch_dir / f"{epoch.epoch_id}.yaml").write_text(
        yaml.safe_dump(epoch.model_dump(mode="json")), encoding="utf-8"
    )

    repo = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [
                str(repo / "harness/src"),
                str(repo / "packages/qfr_core/src"),
                str(repo / "packages/qfr_eval/src"),
            ]
        ),
    }
    owner_dir = tmp_path / "owner_private"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "qfh_evo.evaluator",
            "--once",
            "--full-snapshot",
            str(built.snapshots["full"].path),
            "--protocol-file",
            str(proto_file),
            "--configs-dir",
            str(tmp_path / "configs"),
            "--epoch-name",
            epoch.epoch_id,
            "--outbox-dir",
            str(ipc / "outbox"),
            "--feedback-dir",
            str(ipc / "feedback"),
            "--owner-private-dir",
            str(owner_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    out_doc = json.loads(proc.stdout)
    assert out_doc["evaluated_count"] == 1
    assert out_doc["reports"][0]["candidate_id"] == cid
    assert (ipc / "feedback" / f"{cid}.json").is_file()
    assert (owner_dir / "owner_evidence" / f"{cid}.json").is_file()
    assert [row["candidate_id"] for row in archive.sync_released_feedback()] == [cid]


def test_evo_ui_dry_run_entrypoint(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    import yaml

    built, _epoch, _full_proto, _pub_card, _data, _source = _make_fixture_world(
        tmp_path / "fixture"
    )
    ds_dir = tmp_path / "datasets" / "csi300_s1"
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / "snapshots").symlink_to(built.snapshots["research"].path.parents[1])

    repo = Path(__file__).resolve().parents[2]
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [
                str(repo / "harness/src"),
                str(repo / "packages/qfr_core/src"),
                str(repo / "packages/qfr_eval/src"),
            ]
        ),
    }
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "qfh_evo.ui",
            "--private",
            str(tmp_path),
            "--dataset",
            "csi300_s1",
            "--campaign-id",
            "ui-dry-run",
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    summary = json.loads(proc.stdout)
    assert summary["status"] == "dry_run_ready"
    assert Path(summary["web_credentials_patch"]).is_file()
    patch_path = Path(summary["patch_file"])
    assert patch_path.is_file()

    patch_doc = yaml.safe_load(patch_path.read_text(encoding="utf-8"))
    by_id = {entry["id"]: entry for entry in patch_doc if isinstance(entry, dict) and "id" in entry}
    assert by_id["hmr"]["disabled"] is True
    assert by_id["agent-team"]["config"]["defaultEnabled"] is True

    inserted = [
        entry["insert"] for entry in patch_doc if isinstance(entry, dict) and "insert" in entry
    ]
    services = [svc for group in inserted for svc in group if svc.get("id") == "qfh-evo-service"]
    assert len(services) == 1
    assert services[0]["config"]["daemonURL"].startswith("http://127.0.0.1:")
    assert services[0]["config"]["relayURL"].startswith("http://127.0.0.1:")

    isolation_probe = (
        "import sys, qfh_evo.ui; "
        f"rc = qfh_evo.ui.main(['--private', {str(tmp_path)!r}, '--dataset', 'csi300_s1', "
        "'--campaign-id', 'ui-dry-run-2', '--dry-run']); "
        "assert rc == 0; "
        "assert 'qfh_evo.evaluator' not in sys.modules"
    )
    probe = subprocess.run(
        [sys.executable, "-c", isolation_probe], env=env, capture_output=True, text=True
    )
    assert probe.returncode == 0, probe.stderr + probe.stdout
