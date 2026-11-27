# Quant Factor Harness

Current development is a **Stage A Self-Evolving Orchestrator–Worker Quant Factor
Research Framework** built on **DeepSeek Harness (DSH 0.2.2rc2)** and `qfr_core`
in the existing [QFR repository](https://github.com/VegarGG/Evolutionary-Supervised-ShareInfo-Quant-Factor-Research-Agent-Team).
DSH owns sessions, model/tool loops, subagent spawning and native Agent Teams.
`qfh_evo` (`harness/src/qfh_evo/`) provides a warm loopback Research Daemon,
protocol-locked Bounded `W0` Workbench (`validate_dsl` + `evaluate_w0_bounded`),
MAP-Elites ShareInfo Evolutionary Archive, heterogeneous multi-model routing
(`GLM-5.4` Orchestrator/Critic + `GLM-5.3-Flash` or `deepseek-flash` Factor
Workers, with `deepseek-v4-pro` / `deepseek-flash` profiles built in), and an
independent pull-only `W1/W2/W3` evaluator releasing enum verdicts only.

See the [Stage A Evolutionary Architecture & Live Campaign Report](docs/harness/STAGE_A_EVOLUTION_2026-11-26.md)
for full design details, cached dataset SHA-256 digests (`csi300_s1` 30-stock
CSI300 subset and `cn_etf_e1` 20-ETF Chinese industry universe, plus
`RiceQuantEtfConnector` and `IfindEtfConnector`), multi-generation lineage, and
accounting:

- **Offline checks**: 62 harness unit tests, 714 core/ingest/metric/workbench
  tests, and a dual-profile 2-generation native DSH SDK smoke test
  (`evo_offline_smoke.py` covering `glm_hetero` and `deepseek_glm_hybrid`)
  pass with zero network access.
- **Live multi-generation evolutionary runs**:
  - **`glm_hetero` (`GLM-5.4` + `GLM-5.3-Flash`)**: 203 of 204 live requests
    settled cleanly across `stage-a-canary-s1`, `stage-a-csi300-s1-3gen` (3
    generations on 30 CSI300 stocks, `72.29%` cache hit rate, evolving
    `cand_0006` `Rank((-Mean((($high-$low)/$close),20)))` to **`w1_pass`**
    out-of-sample), and `stage-a-etf-e1-3gen` / `stage-a-etf-e1-3gen-v2`.
  - **`deepseek_glm_hybrid` (`GLM-5.4` + `deepseek-flash`)**: 186 of 186 live
    requests settled (plus 1 clean ¥0 `HTTP_500` pre-HTTP abort recovery)
    across `stage-a-hybrid-canary-s1` (`24` calls, ¥1.47 CNY),
    `stage-a-csi300-s1-dsflash-3gen` (`75` calls, `78.41%` cache hit rate,
    ¥6.17 CNY conservative), and `stage-a-etf-e1-dsflash-3gen` (`87` calls,
    `79.50%` cache hit rate, ¥7.80 CNY conservative). Verified live DeepSeek API
    balance delta across all 3 hybrid campaigns was **¥1.44 CNY** (`71.77` →
    `70.33 CNY`).
- **Cumulative shared ledger (`.qfh-private/campaign/spend.sqlite3`)**: **928**
  recorded calls (`0` pending), **134.290180 CNY** accounted, **14.633400 CNY**
  reserved, and **51.076420 CNY** unreserved under the unchanged **200.00 CNY**
  ceiling (**32.087843 CNY** used/reserved of the **50.00 CNY** Stage A sublimit).

Earlier pre-overhaul prose-equivalence trials are archived at tag
`archive/formula-matrix-paused-2026-11-26` (`harness/archive/`). The
[November 26 formula-description trial](docs/harness/FORMULA_MATRIX_2026-11-26.md)
compares fixed and adaptive DSH workflows on GLM 5.3 Flash and GLM 5.4 with
maximum effort. The selected inspection supplies both the equation and its
written explanation. The trial checks those against the executed specification
and records model decisions, reviewer findings, machine use and token costs.
The owner paused the campaign after 37 settled Flash calls. The fixed reviewer
withheld its report, the adaptive arm paused before peer review, and both live
GLM 5.4 arms remain unstarted. All local trial services are stopped.

The November 17 [typed-evidence trial](docs/harness/TYPED_EVIDENCE_2026-11-17.md)
uses **GLM 5.3 / maximum effort** on the same frozen 186 BaoStock rows. Completed
fixed/adaptive arms use **17/18 calls** and identical 151-file runtime snapshots.
Named statistic/cohort comparisons, host count references and final settled team
receipts pass independent audits. Fixed retains the baseline; adaptive normalizes
171 scores and corrects the analyst's mistaken warmup-loss expectation.

In that trial the adaptive model prose omits `sqrt(lookback)` from its denominator, although
the executable formula is correct. Its reviewer misses that defect. Its post-run
offline guard caught the exact omission. The complete
clean-report/core checkpoint remains **provisional**. [Earlier semantic-guard
results](docs/harness/SEMANTIC_GUARDS_2026-11-17.md) remain immutable.

**323 offline tests pass.** All four attempts, including a false-positive guard
failure and a local budget stop, total **52 settled calls**, **1,459,650 tokens**,
**67.29% input cache hits** and **14.633000 CNY** conservative exposure. Accounting
is **101.185168 CNY accounted**, **14.090240 reserved** and **84.724592 unreserved**
inside the original 200 CNY. The local historical sublimit was explicitly amended
from 100 to 120 CNY for the final adaptive arm; request and credit caps remain
443 and 10000. This administrative difference is disclosed in the comparison.
All prior ledger rows and reservations are unchanged. Coding Plan estimates are
not incremental invoices or account-quota readings. No further paid trial is scheduled.
See [per-agent work, TPM/RPM, cache and machine measurements](docs/harness/evidence/typed-evidence-2026-11-17/METRICS.md).

Next verify complete definition binding and supervisor assignment consistency,
then close the remaining descriptive-report gate before integrating parent-child
evolution. DSH's root footer remains session-only; the host final receipt includes
all team calls. Reports still live inside compact tool cards and full mobile
workflow acceptance remains open. The [structured-report work](docs/harness/STRUCTURED_REPORT_2026-11-17.md)
and [bounded-completion checkpoint](docs/harness/CHECKPOINT_2026-11-17.md) retain
all earlier failures and successful attempts.

The [earlier verified GLM Flash/BaoStock trial](docs/harness/LIVE_GLM_NATIVE_2026-11-13.md)
passed at **12:12–12:20 Beijing on 13 November**: one supervisor, two workers,
15 actual settled calls, 180,678 tokens and an immutable draft. Both workers
independently executed the frozen specification on all 121 real observations.
The result is **inconclusive**, with model-prose caveats recorded separately.
Input cache hit rate was 57.47%; its independent arithmetic audit passed.
The earlier maximum-effort package passed 249 offline tests.

The [16 November unseen-case comparison](docs/harness/UNSEEN_CASE_2026-11-16.md)
reused 177 BaoStock rows in fixed and adaptive workflows. After submission fixes,
the owner directed an exact-task **GLM 5.3** rerun. Both first-pair arms completed
and retained the original factor; no substantive adaptive factor revision was
demonstrated. A repeat stopped before final review on a connection timeout with
unknown usage. Its reservation is retained, and the final planned control repeat
was not run. See the report for every attempt and
[per-agent measurements](docs/harness/evidence/unseen-2026-11-16/METRICS.md).

The owner subsequently requested **GLM 5.3 at maximum reasoning effort** on the
same case. The guard now enforces the frozen effort on every request. A narrowly
scoped continuation holds the exact old timeout reservation in full and permits
only the named fresh experiments; a new unknown charge still stops dispatch.
The 16384-token attempt failed at its response limit, leading to a fresh bounded
32768-token pair. See [the maximum-effort record](docs/harness/MAX_EFFORT_2026-11-16.md)
for the staged protocol, results and limits; this is not a strict effort-only ablation.
The adaptive arm completed but retained the factor and failed independent prose
review. The fixed control inspected normalization, retained the baseline, then
exhausted its worker request allowance before final review. All 34 new calls settled:
880655 tokens and 9.363500 CNY exposure. The native-log exporter now survives
truncated tool receipts. Accounting at that checkpoint was **40.411908 CNY accounted**,
**14.090240 reserved**, and **145.497852 unreserved** under the original 200 CNY cap.

Use **Settings → Models → Z.ai Coding (China) · guarded research** for the
Coding Plan Pro key. The native `zai-coding-cn` route works with the saved key;
the duplicate Research models panel is removed and light/dark select readability
is repaired. See the [native integration record](docs/harness/NATIVE_MODELS_2026-11-13.md).
The original 401, first team failure and a zero-call package refusal remain recorded.

The owner completed the eighth bounded trial and directed continued modular
work. **This is a development prototype, not production ready or completed Hybrid
v1.** The scheduled DeepSeek run is canceled; the shared ledger now permits only
GLM Coding Plan Pro; the owner explicitly switched the current case to GLM 5.3.
There is no automatic fallback or 18:00 provider switch. The original 200 CNY ceiling and
all reservations remain intact.

The shared-state module now supports review of a completed output, immutable
explanation-only amendments and native DSH supervisor follow-ups. The supervisor
can delegate a targeted repair after a failed review, then request review of the
new version before finalization. A source-derived unit check validates exact scale
relationships and recognized explicit prose equations; it does not prove arbitrary prose. See the
[adaptive review record](docs/harness/FINAL_OUTPUT_REVIEW_2026-11-13.md) and
[earlier module experiments](docs/harness/MODULAR_DEVELOPMENT_2026-11-13.md).

Read the [approved plan](docs/harness/PLAN.md),
[trial guide](docs/harness/INTERACTIVE_TRIAL.md),
[staged data expansion](docs/harness/SAMPLE_EXPANSION_2026-11-13.md), and
[role models / market context design](docs/harness/ROLE_MODELS_AND_CONTEXT.md).
Earlier [DeepSeek trial results](docs/harness/LIVE_SPECIFICATION_TRIAL_2026-11-12.md),
[diagnostic pilot](docs/harness/FIRST_PILOT.md),
[data-source comparison](docs/harness/DATA_SOURCES.md) and deployment evidence
remain unchanged and are not presented as GLM results.

## Current deliverable

- Pinned DSH SDK/runtime 0.2.2rc2 and a native Research data settings/tool plugin.
- **BaoStock** as the anonymous free testing default; iFind and RiceQuant RQData
  adapters remain selectable. One data source per session, no automatic fallback.
  Paid-source credentials are entered in DSH, never in model prompts.
- Persistent data quotas, immutable evidence, exact-query reuse and worker tools
  for daily bars plus entitlement-gated RQData report/disclosure/news metadata.
- An atomic wire guard carrying the original 200 CNY budget forward, preserving
  unknown charges and enforcing each authorized route's admission window. GLM
  Coding Plan also retains a separate bounded subscription-credit reservation.
- Ten real-model diagnostic runs across six workflow variants, 24 new API calls.
  All passed the one known-answer case; collaboration showed no accuracy advantage
  and cost more. Those diagnostics are separate from the interactive trial.
- A guarded DSH chat preset with one supervisor and two native child sessions,
  the native Agent Teams task board, cited worker reports and immutable research
  drafts. See the trial guide for the current live validation status.

The owner reported an official cumulative API charge of **20.35 CNY** on
12 November 2026, superseding the earlier 57.084913 CNY conservative estimate.
That observation is now the billing baseline; subsequent requests add conservative
estimates under the unchanged **200 CNY** ceiling. The raw call history and old
estimates are preserved. The first diagnostic pilot's input cache hit rate was 22.64%.
The interactive-trial export reports each role's token usage, cache hits, TPM/RPM,
tariff-estimated cost and shared-process resource observations separately.
Historically, after the owner trial and eleven GLM module calls, the accounted baseline plus
conservative debits is **23.566904 CNY**, with **5.242880 CNY reserved** and
**171.190216 CNY unreserved**. The module tests consumed 69,923 tokens and a
0.463528 CNY exposure debit. Timing corrections passed in both comparison arms;
units formulas were correct but both final explanations failed semantic review.
Full results and counterexamples are in the development record. The GLM trial's
0.498666 CNY is a conservative exposure debit; 54.60039 prepaid credits is an
upper estimate. Neither is an incremental cash invoice. Full per-role accounting
and every retained failure are in the latest report.

The subsequent [completed-output review package](docs/harness/FINAL_OUTPUT_REVIEW_2026-11-13.md)
made 53 real Flash requests and used 565,131 tokens. Both unit counterexamples are
repaired and the adaptive clean-output control passes. Three token-cap failures and
one false model pass remain recorded; the latter led to explicit prose-unit checks.
Its additional conservative debit was **1.590600 CNY**. Accounting at that checkpoint was
**25.157504 CNY**, **5.242880 CNY reserved**, and **169.599616 CNY unreserved**.
That diagnostic route used low reasoning effort and a 120-request aggregate bound.

Accounting before the maximum-effort retry was **31.048408 CNY** baseline
plus conservative debits, **14.090240 CNY reserved**, and **154.861352 CNY unreserved**.
The reservations include the earlier 401 and the new unresolved connection timeout.
The earlier maximum-effort 32768-token route retained 240 aggregate historical requests and
4000 conservative credits, with a 60 CNY local sublimit inside the unchanged 200 CNY
total. These are local bounds, not provider quota readings or subscription invoices.
The old unknown charge is still fully reserved under the named retry authority;
it has not been reconciled or treated as free. Model-only prose review remains
insufficient for general acceptance; [capability cards](docs/harness/WORKFLOW_CAPABILITY_CARDS.md)
keep the minimal core provisional. The latest bounded delivery route allows 295
aggregate historical GLM attempts, 6000 conservative credits and 80 CNY local
exposure. It has used 261 attempts; neither these caps nor the remaining budget
authorize replay of a closed experiment.

## Local setup and checks

Use Python 3.12, uv, Node and pnpm. From the repository root:

```sh
uv sync --project harness --locked
just harness-check
just harness-test
just harness-ui
```

`harness-ui` installs the local plugin and opens a loopback DSH web service on
port 3080. Use its authenticated bootstrap link printed locally. In Settings →
Research data, select BaoStock, iFind or RQData. Saving a credential sends no
provider request. This setup profile has model providers disabled; guarded live
experiments use the separate SDK runner, as described in [harness/README.md](harness/README.md).
The active unseen-case package uses **`glm-5.3` with maximum reasoning effort**,
with its Coding Plan Pro key in native Models. Earlier diagnostic packages retain
their recorded Flash settings. The guarded profile is `just harness-research-ui --private
.qfh-private --install-plugin`; the adaptive diagnostic additionally requires
`--adaptive-package /operator/prepared-package.json`. Its one-session allowance is
separate from the exhausted fixed pilot, while every request uses the same original
campaign ledger. Package preparation alone sends no provider request. Follow the
[adaptive review record](docs/harness/FINAL_OUTPUT_REVIEW_2026-11-13.md); the
setup-only command remains available.

`just harness-data-plan` prints the tiny initial data test without contacting a
provider. Execution requires the explicit `--execute` argument. The current pilot
is one stock, three dates and unadjusted close only. Paid-source allowances remain
one query each; BaoStock's recorded failed attempts and successful retry are counted
in its separate allowance. Exact completed queries reuse local evidence.

All harness runtime homes, keys, raw responses and data stay in ignored
`.qfh-private/`. Use external-volume cache/runtime paths on storage-constrained
machines. No normal check/test target contacts a model or market-data provider.

## Previous implementation and deployment

The existing `packages/`, original [v2.1 plan](docs/QFR-Implementation-Plan-v2.1-EN.html)
and phase documents are retained as historical QFR work. The harness does not wrap
that entire orchestration stack. Read the [preserved deployment evidence](docs/harness/LEGACY_EXPERIMENTS.md)
for real generations, failures, resource measurements and scientific acceptance
limits. Old PRs 14–19 were closed without merging; their branches are preserved.
Legacy commands (`just check`, `just test`, Compose operations) still apply to that
code; the harness has separate dependency and test targets.

## License and use

Copyright (c) 2026 Ziwei Huang. Project-owned code is open source under the
standard [MIT License](LICENSE), including commercial use, modification and
redistribution subject to its copyright and permission-notice requirements.
There is no separate personal-trading exception or commercial-license restriction.

[Third-party materials retain their own licenses](THIRD-PARTY-NOTICES.md),
including DeepSeek Harness's MIT copyright and permission notice. Market-data
access and redistribution remain subject to each provider's terms.
See the [licensing record](docs/LICENSING_REVIEW.md) for scope and package checks.
