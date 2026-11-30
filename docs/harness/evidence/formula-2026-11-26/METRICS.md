# Measured usage by role

Each row uses provider token counters and its own activity window. Peak rates count requests dispatched in a rolling 60-second interval and attribute each request’s full token total to its dispatch. The JSON also records completion rates. RSS and CPU describe the shared DSH and guard process tree during the role window. The team row covers the wall-clock trial.

## formula-53flash-fixed

| Role | Requests | Total tokens | Peak TPM | Peak RPM | Input cache hit | Estimated token cost (CNY) | Wall (s) | Peak CPU (cores) | Peak RSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Team | 17 | 514,411 | 189,473 | 4 | 47.4% | 0.396524 | 935.0 | 0.123 | 705.8 |
| author-2 | 3 | 113,386 | 45,276 | 1 | 37.3% | 0.105136 | 300.7 | 0.079 | 572.6 |
| reviewer-1 | 3 | 72,302 | 49,762 | 2 | 1.2% | 0.083950 | 194.0 | 0.076 | 585.8 |
| reviewer-3 | 3 | 161,560 | 119,752 | 2 | 40.2% | 0.134664 | 323.0 | 0.123 | 370.8 |
| supervisor | 8 | 167,163 | 69,721 | 2 | 76.5% | 0.072773 | 117.2 | 0.088 | 705.8 |

Actor IDs follow DSH task creation order. Accepted tool writes, reviews, revisions and timestamps are in the [arm record](formula-53flash-fixed/RESULT.json).

## formula-53flash-adaptive

| Role | Requests | Total tokens | Peak TPM | Peak RPM | Input cache hit | Estimated token cost (CNY) | Wall (s) | Peak CPU (cores) | Peak RSS (MiB) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Team | 20 | 769,494 | 156,815 | 5 | 69.0% | 0.513113 | 1,309.0 | 0.137 | 700.2 |
| author-2 | 7 | 321,257 | 114,042 | 2 | 64.1% | 0.202710 | 448.8 | 0.137 | 630.6 |
| reviewer-1 | 5 | 264,518 | 118,215 | 2 | 67.3% | 0.222433 | 655.0 | 0.133 | 633.6 |
| supervisor | 8 | 183,719 | 97,466 | 4 | 79.4% | 0.087970 | 205.1 | 0.096 | 700.2 |

Actor IDs follow DSH task creation order. Accepted tool writes, reviews, revisions and timestamps are in the [arm record](formula-53flash-adaptive/RESULT.json).
