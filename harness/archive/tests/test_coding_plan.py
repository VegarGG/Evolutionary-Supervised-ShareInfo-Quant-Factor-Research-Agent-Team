import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from qfh.budget import BudgetPolicy, BudgetRefused, Ledger, ProviderAdmission, Usage
from qfh.coding_plan import (
    CodingLedger,
    CodingPolicy,
    ReservedConnectionTimeout,
    call_fingerprint,
    coding_detail,
    parse_coding_usage,
    read_coding_credential,
)
from qfh.research import PilotExtension, Research
from qfh.trial_metrics import model_metrics

CONFIGS = Path(__file__).resolve().parents[1] / "configs"
NOW = datetime.fromisoformat("2026-11-13T11:00:00+08:00")


def policy(**changes):
    return CodingPolicy.model_validate(
        {
            **yaml.safe_load((CONFIGS / "glm-coding-2026-11-13.yaml").read_text()),
            **changes,
        }
    )


def ledger(tmp_path, **changes):
    cash = Research(CONFIGS / "research-trial.yaml", tmp_path).ledger
    return CodingLedger(cash, policy(**changes))


def test_campaign_cancellation_applies_to_old_launchers_and_keeps_settlements(tmp_path):
    obj = ledger(tmp_path)
    cash = Ledger(obj.path, obj.policy)
    open_window = datetime.fromisoformat("2026-11-13T18:01:00+08:00")
    cash.reserve("already_dispatched", "old", open_window)
    control = ProviderAdmission(
        providers=["glm_coding"], authority="Owner canceled DeepSeek and authorized GLM only."
    )
    amendment = cash.set_provider_admission(control)
    cash.settle(
        "already_dispatched", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1)
    )
    with pytest.raises(BudgetRefused, match="provider disabled"):
        cash.reserve("canceled", "later", open_window)
    with pytest.raises(BudgetRefused, match="provider disabled"):
        Ledger(cash.path, cash.policy).reserve("restarted", "later", open_window)
    obj.reserve("allowed", "glm", NOW, output_tokens=100)
    assert len(cash.snapshot()["calls"]) == 2
    assert cash.set_provider_admission(control) == amendment
    with pytest.raises(ValueError, match="changed"):
        cash.set_provider_admission(
            ProviderAdmission(
                providers=["deepseek"],
                authority="A different operator switch with a stale revision.",
            )
        )
    with pytest.raises(Exception, match="append only"):
        with cash.transaction() as db:
            db.execute("DELETE FROM config WHERE id>1")


def test_owner_pause_blocks_both_providers_and_drains_an_existing_request(tmp_path):
    glm = ledger(tmp_path)
    cash = Ledger(glm.path, glm.policy)
    open_window = datetime.fromisoformat("2026-11-13T18:01:00+08:00")
    cash.reserve("inflight", "prior", open_window)
    cash.set_provider_admission(
        ProviderAdmission(providers=[], authority="Owner paused all paid provider traffic.")
    )
    with pytest.raises(BudgetRefused, match="provider disabled"):
        cash.reserve("deepseek-block", "new", open_window)
    with pytest.raises(BudgetRefused, match="provider disabled"):
        glm.reserve("glm-block", "new", NOW, output_tokens=100)
    cash.settle("inflight", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1))
    assert [c["state"] for c in cash.snapshot()["calls"]] == ["settled"]


def test_continuing_glm_route_has_no_old_clock_cutoff_but_keeps_quota(tmp_path):
    obj = ledger(tmp_path, admission_mode="until_stopped", ends_at=None, max_requests=1)
    later = datetime.fromisoformat("2026-11-14T09:00:00+08:00")
    obj.reserve("one", "one", later, output_tokens=100)
    obj.settle("one", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1))
    with pytest.raises(BudgetRefused, match="request allowance"):
        obj.reserve("two", "two", later, output_tokens=100)
    with pytest.raises(ValidationError, match="finite"):
        policy(ends_at=None)
    with pytest.raises(ValidationError, match="clock expiry"):
        policy(admission_mode="until_stopped")


def test_coding_quota_is_atomic_and_preserves_cash_ledger(tmp_path):
    obj = ledger(tmp_path)
    before = obj.snapshot()

    def attempt(i):
        try:
            obj.reserve(str(i), f"probe:{i}", NOW)
            return str(i)
        except BudgetRefused:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        accepted = [ident for ident in pool.map(attempt, range(8)) if ident is not None]
    assert len(accepted) == 1
    usage = Usage(input_uncached=100, input_cached=20, input_cache_write=0, output=10)
    obj.settle(accepted[0], usage, metadata={"cache_tokens_reported": True})
    obj.settle(accepted[0], usage, metadata={"cache_tokens_reported": True})
    after = obj.snapshot()
    cash_upper = 120 * 2 + 10 * 8
    assert after["cumulative_micro_cny"] == before["cumulative_micro_cny"] + cash_upper
    assert (
        after["remaining_unreserved_micro_cny"]
        == before["remaining_unreserved_micro_cny"] - cash_upper
    )
    detail = coding_detail(after["calls"][0])
    assert detail["quota_settled_upper_microcredits"] == 120 * 230 + 10 * 800
    assert after["calls"][0]["charged"] == cash_upper
    with pytest.raises(ValueError, match="conflicting"):
        obj.settle(accepted[0], usage.model_copy(update={"output": 11}))


def test_unknown_usage_retains_subscription_reservation_across_restart(tmp_path):
    obj = ledger(tmp_path)
    obj.reserve("first", "first", NOW)
    obj.unknown("first", "ReadTimeout")
    restarted = ledger(tmp_path)
    detail = coding_detail(restarted.snapshot()["calls"][0])
    assert detail["quota_reserved_microcredits"] == obj.coding.reservation
    assert detail["quota_settled_upper_microcredits"] is None
    assert detail["route_id"] == obj.coding.id
    with pytest.raises(BudgetRefused, match="unknown"):
        restarted.reserve("next", "next", NOW)


def reserved_connection_fixture(tmp_path, cash=None):
    obj = CodingLedger(cash, policy(max_requests=10)) if cash else ledger(tmp_path, max_requests=10)
    obj.grant_step("old", "old-group", 2, 2, "Original bounded synthetic experiment.")
    obj.reserve("lost", "old", NOW, output_tokens=128)
    obj.unknown("lost", "ConnectTimeout")
    call = obj.snapshot()["calls"][0]
    wire = obj.path.parent / "wire/lost"
    wire.mkdir(parents=True)
    raw = json.dumps({"model": obj.coding.model}).encode()
    (wire / "request.json").write_bytes(raw)
    carry = ReservedConnectionTimeout(
        request_id="lost",
        call_sha256=call_fingerprint(call),
        request_sha256=hashlib.sha256(raw).hexdigest(),
        groups=["fresh-group", "next-group"],
        authority="Owner explicitly requested this fresh retry; retain both old reservations.",
    )
    route = policy(id="owner-max-retry", max_requests=10, reserved_connection_timeouts=[carry])
    new = CodingLedger(obj, route)
    new.grant_step("fresh", "fresh-group", 2, 2, carry.authority)
    return obj, new, wire, call


def test_owner_retry_carries_exact_unknown_without_settlement_or_old_replay(tmp_path):
    old, new, wire, call = reserved_connection_fixture(tmp_path)
    before = old.snapshot()
    with pytest.raises(BudgetRefused, match="unknown"):
        new.reserve("old-replay", "old", NOW, output_tokens=128)
    with pytest.raises(BudgetRefused, match="restricted"):
        new.reserve("ungranted", "arbitrary", NOW, output_tokens=128)
    new.reserve("fresh-call", "fresh", NOW, output_tokens=128)
    fresh = next(c for c in new.snapshot()["calls"] if c["id"] == "fresh-call")
    new.settle(
        "fresh-call", Usage(input_uncached=100, input_cached=0, input_cache_write=0, output=10)
    )
    after = old.snapshot()
    assert next(c for c in after["calls"] if c["id"] == "lost") == call
    assert after["unresolved_micro_cny"] == before["unresolved_micro_cny"]
    assert after["remaining_unreserved_micro_cny"] == before["remaining_unreserved_micro_cny"] - 280
    assert coding_detail(fresh)["carried_unknown_ids"] == ["lost"]
    assert CodingLedger(old, new.coding).verify_reserved_timeout(call).request_id == "lost"
    new.reserve("second-call", "fresh", NOW, output_tokens=128)
    new.unknown("second-call", "ConnectTimeout")
    new.grant_step("other", "next-group", 2, 2, "Same bounded fresh experiment authority.")
    with pytest.raises(BudgetRefused, match="unknown"):
        new.reserve("third-call", "other", NOW, output_tokens=128)
    assert old.policy.total_micro_cny == 200000000


def test_carried_unknown_still_counts_fully_against_original_cash_ceiling(tmp_path):
    original = ledger(tmp_path / "base")
    cash = Ledger(
        tmp_path / "near-limit/spend.sqlite3",
        original.policy.model_copy(update={"carry_micro_cny": 196000000}),
    )
    old, new, _, _ = reserved_connection_fixture(tmp_path, cash=cash)
    before = old.snapshot()
    with pytest.raises(BudgetRefused, match="original cumulative budget"):
        new.reserve("fresh-call", "fresh", NOW, output_tokens=128)
    assert old.snapshot() == before


def test_model_switch_preserves_matching_historical_timeout(tmp_path):
    old, new, _, call = reserved_connection_fixture(tmp_path)
    switched = CodingLedger(
        old,
        CodingPolicy.model_validate(
            {
                **new.coding.model_dump(),
                "model": "glm-5.4",
                "cash_package_micro_cny": 40_000_000,
                "cash_input_micro_cny_per_token": 8,
                "cash_output_micro_cny_per_token": 28,
            }
        ),
    )
    before = old.snapshot()["unresolved_micro_cny"]
    switched.reserve("new-model", "fresh", NOW, output_tokens=128)
    switched.settle(
        "new-model", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1)
    )
    snapshot = old.snapshot()
    assert next(c for c in snapshot["calls"] if c["id"] == "lost") == call
    assert snapshot["unresolved_micro_cny"] == before


@pytest.mark.parametrize(
    "damage", ["request", "http", "stream", "fingerprint", "read_timeout", "wrong_model"]
)
def test_reserved_connection_carry_rejects_changed_or_post_http_evidence(tmp_path, damage):
    old, new, wire, call = reserved_connection_fixture(tmp_path)
    if damage == "request":
        (wire / "request.json").write_text('{"model":"different"}')
    elif damage in ("http", "stream"):
        (wire / ("http.json" if damage == "http" else "response.sse")).write_text("{}")
    elif damage == "fingerprint":
        call = {**call, "reserved": call["reserved"] - 1}
    else:
        detail = coding_detail(call)
        if damage == "wrong_model":
            detail["model"] = "glm-5.4"
        else:
            detail["error_type"] = "ReadTimeout"
        call = {**call, "detail": json.dumps(detail)}
        item = new.coding.reserved_connection_timeouts[0].model_copy(
            update={"call_sha256": call_fingerprint(call)}
        )
        new = CodingLedger(
            old, new.coding.model_copy(update={"reserved_connection_timeouts": [item]})
        )
    with pytest.raises(BudgetRefused):
        new.verify_reserved_timeout(call)


def test_operator_package_amendment_counts_old_calls_and_preserves_saved_policy(tmp_path):
    obj = ledger(tmp_path)
    usage = Usage(input_uncached=1048576, input_cached=0, input_cache_write=0, output=8192)
    for i in range(4):
        obj.reserve(str(i), str(i), NOW, output_tokens=8192)
        obj.settle(str(i), usage)
    before = obj.snapshot()
    with pytest.raises(BudgetRefused, match="work-package"):
        obj.reserve("blocked", "blocked", NOW, output_tokens=8192)
    amended = CodingLedger(
        obj, policy(id="bounded-package-amendment", cash_package_micro_cny=20000000)
    )
    amended.reserve("next", "next", NOW, output_tokens=8192)
    after = amended.snapshot()
    assert [c for c in after["calls"] if c["id"] != "next"] == before["calls"]
    assert obj.policy.package_micro_cny == 10000000
    assert (
        coding_detail(next(c for c in after["calls"] if c["id"] == "next"))[
            "cash_package_micro_cny"
        ]
        == 20000000
    )
    assert Ledger(obj.path, obj.policy).policy == obj.policy


def test_package_amendment_cannot_expand_original_cash_ceiling(tmp_path):
    obj = ledger(tmp_path)
    with pytest.raises(ValueError, match="original cumulative ceiling"):
        CodingLedger(obj, policy(cash_package_micro_cny=200000001))
    cash_policy = BudgetPolicy.model_validate(
        {**obj.policy.model_dump(), "carry_micro_cny": 198000000}
    )
    cash = Ledger(tmp_path / "near-original-limit.sqlite3", cash_policy)
    amended = CodingLedger(cash, policy(cash_package_micro_cny=20000000))
    with pytest.raises(BudgetRefused, match="original cumulative budget"):
        amended.reserve("blocked", "blocked", NOW, output_tokens=8192)
    assert not amended.snapshot()["calls"]


def test_request_extension_and_effort_change_keep_all_historical_calls(tmp_path):
    original = ledger(tmp_path, max_requests=1)
    usage = Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1)
    original.reserve("old", "old", NOW, output_tokens=128)
    original.settle("old", usage)
    before = original.snapshot()
    configured = CodingPolicy.model_validate(
        yaml.safe_load((CONFIGS / "glm-coding-review-low-2026-11-13.yaml").read_text())
    )
    assert configured.max_requests == 120 and configured.reasoning_effort == "low"
    # Exercise the same amendment at a small boundary without 120 synthetic writes.
    smaller = configured.model_copy(update={"max_requests": 2, "starts_at": NOW})
    amended = CodingLedger(original, smaller)
    amended.reserve("new", "new", NOW, output_tokens=128)
    amended.settle("new", usage)
    assert amended.snapshot()["calls"][0] == before["calls"][0]
    assert amended.policy.total_micro_cny == original.policy.total_micro_cny == 200000000
    with pytest.raises(BudgetRefused, match="request allowance"):
        amended.reserve("extra", "extra", NOW, output_tokens=128)


def test_reviewed_auth_rejection_keeps_both_reservations_and_request_count(tmp_path):
    obj = ledger(tmp_path, max_requests=2)
    obj.reserve("first", "probe:1", NOW)
    obj.unknown("first", "ValueError")
    wire = tmp_path / "wire/first"
    wire.mkdir(parents=True)
    request = b'{"model":"glm-5.3-flash"}'
    (wire / "request.json").write_bytes(request)
    (wire / "response.sse").write_text('{"error":{"type":"401","message":"Rejected"}}')
    http = {
        "status": 500,
        "endpoint": obj.coding.endpoint,
        "step": "probe:1",
        "request_sha256": hashlib.sha256(request).hexdigest(),
    }
    (wire / "http.json").write_text(json.dumps(http))
    authority = "Owner replaced the key; operator reviewed a complete authentication rejection."
    with pytest.raises(ValueError, match="complete recorded"):
        obj.review_auth_rejection(wire, authority=authority)
    before = obj.snapshot()
    http["status"] = 401
    (wire / "http.json").write_text(json.dumps(http))
    obj.review_auth_rejection(wire, authority=authority)
    after = obj.snapshot()
    assert after["unresolved_micro_cny"] == before["unresolved_micro_cny"]
    assert after["remaining_unreserved_micro_cny"] == before["remaining_unreserved_micro_cny"]
    call = after["calls"][0]
    assert call["state"] == "rejected_reserved" and call["charged"] is None
    assert coding_detail(call)["quota_settled_upper_microcredits"] is None
    assert coding_detail(call)["quota_reserved_microcredits"] == obj.coding.reservation
    research = Research(CONFIGS / "research-trial.yaml", tmp_path)
    research.extend_allowance(
        PilotExtension(
            amendment_id="reviewed-rejection-repair",
            expected_limit=3,
            new_limit=4,
            authority="Owner authorized a bounded repair and a pilot allowance extension.",
            reason="Permit a new trial while retaining both reviewed rejection reservations.",
        )
    )
    assert research.ledger.snapshot() == after
    assert research.allowance()["effective_limit"] == 4
    with pytest.raises(ValueError, match="matching unknown"):
        obj.review_auth_rejection(wire, authority=authority)
    restarted = ledger(tmp_path, max_requests=2)
    restarted.reserve("repair", "repair:1", NOW, output_tokens=128)
    assert restarted.snapshot()["unresolved_micro_cny"] == (
        obj.policy.reservation + obj.coding.maximum_input_tokens * 2 + 128 * 8
    )
    restarted.settle(
        "repair", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1)
    )
    with pytest.raises(BudgetRefused, match="request allowance"):
        restarted.reserve("extra", "extra", NOW)


def test_coding_caps_expiry_and_no_fallback(tmp_path):
    obj = ledger(tmp_path, max_requests=1)
    obj.reserve("first", "first", NOW)
    obj.settle("first", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1))
    with pytest.raises(BudgetRefused, match="request allowance"):
        obj.reserve("next", "next", NOW)
    with pytest.raises(BudgetRefused, match="window"):
        obj.reserve("late", "late", datetime.fromisoformat("2026-11-13T18:00:00+08:00"))
    with pytest.raises(BudgetRefused, match="already used"):
        obj.reserve("first", "different", NOW)
    for changes in (
        {"endpoint": "https://open.bigmodel.cn/api/paas/v4/chat/completions"},
        {"model": "glm-5.3"},
        {"platform": "untrusted-host"},
    ):
        with pytest.raises(ValidationError):
            policy(**changes)


def test_quota_reservation_accounts_for_previously_settled_usage(tmp_path):
    obj = ledger(tmp_path, max_microcredits=policy().reservation)
    obj.reserve("first", "first", NOW)
    obj.settle("first", Usage(input_uncached=1, input_cached=0, input_cache_write=0, output=1))
    with pytest.raises(BudgetRefused, match="quota allowance"):
        obj.reserve("second", "second", NOW)


def test_explicit_glm53_route_uses_own_prices_and_keeps_flash_history(tmp_path):
    flash = ledger(tmp_path)
    flash.reserve("flash", "flash", NOW, output_tokens=100)
    flash.settle("flash", Usage(input_uncached=10, input_cached=20, input_cache_write=0, output=5))
    before = flash.snapshot()["calls"][0]
    raw = yaml.safe_load((CONFIGS / "glm53-coding-unseen-2026-11-16.yaml").read_text())
    new = CodingLedger(Ledger(flash.path, flash.policy), CodingPolicy.model_validate(raw))
    new.reserve(
        "full", "full", datetime.fromisoformat("2026-11-16T16:00:00+08:00"), output_tokens=100
    )
    full = next(c for c in new.snapshot()["calls"] if c["id"] == "full")
    assert full["reserved"] == 1048576 * 8 + 100 * 28
    new.settle("full", Usage(input_uncached=10, input_cached=20, input_cache_write=0, output=5))
    calls = {c["id"]: c for c in new.snapshot()["calls"]}
    assert calls["flash"] == before and calls["full"]["charged"] == 380
    assert coding_detail(calls["full"])["quota_settled_upper_microcredits"] == 30 * 690 + 5 * 2400
    assert new.policy.total_micro_cny == flash.policy.total_micro_cny == 200_000_000


def test_glm_missing_cache_counters_are_reported_unknown_not_zero(tmp_path):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 20}}},
        {"type": "message_delta", "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    usage, metadata = parse_coding_usage(events)
    assert metadata["cache_tokens_reported"] is False
    obj = ledger(tmp_path)
    obj.reserve("one", "one", NOW)
    obj.settle("one", usage, metadata=metadata)
    measured = model_metrics(obj.snapshot()["calls"], policy().model_dump(mode="json"))
    assert measured["total_tokens"] == 25
    assert measured["input_cache_hit_ratio"] is None
    assert measured["published_price_estimate_cny"] is None
    assert measured["subscription_credits_settled_upper_bound"] == 0.0086
    for malformed in (events[:-1], [events[0], events[-1]]):
        with pytest.raises(ValueError, match="incomplete"):
            parse_coding_usage(malformed)


def test_new_route_freezes_per_trial_without_rewriting_old_trials(tmp_path, monkeypatch):
    monkeypatch.setattr("qfh.research.admission_open", lambda _: True)
    monkeypatch.setattr(CodingPolicy, "admission_open", lambda *_: True)
    research = Research(CONFIGS / "research-trial.yaml", tmp_path)
    research.admit("old", expected_route_id="deepseek")
    old_scope = research.scope("old")
    old_policy = research.policy.model_dump_json()
    route = policy()
    research.activate_model_route(route)
    research.activate_model_route(route)
    assert research.policy.model_dump_json() == old_policy
    assert research.scope("old") == old_scope
    with pytest.raises(BudgetRefused, match="route differs"):
        research.admit("old", expected_route_id=route.id)
    research.admit("new", expected_route_id=route.id)
    assert research.trial_model_route("new")["model"] == "glm-5.3-flash"
    worker = research.begin_worker("new", "researcher", "Inspect the scoped data independently")
    assert worker["route"]["provider"] == "glm_coding"
    assert worker["route"]["model"] == "glm-5.3-flash"
    research.admit(worker["child_id"], expected_route_id=route.id)
    with pytest.raises(ValueError, match="immutable"):
        research.activate_model_route(policy(max_requests=25))
    with research.db() as db:
        rows = list(db.execute("SELECT body FROM events WHERE kind='model_route_activated'"))
    assert len(rows) == 1
    assert json.loads(rows[0][0])["route"]["subscription_tier"] == "Pro"


def test_route_activation_refuses_unresolved_cash_usage(tmp_path, monkeypatch):
    monkeypatch.setattr("qfh.budget.admission_open", lambda _: True)
    research = Research(CONFIGS / "research-trial.yaml", tmp_path)
    research.ledger.reserve("pending", "pending", NOW)
    with pytest.raises(ValueError, match="pending/unknown"):
        research.activate_model_route(policy())


def test_glm_subscription_does_not_bypass_original_cash_ceiling(tmp_path):
    original = ledger(tmp_path)
    tight = original.policy.model_copy(
        update={
            "total_micro_cny": original.policy.carry_micro_cny + original.policy.reservation - 1,
        }
    )
    obj = CodingLedger(Ledger(tmp_path / "tight.sqlite3", tight), policy())
    with pytest.raises(BudgetRefused, match="original cumulative"):
        obj.reserve("one", "one", NOW)
    assert obj.snapshot()["calls"] == []


def test_native_credential_reference_is_owner_only_and_errors_hide_values(tmp_path):
    home = tmp_path / "research-ui-home"
    home.mkdir()
    path = home / ".credentials.yaml"
    key = "dummy-secret-only-for-this-test"
    value = {
        "api_key": key,
        "platform": "bigmodel-cn",
        "plan": "coding",
        "model": "glm-5.3-flash",
        "tier": "Pro",
    }
    path.write_text(
        yaml.safe_dump({"version": 1, "refs": {"QFH_GLM_CODING_CREDENTIAL": json.dumps(value)}})
    )
    path.chmod(0o600)
    assert read_coding_credential(tmp_path) == key
    path.chmod(0o644)
    with pytest.raises(ValueError) as exc:
        read_coding_credential(tmp_path)
    assert key not in str(exc.value)
    path.chmod(0o600)
    path.write_text("invalid: [" + key)
    with pytest.raises(ValueError) as exc:
        read_coding_credential(tmp_path)
    assert key not in str(exc.value)
