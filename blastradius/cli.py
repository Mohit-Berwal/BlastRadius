from __future__ import annotations

import logging

import typer
from rich.console import Console
from rich.table import Table

from blastradius import db
from blastradius.config import DEFAULT_REPOS, get_settings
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
            if client:
                console.print("github:", pipeline.ingest_github(conn, repo_id, full_name, client,
                                                                max_prs, max_issues))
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
    import os
    from pathlib import Path
    return Path(os.environ.get("BLASTRADIUS_DATA_DIR", "./data")).resolve() / "repos"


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
