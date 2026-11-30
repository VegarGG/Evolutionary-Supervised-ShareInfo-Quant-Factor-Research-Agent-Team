"""Offline 2-gen native DSH SDK smoke test (real DSH + evo.js + daemon + evaluator, 0 API cost).

Exercises the exact production DSH 0.2.2rc2 binary, Cordis YAML patch, heterogeneous routing
(glm-5.4 Orchestrator/Critic + glm-5.3-flash Factor Workers), Agent Teams board, Bounded W0
Workbench, ShareInfo Archive, and independent evaluator using synthetic data and mocked SSE.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import httpx
import numpy as np
import polars as pl
from qfr_core.data.panel import build_panel, equal_weight_benchmark, sanity_checks
from qfr_core.data.snapshot import SnapshotData, SnapshotSource, ZoneDirs
from qfr_eval.ingest.config import load_epoch
from qfr_eval.ingest.zones import build_zones

from qfh.budget import BudgetPolicy
from qfh_evo.guard import load_evo_roles_config, make_synthetic_ledger
from qfh_evo.runner import run_evolution_campaign
from qfh_evo.supervisor import (
    SupervisedEvaluator,
    restore_committed_manifests,
    run_supervised,
    settle_archive,
)


class ScriptedHeteroLLM:
    """Simulates GLM-5.4 (Orchestrator + Critic) and Flash Workers across GLM & DeepSeek."""

    def __init__(self, roles: dict) -> None:
        self.roles = roles
        self.expected_worker_model = roles["factor_worker"]["model"]
        self.roles_seen: set[str] = set()
        self.models_seen: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model = body["model"]
        self.models_seen.add(model)
        is_anthropic = "/anthropic" in str(request.url) or "anthropic-version" in request.headers
        messages = body["messages"]

        if is_anthropic:
            tools = {t["name"] for t in (body.get("tools") or [])}
        else:
            tools = {t["function"]["name"] for t in (body.get("tools") or [])}

        # Extract full prompt text across OpenAI messages & Anthropic top-level system + blocks
        chunks: list[str] = []
        sys_block = body.get("system")
        if isinstance(sys_block, str):
            chunks.append(sys_block)
        elif isinstance(sys_block, list):
            for part in sys_block:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chunks.append(part["text"])

        tool_result_texts: list[str] = []
        for m in messages:
            c = m.get("content")
            if m.get("role") == "tool":
                tool_result_texts.append(self._extract_text(c))
            if isinstance(c, str):
                chunks.append(c)
            elif isinstance(c, list):
                for part in c:
                    if not isinstance(part, dict):
                        continue
                    if isinstance(part.get("text"), str):
                        chunks.append(part["text"])
                    if part.get("type") == "tool_result":
                        tr_txt = self._extract_text(part.get("content", ""))
                        tool_result_texts.append(tr_txt)
                        chunks.append(tr_txt)

        full_text = "\n".join(chunks)
        n_tool_turns = len(tool_result_texts)

        if "ROLE: CRITIC." in full_text:
            role = "critic"
        elif "ROLE: FACTOR_WORKER." in full_text:
            role = "factor_worker"
        else:
            role = "orchestrator"
        assert body.get("temperature") == self.roles[role]["temperature"], (
            f"{role} request had temperature {body.get('temperature')!r}"
        )
        self.roles_seen.add(role)

        if role == "critic":
            assert model == "glm-5.4", f"Expected critic on glm-5.4, got {model}"
            if n_tool_turns == 0:
                return self._respond(is_anthropic, model, tool_call=("archive_status", {}))
            if n_tool_turns == 1:
                st = json.loads(tool_result_texts[-1])
                pending = st["frontier"]["pending_critic_candidates"]
                if pending:
                    cid = pending[0]["candidate_id"]
                    return self._respond(
                        is_anthropic,
                        model,
                        tool_call=(
                            "submit_critic_review",
                            {
                                "candidate_id": cid,
                                "verdict": "approve",
                                "economic_plausibility": "strong",
                                "parsimony_assessment": "parsimonious",
                                "critique_summary": "Low-complexity factor with sound mechanism.",
                            },
                        ),
                    )
            return self._respond(is_anthropic, model, text="Critic review completed.")

        if role == "factor_worker":
            assert model == self.expected_worker_model, (
                f"Expected factor_worker on {self.expected_worker_model}, got {model}"
            )
            is_gen2_worker = '"generation": 2' in full_text
            expr = (
                "Rank($volume) + Rank(($high - $low) / $close)"
                if is_gen2_worker
                else "Rank($volume)"
            )
            if n_tool_turns == 0:
                return self._respond(
                    is_anthropic,
                    model,
                    tool_call=(
                        "validate_dsl",
                        {"expression": expr, "expected_sign": 1, "horizon_days": 5},
                    ),
                )
            if n_tool_turns == 1:
                args = {"expression": expr, "expected_sign": 1, "horizon_days": 5}
                if is_gen2_worker:
                    args["parent_id"] = "cand_0001"
                return self._respond(is_anthropic, model, tool_call=("evaluate_w0_bounded", args))
            if n_tool_turns == 2:
                sub_args = {
                    "expression": expr,
                    "expected_sign": 1,
                    "horizon_days": 5,
                    "economic_family": "mean_reversion",
                    "variation_op": "llm_mutation" if is_gen2_worker else "explore",
                    "parent_ids": ["cand_0001"] if is_gen2_worker else [],
                    "hypothesis": "The smoke fixture plants persistent cross-sectional drift.",
                    "mechanism": "Synthetic volume and range encode independent drift components.",
                    "falsification": "Independent returns remove the synthetic signal.",
                }
                if is_gen2_worker:
                    sub_args["change_summary"] = (
                        "Include the independently planted range component."
                    )
                return self._respond(is_anthropic, model, tool_call=("submit_candidate", sub_args))
            return self._respond(is_anthropic, model, text="Submitted verified candidate.")

        # Root Orchestrator (must be glm-5.4 and have spawn_evo_worker!)
        assert "spawn_evo_worker" in tools, f"Missing evo tools on wire: {sorted(tools)}"
        assert model == "glm-5.4", f"Expected orchestrator on glm-5.4, got {model}"
        is_gen2 = "Generation 2 of 2" in full_text
        if n_tool_turns == 0:
            call = ("archive_status", {})
        elif is_gen2 and n_tool_turns == 1:
            call = ("start_generation", {"plan_note": "Gen 2: smooth Gen 1 momentum turnover"})
        elif (not is_gen2 and n_tool_turns == 1) or (is_gen2 and n_tool_turns == 2):
            call = (
                "spawn_evo_worker",
                {
                    "role": "factor_worker",
                    "task_title": "Explore/Mutate Momentum",
                    "instructions": "Build or mutate momentum factor.",
                },
            )
        elif (not is_gen2 and n_tool_turns == 2) or (is_gen2 and n_tool_turns == 3):
            call = ("archive_status", {})
        elif (not is_gen2 and n_tool_turns == 3) or (is_gen2 and n_tool_turns == 4):
            call = (
                "spawn_evo_worker",
                {
                    "role": "critic",
                    "task_title": "Review Pending Candidates",
                    "instructions": "Audit pending candidates.",
                },
            )
        elif (not is_gen2 and n_tool_turns == 4) or (is_gen2 and n_tool_turns == 5):
            call = ("archive_status", {})
        elif (not is_gen2 and n_tool_turns == 5) or (is_gen2 and n_tool_turns == 6):
            last_status = json.loads(tool_result_texts[-1])
            cids = last_status["frontier"]["approved_unpublished_ids"]
            call = (
                "publish_generation_survivors",
                {"candidate_ids": cids, "complete_generation": True},
            )
        else:
            return self._respond(is_anthropic, model, text="Generation completed cleanly.")
        return self._respond(is_anthropic, model, tool_call=call)

    @staticmethod
    def _extract_text(c: object) -> str:
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "".join(
                p.get("text", "")
                for p in c
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
        return str(c)

    @classmethod
    def _respond(
        cls,
        is_anthropic: bool,
        model: str,
        *,
        text: str | None = None,
        tool_call: tuple[str, dict] | None = None,
    ) -> httpx.Response:
        if is_anthropic:
            return cls._anthropic_sse(model, text=text, tool_call=tool_call)
        return cls._sse(model, text=text, tool_call=tool_call)

    @staticmethod
    def _anthropic_sse(
        model: str,
        *,
        text: str | None = None,
        tool_call: tuple[str, dict] | None = None,
    ) -> httpx.Response:
        usage = {
            "input_tokens": 256,
            "cache_read_input_tokens": 256,
            "cache_creation_input_tokens": 0,
            "output_tokens": 0,
        }
        events: list[dict] = [
            {
                "type": "message_start",
                "message": {
                    "id": "smoke-ant-1",
                    "type": "message",
                    "role": "assistant",
                    "model": model,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            }
        ]
        if tool_call is not None:
            tname, targs = tool_call
            events.extend(
                [
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {
                            "type": "tool_use",
                            "id": f"toolu_{tname}",
                            "name": tname,
                            "input": {},
                        },
                    },
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(targs),
                        },
                    },
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                        "usage": {"output_tokens": 64},
                    },
                ]
            )
        else:
            events.extend(
                [
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    },
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": text or "ok"},
                    },
                    {"type": "content_block_stop", "index": 0},
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 64},
                    },
                ]
            )
        events.append({"type": "message_stop"})
        lines: list[str] = []
        for ev in events:
            lines.append("event: " + ev["type"])
            lines.append("data: " + json.dumps(ev))
            lines.append("")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=("\n".join(lines)).encode("utf-8"),
        )

    @staticmethod
    def _sse(
        model: str,
        *,
        text: str | None = None,
        tool_call: tuple[str, dict] | None = None,
    ) -> httpx.Response:
        if tool_call is not None:
            tname, targs = tool_call
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call_{tname}",
                        "type": "function",
                        "function": {"name": tname, "arguments": json.dumps(targs)},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            delta = {"role": "assistant", "content": text or "ok"}
            finish = "stop"

        lines = [
            "data: "
            + json.dumps(
                {
                    "id": "smoke-1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
            ),
            "",
            "data: "
            + json.dumps(
                {
                    "id": "smoke-1",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                }
            ),
            "",
            "data: "
            + json.dumps(
                {
                    "id": "smoke-1",
                    "model": model,
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 512,
                        "completion_tokens": 64,
                        "total_tokens": 576,
                        "prompt_tokens_details": {"cached_tokens": 256},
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
            content=("\n".join(lines)).encode("utf-8"),
        )


def _official_ledger_counts(owner_private_dir: Path) -> dict[str, int]:
    """Read-only counts from the campaign's official ledger for the final assertions."""
    uri = (owner_private_dir / "official_trial_ledger.sqlite3").as_uri() + "?mode=ro"
    terminal = ("w2_pass", "w1_pass", "rejected")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        tiers = [row[0] for row in db.execute("SELECT tier FROM trial_ledger")]
        counts = {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("invalid_manifests", "evaluation_failures", "ledger_bindings")
        }
    return {
        "official_trials": len(tiers),
        "official_terminal": sum(tier in terminal for tier in tiers),
        **counts,
    }


def _build_smoke_dataset(private_dir: Path, repo: Path) -> None:
    """Create a disposable stock panel with two distinct persistent planted components."""
    epoch = load_epoch(repo / "configs", "stage_a_2022_2026")
    dates = pl.date_range(
        epoch.W0.start.replace(year=epoch.W0.start.year - 1),
        epoch.W2.end,
        interval="1d",
        eager=True,
    )
    dates = dates.filter(dates.dt.weekday() <= 5)
    symbols = [f"SH600{i:03d}" for i in range(30)]
    rng = np.random.default_rng(116)
    state = np.zeros((2, len(symbols)))
    close = np.full(len(symbols), 10.0)
    days = []
    for day in dates:
        close *= np.exp(0.002 * state.sum(axis=0) + rng.normal(0, 0.005, len(symbols)))
        state = 0.965 * state + rng.normal(0, 0.26, state.shape)
        volume = np.exp(9 + state[0])
        spread = 0.004 * np.exp(state[1])
        days.append(
            pl.DataFrame(
                {
                    "instrument": symbols,
                    "date": day,
                    "open": close.copy(),
                    "close": close.copy(),
                    "high": close * (1 + spread),
                    "low": close / (1 + spread),
                    "volume": volume,
                    "amount": volume * close,
                    "factor": 1.0,
                }
            )
        )
    membership = pl.DataFrame(
        {
            "universe": "csi300",
            "instrument": symbols,
            "start": dates[0],
            "end": dates[-1],
        }
    )
    panel = build_panel(pl.concat(days), dates, membership)
    data = SnapshotData(panel, membership, equal_weight_benchmark(panel, "csi300"))
    source = SnapshotSource(
        "synthetic", None, None, {"fixture": "native_smoke"}, {}, sanity_checks(panel)
    )
    build_zones(
        ZoneDirs.under(private_dir / "datasets/csi300_s1/snapshots"),
        data,
        source,
        epoch,
        ["full", "research"],
    )


def main() -> None:
    repo = Path(__file__).resolve().parents[2]
    profiles = load_evo_roles_config(repo / "configs/evo/roles.yaml")["profiles"]
    tmp_dir = Path(tempfile.mkdtemp(prefix="qfh-evo-smoke-"))
    try:
        _build_smoke_dataset(tmp_dir, repo)
        policy = BudgetPolicy(
            total_micro_cny=200_000_000,
            carry_micro_cny=0,
            carry_requests=0,
            carry_source_sha256="0" * 64,
            package_micro_cny=50_000_000,
            input_micro_cny_per_token=2,
            output_micro_cny_per_token=8,
            provider_context_tokens=131072,
            provider_max_output_tokens=16384,
            concurrency=4,
            max_requests_per_step=20,
        )
        # An explicit synthetic ledger in the temp folder. The campaign ledger is never opened.
        synthetic_ledger = make_synthetic_ledger(tmp_dir / "synthetic-spend.sqlite3", policy)
        results = {}
        for profile_name, worker_model, camp_id in (
            ("glm_hetero", "glm-5.3-flash", "offline-smoke-glm"),
            ("deepseek_glm_hybrid", "deepseek-flash", "offline-smoke-hybrid"),
        ):
            scripted = ScriptedHeteroLLM(profiles[profile_name]["roles"])
            camp_root = tmp_dir / "evo-campaigns" / camp_id
            evaluator = SupervisedEvaluator(
                private_dir=tmp_dir,
                dataset_key="csi300_s1",
                campaign_id=camp_id,
                poll_interval_seconds=0.1,
            )
            # The same supervised lifecycle as the paired launcher: ready before research,
            # liveness probe during it, stop and final drain after it.
            run = run_supervised(
                evaluator,
                lambda alive, s=scripted, p=profile_name, c=camp_id: run_evolution_campaign(
                    private_dir=tmp_dir,
                    dataset_key="csi300_s1",
                    campaign_id=c,
                    generations=2,
                    profile_name=p,
                    sublimit_cny=5.0,
                    feedback_wait_seconds=10.0,
                    http_client_factory=lambda: httpx.Client(
                        transport=httpx.MockTransport(s.handler)
                    ),
                    ledger_override=synthetic_ledger,
                    evaluator_alive=alive,
                ),
                before_drain=lambda c=camp_root: restore_committed_manifests(c),
            )
            if run.error is not None:
                log_tail = ""
                if evaluator.log_path.is_file():
                    log_tail = evaluator.log_path.read_text(encoding="utf-8")[-4000:]
                raise AssertionError(
                    f"Smoke campaign failed ({profile_name}): {run.error!r}\n{log_tail}"
                ) from run.error
            summary = run.result
            settled = settle_archive(camp_root)
            assert summary is not None and settled is not None
            archive, frontier = settled
            tiers = frontier["tier_counts"]
            published = archive.publication_counts(1)["published_total"]
            official = _official_ledger_counts(evaluator.owner_private_dir)
            expected_models = {"glm-5.4", worker_model}
            checks = {
                "models": scripted.models_seen == expected_models,
                "roles": scripted.roles_seen == {"orchestrator", "factor_worker", "critic"},
                "campaign_completed": summary["status"] == "completed",
                "two_generations_completed": [g["status"] for g in summary["generations"]]
                == ["completed", "completed"],
                "two_candidates": frontier["total_candidates"] == 2,
                "all_published": published == 2 and tiers["not_published"] == 0,
                # Every published candidate has a terminal official verdict: none is still
                # pending and none was refused at the manifest boundary.
                "no_pending": tiers["pending"] == 0,
                "no_invalid_manifest": tiers["invalid_manifest"] == 0,
                "terminal_tier_per_publication": sum(
                    tiers[tier] for tier in ("w2_pass", "w1_pass", "rejected")
                )
                == published,
                "official_trial_per_publication": official["official_trials"] == published
                and official["official_terminal"] == published,
                "no_quarantine_or_failure": official["invalid_manifests"] == 0
                and official["evaluation_failures"] == 0,
                "ledger_bound_once": official["ledger_bindings"] == 1,
                "evaluator_ready": run.evaluator["ready"] is True,
                "evaluator_survived": run.evaluator["exited_before_stop"] is False,
                "final_drain_ok": run.evaluator["final_drain"]["status"] == "ok",
            }
            if not all(checks.values()):
                diag = json.dumps(
                    {
                        "profile": profile_name,
                        "failed_checks": sorted(k for k, ok in checks.items() if not ok),
                        "models_seen": sorted(scripted.models_seen),
                        "generations": summary["generations"],
                        "tier_counts": tiers,
                        "official": official,
                        "evaluator": run.evaluator,
                    },
                    indent=2,
                )
                raise AssertionError(f"Smoke validation mismatch ({profile_name}):\n{diag}")
            results[profile_name] = {
                "models_verified": sorted(scripted.models_seen),
                "generations": len(summary["generations"]),
                "candidates_evolved": frontier["total_candidates"],
                "published": published,
                "tier_counts": tiers,
                "official_trials": official["official_trials"],
                "final_drain": run.evaluator["final_drain"]["status"],
                "synthetic_calls": summary["spend"]["campaign_calls"],
            }
        print(
            json.dumps({"status": "OFFLINE_NATIVE_DSH_SMOKE_PASSED", "profiles": results}, indent=2)
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
