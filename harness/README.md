# Quant Factor Harness (`qfh_evo` + DSH 0.2.2rc2)

## Stage A Evolutionary Commands

Run Stage A commands from the repository root (`uv sync --project harness --locked` installs `qfr-core`, `qfr-eval`, and DSH):

- **Campaign (research runner with its supervised evaluator)**: `just harness-evo --dataset csi300_s2 --campaign-id my-run --generations 3`. This is an alias of `just harness-evo-paired` (`harness/scripts/run_evo_with_eval_daemon.py`). The launcher checks spend authority, credentials and the dataset before anything starts, waits until the evaluator reports ready, stops the campaign when the evaluator dies, and always ends with one `--once` drain. Exit codes: `0` complete, `1` incomplete or failed, `2` refused before research started.
- **Research runner alone (`W0` only, for debugging the research side)**: `just harness-evo-research-only --dataset csi300_s2 --campaign-id my-run --generations 3` (`python -m qfh_evo.runner`). Publications stay pending until an evaluator processes them.
- **Independent evaluator** runs development and eligible confirmation evaluations in a separate process. Use `just harness-evo-eval --dataset csi300_s1 --campaign-id my-run --daemon`. An explicit `--owner-unlock` record binds the separate holdout operation to a confirmed candidate and its evidence digest. `--accept-binding "<reason>"` is the owner action that binds the official ledger to changed metric code, or binds a ledger written before ledger bindings existed.
- **Interactive Stage A Research UI.** Run `just harness-research-ui --dataset csi300_s1 --campaign-id my-run --install-plugin` to open a W0 research session with its own independent evaluator. The launcher waits for evaluator readiness, monitors it while serving DSH Web, and drains pending publications on shutdown. Operators can read released W1 feedback in the same chat. If a separate evaluator already serves the same private root, dataset and campaign ID, add `--no-evaluator` to leave its lifecycle to that operator. Use `--dry-run` to preview routing, paths and the selected evaluator mode without writing campaign files or starting services.
- **Offline smoke**: `just harness-evo-smoke` (real DSH binary, scripted models, synthetic data, no spend).
- Inspect spend and unresolved calls with `just harness-evo-spend status --ledger .qfh-private/campaign/spend.sqlite3` (read-only).

The evaluator reads promoted factors from `promoted_library/<dataset>.json` under the
private root or from `--promoted-library`. The JSON contains `protocol_id`,
`protocol_version`, and a `factors` object mapping owner-selected IDs to DSL
expressions. The owner unlock file goes in the evaluator's `owner_unlocks/`
directory and contains `action` set to `unlock_holdout`, the `candidate_id` and
the ledger's `owner_evidence_sha256`. Ordinary polling ignores these files.

W1 factor gates admit a candidate to confirmation. The owner’s confirmation
record combines horizon-matched, non-overlapping cohorts from W1 and W2 for
multiple-testing checks. Every cohort opens and closes in its own window.
Research feedback reports the W1 result. The decision record describes the
[cohort sizing and ledger compatibility rules](../docs/decisions.md#multi-horizon-confirmation-and-ledger-compatibility).

Use `python -m qfh_evo.calibration --help` for the seeded W0-only placebo and
planted-signal checks. The native offline smoke builds its own disposable panel.

The [post-merge validation report](../docs/harness/POST_MERGE_STAGE_A_VALIDATION_2026-11-30.md)
records the paired live CLI and browser runs, W1 release checks, per-model
charges and the limits of the comparison with November 27.

### Operating rules since 30 November 2026

The [systems hardening record](../docs/decisions.md#2026-11-30--post-stage-a-systems-hardening)
gives the reasons. The limits are in `configs/evo/systems.yaml`.

#### Stage A spend controls

For CLI and conversation testing, the existing shared ledger records calls and
limits spend. `--sublimit-cny` selects the Stage A ceiling for a launch and
defaults to `stage_a_budget.stage_a_sublimit_cny` in `configs/evo/roles.yaml`.
Stage A usage accumulates across campaign IDs. All launches also share the
cumulative ledger ceiling. The founding policy is 200 CNY. An owner-approved
increase appends a revision through `Ledger.record_cumulative_ceiling`.
Both ceilings must have room for the next worst-case reservation.

The current `provider_admission` applies at preflight and again inside each
reservation transaction. An empty provider list pauses dispatch. With no
provider restriction, a normal launch can use the providers in its profile
without a separate `authorize-stage-a` record. Each unknown charge or
reservation overrun blocks further dispatch until the operator acknowledges
that specific call. The optional `authorize-stage-a --acknowledge-call` path
records that acknowledgement. Production user-editable budgets and provider
settings belong in the DSH frontend.

#### Other operating rules

**Evaluator.** One evaluator at a time holds `eval_owner_private/evaluator.lock`. An outbox
entry that fails the manifest contract is recorded, answered with `invalid_manifest` and
moved to `eval_owner_private/quarantine/`. The official ledger is bound to its snapshot pair,
protocol, epoch and `qfr_core` source digest. An evaluator with another binding refuses to
continue it. A campaign folder from before this date holds trials without a binding, so
resuming one needs `--accept-binding`. Until then the evaluator leaves that ledger file
exactly as it is. The daemon's log is `eval_owner_private/evaluator.log`.

**Campaigns.** A generation that ended incomplete or failed is retried under a new session
id when the same campaign id is launched again. The summary in `CAMPAIGN_SUMMARY.json` lists
every attempt. Campaign folders written before this date still hold a copy of the real GLM
key in `dsh-home/.credentials.yaml`. New launches write only the guard's loopback key there.

**Dataset builds.** A build needs bars from `W0.start` to `W3.end` for every symbol.
`max_missing_sessions_per_symbol` is the explicit allowance for gaps. It defaults to zero and
is recorded with the gaps in the full snapshot's manifest. A versioned ETF build also needs
`trading_calendar`, an exchange calendar pinned independently of the bars, such as the
calendar of the pinned Qlib archive. A session without a bar from any fund then stops the
build. `csi300_s1` and `cn_etf_e1` are frozen, and their builders refuse those ids.

Historical prototype logs below reference archived scripts (`start_research_ui.py`, etc.) preserved under `harness/archive/scripts/`.

---

## Historical Prototype Notes

DSH owns the native chat, Models editor, Agent Teams and child sessions. QRH adds
bounded evidence, shared accounting and deterministic calculations without forking
the model loop. Start with the [approved plan](../docs/harness/PLAN.md) and
[interactive guide](../docs/harness/INTERACTIVE_TRIAL.md).

The [earlier verified native GLM trial](../docs/harness/LIVE_GLM_NATIVE_2026-11-13.md)
completed both workers, both Team tasks and an immutable draft: 15 actual Flash
requests, 180,678 tokens, 57.47% input cache hits and zero tool failures. Both workers
executed the full 121-row BaoStock sample; the host result is inconclusive.
That source passed 169 offline tests and GitHub checks; the current module package
passes 271 offline tests. Quantitative audit passed; the
separate qualitative audit flags overly categorical interpretation of the estimate.

Credentials now use **Settings → Models → Z.ai Coding (China) · guarded research**.
The native `zai-coding-cn` route works; the duplicate model settings panel is removed.
See [native Models integration](../docs/harness/NATIVE_MODELS_2026-11-13.md).
The original 401 keeps its full reservation, and both the failed first team and
zero-dispatch package refusal remain in history.

The owner completed the eighth fixed-scope trial. Development now follows the
[modular work package](../docs/harness/MODULAR_DEVELOPMENT_2026-11-13.md).
DeepSeek is disabled at the shared ledger. The owner directed an exact-task switch
from Flash to GLM 5.3 for the 16 November case. GLM Coding Plan Pro has no previous
18:00 cutoff, subject to bounded work packages,
subscription exhaustion and the original 200 CNY total ceiling. The unchanged
interactive eight-session pilot is exhausted; module tests use separate explicit
step grants in the same ledger. This is not yet a production-ready research UI.

The [unseen BaoStock case](../docs/harness/UNSEEN_CASE_2026-11-16.md) freezes three
symbols and 177 real rows for fixed/adaptive controls. The first GLM 5.3 pair
completed with unchanged candidates; the adaptive repeat timed out before review.
Its full reservation remains unknown; the final control repeat was not run.
The owner's later [maximum-effort retry](../docs/harness/MAX_EFFORT_2026-11-16.md)
uses GLM 5.3/max for every role. A fingerprinted continuation preserves that exact
old reservation and permits only named fresh cases; another unknown charge still
blocks dispatch. After a 16384-token length failure, a 32768-token pair retained
the baseline: adaptive completion failed independent prose review, and the fixed
control stopped before review at its five-request worker bound. All 34 new calls
settled. Balance at that checkpoint: 40.411908 CNY accounted, 14.090240 reserved and 145.497852
unreserved. The original 200 CNY cap remains; that route had a 60 CNY local
sublimit, 4000 conservative credits and 240 aggregate historical GLM requests.

The [17 November checkpoint](../docs/harness/CHECKPOINT_2026-11-17.md) uses a new
three-symbol, 186-row bundle. After preserving a 19-call delivery failure, the
repaired fixed/adaptive pair completed in 18/20 calls and both adopted a substantive
volatility-normalized candidate. The fixed candidate passes bounded descriptive
review with caveats; adaptive final prose incorrectly equates next observed closes
with executable signals, so its clean semantic acceptance is withheld. The post-run
offline checker rejects this specific false pass; no live rerun follows it.
All 57 calls used GLM 5.3/max and settled. Current balance is 55.583184 CNY accounted,
14.090240 reserved and 130.326576 unreserved. The active route retains 295 historical
attempts, 6000 conservative credits and an 80 CNY sublimit within the original 200.
No route permits replay of a closed package. The old unknown charge remains reserved.

The case profile exposes native `case_board`, `case_read`, `case_task`, `inspect_case_factor`,
`submit_case_findings`, `revise_case_factor`, `review_case_factor` and `finalize_case`.
The supervisor assigns native child tasks; the host restricts executable factor
specifications, checks source citations and records exact versions/decisions.
Python tools import each server's frozen source snapshot. Raw/normalized scores
and timing are independently recomputed with Decimal; semantic acceptance remains
separate. No evaluator, official publication or arbitrary code execution is exposed.
Two worker role types may create more than two child activations.

Bounded-v2 keeps tool replies within 24000 UTF-8 JSON bytes and exposes complete
immutable sources/events as 2500-character pages. Workers receive up to 65536 bytes
of compact scope JSON with full current evidence when it fits. Six worker work
requests and twelve supervisor work requests each have one separate terminal
acknowledgement; all phases debit the same 36-request case ceiling and original cash
ledger. A submitted artifact never substitutes for successful native completion.
Exact count fields and limited prose counterexamples supplement independent review;
they do not certify arbitrary model text. The research workspace has its own Git root
without moving old native sessions. Startup preserves old package serialization.

`prepare_unseen_case.py` separates the bounded data preparation from model dispatch;
`prepare_case_rerun.py` freezes the owner-directed same-task model amendment.
`prepare_case_delivery_rerun.py` records the one named delivery-repair pair; it is
not a generic quota-reset or automatic retry command.
`start_research_ui.py --case-package PATH --private .qfh-private --install-plugin`
uses the existing Models editor and Agent Teams. Existing run IDs refuse paid replay.
`export_case_run.py` audits wire/accounting and independent factor arithmetic;
`--allow-unresolved` explicitly exports a failed attempt with missing usage, preserving
its blocking reservation. It never resumes inference or reconciles a charge.
`case_runtime_smoke.py` is scripted and offline; `--effort max --output-cap 32768`
exercises the current settings without a provider. The named operator continuation
does not release or reconcile the old timeout or authorize unrelated cases.
The exporter checks native DSH compressed session events as well as wire receipts,
so model-visible tool truncation cannot silently erase task-completion evidence.
Missing, mismatched or in-progress native tasks do not pass as completed.

The [completed-output review module](../docs/harness/FINAL_OUTPUT_REVIEW_2026-11-13.md)
adds a native adaptive profile: `research_board`, initial `research_delegate`,
review-dependent `research_followup`, `submit_final_review`, `amend_final_output`
and `finalize_research_output`. Finalization pins the exact reviewed output.
Explanation amendments preserve the computational definition and contribution
identities. Explicit raw/target equalities and magnitude-direction statements in
current prose are checked against source-derived scales, even when a model review
misses a contradiction. Other phrasing remains outside this limited grammar and
needs semantic review. This diagnostic profile has no market-data, evaluation or publishing
tools. It uses the existing Models editor and native Agent Teams, with fresh bounded
worker activations for follow-ups; it does not introduce a separate model loop.

Prepare an explicitly selected prior output with
`harness/scripts/prepare_adaptive_review.py --private .qfh-private --package-id ID
--origin /operator/RESULT.json`, then supply its printed package path to
`harness/scripts/start_research_ui.py --private .qfh-private --adaptive-package PATH
--install-plugin`. Preparation sends no inference request; sending a DSH chat does.
`adaptive_runtime_smoke.py` is explicitly offline and scripted; real sessions never
substitute its responses. `export_adaptive_run.py` audits the completed live run
against raw provider responses, native task results and frozen source files.
The earlier diagnostic route requests low reasoning effort with thinking enabled;
its 120-request aggregate cap retains all prior GLM usage. Every episode is bounded
by 32 requests, five tasks and a 16384-token output ceiling. Increasing a local
work-package allowance does not increase the original 200 CNY cash ceiling.

## Install and verify

From the repository root, with Python 3.12, uv, Node and pnpm available:

```sh
uv sync --project harness --locked
just harness-check
just harness-test
just harness-ui
```

The standalone lockfile pins SDK/runtime 0.2.2rc2, rqdatac 3.8.2 and BaoStock 0.9.4.
For this Mac's existing Work-volume environment, checks can also use
`.qfh-private/venv/bin/python -m pytest -c harness/pyproject.toml harness/tests -q`.
Set `UV_CACHE_DIR` and `UV_PYTHON_INSTALL_DIR` to the chosen external volume before
installing when local storage placement matters. DSH plugin installation also
uses pnpm's configured store. Its platform-native executable needs a compatible
runtime wheel; the measured environment was macOS ARM64.

The local setup UI listens on 127.0.0.1:3080. Its bootstrap token is private.
In Settings → Research data, BaoStock requires no personal token. iFind accepts
one refresh or access token; RQData accepts its license. Saving/removing is local
and never validates against a paid provider. Models, uploads, inventory telemetry,
ordinary shell/file tools and automatic title calls are disabled in this web
profile. Live model experiments use the separate guarded SDK runner below.

## Research tools and first data test

| Tool | Current adapter support |
|---|---|
| `market_daily_bars` | Bounded unadjusted daily close: BaoStock, iFind, RQData |
| `research_reports` | RQData broker summaries, entitlement required |
| `company_announcements` | RQData disclosure metadata and original links |
| `research_news` | RQData news metadata; rqdatac_news and entitlement required |
| `read_research_evidence` | Session-granted, hash-verified paginated evidence |

Reports/news are disabled by the first pilot policy. Full article/PDF extraction
is not implemented. The optional `qfh.mcp_server.create_server` factory uses the
same guarded boundary with a host credential callback; it has no credential-file
CLI. Owner/evaluator MCP privileges are never added to these research tools.

```sh
just harness-data-plan
# Explicit live data execution, only after reviewing the printed scope:
just harness-data-plan --provider baostock --run-id my-data-check --execute
```

The fixed first query is `000001.XSHE`, 2026-10-28..30, close only. The operator
policy bounds requests, dates, symbols, estimated price cells, bytes and time.
Counters are persistent per provider. A new session cannot reset them. Exact
successful results can be reused across same-account sessions; source switching
within a session is refused. Unknown/failed queries are not silently retried.
The campaign has already consumed BaoStock's three-attempt cap (two failures,
one verified result); this exact query is cached. Paid-source caps are untouched.
New dates or larger scope require a recorded policy revision before dispatch.

The DSH plugin passes stored credentials only through a trusted child's stdin;
model arguments cannot choose keys, arbitrary paths, hosts or policy limits.
Historical downloads are not a point-in-time archive. Corporate actions and
historical-universe construction need explicit protocols before factor measurement.

## Live diagnostic runner

`qfh.experiment` accepts explicit config, fixture, variant, run ID, private campaign
directory and an operator-only DeepSeek key reference. It uses the real DSH SDK
and DeepSeek Messages endpoint. The authorized existing campaign is
`.qfh-private/campaign`; do not create a new ledger to evade its accumulated usage.
No live command runs as part of pytest or the normal just targets.

```sh
PYTHONPATH=harness/src uv run --project harness --locked python -m qfh.experiment --help
PYTHONPATH=harness/src uv run --project harness --locked python harness/scripts/summarize_pilot.py \
  --private .qfh-private/campaign --output docs/harness/evidence/diagnostic-2026-11-12
```

The current diagnostic runner supports single, blackboard, independent,
self_revision, review and debate. Role prompts receive frozen evidence and explicit
peer contributions. Output is schema-checked and citations must identify available
sources/contributions. The withheld answer key is never included in the runtime
workspace or prompts. These diagnostic fixtures are synthetic and cannot be
represented as vendor observations, production factors or official acceptance.

Every actual provider request reserves the documented context/output maxima at
peak prices before dispatch. API compatibility can raise a requested output cap,
so reservation uses provider maxima. Retries consume the same step's call allowance;
unknown outcomes keep their reservation across restart. All input is conservatively
settled at peak cache-miss prices; cache savings are reported separately. A completed
step is loaded without paid replay; an interrupted step requires reconciliation.
The original 56.256735 CNY / 884-call estimate remains historical evidence. The
owner's later official 20.35 CNY total supersedes covered estimates through the
immutable billing-baseline record; newer conservative debits accumulate under
the same 200 CNY ceiling. See the interactive guide for the current balance.

The historical diagnostic runner used DeepSeek, 12:00–14:00 and 18:00–24:00 Beijing;
current campaign controls refuse DeepSeek dispatch. Historically, an in-flight request
may drain after the window closes. Current concurrency is one, below the authorized
ceiling of 500. `deepseek-flash` is the configured/observed response alias; it is
not an independent identification of the backend model.

## Reproducibility and scope

Raw model requests/responses, native session traces, resource samples, data wires
and credential stores stay private on the operator's machine. Public summaries
include hashes and measurements, not keys or vendor row dumps. The live model
pilot, real data transport checks, synthetic model-loop smokes and offline unit
tests are reported separately. The setup-only profile and the new guarded research
profile use separate launch commands. The latter is a bounded supervisor/researcher/
reviewer prototype; its live validation is recorded separately from these earlier
diagnostic checks.

Upstream: [DSH source pin](https://github.com/deepseek-ai/deepseek-harness/tree/e8f7b93a344964de3dca1ace9e72b6e4d6de87cb)
(MIT), [BaoStock SDK](https://pypi.org/project/baostock/0.9.4/),
[RQData API](https://www.ricequant.com/doc/rqdata/python/manual),
[DeepSeek pricing](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) and
[Messages usage](https://api-docs.deepseek.com/api/create-message/).
Project-owned code uses the standard [MIT License](LICENSE). Dependencies and
vendor data retain their own terms; see [third-party notices](THIRD-PARTY-NOTICES.md).


## Standalone shared-state / review module

`qfh.shared_state.Board` owns a local, append-only research episode. The operator
provides an explicit initial candidate, frozen source bundle, actor roles and
bounds. `publish` pins a finding to a candidate and checks exact source excerpts;
`revise` atomically checks the current parent and records a disposition for every
finding before committing a child version. `snapshot` returns the current head
with complete versions and unresolved conflicts. Principals come from the host.
Nothing is executed, published to a pool or sent to an evaluator. Structural
acceptance does not certify the scientific truth of model prose.

The native DSH experiment driver uses two SDK sessions per arm and the same
campaign ledger. `peer_review` exposes the review to the author;
`feedback_disabled` computes but withholds it. Both have the same source bundle
and request/output ceilings; actual tokens can differ. Fixtures are explicitly
synthetic diagnostics and answer keys are outside the model workspace.

Explicit operator command (live subscription usage; not part of ordinary tests):

```sh
PYTHONPATH=harness/src python harness/scripts/module_pilot.py \
  --private .qfh-private --case harness/cases/module-timing.json \
  --run-id your-unused-lowercase-id --variant peer_review
```

Use a unique lowercase run id. Existing attempts refuse paid replay, including
failed attempts. Inspect `RESULT.json`, `AUDIT.json`, source snapshots, raw wire
usage and semantic review separately. An interrupted or quota-rejected request
retains its reservation and stops further dispatch. Do not replace live model
failures with synthetic results. The current CLI module is not yet exposed as
an open-ended DSH chat workflow; adaptive supervision is the next integration gate.
