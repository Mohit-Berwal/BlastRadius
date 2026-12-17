# Eval results

_100 issue/fix pairs (encode/httpx: 26, pallets/flask: 74), run 2026-12-17. 95% bootstrap interval in brackets._

### Finding the code from the issue: All (n=100)

| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 | MRR |
|---|---|---|---|---|---|
| most-changed files (baseline) | 33% (25%-43%) | 54% | 60% | 49% | 47% |
| keyword only | 27% (19%-36%) | 54% | 72% | 63% | 45% |
| vector only | 68% (59%-77%) | 83% | 85% | 73% | 76% |
| hybrid (RRF) | 61% (52%-70%) | 83% | 87% | 80% | 73% |
| hybrid + rerank | 60% (51%-70%) | 84% | 91% | 83% | 72% |

### Finding the code from the issue: encode/httpx (n=26)

| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 | MRR |
|---|---|---|---|---|---|
| most-changed files (baseline) | 15% (4%-31%) | 27% | 31% | 23% | 27% |
| keyword only | 19% (8%-35%) | 35% | 50% | 40% | 35% |
| vector only | 69% (50%-85%) | 81% | 81% | 67% | 75% |
| hybrid (RRF) | 54% (35%-73%) | 77% | 81% | 68% | 66% |
| hybrid + rerank | 38% (19%-58%) | 65% | 81% | 68% | 54% |

### Finding the code from the issue: pallets/flask (n=74)

| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 | MRR |
|---|---|---|---|---|---|
| most-changed files (baseline) | 39% (28%-50%) | 64% | 70% | 58% | 55% |
| keyword only | 30% (19%-41%) | 61% | 80% | 71% | 49% |
| vector only | 68% (57%-78%) | 84% | 86% | 75% | 76% |
| hybrid (RRF) | 64% (53%-74%) | 85% | 89% | 84% | 75% |
| hybrid + rerank | 68% (57%-77%) | 91% | 95% | 88% | 79% |

### Predicting the other library files a PR changes (n=38 multi-file PRs)

| | correct file ranked 1st | in top 3 | share found in top 5 |
|---|---|---|---|
| most-changed files (baseline) | 40% (29%-51%) | 65% | 62% |
| graph | 37% (25%-48%) | 43% | 34% |
| git co-change | 43% (30%-55%) | 73% | 68% |
| graph + co-change | 47% (37%-58%) | 72% | 67% |

### Predicting the test files a PR changes (n=54 PRs)

| | correct file ranked 1st | in top 3 | share found in top 5 | share found anywhere in list | test files listed |
|---|---|---|---|---|---|
| most-changed files (baseline) | 20% (11%-31%) | 48% | 52% | 100% | 100% |
| graph | 30% (19%-43%) | 59% | 59% | 81% | 46% |
| git co-change | 48% (35%-61%) | 65% | 73% | 90% | 59% |
| graph + co-change | 48% (35%-63%) | 69% | 77% | 100% | 73% |
