from __future__ import annotations

import logging

import typer
from rich.console import Console
from rich.table import Table

from blastradius import db
from blastradius.config import DEFAULT_REPOS, get_settings
from blastradius.graph.build import build_graph
from blastradius.ingest import git_history as gh
from blastradius.ingest import pipeline
from blastradius.ingest.github import GitHubClient

app = typer.Typer(help="BlastRadius: code-change impact analysis.", no_args_is_help=True)
console = Console()


@app.callback()
def _main(verbose: bool = typer.Option(False, "--verbose", "-v")) -> None:
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")


@app.command()
def init_db() -> None:
    """Create the database schema (idempotent)."""
    with db.connect() as conn:
        applied = db.migrate(conn)
    console.print(f"Applied: {applied or 'nothing (up to date)'}")


@app.command()
def ingest(
    repos: list[str] = typer.Argument(None, help="owner/name; defaults to the built-in target repos"),
    max_prs: int = typer.Option(400, help="Most recently updated merged PRs to fetch"),
    max_issues: int = typer.Option(600, help="Most recently updated closed issues to fetch"),
    skip_github: bool = typer.Option(False, help="Only ingest code and git history"),
    skip_embed: bool = typer.Option(False, help="Don't compute search embeddings (slow the first time)"),
) -> None:
    """Clone repos, chunk code by AST, ingest git history and GitHub PRs/issues."""
    settings = get_settings()
    repos = repos or DEFAULT_REPOS
    client = None if skip_github else GitHubClient(settings.github_token)
    if client and not settings.github_token:
        console.print("[yellow]GITHUB_TOKEN not set: GitHub API is limited to 60 requests/hour.[/]")
    with db.connect() as conn:
        db.migrate(conn)
        for full_name in repos:
            console.rule(full_name)
            path = gh.clone_or_update(full_name, settings.repos_dir)
            repo_id = pipeline.upsert_repo(conn, full_name, gh.default_branch(path), gh.head_sha(path))
            conn.commit()
            console.print("code:", pipeline.ingest_code(conn, repo_id, path, full_name))
            console.print("history:", pipeline.ingest_history(conn, repo_id, path))
            console.print("graph:", build_graph(conn, repo_id))
            if client:
                console.print("github:", pipeline.ingest_github(conn, repo_id, full_name, client,
                                                                max_prs, max_issues))
            if not skip_embed:
                console.print("embeddings:", _embed(conn, repo_id))
    if client:
        client.close()


@app.command()
def summarize(
    repos: list[str] = typer.Argument(None),
    limit: int = typer.Option(None, help="Cap symbols/PRs summarized per repo (for a cheap trial run)"),
    workers: int = typer.Option(8),
) -> None:
    """Write 1-2 sentence Claude summaries for unsummarized symbols and PRs."""
    with db.connect() as conn:
        for full_name in repos or DEFAULT_REPOS:
            repo_id = pipeline.repo_id_for(conn, full_name)
            console.print(full_name, pipeline.summarize_repo(conn, repo_id, limit, workers))


def _local_symbols(full_name: str, scope: str):
    """Parse the local clone directly (no DB needed). scope: lib | tests | all."""
    from blastradius.ingest.ast_chunker import parse_python
    repo = get_settings_dirs() / full_name.replace("/", "__")
    if not repo.exists():
        raise typer.BadParameter(f"{repo} not found; run `blastradius ingest` (or clone) first")
    for f in gh.tracked_files(repo):
        is_test = f.startswith("tests/") or "/tests/" in f
        is_lib = not is_test and not f.startswith(("docs/", "examples/", "scripts/")) and "/" in f
        if scope == "lib" and not is_lib or scope == "tests" and not is_test:
            continue
        for s in parse_python(f, (repo / f).read_bytes()).symbols:
            yield f, s


def get_settings_dirs():
    return get_settings().repos_dir


@app.command()
def pending_summaries(
    repo: str,
    out: str = typer.Option(..., help="File to write the batch to"),
    scope: str = typer.Option("lib", help="lib | tests | all"),
    batch: int = typer.Option(60),
) -> None:
    """Dump the next batch of symbols lacking a summary in summaries/*.jsonl."""
    from blastradius import summaries_file
    have = summaries_file.load(repo)
    todo = [(f, s) for f, s in _local_symbols(repo, scope) if (s.qualified_name, s.content_hash) not in have]
    chunk = todo[:batch]
    with open(out, "w", encoding="utf-8") as fh:
        for f, s in chunk:
            fh.write(f"### {s.qualified_name}\t{s.content_hash}\t{f}:{s.start_line}-{s.end_line}\t{s.kind}\n")
            fh.write(s.code + "\n\n")
    console.print(f"{len(chunk)} written to {out}; {len(todo) - len(chunk)} remaining after this batch")


@app.command()
def add_summaries(
    repo: str,
    tsv: str = typer.Argument(..., help="Lines of: qualified_name<TAB>content_hash<TAB>summary"),
    model: str = typer.Option("claude-opus-5-5 (claude-code session)"),
) -> None:
    """Merge hand/session-written summaries into summaries/<repo>.jsonl."""
    from blastradius import summaries_file
    valid: set[tuple[str, str]] = set()
    by_qn: dict[str, list[str]] = {}
    for _, s in _local_symbols(repo, "all"):
        valid.add((s.qualified_name, s.content_hash))
        by_qn.setdefault(s.qualified_name, []).append(s.content_hash)
    entries, bad = [], []
    for line in open(tsv, encoding="utf-8"):
        if not line.strip():
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 3 or not parts[2].strip():
            bad.append(line.strip()[:80]); continue
        qn, h, summary = parts
        if h == "-":  # resolve the current hash when the name is unambiguous
            hashes = by_qn.get(qn, [])
            if len(hashes) != 1:
                bad.append(f"cannot resolve hash for {qn} ({len(hashes)} matches)"); continue
            h = hashes[0]
        if (qn, h) not in valid:
            bad.append(f"unknown symbol/hash: {qn} {h}"); continue
        entries.append({"qualified_name": qn, "content_hash": h, "summary": summary.strip(), "model": model})
    n = summaries_file.merge(repo, entries)
    console.print(f"merged {n}; rejected {len(bad)}")
    for b in bad[:20]:
        console.print(f"  [red]{b}[/]")


@app.command("build-graph")
def build_graph_cmd(repos: list[str] = typer.Argument(None)) -> None:
    """(Re)build the dependency graph and co-change table from ingested data."""
    with db.connect() as conn:
        db.migrate(conn)
        for full_name in repos or DEFAULT_REPOS:
            console.print(full_name, build_graph(conn, pipeline.repo_id_for(conn, full_name)))


@app.command()
def impact(
    target: str = typer.Argument(..., help="Qualified name (or dotted suffix: Flask.make_response), or a file path"),
    repo: str = typer.Option(None, help="owner/name, when the name exists in several repos"),
    depth: int = typer.Option(3, help="Max hops through the dependency graph"),
    limit: int = typer.Option(20, help="Rows shown per section"),
    as_json: bool = typer.Option(False, "--json", help="Print the full result as JSON"),
) -> None:
    """What could break if TARGET changes: dependents, affected tests, co-changed files, PR history."""
    import json

    from blastradius.graph.impact import analyze, find_targets
    with db.connect() as conn:
        targets = find_targets(conn, target, repo)
        if not targets:
            console.print(f"[red]No symbol or file matches {target!r}.[/]")
            raise typer.Exit(1)
        distinct = {t["qualified_name"] for t in targets}
        if not target.endswith(".py") and len(distinct) > 1:
            console.print(f"[yellow]{target!r} is ambiguous; use one of:[/]")
            for t in targets[:30]:
                console.print(f"  {t['qualified_name']}  [dim]{t['repo']} {t['path']}:{t['start_line']}[/]")
            raise typer.Exit(1)
        result = analyze(conn, targets, depth, limit)
    if as_json:
        console.print_json(json.dumps(result, default=str))
        return

    colour = {"high": "red", "medium": "yellow", "low": "green"}[result["risk"]]
    console.rule(f"Blast radius in {result['repo']}")
    for t in result["targets"][:10]:
        console.print(f"  target: {t}")
    if len(result["targets"]) > 10:
        console.print(f"  ... and {len(result['targets']) - 10} more symbols in the file")
    c = result["counts"]
    console.print(f"  risk: [bold {colour}]{result['risk'].upper()}[/]   "
                  f"{c['affected_code']} code symbols ({c['direct_dependents']} direct), "
                  f"{c['affected_tests']} tests in {c['affected_test_files']} files, "
                  f"{c['prs_touching_file']} past PRs ({c['bugfix_prs']} bug fixes), "
                  f"{c['file_churn_90d']} commits in last 90 days")

    def table(title: str, rows: list[dict]) -> None:
        if not rows:
            return
        t = Table(title=title, title_justify="left")
        for col in ("score", "hops", "symbol", "via", "location"):
            t.add_column(col, overflow="fold")
        for r in rows:
            t.add_row(f"{r['score']:.2f}", str(r["depth"]), r["qualified_name"],
                      f"{r['edge']}: {'.'.join(r['via'].split('.')[-2:])}" if r["via"] else "", r["location"])
        console.print(t)

    table("Affected code", result["affected_code"])
    table("Affected tests", result["affected_tests"])
    if result["test_files"]:
        console.print("[bold]Run these test files:[/] " + " ".join(result["test_files"]))
    if result["cochanged_files"]:
        t = Table("file", "changed together", "share of target's commits",
                  title="Usually changes together with the target (git history)", title_justify="left")
        for r in result["cochanged_files"]:
            t.add_row(r["path"], str(r["together"]), f"{r['ratio']:.0%}")
        console.print(t)
    if result["recent_prs"]:
        t = Table("PR", "merged", "title", "fixed bug issues",
                  title="Recent PRs touching the target's file", title_justify="left")
        for p in result["recent_prs"]:
            t.add_row(f"#{p['number']}", p["merged"], p["title"],
                      ", ".join(f"#{n}" for n in p["bug_issues"]))
        console.print(t)


def _embed(conn, repo_id: int) -> dict:
    from rich.progress import Progress

    from blastradius.search.embed import embed_repo
    with Progress(console=console, transient=True) as bar:
        task = bar.add_task("embedding", total=None)
        return embed_repo(conn, repo_id, progress=lambda done, total: bar.update(task, completed=done, total=total))


@app.command()
def embed(repos: list[str] = typer.Argument(None)) -> None:
    """Compute missing/stale search embeddings for symbols, PRs and issues."""
    with db.connect() as conn:
        db.migrate(conn)
        for full_name in repos or DEFAULT_REPOS:
            console.print(full_name, _embed(conn, pipeline.repo_id_for(conn, full_name)))


@app.command()
def search(
    query: str = typer.Argument(..., help='Natural language or identifiers, e.g. "where are redirects followed"'),
    repo: list[str] = typer.Option(None, help="Limit to owner/name (repeatable)"),
    kind: list[str] = typer.Option(None, help="symbol | pr | issue (repeatable); default all"),
    k: int = typer.Option(10, help="Results to show"),
    no_rerank: bool = typer.Option(False, "--no-rerank", help="Skip the cross-encoder (faster)"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Hybrid search: full-text + vector retrieval, fused with RRF, reranked by a cross-encoder."""
    import json

    from blastradius.search.hybrid import KINDS
    from blastradius.search.hybrid import search as hybrid_search
    kinds = tuple(kind) if kind else KINDS
    if bad := [x for x in kinds if x not in KINDS]:
        raise typer.BadParameter(f"unknown kind(s): {bad}")
    with db.connect() as conn:
        results = hybrid_search(conn, query, repo or None, kinds, k, not no_rerank)
    if as_json:
        console.print_json(json.dumps(results, default=str))
        return
    t = Table("#", "score", "kind", "result", "where", title=f"Search: {query}", title_justify="left",
              show_lines=True)
    for i, r in enumerate(results, 1):
        score = f"{r['rerank']:.2f}" if "rerank" in r else f"{r['rrf']:.3f}"
        body = f"[bold]{r['title']}[/]\n[dim]{r['snippet'] or ''}[/]"
        t.add_row(str(i), score, r["kind"], body, f"{r['repo']}\n{r['ref']}")
    console.print(t)


@app.command()
def investigate(
    question: str = typer.Argument(..., help="A bug report or planned change, in plain English"),
    repo: str = typer.Option(None, help="owner/name to investigate"),
    max_steps: int = typer.Option(12, help="Max rounds of tool use"),
    out: str = typer.Option(None, help="Also save the report to this file"),
) -> None:
    """Let the AI agent investigate: root cause, what else is affected, tests to run."""
    from pathlib import Path

    from rich.markdown import Markdown
    from rich.markup import escape

    from blastradius.agent.investigate import investigate as run_agent
    from blastradius.agent.llm import ModelError
    try:
        r = run_agent(question, repo, max_steps,
                      on_tool=lambda n, a: console.print(f"[dim]> {n} {escape(a[:140])}[/]"))
    except (ModelError, ValueError) as e:
        console.print(f"[red]{escape(str(e))}[/]")
        raise typer.Exit(1) from None
    console.print(Markdown(r.report))
    if r.unverified:
        console.print("[yellow]Citations that could not be verified:[/] " + escape("; ".join(r.unverified)))
    console.print(f"[dim]{r.model_calls} model calls, {len(r.tool_calls)} tool calls[/]")
    if out:
        Path(out).write_text(r.report, encoding="utf-8")


@app.command()
def replay(
    repo: str = typer.Argument(..., help="owner/name"),
    issue: int = typer.Argument(..., help="Number of an issue that a merged PR closed"),
    out: str = typer.Option(None, help="Also save the report and the real fix to this markdown file"),
) -> None:
    """Investigate a past issue on the code from just before its fix, then show the real fix."""
    from pathlib import Path

    from rich.markdown import Markdown
    from rich.markup import escape
    from rich.syntax import Syntax

    from blastradius.agent.llm import ModelError
    from blastradius.evals.agent import replay as run_replay
    steps: list[str] = []

    def ready(case) -> None:
        console.rule(f"{repo} issue #{issue}")
        console.print(f"[bold]{escape(case.title)}[/]")
        console.print(f"[dim]Code as of {case.base[:8]}, just before the fix. The agent can't see the fix.[/]\n")

    def tool(name: str, args: str) -> None:
        steps.append(f"{name} {args}")
        console.print(f"[dim]> {name} {escape(args[:140])}[/]")

    console.print("[dim]Rebuilding the index from before the fix...[/]")
    try:
        case, r, diff = run_replay(get_settings(), repo, issue, ready, tool)
    except (ModelError, ValueError) as e:
        console.print(f"[red]{escape(str(e))}[/]")
        raise typer.Exit(1) from None
    console.print(Markdown(r.report))
    if r.unverified:
        console.print("[yellow]Citations that could not be verified:[/] " + escape("; ".join(r.unverified)))
    console.rule(f"The real fix: PR #{case.pr}")
    console.print(Syntax(diff, "diff", background_color="default"))
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(
            f"# Replay: {repo} issue #{issue}\n\n**{case.title}**\n\n"
            f"Unedited output of `blastradius replay {repo} {issue}`, run on commit `{case.base[:8]}`, just before "
            f"the fix. The agent could not see the issue's fix or anything later.\n\n## Agent's steps\n\n```\n"
            + "\n".join(steps) + "\n```\n\n## Agent's report\n\n" + r.report.replace("\n## ", "\n### ").replace("## ", "### ", 1)
            + f"\n\n## The real fix (PR #{case.pr})\n\n```diff\n{diff}```\n", encoding="utf-8")


@app.command("eval")
def eval_cmd(
    limit: int = typer.Option(None, help="Only the first N cases (trial run)"),
    out: str = typer.Option("eval_results", help="Folder for results.json and RESULTS.md"),
    restart: bool = typer.Option(False, help="Discard an interrupted run (do this after changing the code)"),
) -> None:
    """Score search and impact on real issue/fix pairs, replayed before each fix (local, no API).

    Interrupted runs continue where they stopped.
    """
    from pathlib import Path

    from blastradius.evals import run as ev
    data = ev.run(get_settings(), limit, restart, lambda i, n, c: print(f"[{i}/{n}] {c.repo} PR #{c.pr}", flush=True))
    ev.save(data, Path(out))
    print(ev.report(data))


@app.command("eval-agent")
def eval_agent_cmd(
    n: int = typer.Option(20, help="Cases, sampled at random with a fixed seed"),
    max_calls: int = typer.Option(300, help="Stop before exceeding this many model calls"),
    out: str = typer.Option("eval_results"),
) -> None:
    """Score `investigate` on issues replayed before their fix. Uses the model API."""
    from pathlib import Path

    from blastradius.evals import agent as ev
    data = ev.run(get_settings(), n, max_calls, lambda m: print(m, flush=True))
    ev.save(data, Path(out))
    print(ev.report(data))


@app.command()
def stats() -> None:
    """Show what's been ingested."""
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT r.full_name,
                 (SELECT count(*) FROM files f WHERE f.repo_id = r.id) AS files,
                 (SELECT count(*) FROM symbols s WHERE s.repo_id = r.id) AS symbols,
                 (SELECT count(*) FROM symbols s WHERE s.repo_id = r.id AND s.summary IS NOT NULL) AS summarized,
                 (SELECT count(*) FROM commits c WHERE c.repo_id = r.id) AS commits,
                 (SELECT count(*) FROM pull_requests p WHERE p.repo_id = r.id) AS prs,
                 (SELECT count(*) FROM issues i WHERE i.repo_id = r.id) AS issues,
                 (SELECT count(*) FROM issues i WHERE i.repo_id = r.id AND i.is_bug) AS bug_issues,
                 (SELECT count(*) FROM pr_issue_links l WHERE l.repo_id = r.id AND l.link_type = 'closes') AS closing_links
               FROM repos r ORDER BY r.full_name"""
        ).fetchall()
    if not rows:
        console.print("Nothing ingested yet.")
        return
    t = Table(*rows[0].keys())
    for r in rows:
        t.add_row(*(str(v) for v in r.values()))
    console.print(t)


if __name__ == "__main__":
    app()
