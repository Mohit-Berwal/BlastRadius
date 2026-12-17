# BlastRadius

Code-change impact analysis: given a file, symbol, diff or bug report, find the
root-cause code, who breaks if it changes, and which past PRs/issues touched
the same area, with `file:line` and PR citations.

Targets for development and the eval benchmark: `pallets/flask`, `encode/httpx`.

## Demo: a real Flask bug

Flask 2.3.0 broke `from flask import Markup`
([issue #5084](https://github.com/pallets/flask/issues/5084)). `replay` goes back to the
code from just before the fix, lets the agent investigate, then shows the real fix:

```powershell
.venv\Scripts\blastradius replay pallets/flask 5084
```

In under a minute the agent pointed to `src/flask/__init__.py:79-88`: the block that
returns `Markup` checks for the wrong name. The maintainers' fix changed exactly that line:

```diff
-    if name == "escape":
+    if name == "Markup":
```

The [full unedited transcript](docs/demo.md) has every step and the whole report. This is
one good example; [Results](#results) has the numbers over many issues, including where
BlastRadius does not beat a simple baseline.

## Status

| Phase | What | State |
| --- | --- | --- |
| 1 | Repo clone, tree-sitter AST chunking, git history, GitHub PRs/issues, Claude summaries | **done** |
| 2 | Dependency/call graph + blast-radius traversal | **done** |
| 3 | Hybrid search (pgvector + Postgres FTS, RRF) + cross-encoder rerank | **done** |
| 4 | Investigation agent + MCP server | **done** |
| 5 | Eval: search and impact on 100 real issue/fix pairs, agent on 20 | **done** |

## Setup (Windows)

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env    # then fill in DATABASE_URL and GITHUB_TOKEN
createdb -U postgres blastradius
```

Phase 3 also needs the pgvector extension in Postgres (see below).

`investigate` needs `COHERE_API_KEY` in `.env` (a free trial key works: 1,000 calls a
month, non-commercial use). Only `summarize` needs Claude credentials
(`ANTHROPIC_API_KEY` or `ant auth login`). Everything else runs locally.

## Usage

```powershell
.venv\Scripts\blastradius init-db
.venv\Scripts\blastradius ingest              # flask + httpx: code, history, PRs, issues, graph, embeddings
.venv\Scripts\blastradius summarize --limit 20   # trial run; drop --limit for all (~4k symbols)
.venv\Scripts\blastradius stats
.venv\Scripts\blastradius impact Flask.make_response   # what breaks if this changes
.venv\Scripts\blastradius impact httpx/_urlparse.py    # ... or anything in this file
.venv\Scripts\blastradius impact Headers.__init__ --json
.venv\Scripts\blastradius build-graph               # rebuild the graph only (ingest does this too)
.venv\Scripts\blastradius search "where are redirects followed"
.venv\Scripts\blastradius search "timeout not applied to streaming" --kind issue --kind pr
.venv\Scripts\blastradius embed                     # embeddings only (ingest does this too)
```

`summarize` needs Claude credentials; the shipped `summaries/*.jsonl` already
cover every library symbol, and `ingest` loads them.

## Results

Measured on 100 real issues and the merged PRs that closed them (74 Flask, 26
httpx). Each case is replayed on the repo **as it was just before the fix**, so
neither the fix nor later history is visible. The baseline ignores the question
and always lists the most frequently changed files.

**Finding the code from the issue text** (about 23 library files to choose from):

| | right file ranked 1st | in top 3 | in top 5 |
|---|---|---|---|
| most-changed files (baseline) | 33% | 54% | 60% |
| keyword only | 27% | 54% | 72% |
| vector only | **68%** | 83% | 85% |
| hybrid (RRF) | 61% | 83% | 87% |
| hybrid + rerank (what `search` uses) | 60% | **84%** | **91%** |

**Predicting the test files a PR changes** (54 PRs):

| | correct file ranked 1st | in top 3 | share found in top 5 |
|---|---|---|---|
| most-changed files (baseline) | 20% | 48% | 52% |
| dependency graph | 30% | 59% | 59% |
| git co-change | **48%** | 65% | 73% |
| graph + co-change | **48%** | **69%** | **77%** |

What this shows:

- Search clearly beats the baseline (+31 points in the top 5, 95% interval +21 to +41).
- Vector search does most of the work. Reranking helps the top 5 slightly (+4, interval
  +1 to +8) but not the top result, and on httpx it ranked the right file first less often.
- Git history is the best predictor of which tests change. Adding the graph gives no
  statistically clear gain.
- For predicting the *other library files* a PR changes (38 PRs), nothing clearly beat the
  baseline, and the graph alone did worse: 34% of files found in the top 5 against 62%.
  The graph lists what depends on a change, which is often not what gets edited with it.

**The investigation agent**, on 20 of the 100 cases picked at random, with the same
pre-fix snapshots (it sees only PRs and issues finished before the fix):

| | right file ranked 1st | in top 3 | in top 5 | share of changed files found |
|---|---|---|---|---|
| search alone, same 20 cases | 70% | 90% | 95% | **90%** |
| agent | **90%** | **100%** | **100%** | 86% |

The agent put the right file first in 4 cases where search did not, and never the reverse
(+20 points, 95% interval +5 to +40). It lists fewer files (1.6 on average), so it finds
slightly fewer of *all* the files a fix touched. Reading its 20 reports against the real fixes,
the stated cause was right in 15, partly right in 3 and wrong in 2; that is one reviewer's
judgement (Claude's), not an automatic score. Proposed fixes were less reliable than the diagnosis.
Per-case results: [eval_results/AGENT.md](eval_results/AGENT.md).

Limits: 20 agent cases is a small sample; two small, well-known repos; files a PR changed stand in for "relevant" or
"affected"; and the embedding and chat models may have seen this public code, and even its
fixes, in training. Full
tables with intervals: [eval_results/RESULTS.md](eval_results/RESULTS.md). Reproduce with
`blastradius eval` (several hours on a laptop the first time, resumable, no API calls) and
`blastradius eval-agent` (about 260 Cohere calls).

To replay a single past issue and compare the report with the real fix, run
`blastradius replay OWNER/REPO ISSUE` (roughly 13 Cohere calls). It works for indexed
issues that were closed by a merged PR.

## The investigation agent

```powershell
.venv\Scripts\blastradius investigate "session is lost when..." --repo pallets/flask
```

A Cohere model picks from `search`, `read_code`, `impact`, `get_pr` and `get_issue` for up
to 12 rounds, then writes a report. Cited files, lines, PRs and issues are checked against
what it actually looked at. That check does not cover its reasoning, which is sometimes
wrong even when it states high confidence: treat the cause as a lead to verify.

## Using it from Claude Code (MCP)

`blastradius-mcp` is an MCP server (stdio) with read-only tools: `list_repos`,
`search`, `impact`, `read_code`, `get_pr`, `get_issue`. Register it once:

```powershell
claude mcp add blastradius -- C:\path\to\BlastRadius\.venv\Scripts\blastradius-mcp.exe
```

or put the same command in a project `.mcp.json` (git-ignored here, since the
path is machine-specific). Then ask Claude Code things like *"what breaks if I
change save_session in Flask?"*. The search models load in the background when
the server starts, so the first search takes a few seconds and later ones
about one.

## How search works

Symbols, PRs and issues are embedded locally with
`jinaai/jina-embeddings-v2-base-code` (ONNX via fastembed, cached in
`data/models`; no API key) into the pgvector `embeddings` table. Only new or
changed items are re-embedded. The first run over both repos takes about 15
minutes on a laptop CPU.

A query runs two retrievers per kind: Postgres full-text (the query's terms
OR-ed, identifiers split on `snake_case`/`camelCase`) and vector cosine
distance. Their rankings are merged with Reciprocal Rank Fusion
(`1/(60 + rank)`), and the top 30 are rescored by the cross-encoder
`jinaai/jina-reranker-v1-turbo-en`. Use `--no-rerank` to skip that step.

## How impact analysis works

`ingest` builds a graph of what depends on what (`edges` table):

- **calls**: resolved statically through imports and re-exports, nested scopes,
  `self`/`cls`/`super()` and the class MRO, and inferred variable types
  (`x = Client()`, `with Client() as x`, annotations, factory return types,
  class attributes, module globals such as Flask's `request`/`current_app`,
  and pytest fixtures). Calls into the stdlib or third-party code are dropped.
- **inherits**, **overrides**, **fixture** (a test uses a pytest fixture).

Each edge has a confidence: 1.0 when resolved exactly, 0.8 through an
inferred type, 0.3 or less when only the method name matched.

`impact` walks the edges backwards from the target (for a class: the class and
all its methods). Each hop scores `parent score x confidence x 0.85`, up to 3
hops. Overrides count both ways: a call resolved to a base method (the receiver's
declared type) reaches the subclass implementations at runtime, so a changed
override flags its base method's callers (edge `dispatch`). It reports affected code and tests, the test files to run, files that
historically change in the same commits (`file_cochange`), and the PRs that
touched the file, with the bug issues they closed. The risk label is a simple
heuristic over those counts.

Known gaps: dynamic dispatch the code can't show statically. For example,
Flask tests that call `client.get(...)` reach `Flask.wsgi_app` through
werkzeug, so those tests link to the app only through the `app` fixture.
See [Results](#results) for how well this predicts real changes.

## Installing pgvector on Windows (needed from Phase 3)

1. Install the C++ build tools (admin):
   ```powershell
   winget install Microsoft.VisualStudio.2022.BuildTools --override "--wait --passive --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
   ```
2. Open **x64 Native Tools Command Prompt for VS 2022** as Administrator and run:
   ```bat
   set "PGROOT=C:\Program Files\PostgreSQL\15"
   cd %TEMP%
   git clone --branch v0.8.7 https://github.com/pgvector/pgvector.git
   cd pgvector
   nmake /F Makefile.win
   nmake /F Makefile.win install
   ```
3. Verify: `psql -U postgres -d blastradius -c "CREATE EXTENSION vector;"`

## Layout

- `blastradius/ingest/ast_chunker.py`: tree-sitter Python chunker (symbols, line ranges, imports, calls, bases)
- `blastradius/ingest/git_history.py`: clone/update, first-parent log with numstat, PR number parsing
- `blastradius/ingest/github.py`: merged PRs, closed issues, PR→issue link extraction
- `blastradius/ingest/summarize.py`: Claude Haiku 5.5 summaries for symbols and PRs
- `blastradius/ingest/pipeline.py`: writes everything to Postgres; idempotent re-ingest, summaries kept for unchanged code
- `blastradius/graph/build.py`: call resolution, edges, file co-change
- `blastradius/graph/impact.py`: reverse traversal, ranking, history for `impact`
- `blastradius/search/embed.py`: incremental embedding of symbols, PRs, issues
- `blastradius/search/hybrid.py`: full-text + vector retrieval, RRF, cross-encoder rerank
- `blastradius/search/models.py`: local embedding/rerank models
- `blastradius/agent/`: the `investigate` agent (tool loop, Cohere client, citation check)
- `blastradius/evals/`: eval cases from history, pre-fix snapshots, metrics, report
- `blastradius/mcp_server.py`: MCP server exposing search/impact/code/PR/issue tools
- `blastradius/db/*.sql`: migrations

## License

[MIT](LICENSE)
