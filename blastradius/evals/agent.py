"""Score the investigation agent on issues replayed just before their fix.

The agent gets the issue's text and the usual tools, pointed at the pre-fix
snapshot. PRs merged and issues closed before that point are available to it;
the issue itself, its fix and everything later are not. Scored on whether the
files it says need changing are files the fix changed. Whether its explanation
is right is not scored automatically: reports are saved for reading.
"""
from __future__ import annotations

import json
import os
import random
from collections.abc import Callable
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import psycopg

from blastradius import db
from blastradius.agent.investigate import Investigation, files_to_change, investigate
from blastradius.agent.llm import BadToolCall, ModelError, default_model
from blastradius.config import Settings
from blastradius.evals import metrics as m
from blastradius.evals.cases import Case, _git, build_cases, is_lib
from blastradius.evals.run import QUERY_CHARS, SCHEMA, _cached_embed, _connect, _localize, _snapshot

SEED = 0
MAX_STEPS = 12
MAX_CALLS_PER_CASE = MAX_STEPS + 2


def copy_past_history(conn: psycopg.Connection, case: Case, repo_id: int) -> None:
    """PRs and issues finished before the base commit, with links and vectors."""
    cutoff = conn.execute("SELECT authored_at FROM commits WHERE repo_id = %s AND sha = %s",
                          (repo_id, case.base)).fetchone()["authored_at"]
    a = {"r": repo_id, "src": conn.execute("SELECT id FROM public.repos WHERE full_name = %s",
                                           (case.repo,)).fetchone()["id"],
         "t": cutoff, "issue": case.issue, "pr": case.pr}
    for table in ("pr_issue_links", "pr_files", "pull_requests", "issues"):
        conn.execute(f"DELETE FROM eval.{table} WHERE repo_id = %(r)s", a)
    conn.execute("DELETE FROM eval.embeddings WHERE repo_id = %(r)s AND kind <> 'symbol'", a)
    conn.execute(
        """INSERT INTO eval.pull_requests (repo_id, number, title, body, state, author, created_at,
                                           merged_at, merge_commit_sha, url, labels, summary)
           SELECT %(r)s, number, title, body, state, author, created_at, merged_at, merge_commit_sha,
                  url, labels, summary
           FROM public.pull_requests WHERE repo_id = %(src)s AND merged_at <= %(t)s AND number <> %(pr)s""", a)
    conn.execute(
        """INSERT INTO eval.issues (repo_id, number, title, body, state, author, created_at,
                                    closed_at, url, labels, is_bug)
           SELECT %(r)s, number, title, body, state, author, created_at, closed_at, url, labels, is_bug
           FROM public.issues WHERE repo_id = %(src)s AND closed_at <= %(t)s AND number <> %(issue)s""", a)
    conn.execute(
        """INSERT INTO eval.pr_files SELECT %(r)s, f.number, f.path, f.additions, f.deletions
           FROM public.pr_files f JOIN eval.pull_requests p ON p.repo_id = %(r)s AND p.number = f.number
           WHERE f.repo_id = %(src)s""", a)
    conn.execute(
        """INSERT INTO eval.pr_issue_links SELECT %(r)s, l.pr_number, l.issue_number, l.link_type
           FROM public.pr_issue_links l JOIN eval.pull_requests p ON p.repo_id = %(r)s AND p.number = l.pr_number
           WHERE l.repo_id = %(src)s AND l.issue_number <> %(issue)s""", a)
    conn.execute(
        """INSERT INTO eval.embeddings (repo_id, kind, key, model, text_hash, embedding)
           SELECT %(r)s, e.kind, e.key, e.model, e.text_hash, e.embedding FROM public.embeddings e
           WHERE e.repo_id = %(src)s AND (
             e.kind = 'pr' AND EXISTS (SELECT 1 FROM eval.pull_requests p
                                       WHERE p.repo_id = %(r)s AND p.number::text = e.key)
             OR e.kind = 'issue' AND EXISTS (SELECT 1 FROM eval.issues i
                                             WHERE i.repo_id = %(r)s AND i.number::text = e.key))""", a)
    conn.commit()


@contextmanager
def _tools_on_snapshot(settings: Settings):
    """Point the agent's tools at the eval schema and its worktrees."""
    os.environ["BLASTRADIUS_SCHEMA"] = SCHEMA
    os.environ["BLASTRADIUS_REPOS_DIR"] = str(settings.data_dir / "eval")
    try:
        yield
    finally:
        del os.environ["BLASTRADIUS_SCHEMA"], os.environ["BLASTRADIUS_REPOS_DIR"]


def question(case: Case) -> str:
    return f"{case.title}\n\n{case.body[:QUERY_CHARS]}"


def replay(settings: Settings, repo: str, issue: int, on_ready: Callable[[Case], None],
           on_tool: Callable[[str, str], None]) -> tuple[Case, Investigation, str]:
    """Investigate one past issue on the code from just before its fix.
    Returns the case, the investigation, and the real fix as a diff of library files."""
    with db.connect() as conn:
        cases, _ = build_cases(conn, settings.repos_dir, only=(repo, issue))
    if not cases:
        raise ValueError(f"{repo} issue #{issue} can't be replayed: it needs an indexed issue closed by an "
                         "indexed PR that changed existing library files")
    case = cases[0]
    with _connect() as conn, _connect() as cache_conn:
        cache_conn.autocommit = True
        copy_past_history(conn, case, _snapshot(conn, settings, case, _cached_embed(cache_conn)))
    on_ready(case)
    with _tools_on_snapshot(settings):
        result = investigate(question(case), repo, MAX_STEPS, on_tool=on_tool)
    clone = settings.repos_dir / repo.replace("/", "__")
    diff = _git(clone, "diff", "--no-renames", "--no-ext-diff", case.base, case.fix, "--", *case.lib_files) or ""
    return case, result, diff


def run(settings: Settings, n: int, max_calls: int, log: Callable[[str], None]) -> dict:
    with db.connect() as conn:
        cases, _ = build_cases(conn, settings.repos_dir)
    order = random.Random(SEED).sample(cases, len(cases))[:n]
    partial = settings.data_dir / "eval" / "agent_partial.jsonl"
    partial.parent.mkdir(parents=True, exist_ok=True)
    done = {}
    if partial.exists():
        done = {(r["repo"], r["pr"]): r for r in map(json.loads, partial.read_text("utf-8").splitlines())}
    calls = sum(r["model_calls"] for r in done.values())
    stopped = None

    with _connect() as conn, _connect() as cache_conn:
        cache_conn.autocommit = True
        embed = _cached_embed(cache_conn)
        for i, case in enumerate(order, 1):
            if (case.repo, case.pr) in done:
                continue
            if calls + MAX_CALLS_PER_CASE > max_calls:
                stopped = f"call limit ({calls} used)"
                break
            repo_id = _snapshot(conn, settings, case, embed)
            copy_past_history(conn, case, repo_id)
            ranked = _localize(conn, case)["hybrid + rerank"]
            conn.commit()
            model = default_model()
            try:
                with _tools_on_snapshot(settings):
                    r = investigate(question(case), case.repo, MAX_STEPS, model)
            except BadToolCall as e:  # the agent failed on this case: that is a miss, not a skip
                r = Investigation(f"(no report: {e})", model.calls)
            except ModelError as e:
                stopped = str(e)
                break
            calls += r.model_calls
            result = {"repo": case.repo, "pr": case.pr, "issue": case.issue, "title": case.title,
                      "base": case.base, "lib_files": case.lib_files,
                      "agent_files": [f for f in files_to_change(r.report) if is_lib(case.repo, f)],
                      "search_files": ranked, "model_calls": r.model_calls, "tool_calls": r.tool_calls,
                      "unverified": r.unverified, "report": r.report}
            done[case.repo, case.pr] = result
            with partial.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(result) + "\n")
            log(f"[{i}/{n}] {case.repo} PR #{case.pr} calls={r.model_calls} total={calls} "
                f"agent={result['agent_files']} truth={case.lib_files}")
    if stopped:
        log(f"stopped early: {stopped}; run again to continue")
    return {"date": str(date.today()), "model": default_model().model, "seed": SEED, "requested": n,
            "stopped": stopped, "cases": [done[c.repo, c.pr] for c in order if (c.repo, c.pr) in done]}


def scores(cases: list[dict], key: str) -> list[list[float]]:
    return [[m.hit_at(c[key], set(c["lib_files"]), k) for k in (1, 3, 5)]
            + [m.recall_at(c[key], set(c["lib_files"]), 5)] for c in cases]


def report(data: dict) -> str:
    cases = data["cases"]
    if not cases:
        return f"No cases finished ({data['stopped']})."
    L = [f"_{len(cases)} of {data['requested']} randomly sampled cases (seed {data['seed']}), "
         f"`{data['model']}`, run {data['date']}. 95% bootstrap interval in brackets._", "",
         "| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 |", "|---|---|---|---|---|"]
    for label, key in (("search alone, same cases", "search_files"), ("investigation agent", "agent_files")):
        cols = list(zip(*scores(cases, key)))
        cells = []
        for c in cols:
            lo, hi = m.bootstrap_ci(list(c))
            cells.append(f"{m.mean(list(c)):.0%} ({lo:.0%}-{hi:.0%})")
        L.append(f"| {label} | " + " | ".join(cells) + " |")
    listed = m.mean([len(c["agent_files"]) for c in cases])
    L += ["", f"The agent listed {listed:.1f} files per case on average and used "
          f"{m.mean([c['model_calls'] for c in cases]):.1f} model calls. "
          f"{sum(bool(c['unverified']) for c in cases)} reports had a citation that failed the check.", "",
          "| Case | Agent's files | Files the fix changed | 1st right |", "|---|---|---|---|"]
    for c in cases:
        title = c["title"].replace("|", "\\|")[:70]
        L.append(f"| {c['repo']} #{c['issue']} {title} | {', '.join(c['agent_files']) or '-'} | "
                 f"{', '.join(c['lib_files'])} | {'yes' if c['agent_files'][:1] and c['agent_files'][0] in c['lib_files'] else 'no'} |")
    return "\n".join(L)


def save(data: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "agent.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    (out_dir / "AGENT.md").write_text("# Agent eval results\n\n" + report(data) + "\n", encoding="utf-8")
