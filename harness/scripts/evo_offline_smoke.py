"""Offline 2-gen native DSH SDK smoke test (real DSH + evo.js + daemon + evaluator, 0 API cost).

Exercises the exact production DSH 0.2.2rc2 binary, Cordis YAML patch, heterogeneous routing
(glm-5.4 Orchestrator/Critic + glm-5.3-flash Factor Workers), Agent Teams board, Bounded W0
Workbench, ShareInfo Archive, and Independent W1/W2/W3 Evaluator using mocked SSE responses.
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import httpx

from qfh.budget import BudgetPolicy, Ledger
from qfh_evo.runner import run_evolution_campaign


class ScriptedHeteroLLM:
    """Simulates GLM-5.4 (Orchestrator + Critic) and GLM-5.3-Flash (Workers) over SSE."""

    def __init__(self) -> None:
        self.turns_by_session: dict[str, int] = {}
        self.worker_counter = 0
        self.models_seen: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        model = body["model"]
        self.models_seen.add(model)
        messages = body["messages"]
        tools = {t["function"]["name"] for t in (body.get("tools") or [])}

        # Extract text across both str and block-list OpenAI message content shapes
        chunks: list[str] = []
        for m in messages:
            c = m.get("content")
            if isinstance(c, str):
                chunks.append(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        chunks.append(part["text"])
        full_text = "\n".join(chunks)
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        n_tool_turns = len(tool_msgs)

        if "ROLE: CRITIC." in full_text:
            # Critic subagent (must be glm-5.4!)
            assert model == "glm-5.4", f"Expected critic on glm-5.4, got {model}"
            if n_tool_turns == 0:
                return self._sse(model, tool_call=("archive_status", {}))
            if n_tool_turns == 1:
                st = json.loads(self._msg_text(tool_msgs[-1]))
                pending = st["frontier"]["pending_critic_candidates"]
                if pending:
                    cid = pending[0]["candidate_id"]
                    return self._sse(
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
            return self._sse(model, text="Critic review completed.")

        if "ROLE: FACTOR_WORKER." in full_text:
            # Factor Worker subagent (must be glm-5.3-flash!)
            assert model == "glm-5.3-flash", f"Expected factor_worker on glm-5.3-flash, got {model}"
            is_gen2_worker = '"generation": 2' in full_text
            expr = "Rank(EMA(-Pct($close, 5), 5))" if is_gen2_worker else "Rank(-Pct($close, 5))"
            if n_tool_turns == 0:
                return self._sse(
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
                return self._sse(model, tool_call=("evaluate_w0_bounded", args))
            if n_tool_turns == 2:
                sub_args = {
                    "expression": expr,
                    "expected_sign": 1,
                    "horizon_days": 5,
                    "economic_family": "mean_reversion",
                    "variation_op": "llm_mutation" if is_gen2_worker else "explore",
                    "parent_ids": ["cand_0001"] if is_gen2_worker else [],
                    "hypothesis": "5-day A-share short-term reversal from liquidity provision.",
                    "mechanism": "Overreaction over 5 days reverts over the subsequent week.",
                    "falsification": "Strong macro trend breakouts.",
                }
                if is_gen2_worker:
                    sub_args["change_summary"] = (
                        "Wrapped 5-day return with EMA(..., 5) to reduce turnover."
                    )
                return self._sse(model, tool_call=("submit_candidate", sub_args))
            return self._sse(model, text="Submitted verified candidate.")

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
            last_status = json.loads(self._msg_text(tool_msgs[-1]))
            cids = last_status["frontier"]["approved_unpublished_ids"]
            call = (
                "publish_generation_survivors",
                {"candidate_ids": cids, "complete_generation": True},
            )
        else:
            return self._sse(model, text="Generation completed cleanly.")
        return self._sse(model, tool_call=call)

    @staticmethod
    def _msg_text(msg: dict) -> str:
        c = msg.get("content", "")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "".join(
                p.get("text", "")
                for p in c
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
        return str(c)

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


def main() -> None:
    repo = Path(__file__).resolve().parents[2]
    real_private = repo / ".qfh-private"
    tmp_dir = Path(tempfile.mkdtemp(prefix="qfh-evo-smoke-"))
    try:
        # Symlink pre-built datasets into isolated smoke dir; never touch real campaign spend DB!
        (tmp_dir / "datasets").symlink_to(real_private / "datasets")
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
        synthetic_ledger = Ledger(tmp_dir / "synthetic-spend.sqlite3", policy)
        scripted = ScriptedHeteroLLM()

        summary = run_evolution_campaign(
            private_dir=tmp_dir,
            dataset_key="csi300_s1",
            campaign_id="offline-smoke-2gen",
            generations=2,
            profile_name="glm_hetero",
            sublimit_cny=5.0,
            http_client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(scripted.handler)
            ),
            ledger_override=synthetic_ledger,
        )
        if scripted.models_seen != {"glm-5.4", "glm-5.3-flash"} or (
            summary["final_frontier"]["total_candidates"] != 2
        ):
            diag = json.dumps(
                {
                    "models_seen": sorted(scripted.models_seen),
                    "generations": summary["generations"],
                    "frontier": summary["final_frontier"],
                },
                indent=2,
            )
            raise AssertionError(f"Smoke validation mismatch:\n{diag}")
        print(
            json.dumps(
                {
                    "status": "OFFLINE_NATIVE_DSH_SMOKE_PASSED",
                    "models_verified": sorted(scripted.models_seen),
                    "generations": len(summary["generations"]),
                    "candidates_evolved": summary["final_frontier"]["total_candidates"],
                    "tier_counts": summary["final_frontier"]["tier_counts"],
                    "synthetic_calls": summary["spend"]["campaign_calls"],
                },
                indent=2,
            )
        )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
