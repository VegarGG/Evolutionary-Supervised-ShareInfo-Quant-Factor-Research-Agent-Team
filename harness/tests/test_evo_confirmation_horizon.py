"""Twenty-session confirmation through publication, official peer history, and CSCV."""

import hashlib
import json
from dataclasses import replace

import numpy as np
from qfr_core.config import WindowConfig
from qfr_core.data.snapshot import ZoneDirs
from qfr_eval.ingest.zones import build_zones
from test_evaluator_gates import make_w0_source, manifest, owner_evidence, setup_evaluator
from test_qfh_evo import _make_fixture_world


def test_fourth_twenty_session_candidate_can_confirm_after_72_search_trials(tmp_path, monkeypatch):
    _, epoch, protocol, _, panel, source = _make_fixture_world(tmp_path / "panel", w0_days=420)
    days = panel.calendar["date"].to_list()
    epoch = epoch.model_copy(
        update={
            "W0": WindowConfig(start=days[60], end=days[200]),
            "W1": WindowConfig(start=days[215], end=days[410]),
            "W2": WindowConfig(start=days[425], end=days[620]),
            "W3": WindowConfig(start=days[635], end=days[675]),
        }
    )
    built = build_zones(
        ZoneDirs.under(tmp_path / "zones"), panel, source, epoch, ["full", "research"]
    )
    ledger = tmp_path / "campaign/research/w0_trials.sqlite3"
    ev = setup_evaluator(
        tmp_path / "campaign",
        dict(full_snapshot_path=built.snapshots["full"].path, epoch=epoch, protocol=protocol),
        w0_trial_ledger=ledger,
        research_snapshot_id=built.snapshots["research"].snapshot_id,
    )
    trials = [
        manifest(ev, built.snapshots["research"], cid=f"cand_{i:04d}", expr=f"Rank(${field})")
        | {"horizon_days": 20}
        for i, field in enumerate(("close", "low", "high", "volume"), start=1)
    ]
    observed = [t["ast_hash"] for t in trials]
    observed += [hashlib.sha256(f"placebo-{i}".encode()).hexdigest() for i in range(64)]
    make_w0_source(ledger, [(key, 1, 20, ev.research_snapshot_id) for key in observed])
    rank = {t["canonical_expression"]: i for i, t in enumerate(trials)}
    evaluate_window = ev._evaluate_window

    def planted_window(window, expression, sign, horizon, library):
        assert window in (epoch.W1, epoch.W2)
        factor, backtest = evaluate_window(window, expression, sign, horizon, library)
        sessions = len(factor.series.dates)
        assert sessions == 196 and horizon == 20
        # Four planted candidates ordered consistently across CSCV folds. The
        # alternating cohort shocks keep per-fold and per-candidate variance finite.
        cohorts = np.arange(sessions) // horizon
        net = 0.03 + 0.001 * rank[expression] + np.where(cohorts % 2 == 0, 0.02, -0.02)
        net[:horizon] = np.nan
        net[-(horizon + 1) :] = np.nan
        metrics = factor.metrics.model_copy(
            update=dict(
                coverage=1.0,
                rankic_mean=0.1,
                rankic_t_nw=5.0,
                rankic_ir=1.0,
                top_turnover=0.1,
                bottom_turnover=0.1,
                ls_net_sharpe=2.0,
                top_net_excess_ir=1.0,
            )
        )
        return replace(factor, metrics=metrics, series=replace(factor.series, ls_net=net)), backtest

    monkeypatch.setattr(ev, "_evaluate_window", planted_window)
    ev.outbox_dir.mkdir(parents=True)
    for trial in trials:
        (ev.outbox_dir / f"{trial['candidate_id']}.json").write_text(json.dumps(trial))
        (report,) = ev.poll_once()
        assert report["tier"] == "w1_pass"
        assert "selection_statistics" not in report

    evidence = json.loads(owner_evidence(ev, trials[-1]["candidate_id"]))
    assert evidence["tier"] == "w2_pass"
    w1, w2 = evidence["windows"]["W1"], evidence["windows"]["W2"]
    assert len(w1["net_return_sample"]) == 8
    expected_dates = [
        days[start + i].isoformat() for start in (215, 425) for i in range(20, 180, 20)
    ]
    assert w2["cohort_dates"] == expected_dates
    stats = w2["selection_statistics"]
    assert (stats["w0_trials"], stats["official_trials"], stats["trials"]) == (68, 4, 72)
    assert stats["trial_history_complete"] and stats["complete_share"] == 1.0
    assert (stats["observations"], stats["cohort_size"], stats["pbo_blocks_used"]) == (16, 4, 8)
    assert stats["pbo_status"] == "estimated" and stats["pbo"] == 0.0
    assert stats["dsr"] >= protocol["gates"]["acceptance"]["dsr_min"]
