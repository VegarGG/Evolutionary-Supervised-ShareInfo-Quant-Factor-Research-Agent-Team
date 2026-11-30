# AGENTS.md: rules for every coding session

Project: QFR, the owner-driven Multi-Agent Quantitative Factor Research and Evolution System.
Current development authority: `docs/harness/PLAN.md`, approved by the owner on
12 November 2026 Beijing. `docs/PLAN.md` and the old phase records are historical
QFR specifications. Preserve them and their evidence. Decision log: docs/decisions.md.

## Approved harness work
- **Stage A Evolutionary Overhaul (November 26–27) and post-review hardening
  (November 30)**: Following the owner's graceful pause of
  `formula-matrix-20261126` (preserved at tag
  `archive/formula-matrix-paused-2026-11-26` and `harness/archive/`), the owner
  authorized Stage A development and a Stage A sublimit inside the original
  ¥200.00 cumulative ledger. The sublimit started at CNY 50.00 and the owner
  amended it to **CNY 65.00** on 27 November:
  1. Bounded `W0` Research Workbench (`BoundedWorkbench`) with protocol-locked
     settings, quota caps, and coarsened/banded diagnostics; strict pull-only
     `IndependentEvaluator` releasing enum verdicts/flags only. Routine polling
     covers `W1` development and `W2` confirmation. `W3` opens only through an
     owner unlock record for a confirmed candidate.
  2. Dual cached datasets, both frozen: `csi300_s1` (30-stock CSI300 subset
     from the `chenditc/investment_data` Qlib archive) and `cn_etf_e1` (20
     industry ETFs from the public Tencent feed, `public_tencent`). `cn_etf_e1`
     is a historical Stage A artifact only: its price adjustment is wrong for
     three dividend-paying funds, its `$vwap` and `$amount` are synthetic and
     its universe is a hand-written list. New data needs a new dataset id.
     `RiceQuantEtfConnector` and `IfindEtfConnector` exist for live
     exit-gate/deployment use and have never met a live response.
  3. Heterogeneous DSH role routing (`configs/evo/roles.yaml`): `glm_hetero`
     default (`glm-5.4` Orchestrator & Critic + `glm-5.3-flash` Workers) plus
     dual-transport `deepseek_glm_hybrid` (`glm-5.4` Orchestrator & Critic +
     `deepseek-flash` Workers over Anthropic Messages) and `deepseek_hetero`
     (`deepseek-v4-pro` + `deepseek-flash`).
  4. Completed dual-profile offline smoke (`glm_hetero` +
     `deepseek_glm_hybrid`) and **11 live Stage A runs**, 7 before and 4 after
     the PR #22 review fixes: `697/699` calls settled, `1` preserved `unknown`
     stream reset, and `1` call recorded as `aborted_pre_http` at ¥0 although
     it was dispatched and answered with HTTP 500. `59.078753 CNY` is
     used/reserved of the `65.00 CNY` Stage A sublimit, `5.921247 CNY` remains.
     Verified live DeepSeek API balance delta for all five
     `deepseek_glm_hybrid` runs: `2.05 CNY` (`71.77 -> 70.33 -> 69.72 CNY`).
     Current shared ledger (`1,237` rows, `0` pending): `161.281090 CNY`
     accounted, `14.633400 CNY` reserved, `24.085510 CNY` unreserved. Evidence
     and corrections: `docs/harness/STAGE_A_FINAL_REPORT_2026-11-27.md`. Earlier
     architecture record: `docs/harness/STAGE_A_EVOLUTION_2026-11-26.md`. Do not
     run further paid campaigns without explicit owner direction.
  5. Holdout hygiene (30 November): Stage A computed the `W3` window
     `2025-12-01..2026-10-30` into owner-private files for all 29 published
     candidates, and a tracked report disclosed two of those values until
     they were removed. That window is retired from future confirmatory
     claims. Never copy a `W3` value from `eval_owner_private/` into a tracked
     file, a prompt or a configuration. The Stage A `W1`/`W2` values in the
     reports are spent looks: never use them to choose Stage B candidates,
     operators or prompts.
  6. Systems rules since the 30 November hardening (`docs/decisions.md`,
     "Post-Stage-A systems hardening"; limits in `configs/evo/systems.yaml`).
     Live SDK and UI sessions use the existing `campaign/spend.sqlite3` to
     record spend and enforce the cumulative cap. The founding policy is
     200 CNY. The [post-merge validation](docs/harness/POST_MERGE_STAGE_A_VALIDATION_2026-11-30.md)
     required an owner-authorized append-only increase to 226 CNY with a
     separate 109.078753 CNY cumulative Stage A limit for that round. The Stage A sublimit
     comes from `configs/evo/roles.yaml` or the explicit `--sublimit-cny`.
     Check the current `provider_admission` at launch and in the reservation
     transaction. A pause blocks dispatch. Preserve worst-case reservations,
     unknown charges and call-specific acknowledgements. Routine launches
     need no separate `authorize-stage-a` record. Production budget and
     provider settings belong in the DSH frontend.
     A campaign starts through the paired launcher (`just harness-evo`),
     which supervises the evaluator and stops the campaign when it dies. The
     evaluator's official ledger is bound to its snapshot pair, protocol,
     epoch and `qfr_core` source digest. Re-binding is an explicit owner
     action (`--accept-binding`), and a ledger that predates bindings is left
     untouched until then. A versioned ETF build needs an independent exchange
     calendar (`trading_calendar`).
- **Owner paused prior formula-matrix trials** on November 26 at 21:27 New York.
  The last Flash request settled and both GLM 5.4 formula-matrix arms remain
  unstarted and archived.
- November 26 owner work package covers the remaining formula-description issue and
  four serial native BaoStock arms. Run one fixed and one adaptive workflow each on
  GLM 5.3 Flash and GLM 5.4 at maximum effort, using the original ¥200 cumulative
  ledger. The frozen four-arm design preserves the prior data, prompt and work
  limits. Evidence and outcome are in `docs/harness/FORMULA_MATRIX_2026-11-26.md`.
  Keep provider token-equivalent estimates, conservative admission and unresolved
  reservations distinct. This authorization covers only the four named arms.
- November 17 work package completed: four recorded attempts, 52 settled GLM 5.3/max
  calls, 1459650 tokens and 14.633000 CNY conservative exposure. Completed fixed/
  adaptive use 17/18 calls and identical 151-file runtime snapshots. Named comparisons,
  count references and exact settled receipts pass; no supervisor acknowledgement.
  Adaptive corrects warmup and changes 171 scores, but its explicit prose definition
  omits sqrt(lookback) and its model reviewer misses it. A narrow post-run offline
  regression brings checks to 323 tests; it is not live-verified. Keep the core gate
  provisional. Current ledger: 101.185168 accounted, 14.090240 reserved, 84.724592
  unreserved. Historical GLM: 423/443 attempts, 8266.282520/10000 credits. Local
  historical sublimit is now 120 CNY inside original 200. All 449 prior call rows
  unchanged. No further automatic trial. Next complete definition/assignment
  consistency, then parent-child evolution and released-report matching.
- Latest recorded operator completion amendment: the repaired adaptive arm stopped
  after four settled calls on the local historical cash sublimit before design.
  Preserve `typed-repair-adaptive-04`; the completed fixed control is not rerun.
  One fresh `typed-completion-adaptive-05` uses `glm53-typed-completion-2026-11-17`
  with local historical sublimit 120 CNY instead of 100, inside the unchanged
  original 200 CNY. Request ceiling 443 and credit ceiling 10000 stay unchanged.
  Disclose that administrative difference; runtime/data/model/per-arm caps stay
  identical. No further automatic trial; no old call or reservation is altered.
- Recorded repair inside the same current work package: the first typed fixed arm
  failed after 13 settled calls due to a reproduced false-positive comparison guard.
  Preserve that result; retire its unstarted adaptive arm. The replacement pair is
  `typed-repair-fixed-03` / `typed-repair-adaptive-04`, route
  `glm53-typed-repair-2026-11-17`. ORIGINAL 443-request, 10000-credit and 100 CNY
  local ceilings remain unchanged; the failed attempt consumes allowance. No
  further automatic pair. This necessary bug repair follows the owner instruction
  to diagnose, fix and rerun; it is not an expansion of paid authorization.
- Current owner work package: diagnose and fix comparison, warm-up count and usage
  reporting, then one fresh GLM 5.3/max fixed/adaptive pair. The owner explicitly
  authorizes this pair after the previous package closed. Route
  `glm53-typed-evidence-2026-11-17` permits only `typed-evidence-fixed-01` and
  `typed-evidence-adaptive-02`, retaining the same 186 rows and original root prompt.
  Historical bounds: 443 GLM attempts (371 + 72), 10000 conservative credits,
  unchanged 100 CNY local exposure limit inside the original 200 CNY. Preserve both
  old reservations and fingerprints. Typed evidence binds finding facts and named
  comparison measures/cohorts; native finalization renders settled team usage and
  concludes the supervisor turn without a paid prose summary. No extra pair or
  official acceptance. See `docs/harness/TYPED_EVIDENCE_2026-11-17.md`.
- Develop in `harness/` in this same repository. DSH owns research sessions and
  model/tool loops; do not wrap the entire old orchestration engine or fork DSH's loop.
- First establish collaboration capabilities against equal-evidence controls.
  Diagnostic cases and withheld keys belong to tests, never a production factor pool.
- Daily China A-share adapters are iFind, RiceQuant RQData and anonymous BaoStock
  (the free testing default). A research session pins exactly one source; never
  fall back or mix sources automatically. Credentials are entered in DSH Settings.
  Reports/news are read-only cited evidence with publication, ingestion and
  retrieval timestamps kept distinct. Keep paid data pilots narrowly bounded.
- DSH's native DeepSeek Messages transport is authorized for these experiments.
  On 13 November the owner additionally authorized GLM Coding Plan during
  DeepSeek peak hours, using GLM 5.3 Flash first. On 16 November the owner explicitly
  directed a GLM 5.3 rerun of the exact same task after fixes; this supersedes the
  earlier Flash-only condition for the unseen-case package. The owner confirmed DSH eligibility with
  Zhipu. Credentials are entered in DSH Settings; no metered-API fallback is
  authorized. The owner has now canceled the scheduled DeepSeek run and directed
  GLM testing until quota exhaustion or an explicit owner switch. The earlier
  18:00 cutoff is superseded. The append-only provider restriction in the shared
  ledger enforces GLM-only dispatch; there is no automatic fallback.
  Other providers and local models remain unauthorized.
  The owner subsequently identified DSH's working `zai-coding-cn` route and
  requested guard extensions in the native Models page. Use its native pi-ai
  Coding Plan transport, editor and credential reference; preserve the failed
  Anthropic probe and both reservations. Details: `NATIVE_MODELS_2026-11-13.md`.
- Preserve the original cumulative 200 CNY cap and carry-forward evidence. Admit
  every paid wire request atomically; retain reservations for unknown charges.
- The owner now requests one fresh fixed/adaptive pair under the updated semantic
  guards, GLM 5.3/max. `glm53-semantic-guards-2026-11-17` permits only
  `semantic-guards-fixed-01` and `semantic-guards-adaptive-02`, preserving the old
  timeout fingerprints and reservation. Historical bounds: 407 requests (335 plus
  72), 9000 conservative credits and the unchanged 100 CNY local exposure ceiling,
  inside the original 200 CNY. Same frozen 186 rows and root prompt, no new data.
  See `docs/harness/SEMANTIC_GUARDS_2026-11-17.md`. Verify both final narratives
  independently; known grammar guards do not prove general semantics. No automatic
  extra pair or official acceptance.
  The pair is now complete in 17/19 settled calls: fixed retains, adaptive normalizes
  171 scores and corrects its analyst's coverage expectation. Both arithmetic/report
  audits pass; adaptive descriptive review passes with limits, fixed still needs a
  named comparison measure. Both final chat summaries reuse a stale eight-request
  count; actual supervisor use is nine work plus one acknowledgement. Preserve these
  errors, the clean-pair gate stays provisional. All 294 offline tests pass. New usage
  is 36 calls/1002810 tokens/9.613800 CNY conservative exposure. Current ledger:
  86.552168 accounted, 14.090240 reserved, 99.357592 unreserved. Historical GLM use
  is 371 attempts and 7006.403120 used/reserved credits. No further paid pair. Next
  typed comparison/cohort records, finding count references and settled team summaries.
- Preceding owner work package, 17 November: structured final-output reporting,
  semantic fixes and a GLM 5.3/max fixed/adaptive rerun. See
  `docs/harness/STRUCTURED_REPORT_2026-11-17.md`. `structured-v3` renders host facts,
  units/timing/provenance and binds reviews to the complete report. Preserve all
  legacy package bytes and immutable old outputs. The initial fixed run completed
  in 22 calls; adaptive failed after nine calls on manual candidate-hash copying.
  A specific recorded repair introduces immutable task-bound labels and short case
  references, never guessed IDs or host-rewritten research prose. Fresh packages
  `task-bound-fixed-01` and `task-bound-adaptive-02` use identical 142-file snapshots
  and the same frozen 186 BaoStock rows; no new data. Both finish in 25/18 calls:
  fixed retains the baseline, adaptive adopts normalization (171 changed scores).
  Computed reports and independent arithmetic pass. Adaptive descriptive review
  passes with limits; fixed prose needs a named relative-versus-absolute dispersion
  measure. Intermediate model errors are also preserved. Do not relabel model or
  native completion as an independently clean artifact.
  All four attempts total 74 settled calls, 2202398 tokens and 21.355184 CNY
  conservative exposure. Current accounting: 76.938368 accounted, 14.090240 reserved,
  108.971392 unreserved. Latest local historical limits are 364 GLM attempts, 7500
  conservative credits and 100 CNY exposure within the original 200; 335 attempts
  and 6178.406360 settled/reserved credits are used. The exact old timeout remains
  unknown with its fingerprint/reservation; the named pair is complete, with no
  replay or further automatic pair. The earlier 401 reservation is unchanged.
  Live snapshots passed 282/288 offline tests. Four further regressions for vague
  comparison measures and a false intermediate units-heading bring final tests to
  292; two independent-audit regressions bring the final total to 294. Both live
  snapshots froze before these changes. These guards are offline-verified only and
  do not prove arbitrary prose or change historical outcomes. Keep the complete
  clean-pair/minimal-core gate provisional before attaching evolution. Native DSH
  still owns Models, Agent Teams and the model loop. Root footer is session-only;
  audited team totals include all terminal acknowledgements. Full mobile workflow
  is unaccepted; a settled closed-sidebar view fits 390px, correcting the earlier
  interpretation of transient clipped resize screenshots. No production claim.
- On 17 November the owner authorized the next checkpoint. The new frozen
  `glm53-checkpoint-2026-11-17` route keeps GLM 5.3/max and permits only
  `checkpoint-glm53-max-fixed-01` and `checkpoint-glm53-max-adaptive-02` under the
  same fingerprinted old-timeout reservation. Historical limits are now 276 GLM
  attempts, 6000 conservative credits and 80 CNY local exposure, still inside the
  original 200 CNY. Each fresh arm has 36 aggregate requests, six work requests
  per worker, twelve supervisor work requests and one separate acknowledgement
  per actor. Atomic group admission reserves terminal slots. No replay/fallback.
  Compact/paged evidence, exact count claims, limited prose counterexamples and
  an isolated Git boundary are covered by 265 offline tests. The scripted native
  fixture completes five tasks in 25 synthetic requests; these are not real
  inference or campaign spending. See `CHECKPOINT_2026-11-17.md` for the frozen
  three-symbol/186-row real case and its separately recorded live results.
  The first control then failed before review: paging consumed six work requests,
  and the reader omitted inspection events. Preserve its 19 settled calls and
  4.031364 CNY exposure; its adaptive counterpart was not started. The recorded
  delivery amendment preloads bounded 65536-byte worker contexts, retains 24000-byte
  tool views, exposes inspection receipts and remaining request counts. The fresh
  `glm53-delivery-2026-11-17` route permits only `checkpoint-delivery-fixed-01` and
  `checkpoint-delivery-adaptive-02`, with 295 historical attempts and unchanged
  credit/cash ceilings and old reservations. No further automatic retry. All 266
  offline tests and the updated 27-request synthetic native fixture pass.
  Both repaired arms completed: fixed 18 calls/512704 tokens, adaptive 20/607925.
  Both adopted volatility normalization (171 changed scores). Independent arithmetic
  passes; fixed descriptive review passes with caveats, while adaptive incorrectly
  calls 56 next-close observations executable signals. Its model reviewer repeated
  the claim, so clean semantic acceptance remains open. Preserve that false pass.
  A post-run offline counterexample guard now blocks it; historical outputs are
  unchanged and no further paid retry occurred. Startup also preserves legacy
  package fields exactly. Final checks pass 271 tests. All three live attempts total
  57 settled calls, 1523122 tokens and 15.171276 CNY exposure. Current accounting:
  55.583184 CNY accounted, 14.090240 reserved, 130.326576 unreserved. Historical GLM
  attempts are 261/295. Next close typed final-output/metric/execution semantics
  before attaching parent-child evolution. No official acceptance or production claim.
- Owner direction, 16 November: retry the same task with GLM 5.3 at maximum
  reasoning effort. `glm53-max-unseen-2026-11-16` pins max on every native role and
  wire request. The exact old pre-HTTP ConnectTimeout remains unknown and fully
  reserved. A fingerprinted operator continuation permits only the two named fresh
  max-effort groups, not replay of the old task or release of its reservation.
  Any new unknown usage blocks again. This implements the explicit retry instruction;
  it is not a billing reconciliation. See `MAX_EFFORT_2026-11-16.md`.
  After the first maximum-effort analyst hit the 16384-token response limit, a
  recorded operator amendment creates the fresh `glm53-max-32k-unseen-2026-11-16`
  pair at 32768 tokens/request and a 60 CNY local historical-exposure sublimit.
  The original 200 CNY ceiling, 240 historical requests, 4000 conservative credits,
  frozen case and all prior reservations remain. No automatic cap expansion or replay.
  That three-stage package is now recorded: 34 settled calls, 880655 tokens and
  9.363500 CNY exposure. The 32k adaptive arm retained the factor and failed independent
  prose review; the fixed arm inspected an alternative but retained the baseline,
  then exhausted its five-request worker bound after submission, before review.
  Never relabel that native error as completion. Accounting then was 40.411908 CNY,
  14.090240 reserved and 145.497852 unreserved. 249 offline tests pass. Export uses
  native session events when model-visible tool JSON is truncated; the two live
  arms used the same 125-file source freeze. No minimal-core acceptance is claimed.
- Earlier verified native GLM trial: `docs/harness/LIVE_GLM_NATIVE_2026-11-13.md`.
  Earlier unseen-case package: `docs/harness/UNSEEN_CASE_2026-11-16.md` and route
  `glm53-coding-unseen-2026-11-16`. That earlier GLM 5.3 route used model-specific cash/credit
  reservations, a 40 CNY local package sublimit inside the original 200 CNY ceiling,
  240 aggregate historical GLM requests and 4,000 conservative credits. These are
  local caps, not account quota readings. Unknown charges block further dispatch
  except the specifically authorized reserved continuation above; preserve the
  unknown state and full reservation until supported reconciliation.
  All eight fixed-scope pilot sessions are used. Standalone module tests have
  distinct step grants in the same ledger; never reset history to create slots.
  Prior diagnostic work: `docs/harness/FINAL_OUTPUT_REVIEW_2026-11-13.md`. Those reruns
  were GLM 5.3 Flash only; native low reasoning effort follows recorded high-effort
  output-cap failures. Those adaptive packages admit one supervisor, at most five native
  tasks and 32 requests, with a 16384-token response ceiling. These grants retain
  every earlier debit/reservation and do not replenish the exhausted fixed pilot.
  Completed-output amendments preserve computational definitions. Finalization
  requires a review of the exact current version plus source-derived unit checks,
  including recognized explicit prose relationships. This limited grammar does
  not establish general semantic correctness; retain false model passes separately.
- The original unseen case packages use the same frozen BaoStock evidence, initial executable
  definition and question in fixed/adaptive controls. At most six native tasks,
  32 requests and six factor inspections are allowed. Native DSH retains its model
  loop; Python tools import the server's frozen source snapshot. Retention and
  explanation changes are not substantive factor revisions. Follow the frozen stop
  rule; never replay a failed attempt or bypass uncertainty to finish a comparison.
- Run offline checks with `just harness-check` and `just harness-test`. Live
  experiments are separate commands with explicit campaign state and audit records.
  No ordinary test target may call a real model or data provider.
- Current experiments do not publish official results, operate pools, or control
  evaluation. The invariants below continue to govern any reused QFR services.
- End each work package with updated README, decision/experiment records and a
  commit. Do not merge a new PR without authorization.
- The owner now authorizes the bounded interactive supervisor/two-worker prototype
  in `docs/harness/INTERACTIVE_TRIAL.md`. Use native DSH Agent Teams/subagents;
  preserve every earlier trace. Additional role/provider designs are staged in
  `ROLE_MODELS_AND_CONTEXT.md`; the GLM replacement and its bounds are recorded in
  `GLM_CODING_PLAN_2026-11-13.md` without changing prior trial histories.
- The owner-reported official cumulative 20.35 CNY observation supersedes the old
  conservative spending estimate as the budget baseline. Keep the immutable
  reconciliation, covered-call digest and raw usage; charge new calls afterward.

## Non-negotiable invariants (each one has tests; never weaken them)
1. Research code never invokes, configures, prioritizes or cancels evaluation, and never touches simulated accounts or pools. No such tool, endpoint or credential may exist on the research side.
2. Published artifact versions are immutable. Any change creates a new version. Pool changes are append-only events.
3. The evaluator pulls artifacts and pool changes on its own schedule. There is no push or trigger from research or from the front door.
4. Research reads feedback only through the GET-only Feedback API, which serves released reports only.
5. Every official record and released report references the artifact version id, content hash, protocol version, data snapshot id and evaluator code version.
6. W3 holdout numbers never reach research. Only decisions and reason categories leave the evaluation zone toward research. The owner reads them through the eval admin API only.
7. Every evaluated version is written to the trial ledger, including failures.
8. Official measurement has no LLM, no network and no wall-clock dependence. Results are reproducible bit for bit.
9. Research processes read only the research-zone snapshot (dates on or before the cutoff) and only their own logs.
10. Every write is attributed to a principal and logged in an append-only event table, and every MCP call is audited.
11. Nothing enters a pool and no acceptance case closes as accepted without an approval record created from the owner's verbatim confirmation through MCP. No code path promotes automatically.
12. Released diagnostics are enum codes only. Never release free text produced by executing artifact code.
13. Every published version has a complete, append-only development trace. The packager refuses to publish without it. Agent runs store the full request and response.
14. The MCP front door exposes owner-grade control only: briefs, reads, approvals, pool curation, operations and logs. It never runs research tools, publishes, writes official records, alters runs or holds LLM keys.

## Engineering rules
- Python 3.12 in a uv workspace with packages qfr_core, qfr_registry, qfr_research, qfr_eval and qfr_mcp. import-linter contracts must pass; qfr_mcp imports only qfr_core.
- Every tunable lives in configs/*.yaml with the defaults from PLAN Section 20. No magic numbers.
- There are no default factors, default strategies, demo seeds or reference samples in code or configuration. A fresh deployment is empty until the owner imports a raw factor pool.
- Research LLMs are the Kimi, GLM and DeepSeek online APIs through OpenAI-compatible chat completions, reached through PydanticAI's provider classes and configured per role in configs/research. Never hard-code a model id, endpoint, price or thinking setting. Never force tool_choice. Never add another provider or a local model.
- Every cross-boundary payload is a Pydantic v2 model, validated before it is persisted.
- Timing convention: factor at close t, execution at close t+1, label from close t+1 to close t+1+h.
- Log everything through the shared structlog setup with the mandatory fields and correlation ids. A log line about an entity carries that entity's id. Never log a secret; the redaction processor is mandatory on every sink.
- Every step that changes what happens to a candidate is a trace step written by deterministic code, never by an agent.
- Write tests together with each feature. Tests never call real providers: disable model requests and use FunctionModel or TestModel. Tests never call a real MCP client; use the scripted client.
- Use deterministic seeds everywhere. Hashed outputs use canonical JSON with sorted keys and no unordered iteration.
- Schema changes go through Alembic only. Insert-only tables are protected by triggers.
- Official-record schemas live in qfr_eval and must never be imported by research code or qfr_mcp.
- Images are built for linux/arm64 first; a dependency without an arm64 wheel is not an option.
- When the plan is ambiguous, choose the option that better protects measurement integrity and traceability, record it in docs/decisions.md and continue.
- A task is done when code, tests, logs and docs are updated and the check and test targets are green.
