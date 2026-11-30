# Stage A Final Campaign Report & Production-Readiness Gap Analysis (2026-11-27)

> **Hygiene & Accounting Notice (corrected 2026-11-30):** All metrics below come directly from `.qfh-private/campaign/spend.sqlite3`, `.qfh-private/evo-campaigns/*/` (`research/archive.sqlite3`, `research/w0_trials.sqlite3`, `eval_owner_private/`), and verified DeepSeek API wallet balance queries. `W3` **was** computed in Stage A. The evaluator of that period evaluated the holdout window for every published candidate, whatever its `W1` and `W2` outcome, and stored the result under `W3_HOLDOUT_OWNER_ONLY` in the owner-private evidence file. All 29 evidence files of the 11 runs carry that block, including the 17 from the post-fix reruns. No `W3` value was released to research: `ipc/feedback/` holds enum tiers and flags only and had **0** `W3` leaks across all 11 runs. This report contains no `W3` value. The window `2025-12-01..2026-10-30` is retired from future confirmatory claims ([decision record](../decisions.md#retired-holdout-window-and-frozen-cn_etf_e1)).
>
> **Corrections made on 2026-11-30**, after two independent post-Stage-A reviews:
> 1. This notice. The earlier text said that `W3` was not evaluated in the reruns.
> 2. Dataset provenance and data caveats: new Section 2.3, and Section 5 row 2. The campaigns did not use BaoStock or EastMoney data.
> 3. Section 3: the all-run `W0` evaluation count of `deepseek_glm_hybrid` is `154`, not `179`.
> 4. Section 4.1: one sign orientation for every RankIC, IR and NW $t$ value. Only the IR and NW $t$ of the one `sign=-1` candidate change sign.
> 5. Sections 4.1, 4.2 and 6: the recommendations that chose a Stage B base factor by its `W2` result are withdrawn.
> 6. Section 5 row 6: the long-only reference backtest already blocks limit-up buys and limit-down or suspended sells.
> 7. Section 2.2: one call recorded as `aborted_pre_http` was in fact dispatched.
> 8. Section 2.2: the Stage A guard of that period did not consult the ledger's provider-admission records, and the `65.00 CNY` sublimit existed only in `configs/evo/roles.yaml`. Both money caps held. A live run now needs an append-only Stage A authority record in the ledger ([decision record](../decisions.md#2026-11-30--post-stage-a-systems-hardening)).
>
> The `W1` and `W2` values in Section 4 are spent looks at those windows of `csi300_s1` and `cn_etf_e1`. Do not use them to choose candidates, operators or prompts for Stage B.

---

## 1. Executive Summary & Post-Review Architecture Verification

Following the 9 PR #22 Codex review fixes (`8d15961`..`acf18a7`, notably out-of-process `IndependentEvaluator`, atomic `W0` quota reservation, post-dispatch guard accounting, version-bound evaluator ledgers, and atomic recoverable feedback IPC), we amended the Stage A conservative sublimit from `50.0 CNY` to `65.0 CNY` inside the unchanged `200.0 CNY` global ceiling and executed a **complete 2×2 matched rerun matrix** across both profiles (`glm_hetero` and `deepseek_glm_hybrid`) and both frozen datasets (`csi300_s1` and `cn_etf_e1`, 3 generations each).

### Post-Fix Runtime Invariants (`stage-a-r2-*`, 4 Campaigns)
| Invariant | Verified Outcome |
|---|---|
| **API Transport Reliability** | **309 / 309** requests `settled` (**100.00%**), `0` `pending`, `0` `unknown`, `0` `aborted_pre_http` |
| **Decoupled Out-of-Process Evaluator** | `IndependentEvaluator` (`--daemon --poll-interval-seconds 0.25`) evaluated **17 / 17** published survivors cleanly between generations (`pending = 0` on every run) |
| **Version & Protocol Binding** | **17 / 17** `official_trial_ledger.sqlite3` rows & `owner_evidence` files bind `protocol_version = 1` and `evaluator_code_version = qfh-evo-evaluator/0.1.0+692806ae0e7b` |
| **Atomic W0 Quota Enforcement** | **129 / 129** `w0_trial_ledger` rows have `state = 'completed'`; per-worker max = `6` (`<= 6`), per-generation max = `12` (`<= 24`) |
| **Research ↔ Evaluator Firewall** | `w3_leaks = []` across all 11 campaigns; AST & clean-subprocess checks confirm `qfh_evo.runner`, `daemon`, and `ui` never import `qfh_evo.evaluator` or open `zones.full` |
| **Out-of-Sample Yield Improvement** | Post-fix 2×2 reruns produced **9 `w1_pass`** survivors out of 17 published (**52.9% `W1` pass rate**), up from **1 `w1_pass`** across all 7 pre-fix campaigns |

---

## 2. Complete Stage A Campaign Inventory & Accounting

### 2.1 All 11 Live Stage A Runs (7 Pre-Fix + 4 Post-Fix Reruns)

| Campaign ID | Phase | Dataset | Profile | Gens | Calls (`settled` / other) | Cache Hit | Input / Output Tokens | Conservative CNY | `W0` Evals / Dead Ends | Cands (Pub → `w1_pass`) |
|---|---|---|---|---:|---|---:|---:|---:|---:|---|
| `stage-a-canary-s1` | Pre-fix | `csi300_s1` | `glm_hetero` | 1 | 25 (`25` / 0) | 59.22% | 426,569 / 26,141 | ¥1.460116 | 12 / 4 | 4 (`0` → `0`) |
| `stage-a-csi300-s1-3gen` | Pre-fix | `csi300_s1` | `glm_hetero` | 3 | 75 (`75` / 0) | 72.29% | 1,672,464 / 112,108 | ¥6.449542 | 31 / 14 | 8 (`1` → **`1`**) |
| `stage-a-etf-e1-3gen` | Pre-fix | `cn_etf_e1` | `glm_hetero` | 3 | 49 (`49` / 0) | 67.57% | 944,848 / 87,750 | ¥3.890731 | 21 / 6 | 5 (`2` → `0`) |
| `stage-a-etf-e1-3gen-v2` | Pre-fix | `cn_etf_e1` | `glm_hetero` | 3 | 55 (`54` / 1 unk) | 65.93% | 1,178,163 / 69,605 | ¥4.303940 | 26 / 11 | 8 (`3` → `0`) |
| `stage-a-hybrid-canary-s1` | Pre-fix | `csi300_s1` | `deepseek_glm_hybrid` | 1 | 24 (`24` / 0) | 77.43% | 418,730 / 22,305 | ¥1.466222 | 12 / 7 | 2 (`0` → `0`) |
| `stage-a-csi300-s1-dsflash-3gen` | Pre-fix | `csi300_s1` | `deepseek_glm_hybrid` | 3 | 75 (`74` / 1 abort, see 2.2) | 78.41% | 1,704,049 / 117,385 | ¥6.174282 | 36 / 22 | 7 (`2` → `0`) |
| `stage-a-etf-e1-dsflash-3gen` | Pre-fix | `cn_etf_e1` | `deepseek_glm_hybrid` | 3 | 87 (`87` / 0) | 79.50% | 2,063,084 / 121,629 | ¥7.799850 | 35 / 13 | 6 (`4` → `0`) |
| **`stage-a-r2-csi300-s1-glm-3gen`** | **Post-fix** | `csi300_s1` | `glm_hetero` | 3 | **73** (`73` / 0) | 72.00% | 1,485,555 / 89,094 | ¥5.078325 | 32 / 13 | 7 (`4` → **`2`**) |
| **`stage-a-r2-etf-e1-glm-3gen`** | **Post-fix** | `cn_etf_e1` | `glm_hetero` | 3 | **67** (`67` / 0) | 72.53% | 1,477,675 / 113,553 | ¥5.966431 | 26 / 11 | 8 (`5` → **`3`**) |
| **`stage-a-r2-csi300-s1-hybrid-3gen`** | **Post-fix** | `csi300_s1` | `deepseek_glm_hybrid` | 3 | **87** (`87` / 0) | **81.38%** | 2,035,347 / 119,236 | ¥7.340410 | 36 / 20 | 7 (`3` → **`1`**) |
| **`stage-a-r2-etf-e1-hybrid-3gen`** | **Post-fix** | `cn_etf_e1` | `deepseek_glm_hybrid` | 3 | **82** (`82` / 0) | 75.71% | 2,105,262 / 151,472 | ¥8.605744 | 35 / 12 | 9 (`5` → **`3`**) |

### 2.2 Cumulative Ledger & Verified Official Wallet Accounting

- **Shared Ledger (`.qfh-private/campaign/spend.sqlite3`)**:
  - **Immutable Cumulative Ceiling**: `200.000000 CNY` (`200,000,000` micro-CNY)
  - **Total Recorded Call Rows**: **1,237** (`1,233` `settled`, `1` historical `rejected_reserved`, `2` `unknown` with full reservations preserved, `1` recorded as `aborted_pre_http` at ¥0, **`0` `pending`**)
    - *Correction, 2026-11-30:* the `aborted_pre_http` row is mislabeled. That `glm-5.4` call in `stage-a-csi300-s1-dsflash-3gen` was dispatched and came back with HTTP 500 after about three minutes, and the guard of that hour released its reservation. The row is left as recorded. The guard now keeps the reservation of such a call and records it as `unknown` (any 5xx status, and 408). A dispatched request that the provider refused with another 4xx status is recorded as `rejected_upstream` at zero charge, and `aborted_pre_http` is kept for connections that never reached the provider.
  - **Spend authority (correction, 2026-11-30)**: the Stage A guard of that period ran its own model, concurrency, sublimit and total checks and did not consult the ledger's provider-admission records. The newest admission record at that time admitted no provider, and all 699 Stage A calls were dispatched after it. The owner authorized these runs, so this is a gap in what the ledger can show and enforce, with no unauthorized spend claimed. Both money caps held. The guard now refuses a live request unless the ledger holds a matching owner authority record, and a caller can only tighten the recorded sublimit.
  - **Accounted Baseline + Settled Exposure**: `161.281090 CNY` (`carry = 56.256735 CNY` + `new_settled = 141.759268 CNY`, reconciled against the historical `20.35 CNY` billing baseline)
  - **Unresolved Reservations Retained**: `14.633400 CNY` (`14.090240` historical + `0.543160` pre-fix `etf-e1-v2` stream reset)
  - **Remaining Unreserved Campaign Balance**: **`24.085510 CNY`**
  - **Stage A Sublimit (`65.00 CNY`)**: `59.078753 CNY` used/reserved across all 11 Stage A runs, **`5.921247 CNY` remaining**
- **Verified Official DeepSeek API Wallet Balance (`https://api.deepseek.com/user/balance`)**:
  - Pre-Stage A (before `stage-a-hybrid-canary-s1`): `71.77 CNY`
  - Pre-R2 reruns (before Run 3): `70.33 CNY` (`1.44 CNY` spent across first 3 hybrid runs)
  - Post-R2 reruns (after Run 4): **`69.72 CNY`** (**`0.61 CNY` actual cash** spent across the two 3-gen R2 hybrid reruns — `100` `deepseek-flash` calls, `2.23M` tokens)
  - Conservative guard over-allocation vs actual DeepSeek cash: `~4.95 CNY` conservative (`deepseek-flash` ledger rate `2/8` micro-CNY) vs `0.61 CNY` actual (~8× safety factor).

### 2.3 Dataset Provenance & Known Data Caveats (added 2026-11-30)

Both datasets are frozen and are not rebuilt. The sources are the ones recorded in the dataset manifests. The findings are those of the independent review of 2026-11-30, measured on `W0` rows; the same build code produced every window.

| Dataset | Source | What the review found |
|---|---|---|
| `csi300_s1` | `chenditc/investment_data`, a Qlib-format archive | The universe is point-in-time: 30 stocks drawn from the CSI300 members on `2022-01-04` with a recorded seed, stratified by board. The adjustment factor is anchored at listing, so price levels carry no look-ahead. `$vwap` is a real volume-weighted price. There are no entrants, so breadth decays from 30 names to 25 at the end of `W0`, then 25, 24 and 22 in `W1`, `W2` and at the end of `W3`, against a floor of 20. |
| `cn_etf_e1` | `public_tencent`, the anonymous public Tencent quote feed, fetched `2026-11-27T03:49Z` | (1) The price adjustment is wrong for 3 of the 20 funds (`SH512690`, `SH515210`, `SH515220`): the feed's back-adjusted close adds distributions back as a constant instead of scaling the history, and the build used it as a total-return price. (2) For the 12 funds with an adjustment factor of 1 the build could not tell "no corporate action" from "adjusted series missing", because it fell back to raw prices without a record. (3) `$vwap` and `$amount` are synthetic: `$vwap` is `(high + low + close) / 3` on every row, and `$amount` is that value times volume. (4) The universe is a hand-written list of 20 funds from November 2026 with one start date and no exits, so it is not point-in-time. |

Every ETF result in this report inherits these defects. `cn_etf_e1` is frozen as a historical Stage A artifact only, and the builder refuses to rebuild it. Corrected ETF data needs a new dataset id with dated eligibility evidence and multiplicative adjustment evidence ([decision record](../decisions.md#2026-11-30--post-stage-a-quantitative-remediation)). BaoStock and EastMoney supplied no Stage A campaign data.

---

## 3. Head-to-Head Profile Comparison: `glm_hetero` vs `deepseek_glm_hybrid`

| Metric | `glm_hetero` (`R2` 2 runs) | `deepseek_glm_hybrid` (`R2` 2 runs) | `glm_hetero` (All 6 runs) | `deepseek_glm_hybrid` (All 5 runs) |
|---|---:|---:|---:|---:|
| **API Requests** | **140** (`75` Flash / `65` 5.4) | **169** (`100` DS-Flash / `69` 5.4) | **344** | **355** |
| **Input Cache Hit Rate** | `72.26%` | **`78.50%`** (`81.38%` peak) | `69.84%` | **`78.67%`** |
| **Total Output Tokens** | `202,647` | `270,708` (`+33.6%`) | `498,251` | `532,027` |
| **Wall Clock (CSI300 / ETF 3-gen)** | `1,152.8s` / `1,305.0s` | `1,125.9s` / `1,515.7s` | `~21 min/run` | `~22 min/run` |
| **`W0` Evals Used / Dead Ends Logged** | `58` / `24` | `71` / `32` (`+22.4%` Evals) | `148` / `59` | `154` / `74` |
| **Candidates Evolved (`Pub` → `w1_pass`)** | `15` (`9` → **`5`**) | `16` (`8` → **`4`**) | `40` (`15` → **`6`**) | `31` (`14` → **`4`**) |
| **Critic Approval Rate (`Pub / Cands`)** | **60.0%** | **50.0%** | **37.5%** | **45.2%** |
| **Conservative Ledger Cost (`R2`)** | `¥11.044756` | `¥15.946154` (`¥0.61` DS cash + GLM) | `¥27.149085` | `¥31.386508` |

*Corrected 2026-11-30: the all-run `W0` evaluation count of `deepseek_glm_hybrid` is `154`, the sum `12 + 36 + 35 + 36 + 35` of its five rows in Section 2.1. The earlier `179` was an arithmetic error. All 11 runs together used `302` `W0` evaluations and `29` official evaluations.*

### Behavioral Takeaways
1. **`deepseek-flash` is a higher-throughput searcher (+22–33% more `W0` probes & tool calls) with superior prompt caching (`78.7%` vs `69.8%`)**: On identical generation quotas, `deepseek-flash` consistently runs near the full `6`-eval worker ceiling (`35–36` evals per 3-gen run vs `26–32` for `glm-5.3-flash`) and discovers structural liquidity/microstructure expressions (`-Mean(Corr($close, Log($volume), 20), 20)`, `Mean(Abs($ret)/$amount, 60)`). However, it takes slightly more multi-turn steps per worker (`~25` vs `~19` worker calls/run).
2. **`glm-5.3-flash` pairs more concisely with `GLM-5.4` Critic & executes clean genetic crossovers**: `glm_hetero` achieved slightly fewer wasted steps (`140` vs `169` total calls in R2), produced clean multi-parent crossovers (e.g., `stage-a-r2-etf-e1-glm-3gen cand_0007 = (Rank((-EMA($ret,20))) + Rank(Mean((($low-$high)/$close),40)))` reaching `W0 fit = 0.9215` and `W1 ic = +0.0536`), and yielded **5 `w1_pass`** vs **4 `w1_pass`** in R2.
3. **Cross-vendor Critic diversity works cleanly**: Having `GLM-5.4` critique `deepseek-flash` outputs introduces true cross-model review independence (`must_differ_from_worker: true`) without any Anthropic/OpenAI protocol friction under `MultiRouteGuardProxy`.

---

## 4. Quantitative Factor Discovery & Regime Shift Findings

### 4.1 All `w1_pass` Survivors & One `W1`-Rejected Candidate

*Orientation (corrected 2026-11-30): every RankIC, IR, NW $t$ and `lsSh` value below is oriented by the candidate's expected sign, so a positive value means that the factor worked in its stated direction. `refSh` is the absolute Sharpe of the long-only reference portfolio and mostly reflects the market of that window. Before the correction, the IR and NW $t$ of the one `sign=-1` candidate (`r2-etf-glm` / `cand_0001`) were printed in the raw factor orientation, next to a signed RankIC. Their magnitudes are unchanged.*

| Campaign / Candidate | Formula (`qfr-dsl/1`), Horizon & Op | `W0` RankIC / Fitness / TO | `W1` (2024) RankIC / IR / NW $t$ / `refSh` | `W2` (2025) RankIC / IR / NW $t$ / `lsSh` / `refSh` | Verdict / Failure Reason |
|---|---|---|---|---|---|
| `csi300-s1-3gen` / `cand_0006` *(pre-fix)* | `Rank((-Mean((($high-$low)/$close),20)))` (`h=20`, `explore`) | `+0.047` / `0.5619` / `0.06` | **`+0.1245`** / `+0.40` / `+1.62` / `+1.16` | `+0.0328` / `+0.09` / `+0.32` / `+0.01` / `+1.44` | **`w1_pass`** (`W2 lsSh=0.01 < 0.20`) |
| `r2-csi300-glm` / `cand_0005` | `Rank((-Mean((($high-$low)/$close),20)))` (`h=5`, `explore`) | `+0.049` / `0.5929` / `0.06` | **`+0.0646`** / `+0.21` / `+1.57` / `+1.16` | `+0.0211` / `+0.07` / `+0.51` / `+0.01` / `+1.44` | **`w1_pass`** (`W2 lsSh=0.01 < 0.20`) |
| `r2-csi300-glm` / `cand_0006` | `Rank((-(Std($ret,20)+Std($ret,60))))` (`h=5`, `explore`) | `+0.044` / `0.6177` / `0.07` | **`+0.0608`** / `+0.18` / `+1.39` / `+1.72` | `+0.0115` / `+0.03` / `+0.26` / `+0.20` / `+0.86` | **`w1_pass`** (`W2 ir=0.03 < 0.07`) |
| `r2-csi300-hybrid` / `cand_0003` | `Rank((-Mean((($high-$low)/$close),60)))` (`h=20`, `explore`) | `+0.066` / `0.9707` / `0.03` | **`+0.0989`** / `+0.29` / `+1.13` / `+1.90` | `+0.0093` / `+0.02` / `+0.08` / `-0.45` / `+1.03` | **`w1_pass`** (`W2 ir/lsSh` weak) |
| `r2-csi300-hybrid` / `cand_0005` *(rejected on `W1`)* | `Rank((-Mean(Corr($close,Log($volume),20),20)))` (`h=20`, `repair`) | `+0.043` / `0.5965` / `0.06` | `+0.0213` / `+0.09` / `+0.36` / `+1.16` | `+0.1102` / `+0.46` / `+1.96` / `+1.71` / `+1.69` | `rejected` on `W1` (`ir=0.09 < 0.10`, `t=0.36`). Its `W2` figures are the best of 29 looks at that window and carry no selection weight. |
| `r2-etf-glm` / `cand_0001` | `Rank(EMA($ret,20))` (`h=5`, `sign=-1`, `explore`) | `+0.049` / `0.7445` / `0.28` | **`+0.0488`** / `+0.14` / `+1.16` / `+1.59` | `-0.0319` / `-0.09` / `-0.65` / `-1.59` / `+0.56` | **`w1_pass`** (`W2` inverted) |
| `r2-etf-glm` / `cand_0002` | `Rank((-TsZ($close,20)))` (`h=5`, `explore`) | `+0.030` / `0.5986` / `0.31` | **`+0.0699`** / `+0.22` / `+1.88` / `+1.88` | `-0.0575` / `-0.17` / `-1.36` / `-2.41` / `+0.20` | **`w1_pass`** (`W2` inverted) |
| `r2-etf-glm` / `cand_0007` | `(Rank((-EMA($ret,20)))+Rank(Mean((($low-$high)/$close),40)))` (`h=5`, `crossover`) | `+0.081` / `0.9215` / `0.24` | **`+0.0536`** / `+0.15` / `+1.17` / `+1.71` | `-0.0591` / `-0.15` / `-1.10` / `-1.14` / `+1.62` | **`w1_pass`** (`W2` inverted) |
| `r2-etf-hybrid` / `cand_0003` | `Rank((-Pct($close,40)))` (`h=10`, `explore`) | `+0.081` / `1.2399` / `0.17` | **`+0.0612`** / `+0.17` / `+1.13` / `+1.55` | `-0.0796` / `-0.21` / `-1.19` / `-1.45` / `+1.10` | **`w1_pass`** (`W2` inverted) |
| `r2-etf-hybrid` / `cand_0004` | `Rank(Mean((-Pct($close,40)),5))` (`h=10`, `repair` of `0003`) | `+0.076` / `0.8621` / `0.08` | **`+0.0554`** / `+0.16` / `+1.01` / `+1.68` | `-0.0837` / `-0.23` / `-1.24` / `-1.25` / `+1.50` | **`w1_pass`** (`W2` inverted) |
| `r2-etf-hybrid` / `cand_0009` | `(Rank(Mean((-Pct($close,40)),5))-Rank(Std($ret,20)))` (`h=10`, `repair` of `0004`) | `+0.084` / `1.1434` / `0.16` | **`+0.0733`** / **`+0.23`** / **`+1.49`** / `+1.45` | `-0.0641` / `-0.16` / `-0.79` / `-1.53` / `+1.67` | **`w1_pass`** (evolution improved `W1`, `W2` inverted) |

### 4.2 Scientific Insights from Stage A
1. **Evolution & Feedback Loops Are Demonstrably Working**: Across R2, `W0` diagnosis + Critic review + `W1/W2` enum flags drove meaningful multi-generation repairs—e.g., `r2-etf-hybrid` smoothed 40-day reversal (`cand_0003` TO `0.17 -> cand_0004` TO `0.08`), then combined it with low-volatility (`cand_0009`), lifting `W1` RankIC (`+0.0554 -> +0.0733`), IR (`0.16 -> 0.23`), and NW $t$ (`1.01 -> 1.49`); `r2-etf-glm` crossed range stability and smoothed return (`cand_0007`) to lift `W0` NW $t$ (`2.0 -> 3.1`).
2. **Why `0 / 71` Factors Cleared `W2` (`w2_pass`)**:
   - **Macro Regime Contrast Between `W0`/`W1` and `W2`**: `W0` (`2022-01`..`2023-12`) was an A-share bear/defensive market, so low-volatility, narrow-range, and medium-horizon reversal signals dominated `W0` and also held up in `W1` (`2024`). In `W2` (`2025`), China equities/ETFs rotated into a sharp growth/tech momentum rally where defensive/reversal signals inverted (`W2 ic = -0.03` to `-0.08` across ETFs).
   - **Small Cross-Section Noise (`N = 20` ETFs / `N = 30` CSI300 stocks)**: With quintile long-short legs containing only `4` ETFs or `6` stocks each, long-short Sharpe and monotonicity suffer extreme idiosyncratic variance, and `10 bps/side` L/S cost drag on `csi300_s1` turns positive `W2` RankIC (`+0.0211` on `cand_0005`, `refSh = +1.44`) into near-zero `ls_net_sharpe` (`+0.01 < 0.20`).
   - **No Conditioned / Non-Linear / Multi-Factor Combination Yet**: Stage A evaluates single factors only (`supported_kinds` includes `strategy`, which is not yet exposed to research tools). *Withdrawn 2026-11-30: this item recommended pairing a defensive-volatility leg with one named volume-price candidate because of its `W2` result. That candidate failed `W1`, and its `W2` result is the best of 29 looks at that window, so choosing it is selection on the confirmation window. No Stage B component is chosen from a Stage A `W1` or `W2` outcome.*

---

## 5. Gap Between Current Stage A System and Production-Ready Grade

Stage A successfully proves **framework mechanics, research↔evaluator firewall integrity, heterogeneous multi-model stability, and evolutionary search**—but **it is not yet production-ready for live capital deployment**. Below is the exact engineering and quantitative gap analysis:

| Dimension | Current Stage A State | Production-Ready Requirement | Severity | Required Closing Work |
|---|---|---|---|---|
| **1. Universe Scale & Data Breadth** | Frozen `30` CSI300 stocks / `20` industry ETFs, OHLCV + `$vwap/$ret/$adv20` only (`1` snapshot build). | Full CSI300 / CSI500 / CSI1000 (`N=300..2,000+` stocks) or `50–100+` liquid ETFs; point-in-time ST/`*ST`/delisting/suspension/limit-up/down flags; corporate actions, market cap, and fundamental/financial ratios. | **Critical** | Scale `qfr_eval` ingestion to full index universes via Stage B snapshots (`csi300_full`, `csi1000`); add PIT tradability mask columns (`can_buy`, `can_sell`, `float_mv`, `industry_code`). |
| **2. Live Market Data Integration** | `RiceQuantEtfConnector` and `IfindEtfConnector` are tested with fakes only and have never met a live response. The campaigns used two frozen cached snapshots: `csi300_s1` from the `chenditc/investment_data` Qlib archive and `cn_etf_e1` from the public Tencent feed (`public_tencent`), with the adjustment and synthetic-field defects of Section 2.3. *(Corrected 2026-11-30: the earlier text named BaoStock and EastMoney.)* | Daily scheduled incremental ingestion, corporate-action split/dividend adjustment verification, missing-bar alerting, and stale-source circuit breakers on live credentials. | **High** | Before any paid fetch, check the iFinD adjustment parameters against the vendor's documentation. The connectors now refuse incomplete, duplicate or inconsistent vendor rows (2026-11-30). Then run live credentialed RQData / iFinD smoke ingestion, add equity connectors beyond ETFs, and wire daily snapshot append/verify jobs. |
| **3. `W0` Regime Coverage & Walk-Forward Validation** | Fixed 2-year `W0` (2022–2023 bear market) -> 1-year `W1` -> 1-year `W2`; agents optimize solely for `2022–2023`. | Multi-cycle `W0` (`5–8+` years covering bull, bear, stimulus squeeze, and low-vol chop) plus expanding/rolling walk-forward validation and mandatory regime-consistency sub-window floors. | **Critical** | Extend `EpochConfig` to 2018–2026 (`W0` multi-regime 5–6 yr) and expose multi-regime worst-block diagnostics (without leaking holdout). |
| **4. Risk Neutralization & Cross-Sectional Controls** | Single `Neutralize` placeholder/size diagnostic only; `ls_net_sharpe` uses unhedged raw quintiles on 4–6 assets/leg. | Strict **industry + Barra style neutralization** (Size, Beta, Volatility, Liquidity, Momentum) inside factor standardization (`IndNeutralize(expr, $sw_l1)` + OLS residualization) so factors deliver true alpha rather than size/defensive beta. | **Critical** | Add `industry_code` / style matrix to snapshot schema and enforce industry/size neutralization in evaluator & W0 diagnostics. |
| **5. Portfolio Combination, Multiple Testing & Factor Zoo** | Evaluates univariate factors in isolation (`library` correlation check was `vacuous=true` on empty library); `dsr_min=0.80`, `pbo_max=0.35`, `hlz_t_min=2.0` defined in YAML but not enforced in `evaluator.py`. | Persistent promoted **Factor Zoo Library** rejecting correlated clones (`library_correlation_max <= 0.65`), enforcing **Deflated Sharpe Ratio (DSR)**, **CSCV Probability of Backtest Overfitting (PBO)**, **Harvey-Liu-Zhu multiple-testing $t$-stat (`>= 2.0–3.0`)**, and multi-factor **Strategy Synthesis / Weight Optimization**. | **High** | Wire persistent `promoted_library/` into `IndependentEvaluator`, implement `DSR`/`PBO`/`HLZ` gates from protocol YAML, and activate `strategy` mode in Stage B. |
| **6. Execution Realism & A-Share Microstructure** | The long-only reference backtest (`packages/qfr_core/src/qfr_core/backtest.py`: daily `topk_dropout`, flat `5/15 bps` for `csi300` or `3/3 bps` for `etf`) already blocks buys of suspended or limit-up (`涨停`) names and sells of suspended or limit-down (`跌停`) names at the `t+1` close, and it retries a blocked sell on the next day. It is weight based, with no lots and no `% ADV` slippage. The Stage A tiers did not gate on it: it supplied `refSh` and a drawdown flag, while the `W2` gate ran on a long-short quintile spread that has no such blocks. *(Corrected 2026-11-30: the earlier text said that no limit or suspension handling existed.)* | Exact A-share execution simulator respecting `涨停不可买 / 跌停不可卖 / 停牌锁仓`, `T+1` lot sizing (`100` shares), VWAP/TWAP execution windows, and square-root `% ADV` market impact + capacity estimates. | **High** | Gate on a portfolio that can be traded under the reference backtest's blocked-trade rules, and extend the `qfr_core` simulator (`simulation` protocol fields already exist: `lot_size: 100`, `capital_cny: 10_000_000`) with lot sizing and ADV-participation constraints. |
| **7. Search Horizon, Stage B Meta-Evolution & Security Boundary** | Short `3`-generation runs (`2` workers/gen); static persona prompts; both runner & evaluator share the same macOS user directory (app-level AST/IPC boundary only). | `15–30+` generation campaigns; **Stage B** cross-campaign meta-evolution updating prompts/operators/budget allocation (`playbook_version` already stubbed in archive); **OS-level filesystem isolation** (separate UID/container holding `zones/full` & `eval_owner_private` read-only to research process). | **Medium-High** | Implement Stage B outer meta-learner loop, automate the paper-trading promotion pipeline (`simulation.trading_days = 60`) on a fresh holdout window that only an owner unlock record opens (the Stage A `W3` window is retired), and deploy evaluator inside a separate OS user/container. |

---

## 6. Recommended Immediate Next Steps

1. **Stage A Wrap-Up (Before Stage B)**: Commit this report & updated ledger metrics to PR #22 and close out Rung S1/E1 benchmarking (`¥5.92 CNY` remains under the `65 CNY` Stage A sublimit).
2. **Data Scale-Up First (Biggest Single Quantitative Bottleneck)**: Build a **multi-regime 2019–2026 CSI300/CSI500 full-universe frozen snapshot (`N = 300–500`)** with industry codes + PIT tradability masks so cross-sectional RankIC IR, monotonicity, and L/S net Sharpe reflect genuine alpha rather than 4–6 stock quantile noise.
3. **Stage B Implementation Sequence**:
   - Wire persistent Factor Library + `DSR` / `PBO` / `HLZ` gates into `IndependentEvaluator`.
   - Enable **multi-factor `strategy` synthesis** in the research tools. Choose its components on a fresh epoch from development evidence under cumulative trial accounting, never from a Stage A `W1` or `W2` outcome. *(Corrected 2026-11-30: the earlier text named two Stage A candidates, one of them picked by its `W2` result.)*
   - Exercise live credentialed `RiceQuantEtfConnector` / `IfindEtfConnector` and paper-trading forward monitoring (`simulation.trading_days = 60`).
