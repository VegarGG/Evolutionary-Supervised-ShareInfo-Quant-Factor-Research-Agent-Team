# Stage A Self-Evolving Orchestrator–Worker Quant Factor Research Framework (2026-11-26)

> **Owner Hygiene Note (revised 2026-11-30):** Section 4.4 summarizes validation outcomes for operator review. Until 2026-11-30 its table also carried a `Sealed W3` column with holdout values for two candidates. The research agents never received those values, but this tracked file disclosed them to every person and coding session that read it. The column is removed, and the window `2025-12-01..2026-10-30` is retired from future confirmatory claims (see the [decision record](../decisions.md#retired-holdout-window-and-frozen-cn_etf_e1)). `W3` holdout metrics belong in `eval_owner_private/` only. Never copy them into a tracked file, a research prompt or a configuration.
>
> **Status on 2026-11-30:** This document is the record as of 2026-11-26: four live runs and a CNY 50.00 Stage A sublimit. The [final report](STAGE_A_FINAL_REPORT_2026-11-27.md) holds the later figures (11 runs, CNY 65.00 sublimit), the dataset provenance and the corrections from the two post-Stage-A reviews. The commands in Section 6 are superseded by [harness/README.md](../../harness/README.md): a campaign now starts together with its evaluator, and a live run needs a recorded Stage A spend authority.

## 1. Summary & Architectural Overhaul

Following the graceful pause of the November 26 prose-equivalence matrix (`archive/formula-matrix-paused-2026-11-26` at `d299a08`), the harness was overhauled on branch `feat/stage-a-evo-harness` into **Stage A** of the two-stage Self-Evolving Quant Factor Research System on **DeepSeek Harness (`0.2.2rc2`)** + **`packages/qfr_core`**.

### Root Causes Eliminated from Legacy Trials
1. **Replaced brittle prose-regex policing & string-in-JSON tool wrappers (`payload_json`)** with typed native JSON tool schemas (`harness/dsh-plugin/evo.js`) and deterministic AST/formula explanation via `qfr_core.dsl.explain`.
2. **Replaced blind zero-signal guessing with a Protocol-Locked Bounded `W0` Workbench (`BoundedWorkbench`)**: workers receive free syntax/lookahead/dedup validation (`validate_dsl`) and quota-capped (`6` per worker, `24` per generation) coarsened/banded `W0` diagnostics (`evaluate_w0_bounded`) with **zero manipulable backtest parameters** (universe, `close_t -> close_t+1` execution, transaction costs, top-$k$, winsorization, and normalization are protocol-locked).
3. **Preserved the strict Research ↔ Independent Evaluator Firewall (`IndependentEvaluator`)**: `W1` (2024), `W2` (2025), and `W3` (2025-12..2026-10 holdout) execute only in the pull-based evaluator over `zones/full`, releasing **only** enum tiers (`w2_pass`, `w1_pass`, `rejected`) and `DiagnosticFlag`s to `ipc/feedback/` (`test_independent_evaluator_zero_w3_leak` verifies bit-for-bit identical released reports under extreme `W3` perturbations).
4. **Eliminated subprocess cold-starts & conservative ¥9.3/call reservation stalls**: `ResearchDaemonServer` keeps snapshots warm in memory (`<100ms` per tool call), while `MultiRouteGuardProxy` + `StageASpendLedger` reserve realistic prompt+output token budgets, recover cleanly from pre-HTTP connection blips (`aborted_pre_http`, ¥0 charged), and enforce the owner-authorized **CNY 50.00** Stage A sublimit inside the unchanged **CNY 200.00** cumulative campaign ceiling.

---

## 2. Dual Data Tracks (Download-Once Cached Snapshots & Live Connectors)

Epoch configuration (`configs/epochs/stage_a_2022_2026.yaml`):
- **`W0` (Research Zone)**: `2022-01-04` .. `2023-12-29`
- **`W1` (Validation 1)**: `2024-02-05` .. `2024-11-29`
- **`W2` (Validation 2)**: `2025-01-02` .. `2025-10-31`
- **`W3` (Sealed Holdout)**: `2025-12-01` .. `2026-10-30` (with 20 trading-day purge gaps between adjacent windows)

| Track | Dataset Key | Universe & Cost Protocol | Full Snapshot SHA-256 | Research (`W0`) Snapshot SHA-256 |
|---|---|---|---|---|
| **Track 1: CSI300 Subset (Rung S1)** | `csi300_s1` | 30 stratified point-in-time CSI300 A-shares, 42,817 rows; `5 bps` buy / `15 bps` sell (`cn_csi300_subset_v1.yaml`) | `1d377332e2c633ca52362e1282f15f9de64826fe0f890af4ca62281cfb293a09` | `da144ab5ed467d35f2b3ee6578f7d914c3036abf7affa4bb61e8b6526807be50` |
| **Track 2: Chinese Industry ETFs (Rung E1)** | `cn_etf_e1` | 20 liquid sector/industry ETFs (Semis, EV, PV, Banks, Brokerages, Coal, Pharma, Defense, Consumer, Gold, etc.), 27,360 rows; 0 stamp duty (`3 bps` buy / `3 bps` sell, `cn_industry_etf_daily_v1.yaml`) | `2cf091dd0d6418ef814dde71d9922babf2eb7ad7b783a556e3726633063dc08e` | `8d2fcb83ed18925e7e8042853dd92876ac4d20e0bc5fc36b94fd90e0299c6f9e` |

### Reusable ETF Cache & Live Deployment Connectors (`packages/qfr_eval/src/qfr_eval/ingest/cn_etf.py`)
- **Offline cache**: Downloaded once into `.qfh-private/datasets/cn_etf_e1/etf-raw-cache/etf_daily_bundle_v1.parquet` (`manifest.json` SHA-256 verified on load; zero repeat network fetches).
- **Live Exit-Gate / Deployment Connectors**: `RiceQuantEtfConnector` (`rqdatac` / RQData HTTP) and `IfindEtfConnector` (iFinD `cmd_history_quotation` + `hfq` adjustment factor derivation) emit the exact same `PANEL_SCHEMA` (`in_industry_etf`) for live exit-gate and deployment environments.

---

## 3. Heterogeneous Multi-Agent Routing (`configs/evo/roles.yaml`)

- **Active Default Profile (`glm_hetero`)**:
  - `orchestrator`: **`glm-5.4`** (`high` reasoning effort, `28,672` max output tokens) — inspects MAP-Elites frontier, plans generations, delegates parallel workers and Critic, publishes approved survivors.
  - `factor_worker` (2x parallel per generation): **`glm-5.3-flash`** (`low` reasoning effort, `12,288` max output tokens) — fast `qfr-dsl/1` validation, bounded `W0` probing, mutation/repair/crossover, and dead-end lesson sharing.
  - `critic`: **`glm-5.4`** (`high` reasoning effort, `20,480` max output tokens, `must_differ_from_worker: true`) — adversarial economic mechanism & parsimony filter prior to `W1/W2` publication.
- **Built-in DeepSeek Profiles**:
  - `deepseek_glm_hybrid`: `deepseek-reasoner` (`orchestrator` + `critic`) + `glm-5.3-flash` (`factor_worker`).
  - `deepseek_hetero`: `deepseek-reasoner` (`orchestrator` + `critic`) + `deepseek-chat` (`factor_worker`).
  - Switch via `--profile deepseek_glm_hybrid` or `--profile deepseek_hetero` on `python -m qfh_evo.runner`.

---

## 4. Live Evolutionary Campaign Results

### 4.1 Campaign Execution & Accounting Summary

Across all four live Stage A runs, **203 of 204 API requests settled cleanly (99.51%)** with **67.3%–72.3% prompt cache hit rates** on multi-generation runs and **¥16.647489 CNY** total Stage A usage/reservation inside the **CNY 50.00** sublimit (**¥33.352511 CNY** Stage A sublimit remaining):

| Campaign ID | Dataset | Gens | Settled Calls (`5.4` / `5.3-Flash`) | Input Tokens (Cache Hit %) | Output Tokens | Settled CNY | Candidates Archived |
|---|---|---:|---:|---:|---:|---:|---:|
| `stage-a-canary-s1` | `csi300_s1` | 1 | 25 (`11` / `14`) | 426,569 (`59.22%`) | 26,141 | ¥1.460116 | 4 |
| `stage-a-csi300-s1-3gen` | `csi300_s1` | 3 | 75 (`35` / `40`) | 1,672,464 (`72.29%`) | 112,108 | ¥6.449542 | 8 (`1 w1_pass`) |
| `stage-a-etf-e1-3gen` | `cn_etf_e1` | 3* | 49 (`24` / `25`) | 944,848 (`67.57%`) | 87,750 | ¥3.890731 | 5 |
| `stage-a-etf-e1-3gen-v2` | `cn_etf_e1` | 3 | 54 settled + 1 unknown (`27` / `28`) | 1,178,163 (`65.93%`) | 69,605 | ¥4.303940 (+¥0.543160 res.) | 8 (incl. 2 crossovers) |

*\*In `stage-a-etf-e1-3gen`, Gen 3 hit the initial 16k output-token limit during high-effort reasoning and surfaced an inverted-sign submission against an earlier `+1` probe; raising `glm-5.4` output allowance to 28,672 tokens and enforcing exact `(ast_hash, expected_sign, horizon_days)` matching resolved both in `stage-a-etf-e1-3gen-v2`.*

### 4.2 Track 1 (`stage-a-csi300-s1-3gen`, 30 CSI300 Stocks) — Multi-Generation Lineage
- **Generation 1 (`explore`)**: Explored 10-day reversal `cand_0001 = Rank(-Pct($close, 10))` (`w0_fitness = 0.0067`) and `cand_0002 = Rank(-EMA(Pct($close, 10), 20))` (`-0.0519`). Critic identified chronological sign flip (`early -0.046` vs `late +0.073`) as regime instability rather than turnover.
- **Generation 2 (`repair` + `explore`)**: Workers repaired `cand_0001` (`cand_0004`, `cand_0005`), recorded 4 empirical dead-end lessons, and discovered microstructure flow factor `cand_0003 = Rank(EMA(TsZ((($vwap/$close)-1), 20), 10))` (`expected_sign = -1`, `h = 20`, `W0` signed RankIC `0.020`, `w0_fitness = 0.1253`).
- **Generation 3 (`repair` + `explore` -> Out-of-Sample `w1_pass`)**:
  - **Lineage Repair**: Worker mutated `cand_0003` → `cand_0008 = Rank(WMA(TsRank((($vwap/$close)-1), 40), 20))`, curing `UNSTABLE_YEARLY`, cutting turnover `0.38 -> 0.25`, lifting `W0` RankIC `0.020 -> 0.029`, and quadrupling `w0_fitness` (`0.1253 -> 0.5013`).
  - **Breakthrough Survivor (`cand_0006`)**: Explored `volatility_risk` niche and discovered `Rank(-Mean((($high-$low)/$close), 20))` (`expected_sign = +1`, `h = 20`, 9 AST nodes, `W0` signed RankIC `+0.047`, `4/4` positive chronological blocks, turnover `0.06`). Approved by Critic (`glm-5.4`) and **passed out-of-sample `W1` (`w1_pass`)** in `IndependentEvaluator`.

### 4.3 Track 2 (`stage-a-etf-e1-3gen-v2`, 20 Chinese Industry ETFs) — Regime Shift & Crossover
- **Generation 1 (`explore`)**: Discovered 20-day smoothed sector overextension reversal `cand_0003 = Rank(-EMA(Pct($close, 20), 5))` (`h = 20`, `W0` signed RankIC `+0.094`, `NW t = 2.1`, turnover `0.10`, `w0_fitness = 1.3627`). Approved by Critic; `IndependentEvaluator` tested it on 2024 `W1` (which includes the Sept 2024 stimulus rally where beaten-down high-beta sectors surged and reversed regime behavior) and returned enum feedback `tier = rejected`, `flags = [LOW_MONOTONICITY, SIGN_MISMATCH]`.
- **Generation 3 (`explore` + `crossover`)**: Responding to `cand_0003`'s out-of-sample `SIGN_MISMATCH`, workers discovered 40-day smoothed sector low-volatility `cand_0005 = Rank(-EMA(Std($ret, 40), 20))` (`W0` signed RankIC `+0.104`, turnover `0.01`, `w0_fitness = 1.4630`) and executed **two-parent genetic crossover** (`parent_ids = ["cand_0003", "cand_0005"]`) to form `cand_0007 = (Zscore(-EMA(Pct($close, 20), 5)) + Zscore(-EMA(Std($ret, 40), 20)))` (`W0` signed RankIC `+0.137`, `4/4` positive blocks, turnover `0.08`, `w0_fitness = 1.8365`). While `cand_0007` lifted 2024 `W1` signed RankIC back into positive territory (`+0.0148` at 20d, `+0.0689` at 10d), `IndependentEvaluator` properly held the line (`rejected`) because 2025 `W2` growth-sector momentum inverted defensive factors—demonstrating that the firewall prevents bear-market `W0` winners from sneaking into deployment without surviving out-of-sample regime shifts.

### 4.4 Owner-Only Validation Summary (`W1` and `W2`, Operator Eyes Only)

*Redaction, 2026-11-30: this table had a seventh column, `Sealed W3 (2025-12..2026-10) Signed RankIC`, with holdout values for the two candidates below. The column is removed so that no candidate-linked `W3` value is carried in the tracked tree. The owner-private evidence files of the two campaigns keep the values. Earlier commits of the Stage A branch still contain the column, so the branch has to be squash-merged or rewritten to keep it out of the history of `main`.*

| Campaign / Candidate | Canonical `qfr-dsl/1` Expression | `W0` (2022–23) Signed RankIC | `W1` (2024) Signed RankIC / Ref Sharpe | `W2` (2025) Signed RankIC / Ref Sharpe | Released Tier |
|---|---|---:|---:|---:|---|
| `csi300-s1` / `cand_0006` | `Rank((-Mean((($high-$low)/$close),20)))` | `+0.047` | **`+0.1245`** (IR `0.40`, Sharpe `1.16`) | `+0.0328` (Size-neut `+0.100`, Sharpe `1.44`) | **`w1_pass`** |
| `etf-e1-v2` / `cand_0007` | `(Zscore((-EMA(Pct($close,20),5)))+Zscore((-EMA(Std($ret,40),20))))` | `+0.137` | `+0.0148` (10d `+0.0689`, Sharpe `1.49`) | `-0.0589` | `rejected` |

---

## 5. Cumulative Shared Ledger Accounting (`.qfh-private/campaign/spend.sqlite3`)

- **Immutable Ceiling**: `200.000000 CNY` (`200,000,000` micro-CNY)
- **Total Recorded Call Rows**: `742` (`739` `settled`, `1` historical `rejected_reserved`, `2` `unknown` with full reservations preserved, `0` `pending`)
- **Accounted Baseline + Settled Exposure**: `118.849826 CNY` (`118,849,826` micro-CNY)
- **Unresolved Reservations Retained**: `14.633400 CNY` (`14,633,400` micro-CNY: historical `14.090240 CNY` + `0.543160 CNY` stream reset in `etf-e1-v2`)
- **Remaining Unreserved Campaign Balance**: **`66.516774 CNY`** (`66,516,774` micro-CNY)
- **Stage A Sublimit Status**: `16.647489 CNY` used/reserved of `50.000000 CNY` (**`33.352511 CNY` remaining**)

---

## 6. Commands & Stage B Hooks

```sh
# Offline checks & tests (0 network, 0 API spend)
.qfh-private/venv/bin/ruff check harness packages/qfr_core packages/qfr_eval
.qfh-private/venv/bin/pytest -c harness/pyproject.toml harness/tests -q

# Offline 2-generation native DSH 0.2.2rc2 smoke test (mocked SSE, 0 CNY)
.qfh-private/venv/bin/python harness/scripts/evo_offline_smoke.py

# Live evolutionary campaign (GLM-5.4 + GLM-5.3-Flash default, or --profile deepseek_glm_hybrid)
.qfh-private/venv/bin/python -m qfh_evo.runner \
  --dataset csi300_s1 --campaign-id my-evo-run --generations 3 \
  --profile glm_hetero --sublimit-cny 50.0
```

Stage B hooks (`playbook_version` column on `candidates` in `ShareInfoArchive` and modular role prompts/quotas in `configs/evo/roles.yaml`) are in place for future meta-evolution of orchestration strategies across campaigns.
