"""End-to-end Phase 1 ingestion into Postgres."""
from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from blastradius import summaries_file
from blastradius.config import Settings
from blastradius.ingest import git_history as gh
from blastradius.ingest.ast_chunker import parse_python
from blastradius.ingest.github import GitHubClient, extract_issue_links, is_bug
from blastradius.ingest.summarize import PR_SYSTEM, SYMBOL_SYSTEM, pr_prompt, summarize_many, symbol_prompt
from blastradius.config import SUMMARY_MODEL

log = logging.getLogger(__name__)


def upsert_repo(conn: psycopg.Connection, full_name: str, branch: str, sha: str) -> int:
    row = conn.execute(
        """INSERT INTO repos (full_name, default_branch, head_sha, ingested_at)
           VALUES (%s, %s, %s, now())
           ON CONFLICT (full_name) DO UPDATE
             SET default_branch = EXCLUDED.default_branch, head_sha = EXCLUDED.head_sha,
                 ingested_at = now()
           RETURNING id""",
        (full_name, branch, sha),
    ).fetchone()
    return row["id"]


def repo_id_for(conn: psycopg.Connection, full_name: str) -> int:
    row = conn.execute("SELECT id FROM repos WHERE full_name = %s", (full_name,)).fetchone()
    if not row:
        raise ValueError(f"{full_name} has not been ingested")
    return row["id"]


# ---------------------------------------------------------------- code

def ingest_code(conn: psycopg.Connection, repo_id: int, repo_path: Path, full_name: str) -> dict[str, int]:
    paths = gh.tracked_files(repo_path, ".py")
    last_sha = gh.last_commit_per_file(repo_path, paths)

    # Summaries from summaries/*.jsonl, then ones already in the DB (DB wins),
    # applied only to symbols whose code hash is unchanged.
    kept = summaries_file.load(full_name)
    kept |= {
        (r["qualified_name"], r["content_hash"]): (r["summary"], r["summary_model"])
        for r in conn.execute(
            "SELECT qualified_name, content_hash, summary, summary_model FROM symbols "
            "WHERE repo_id = %s AND summary IS NOT NULL", (repo_id,),
        )
    }

    n_files = n_syms = n_errors = 0
    with conn.transaction():
        conn.execute("DELETE FROM symbols WHERE repo_id = %s", (repo_id,))
        conn.execute(
            "DELETE FROM files WHERE repo_id = %s AND NOT (path = ANY(%s))", (repo_id, paths)
        )
        for path in paths:
            try:
                source = (repo_path / path).read_bytes()
                parsed = parse_python(path, source)
            except Exception as e:  # noqa: BLE001 - skip unparsable files, keep going
                log.warning("parse failed for %s: %s", path, e)
                n_errors += 1
                continue
            file_id = conn.execute(
                """INSERT INTO files (repo_id, path, language, module, imports, globals, last_commit_sha)
                   VALUES (%s, %s, 'python', %s, %s, %s, %s)
                   ON CONFLICT (repo_id, path) DO UPDATE
                     SET module = EXCLUDED.module, imports = EXCLUDED.imports,
                         globals = EXCLUDED.globals, last_commit_sha = EXCLUDED.last_commit_sha
                   RETURNING id""",
                (repo_id, path, parsed.module, Jsonb([i.__dict__ for i in parsed.imports]),
                 Jsonb(parsed.globals), last_sha.get(path)),
            ).fetchone()["id"]
            n_files += 1
            with conn.cursor() as cur:
                rows = []
                for s in parsed.symbols:
                    summary, model = kept.get((s.qualified_name, s.content_hash), (None, None))
                    rows.append((
                        repo_id, file_id, s.kind, s.name, s.qualified_name, s.parent_qualified_name,
                        s.start_line, s.end_line, s.signature, s.docstring, s.code,
                        Jsonb(s.calls), Jsonb(s.bases), Jsonb(s.meta), summary, model, s.content_hash,
                    ))
                cur.executemany(
                    """INSERT INTO symbols (repo_id, file_id, kind, name, qualified_name,
                         parent_qualified_name, start_line, end_line, signature, docstring, code,
                         calls, bases, meta, summary, summary_model, content_hash)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (repo_id, qualified_name, start_line) DO NOTHING""",
                    rows,
                )
                n_syms += len(rows)
    n_summarized = conn.execute(
        "SELECT count(*) AS n FROM symbols WHERE repo_id = %s AND summary IS NOT NULL", (repo_id,)
    ).fetchone()["n"]
    return {"files": n_files, "symbols": n_syms, "summarized": n_summarized, "parse_errors": n_errors}


# ---------------------------------------------------------------- git history

def ingest_history(conn: psycopg.Connection, repo_id: int, repo_path: Path) -> dict[str, int]:
    commits = gh.iter_commits(repo_path)
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO commits (repo_id, sha, author, authored_at, message, pr_number)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (repo_id, sha) DO UPDATE SET pr_number = EXCLUDED.pr_number""",
            [(repo_id, c.sha, c.author, c.authored_at, c.message, c.pr_number) for c in commits],
        )
        cur.executemany(
            """INSERT INTO commit_files (repo_id, sha, path, additions, deletions)
               VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            [(repo_id, c.sha, p, a, d) for c in commits for (p, a, d) in c.files],
        )
        # Churn relative to the newest commit, so results are reproducible
        # for a pinned checkout rather than drifting with wall-clock time.
        if commits:
            cutoff = commits[0].authored_at - timedelta(days=90)
            cur.execute(
                """UPDATE files f SET churn_90d = (
                       SELECT count(*) FROM commit_files cf
                       JOIN commits cm ON cm.repo_id = cf.repo_id AND cm.sha = cf.sha
                       WHERE cf.repo_id = f.repo_id AND cf.path = f.path AND cm.authored_at >= %s)
                   WHERE f.repo_id = %s""",
                (cutoff, repo_id),
            )
    return {"commits": len(commits), "commit_files": sum(len(c.files) for c in commits)}


# ---------------------------------------------------------------- GitHub

def ingest_github(
    conn: psycopg.Connection, repo_id: int, full_name: str, client: GitHubClient,
    max_prs: int, max_issues: int,
) -> dict[str, int]:
    n_prs = n_api_file_lookups = n_links = 0
    for pr in client.merged_pulls(full_name, limit=max_prs):
        labels = [l["name"] for l in pr.get("labels", [])]
        with conn.transaction():
            conn.execute(
                """INSERT INTO pull_requests (repo_id, number, title, body, state, author,
                     created_at, merged_at, merge_commit_sha, url, labels)
                   VALUES (%s,%s,%s,%s,'merged',%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (repo_id, number) DO UPDATE
                     SET title = EXCLUDED.title, body = EXCLUDED.body, labels = EXCLUDED.labels,
                         merge_commit_sha = EXCLUDED.merge_commit_sha""",
                (repo_id, pr["number"], pr["title"], pr.get("body"), (pr.get("user") or {}).get("login"),
                 pr.get("created_at"), pr.get("merged_at"), pr.get("merge_commit_sha"),
                 pr.get("html_url"), Jsonb(labels)),
            )
            # Prefer files from the local merge/squash commit; fall back to the API.
            local = conn.execute(
                """SELECT cf.path, cf.additions, cf.deletions FROM commit_files cf
                   JOIN commits c ON c.repo_id = cf.repo_id AND c.sha = cf.sha
                   WHERE c.repo_id = %s AND (c.sha = %s OR c.pr_number = %s)""",
                (repo_id, pr.get("merge_commit_sha"), pr["number"]),
            ).fetchall()
            if local:
                files = [(r["path"], r["additions"], r["deletions"]) for r in local]
            else:
                files = [(f["filename"], f.get("additions"), f.get("deletions"))
                         for f in client.pull_files(full_name, pr["number"])]
                n_api_file_lookups += 1
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO pr_files (repo_id, number, path, additions, deletions)
                       VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                    [(repo_id, pr["number"], p, a, d) for p, a, d in files],
                )
                links = extract_issue_links(f"{pr['title']}\n{pr.get('body') or ''}",
                                            (pr.get("user") or {}).get("login"))
                links.pop(pr["number"], None)
                cur.execute("DELETE FROM pr_issue_links WHERE repo_id = %s AND pr_number = %s",
                            (repo_id, pr["number"]))
                cur.executemany(
                    """INSERT INTO pr_issue_links (repo_id, pr_number, issue_number, link_type)
                       VALUES (%s,%s,%s,%s)
                       ON CONFLICT (repo_id, pr_number, issue_number) DO UPDATE SET link_type = EXCLUDED.link_type""",
                    [(repo_id, pr["number"], n, t) for n, t in links.items()],
                )
                n_links += len(links)
        n_prs += 1

    n_issues = 0
    with conn.transaction(), conn.cursor() as cur:
        rows = []
        for it in client.closed_issues(full_name, limit=max_issues):
            labels = [l["name"] for l in it.get("labels", [])]
            rows.append((
                repo_id, it["number"], it["title"], it.get("body"), it["state"],
                (it.get("user") or {}).get("login"), it.get("created_at"), it.get("closed_at"),
                it.get("html_url"), Jsonb(labels), is_bug(labels, it["title"]),
            ))
        cur.executemany(
            """INSERT INTO issues (repo_id, number, title, body, state, author, created_at,
                 closed_at, url, labels, is_bug)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT (repo_id, number) DO UPDATE
                 SET title = EXCLUDED.title, body = EXCLUDED.body, state = EXCLUDED.state,
                     labels = EXCLUDED.labels, is_bug = EXCLUDED.is_bug, closed_at = EXCLUDED.closed_at""",
            rows,
        )
        n_issues = len(rows)
    return {"prs": n_prs, "pr_api_file_lookups": n_api_file_lookups,
            "pr_issue_links": n_links, "issues": n_issues}


# ---------------------------------------------------------------- summaries

def summarize_repo(conn: psycopg.Connection, repo_id: int, limit: int | None, workers: int) -> dict[str, int]:
    syms = conn.execute(
        """SELECT s.id, s.qualified_name, s.kind, s.code, f.path FROM symbols s
           JOIN files f ON f.id = s.file_id
           WHERE s.repo_id = %s AND s.summary IS NULL
           ORDER BY f.path, s.start_line LIMIT %s""",
        (repo_id, limit),
    ).fetchall()

    def save_symbol(sym_id: object, summary: str) -> None:
        conn.execute("UPDATE symbols SET summary = %s, summary_model = %s WHERE id = %s",
                     (summary, SUMMARY_MODEL, sym_id))
        conn.commit()

    s_ok, s_fail = summarize_many(
        ((r["id"], symbol_prompt(r["path"], r["qualified_name"], r["kind"], r["code"])) for r in syms),
        SYMBOL_SYSTEM, save_symbol, workers=workers,
    )

    prs = conn.execute(
        """SELECT p.number, p.title, p.body,
                  coalesce(array_agg(pf.path) FILTER (WHERE pf.path IS NOT NULL), '{}') AS files
           FROM pull_requests p LEFT JOIN pr_files pf ON pf.repo_id = p.repo_id AND pf.number = p.number
           WHERE p.repo_id = %s AND p.summary IS NULL
           GROUP BY p.number, p.title, p.body LIMIT %s""",
        (repo_id, limit),
    ).fetchall()

    def save_pr(number: object, summary: str) -> None:
        conn.execute("UPDATE pull_requests SET summary = %s WHERE repo_id = %s AND number = %s",
                     (summary, repo_id, number))
        conn.commit()

    p_ok, p_fail = summarize_many(
        ((r["number"], pr_prompt(r["title"], r["body"], r["files"])) for r in prs),
        PR_SYSTEM, save_pr, workers=workers,
    )
    return {"symbols_summarized": s_ok, "symbols_failed": s_fail,
            "prs_summarized": p_ok, "prs_failed": p_fail}
