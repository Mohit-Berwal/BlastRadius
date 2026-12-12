# BlastRadius

Code-change impact analysis: given a file, symbol, diff or bug report, find the
root-cause code, who breaks if it changes, and which past PRs/issues touched
the same area, with `file:line` and PR citations.

Targets for development and the eval benchmark: `pallets/flask`, `encode/httpx`.

## Status

| Phase | What | State |
| --- | --- | --- |
| 1 | Repo clone, tree-sitter AST chunking, git history, GitHub PRs/issues, Claude summaries | **done** |
| 2 | Dependency/call graph + blast-radius traversal | **done** |
| 3 | Hybrid search (pgvector + Postgres FTS, RRF) + cross-encoder rerank | **done** |
| 4 | Investigation agent + MCP server | MCP server **done**; agent next |
| 5 | Eval suite (40-60 real bug PRs) + demo | |

## Setup (Windows)

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
copy .env.example .env    # then fill in DATABASE_URL and GITHUB_TOKEN
createdb -U postgres blastradius
```

Phase 3 also needs the pgvector extension in Postgres (see below).

Claude credentials: `ant auth login` (or set `ANTHROPIC_API_KEY`).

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
Phase 5 measures how much this misses against real bug-fix PRs.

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
- `blastradius/mcp_server.py`: MCP server exposing search/impact/code/PR/issue tools
- `blastradius/db/*.sql`: migrations
