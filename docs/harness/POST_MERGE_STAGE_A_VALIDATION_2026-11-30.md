# Post-merge Stage A comprehensive validation

Both model setups completed the three-generation CLI benchmark and the live browser round trip. Each browser displayed the evaluator's released W1 verdict for its own approved publication. The four campaigns settled 325 calls for CNY 27.718045. The hybrid browser uncovered a W0 feedback defect and verified its repair. The workflow is ready for a controlled pilot on fresh Stage B data. These runs provide no basis for promoting a factor from the frozen Stage A sample.

## Scope and evidence

The baseline is the merged tree at `5346a51`. The validation branch applies the integration fixes at `e4e2af6`. The comparison matches the November 27 CSI300 run on frozen 30-stock `csi300_s1` panel, protocol ID and generation count. Metric definitions, admission rules and role temperatures changed between runs. The historical ETF snapshot was excluded from this comparison because its adjustment defect is documented. No fresh market data was requested.

Command logs, read-only extracts of the spend ledger, the browser trace and screenshots are under `.qfh-private/postmerge-5346a51/`. Per-campaign inputs and results are under `.qfh-private/evo-campaigns/postmerge-5346a51-*/`. Wire bodies, relay credentials and private evaluator documents stay in those directories.

## 1. Integration review

| Boundary | Implementation inspected | Finding and verification |
| --- | --- | --- |
| Publication and evaluation | `qfh_evo/archive.py::publish_approved`, `ipc.py::OutboxManifest`, `evaluator.py::poll_once` and `_selection_evidence` | Publication commits the manifest before atomic delivery. The evaluator binds the filename to the candidate, validates the bounded regular file and quarantines invalid submissions. Fixed a second read path used to count pending selections across campaigns. It now applies the same bounded reader and strict parser and excludes publications already terminally quarantined. |
| Confirmation statistics | `evaluator.py::_evaluate_one`, `qfr_core/metrics/stats.py::selection_statistics` | A W1 factor pass admits the candidate to private W2 evaluation. Disjoint, dated holding cohorts from the two windows supply multiple-testing evidence. Peers match cohort dates and the numerical kernel. Adaptive CSCV uses finite common observations. The Newey–West calculation breaks lag products at the embargo. Library correlation and the deflated Sharpe gate run on the owner side. |
| Research release | `protocol_card.py::build_public_protocol_card`, `daemon.py::_development_feedback` | Both public gate namespaces are W1-only. Fixed the first candidate inspection to synchronize released feedback before reading its tier. The RPC checks the released file's candidate, AST, protocol, tier and original flags and suppresses unverifiable flags, including legacy mixed-window flags. Routine polling has no holdout unlock. |
| Roles and browser tools | `daemon.py::session_of` and `ROLE_OPERATIONS`, `dsh-plugin/evo.js` | Fixed a race between simultaneous first tool calls in the same DSH Web chat. Root registration and consumption of its single claim are atomic within the daemon. Workers can submit, critics can review, and the orchestrator can publish. Added an opt-in public protocol card to the archive tool and corrected its description of DSL validation quotas. |
| Bounded research | `bounded_workbench.py::evaluate_w0_bounded`, `_prefix_no_lookahead_check`, `daemon.py::_precritic_screen` | The ledger accounts for distinct AST, sign and horizon across worker, generation and campaign quotas (6, 24 and 72). Five spaced truncation probes use the protocol tolerance. Release-policy rounding is applied to W0 diagnostics. The host records its numerical screen and gates Critic dispatch and publication on the result. |
| Process pairing | `supervisor.py::run_supervised`, `ui.py::prepare_ui_session`, `evaluator.py::build_campaign_evaluator` | The CLI supervises the independent evaluator and performs a final drain. The Web launcher and standalone evaluator derive the same IPC root and snapshot binding from the private root, campaign ID and dataset. The offline planted browser control reached a terminal reply with two subagents, publication and a clean drain. |

The focused evaluator, model-facing, archive and W0 regression selection passed 50 tests. An existing invalid-filename fixture now uses a distinct candidate number so it can coexist with the valid file on case-insensitive filesystems. The statistical decisions and thresholds are unchanged from the merged baseline.

## 2. Offline verification

| Command | Result |
| --- | --- |
| `just check` | Passed. Ruff formatting covered 221 files, mypy checked 62 source files, all four import contracts held, generated schemas/cards matched Git, and the license audit passed. |
| `just harness-check` | Passed. Ruff checked the harness and verified formatting of 44 files. The four plugin files passed Node syntax checks and licenses passed. |
| `for f in harness/dsh-plugin/*.js; do node --check "$f" || exit 1; done` | Passed all four files. |
| `just test` (root pytest) | 954 passed, 54 skipped, one warning, 27.93 s. The skips require PostgreSQL integration credentials (45) or registry migration credentials (9). The warning concerns Starlette's HTTPX test client. |
| `just harness-test` | 240 passed in 55.60 s. |
| `just harness-evo-smoke` | Both profiles passed with two generations, two publications, two official trials, 29 scripted calls each and successful final drains. |
| `just harness-research-ui --profile glm_hetero --dataset csi300_s1 --campaign-id postmerge-dry-0 --dry-run` | Passed. The dry run opened no ledger and read no credentials. |
| `just harness-research-ui --profile deepseek_glm_hybrid --dataset csi300_s1 --campaign-id postmerge-dry-1 --dry-run` | Passed with the same isolation. |

The macOS run used the installed locked environments offline and a case-sensitive temporary volume for filename tests. The native scripted browser control recorded 243 WebSocket frames and 14 scripted calls. The pre-test and post-test ledger extracts had identical hashes for all 1,237 existing call rows and original configuration rows. Stage A exposure remained CNY 59.078753 and the pending count was zero.

During the hybrid browser campaign, paid dispatch paused for two further repairs. Commit `2f55ae0` adds an append-only cumulative ceiling. Commit `7be78b4` exposes the host's existing numerical admission verdict alongside W0 tool diagnostics. The full offline check on those commits passed 244 harness tests in 55.88 s and 954 root tests in 28.70 s (the same 54 skips and one warning). Both `just` check targets, both native smoke profiles and both UI dry runs passed again. There were 299 settled incremental calls before and after that verification and zero pending.

## 3. Matched live CLI campaigns

The two campaigns ran serially through `just harness-evo`, with `--dataset csi300_s1 --generations 3 --sublimit-cny 109.078753`. The profile and campaign ID were the only command-line differences. The evaluator ran in its own process throughout. An archive submission counts once at its host screen. Dead ends are separately logged worker decisions. The two counts use different denominators.

| Profile | Generation | W0 trials | Dead ends | Submitted | Host pass | Critic approve / reject | Published | W1 passed | Owner W2 confirmed |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |
| GLM | 1 | 6 | 4 | 2 | 0 | 0 / 0 | 0 | 0 | 0 |
| GLM | 2 | 6 | 5 | 1 | 1 | 1 / 0 | 1 | 1 | 0 |
| GLM | 3 | 5 | 0 | 2 | 2 | 1 / 1 | 1 | 0 | 0 |
| Hybrid | 1 | 6 | 5 | 1 | 0 | 0 / 0 | 0 | 0 | 0 |
| Hybrid | 2 | 9 | 7 | 1 | 0 | 0 / 0 | 0 | 0 | 0 |
| Hybrid | 3 | 9 | 4 | 2 | 1 | 1 / 0 | 1 | 0 | 0 |

GLM blocked 2/5 submitted candidates (40%) before the Critic. Both failed the W0 significance, fold consistency and RankIC IR bars. A generation 3 tool response carried the released W1 pass for `cand_0003`, and the archive recorded it as the repair parent of `cand_0004`. Five candidates occupied four behavioral niches. The marked owner confirmation window was entered once. The official ledger and feedback files agreed on both publications.

Hybrid blocked 3/4 submissions (75%). Its four candidates occupied three behavioral niches. The Critic approved a repair in generation 3. It was published and rejected at W1, so it never entered confirmation. There was no fourth generation to check feedback consumption. All three CLI publications matched the original committed bytes, the responsible Critic session, the owner-evidence hash and the W1-only released report. Both evaluators reported ready, stayed alive and drained successfully. Neither run recorded an invalid manifest, evaluation failure or holdout file.

### Cost, latency and historical comparison

| Run on CSI300 S1 | Calls | Input / output tokens | Input cache hit | Guard call p50 / p95 (s) | Campaign wall (s) | Guard charge (CNY) |
| --- | ---: | --- | ---: | --- | ---: | ---: |
| GLM, November 27 R2 | 73 | 1,485,555 / 89,094 | 72.002% | 10.23 / 86.69 | 1,152.80 | 5.078325 |
| GLM, post-merge | 69 | 1,426,964 / 79,486 | 76.712% | 5.75 / 77.94 | 962.89 | 4.818609 |
| Hybrid, November 27 R2 | 87 | 2,035,347 / 119,236 | 81.378% | 6.31 / 78.07 | 1,125.89 | 7.340410 |
| Hybrid, post-merge | 89 | 2,218,656 / 113,409 | 85.278% | 8.01 / 50.13 | 1,042.93 | 7.209352 |

Campaign wall time comes from the runner. Guard latency runs from SQLite reservation to settlement, including streaming. Cache hit is cached input tokens divided by all input tokens. The current GLM generation times were 130.79, 317.68 and 513.71 s. Hybrid took 156.97, 432.00 and 453.35 s.

| November 27 R2 generation sequence, 1 / 2 / 3 | W0 trials | Submissions | Publications | Historical W1 passes |
| --- | --- | --- | --- | --- |
| GLM | 12 / 11 / 9 | 3 / 1 / 3 | 2 / 0 / 2 | 0 / 0 / 2 |
| Hybrid | 12 / 12 / 12 | 2 / 3 / 2 | 1 / 2 / 0 | 0 / 1 / 0 |

Both current runs used fewer W0 trials and completed faster than their respective R2 runs. Historical pre-Critic decisions and niche counts are incomparable under the revised gates and niche definitions. All 160 historical wire bodies omitted temperature. The present sample contains one campaign per profile, with different model-chosen hypotheses and call counts. It provides no causal ranking of the worker models. [November 27 comparison](STAGE_A_FINAL_REPORT_2026-11-27.md)

### Live role and credential checks

| CLI run | Orchestrator | Factor Worker | Critic |
| --- | --- | --- | --- |
| GLM | 22 × glm-5.4, 0.2, OpenAI | 40 × glm-5.3-flash, 0.3, OpenAI | 7 × glm-5.4, 0.1, OpenAI |
| Hybrid | 21 × glm-5.4, 0.2, OpenAI | 63 × deepseek-flash, 0.3, Anthropic | 5 × glm-5.4, 0.1, OpenAI |

The figures use each actual request body, its digest and the associated session. Both transports streamed responses. All 158 wire digests matched and all responses had HTTP 200. The two credential references in each DSH store and sampled child environment held the same loopback-only key (prefix `sk-qfh-evo-`). The store mode was 0600. Across 300 GLM and 333 hybrid DSH observations, taken over three DSH processes per campaign, the sampler found no upstream credential. The final scan of 321 GLM and 397 hybrid files, including decompressed DSH chat transcripts and launch logs, found no match. Both runs had zero remaining campaign processes after shutdown.

## 4. Interactive browser verification

Playwright drove an installed Chrome browser at a native DSH loopback invitation. It typed into the composer, clicked Send, observed streamed responses, opened the Team and tool activity views and captured the final rendered answer. A separate evaluator joined each campaign's dataset and IPC directories before the UI started. The UI command was `just harness-research-ui --private .qfh-private --dataset csi300_s1 --campaign-id ID --profile PROFILE --sublimit-cny 109.078753 --port PORT --install-plugin`. Its paired process ran the same `python -m qfh_evo.evaluator` entry point as `just harness-evo-eval`, with `--daemon`, followed by a final `--once` drain. The chat never submitted tool actions through a direct HTTP client.

**GLM.** Chrome showed a workspace sidebar, the `qfh-research` preset, the guarded GLM model selector and a usable composer after 2.52 s. The operator's first prompt inspected the public card and spawned two workers. They evaluated four W0 tuples. The only submission failed the host significance bar. A second generation in that chat used four further tuples and produced one eligible repair. A genuine Critic approved it and the root published `cand_0002`. A fresh read-only chat turn called the archive and candidate tools and rendered `w1_pass` and an empty flag list. The owner ledger recorded entry to W2 and no confirmation. Both archive candidates occupied the same behavioral niche.

The three GLM turns took 130.75, 218.78 and 15.31 s from Send to terminal response. The network observer recorded 10,767 WebSocket events and no console errors, page errors, failed requests or external browser requests. A local 303 was the invitation redirect. The native Team view and the archive identified four Factor Worker sessions and a Critic under one root. Wire inspection matched 47/47 requests (19 root at 0.2, 25 GLM worker requests at 0.3, three requests from the Critic at 0.1). The final credential scan covered 133 live DSH observations and 254 files, with zero upstream-key matches. After interrupting the Web command, the independent evaluator exited 0 and its final drain succeeded. The first launch had failed before any browser prompt or paid call when uv tried to sync against an incomplete offline cache. The successful launch used the installed environment with `UV_NO_SYNC=1`. Both startup records are retained.

Private screenshot paths are relative to `.qfh-private/postmerge-5346a51/postmerge-5346a51-ui-glm/`. `turn-loaded.png` shows the composer and model, `turn-team-list.png` the workers, `repair-tools.png` the research and publication tools, and `followup-final.png` the rendered W1 receipt. The same directory contains per-turn browser network/console summaries and evaluator supervision.

**Hybrid before the W0 feedback repair.** The first four browser generations opened 5, 5, 5 and 6 W0 trials. The team submitted one candidate in generation 2. It failed the host screen. The archive had no eligible submission for a Critic. The team restored the original chat from the workspace sidebar for generation 4, with its first three turns visible. All four completed generations, including their unsuccessful selections, are retained.

Replay of the unchanged W0 predicate on the 21 completed tuples found four eligible, unsubmitted looks. All four appeared in model-visible dead-end lessons. Three had been rejected by workers for fold consistency and one for an advisory crowding flag. The public all-fold indicator requires four positive folds, while the configured host bar admits three positive folds out of four. The screen previously appeared only at submission. The repair returns its verdict and failed-bar names with fresh and cached W0 evaluations. It changes no measurement, threshold, tuple quota or Critic authority. The continuation prompt asked the workers to reconsider their own public lessons and use that verdict. It supplied no formula, identity, horizon, sign or sealed information.

**Hybrid after the repair.** Chrome reopened the same chat on the updated guard and research host. Before sending, the browser confirmed the four prior completed turns were visible. Generation 5 re-evaluated three earlier tuples under new worker sessions. The actual DeepSeek tool responses contained two host passes and one failure. One candidate was submitted. Its verdict exactly matched the archive. A real GLM Critic approved it, the orchestrator published it, and the evaluator released W1. A dedicated subsequent browser turn obtained `w1_pass` and an empty flag list for the campaign-local `cand_0002`. Its owner-only W2 evaluation did not confirm. No sixth generation was needed. The campaign recorded 24 completed W0 rows and 21 distinct statistical tuples. Same-worker cache reuse was covered offline.

| Hybrid browser generation | W0 rows | Dead ends | Submitted | Passed host screen | Published | Time from Send to completion |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 5 | 5 | 0 | 0 | 0 | 143.26 s |
| 2 | 5 | 4 | 1 | 0 | 0 | 158.51 s |
| 3 | 5 | 5 | 0 | 0 | 0 | 193.88 s |
| 4 | 6 | 6 | 0 | 0 | 0 | 168.77 s |
| 5 | 3 | 1 | 1 | 1 | 1 | 345.10 s |

The hybrid composer was usable in 2.54 s on initial load. The receipt turn took 12.82 s. Across three browser attachments, Chrome recorded 167 local HTTP 200s, three invitation redirects and 33,342 WebSocket events, with zero console or page errors, failed requests or external browser requests. All 120 model requests returned HTTP 200. Of these, 40 used the GLM root at 0.2, 76 the DeepSeek worker at 0.3 via Anthropic Messages and four the GLM Critic at 0.1. The owner digest, committed manifest, attributed approval, on-disk feedback and real UI tool results agreed. Every evaluator attachment completed its final drain.

The GLM and hybrid `browser-evidence.json` indexes contain hashes for 24 and 50 screenshots respectively. Under `.qfh-private/postmerge-5346a51/postmerge-5346a51-ui-hybrid/resumed-after-budget/`, `gen5-restored-chat.png` shows the restored conversation, `gen5-team-list.png` the native team board, and `followup-final.png` the operator's W1 receipt. The native UI shows a generic “Workspace Write” label even for the guarded preset. The GLM receipt also volunteered public W0 annotations on a W1-only question. Neither browser rendered private confirmation details.

Across the hybrid browser restarts, 450 DSH process observations and 596 files passed the credential checks. In total, the four campaigns accounted for 1,216 observations over 10 DSH process IDs and 1,568 files. Every sampled credential store was mode 0600 and contained only a campaign relay. There were no denied environment reads, upstream-key matches or surviving campaign DSH, evaluator or host processes at the final check. The private `credentials-final.json` records coverage by campaign.

## 5. Budget and ledger reconciliation

All four campaigns together settled **325 calls for CNY 27.718045**, leaving **CNY 22.281955** of the authorized CNY 50.00 increment. The GLM setup used CNY 7.316819 and the hybrid setup used CNY 20.401226. The table uses settled guard charges at configured rates. Provider cash invoices were not collected.

| Campaign | Model | Settled calls | Input tokens | Cached input | Output tokens | Charge (CNY) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| GLM CLI | glm-5.3-flash | 40 | 676,629 | 557,568 | 10,928 | 0.720341 |
| GLM CLI | glm-5.4 | 29 | 750,335 | 537,088 | 68,558 | 4.098268 |
| Hybrid CLI | deepseek-flash | 63 | 1,533,600 | 1,393,792 | 51,577 | 3.479816 |
| Hybrid CLI | glm-5.4 | 26 | 685,056 | 498,240 | 61,832 | 3.729536 |
| GLM Web | glm-5.3-flash | 25 | 157,650 | 101,056 | 7,643 | 0.188222 |
| GLM Web | glm-5.4 | 22 | 488,009 | 408,576 | 22,372 | 2.309988 |
| Hybrid Web | deepseek-flash | 76 | 880,671 | 765,696 | 43,188 | 2.106846 |
| Hybrid Web | glm-5.4 | 44 | 2,540,525 | 2,280,192 | 57,683 | 11.085028 |
| **Total** | | **325** | **7,712,475** | **6,542,208** | **323,781** | **27.718045** |

GLM Web settled CNY 2.498210 at 78.932% cache hit, with guard call p50/p95 of 5.52/31.45 s. Hybrid Web settled CNY 13.191874 at 89.030% cache hit, with p50/p95 of 6.27/35.37 s. It required five generations and carried the earlier conversation into each resumed turn. Its 1,427.86 s from first reservation to final settlement includes the pause for offline repairs. The GLM interval was 372.62 s.

| Shared ledger measure | Before | After |
| --- | ---: | ---: |
| All calls / Stage A calls | 1,237 / 699 | 1,562 / 1,024 |
| Pending calls | 0 | 0 |
| Stage A settled charge (CNY) | 58.535593 | 86.253638 |
| Stage A settled plus unresolved (CNY) | 59.078753 | 86.796798 |
| Global effective settled charge (CNY) | 161.281090 | 188.999135 |
| Global unresolved reservations (CNY) | 14.633400 | 14.633400 |
| Global effective exposure (CNY) | 175.914490 | 203.632535 |
| Effective global ceiling (CNY) | 200.000000 | 226.000000 |
| Global unreserved balance (CNY) | 24.085510 | 22.367465 |

Revision 4 enabled the two requested providers. Revision 5 acknowledged only the specified historical unknown call and retained its CNY 0.543160 exposure. On the pause after hybrid Web generation 4, all 299 new calls were settled, and global headroom was CNY 1.859923. Owner-authorized revision 6 raised the shared ceiling to CNY 226.000000. The first resumed request reserved CNY 1.973360, exceeding the original headroom by CNY 0.113437. The guard kept the independent Stage A ceiling at CNY 109.078753 for every live turn. Two historical unknowns remain in the full ledger. This round produced zero unknowns, pending calls or orphaned reservations.

The pre/post digest of the 1,237 original call rows is `740d3de4ef549466bd214ab635a3020bd1bb3fd768585fc9fa9c668083094463`. The original config-row digest is `ae4ddae8c291dd0814929f292633d66ef07e68d354a36f36f63356f2b20e835d`. SQLite integrity checking passed. Private `ledger-pre.json`, `ledger-after-offline.json`, `ledger-before-ceiling.json`, `base-amendment.json` and `ledger-after-all-paid.json` preserve the checkpoints. The combined hash of the 36 snapshot files under the two frozen dataset snapshot trees matched across live validation.

Replay of reservations and settlements found peak round exposure of CNY 29.736501 and peak cumulative Stage A exposure of CNY 88.815254. At most two requests were reserved concurrently. The lowest global headroom under the founding ceiling was CNY 0.283339. Each reservation matched the controls in force and settled within its bound. `budget-peaks-final.json`, `final-rollup.json` and `ledger-post-round-audit.json` contain the independent checks. At close, provider admission remained at the explicitly requested revision 4, enabling `glm_coding` and `deepseek`. All campaign and monitoring processes had stopped.

## 6. Stage B readiness

**The guarded research workflow is ready for a controlled Stage B pilot on fresh data.** Both CLI profiles completed three generations with an independent evaluator. Both real browser profiles displayed the W1 receipt for a candidate that went through a genuine Critic and a verified publication. Across the four runs, five candidates reached official evaluation, three passed W1 and entered confirmation, and none confirmed. Routine polling produced no holdout artifacts. These spent Stage A looks cannot support factor promotion or guide Stage B candidate, operator or prompt choices.

The comparative evidence is strongest for transport, attribution, custody of feedback and spending controls. The sustained hybrid conversation showed how context length affects the cost of a single reservation. The new screen was exercised live in the resumed hybrid browser only. Earlier GLM and CLI runs used the preceding tool response. The observations do not estimate its causal effect on candidate quality. The ledger had no promoted library for these campaigns, so the nonempty-library path has offline coverage only. PostgreSQL-backed integration remains unverified on this host. Stage B still needs new versioned point-in-time data and a fresh confirmatory epoch.
