# Formula-description checkpoint on the frozen BaoStock case

The November 17 adaptive arm computed the normalized factor correctly and left the square root of the return lookback out of its written definition. The model reviewer approved that report. The calculation and the review outcome are preserved in the [original experiment](TYPED_EVIDENCE_2026-11-17.md).

In the new trial, each selected inspection supplies an executable specification hash, the rendered equation and a plain-language description. The released report must carry the same receipt. For a normalized candidate the denominator is the product of the sample standard deviation of the trailing one-observation returns and the square root of the return lookback. The volatility window and return lookback can differ. A separate audit decodes the equation and prose and checks their operands against the stored specification. Research agents supply the proposed change, evidence and interpretation. The harness checks several explicit equation and denominator constructions in their prose. Other wording still requires semantic review.

Before dispatch, an offline sweep checked 1,292 specifications covering both signs, every supported integer lookback, every supported volatility window or no normalization, and two eligibility filters. Removing the square-root term from the description caused all 1,216 normalized cases to fail the independent audit. [Formula sweep](evidence/formula-2026-11-26/FORMULA_GRID.json)

## Trial design

Each native DSH session received the identical owner prompt and frozen input. The panel contains 62 observed closes for each of three China A-share symbols from May 6 through July 31, 2026. Fixed workflow requires analysis, design and review in order. Adaptive workflow lets the supervisor choose assignments and follow up on review findings, within the same per-arm request and output limits. The analysis uses a known case and descriptive scores. It has no holdout or return-performance test. [Frozen design](evidence/formula-2026-11-26/DESIGN.json) · [Protocol](evidence/formula-2026-11-26/PROTOCOL.md)

The DSH build predates GLM 5.4. In the first local rehearsal, the model picker displayed Max while the native adapter omitted the wire setting. The guard refused the request before forwarding it. The corrected model profile declares its supported effort levels and Zhipu request format. The next synthetic DSH session sent 26 of 26 requests with maximum effort and enabled thinking across supervisor and child sessions. [Native adapter evidence](evidence/formula-2026-11-26/GLM54_NATIVE_OFFLINE.json)

All four live arms use the China GLM Coding Plan. Flash token estimates use its published CNY tariff. GLM 5.4 uses the published GLM 5.3 tariff as a proxy pending a model-specific tariff. We preserve the more conservative admission ledger for the original ¥200 ceiling. The starting amounts were ¥101.185168 accounted, ¥14.090240 reserved and ¥84.724592 available. [Model and price basis](FORMULA_MATRIX_MODEL_BASIS_2026-11-26.md) · [Ledger baseline](evidence/formula-2026-11-26/BASELINE.json)

## Outcomes at the owner’s pause

The operator closed admission to all providers at **10:27 Beijing on November 27** (21:27 New York on November 26). One supervisor request was already in flight. It settled normally. DSH received a local refusal on its next attempt and stopped. Both trial servers exited with code 0. The operator lock was free, and no trial watchers, project listeners or pending model requests remained. [Shutdown verification](evidence/formula-2026-11-26/SHUTDOWN.json)

| Arm | Requests | Tokens | Estimated token cost | Outcome |
|---|---:|---:|---:|---|
| GLM 5.3 Flash fixed | 17 | 514,411 | ¥0.396524 | Reviewer withheld the report. The designer selected normalized scores while claiming to retain raw scores. It also cited baseline mean-score signs for the normalized candidate. |
| GLM 5.3 Flash adaptive | 20 | 769,494 | ¥0.513113 | Designer adopted normalization and changed 171 scores. The saved formula and adoption narrative agree. Paused before independent peer review and release. |
| GLM 5.4 fixed | 0 | 0 | ¥0 | Paused before live start. |
| GLM 5.4 adaptive | 0 | 0 | ¥0 | Paused before live start. |

The first arm contains a correctly withheld inconsistent candidate. Its final visible supervisor message explained both defects. In the second arm, two findings submissions were rejected because the digit guard interpreted valid stock identifiers as copied measurements. Separately, a disclaimer about improved signal strength triggered the measured-comparison diagnostic. These errors consumed worker turns. The final candidate had 171 changed scores, and neither arm released a report. The host’s formula passed independent inspection in both arms. End-to-end live verification of the released formula and the comparison with GLM 5.4 remain open. [Fixed semantic audit](evidence/formula-2026-11-26/formula-53flash-fixed/SEMANTIC_REVIEW.json) · [Adaptive semantic audit](evidence/formula-2026-11-26/formula-53flash-adaptive/SEMANTIC_REVIEW.json)

All **37 live requests settled**, consuming **1,283,905 tokens**. The cache-aware published-price equivalent is **¥0.90963696**. The conservative ledger charged **¥1.560329** for these requests. It now shows **¥102.745497 accounted**, **¥14.090240 historically reserved**, and **¥83.164263 available** inside the original ¥200 cap. The hashes of all 501 pretrial call records matched the initial snapshot. The model and effort on each paid request, returned model, per-role usage, native tool activity, resource windows and artifact hashes are recorded. [Per-role measurements](evidence/formula-2026-11-26/METRICS.md) · [Independent token-cost audit](evidence/formula-2026-11-26/TOKEN_COST_AUDIT.json) · [Ledger reconciliation](evidence/formula-2026-11-26/RECONCILIATION.json)
