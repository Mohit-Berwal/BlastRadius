"""Run the retrieval and impact evals. Local only: no LLM or paid API calls.

Each case is replayed on a snapshot of the repo at the commit just before the
fix: the normal ingest, history, graph and embedding code runs on a git
worktree checked out there, into a separate Postgres schema (`eval`). Neither
the fix nor anything later is visible. Summaries are used only for symbols
whose code is identical to the version that was summarized.

Localization: query with the issue's title and body; does search rank the
library files the fix changed near the top?
Impact: given the symbols changed in one file, does impact rank the other
library files the same PR changed, and the test files it changed?
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import asdict
from datetime import date
from pathlib import Path

import psycopg
from pgvector.psycopg import register_vector

from blastradius import db
from blastradius.config import Settings
from blastradius.evals import metrics as m
from blastradius.evals.cases import Case, build_cases, changed_symbols, is_lib, is_test_module
from blastradius.graph.build import build_graph
from blastradius.graph.impact import traverse
from blastradius.ingest import pipeline
from blastradius.search.embed import _hash, embed_repo
from blastradius.search.hybrid import search

SCHEMA = "eval"
QUERY_CHARS = 1500   # of the issue body
SEARCH_K = 30        # symbols retrieved, then collapsed to files

SEARCH_VARIANTS: dict[str, dict] = {
    "keyword only": {"retrievers": ("fts",), "use_rerank": False},
    "vector only": {"retrievers": ("vec",), "use_rerank": False},
    "hybrid (RRF)": {"use_rerank": False},
    "hybrid + rerank": {"use_rerank": True},
}


def _connect() -> psycopg.Connection:
    conn = db.connect()
    conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    conn.commit()
    conn.execute(f"SET search_path TO {SCHEMA}, public")
    conn.commit()
    db.migrate(conn)
    conn.execute("DROP INDEX IF EXISTS eval.embeddings_hnsw_idx")  # exact vector search
    conn.execute("CREATE TABLE IF NOT EXISTS eval.vector_cache "
                 "(text_hash TEXT PRIMARY KEY, embedding vector(768) NOT NULL)")
    conn.commit()
    register_vector(conn)
    return conn


def _cached_embed(conn: psycopg.Connection) -> Callable[[list[str]], list]:
    """Embed through a cache, so re-running the eval doesn't re-embed.

    `conn` must be an autocommit connection of its own: vectors are then kept
    even if the case being replayed is interrupted.
    """
    from blastradius.search.models import embed_documents

    def embed(texts: list[str]) -> list:
        hashes = [_hash(t) for t in texts]
        have = {r["text_hash"]: r["embedding"] for r in conn.execute(
            "SELECT text_hash, embedding FROM eval.vector_cache WHERE text_hash = ANY(%s)", (hashes,))}
        new = {h: t for h, t in zip(hashes, texts) if h not in have}
        if new:
            vectors = embed_documents(list(new.values()))
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO eval.vector_cache VALUES (%s, %s) ON CONFLICT DO NOTHING",
                                list(zip(new, vectors)))
            have |= dict(zip(new, vectors))
        return [have[h] for h in hashes]
    return embed


def _checkout(settings: Settings, repo: str, sha: str) -> Path:
    clone = settings.repos_dir / repo.replace("/", "__")
    tree = settings.data_dir / "eval" / repo.replace("/", "__")
    if tree.exists():
        cmd = ["git", "-C", str(tree), "checkout", "--quiet", "--force", "--detach", sha]
    else:
        tree.parent.mkdir(parents=True, exist_ok=True)
        cmd = ["git", "-C", str(clone), "worktree", "add", "--quiet", "--force", "--detach", str(tree), sha]
    subprocess.run(cmd, check=True, capture_output=True)
    return tree


def _snapshot(conn: psycopg.Connection, settings: Settings, case: Case, embed) -> int:
    tree = _checkout(settings, case.repo, case.base)
    repo_id = pipeline.upsert_repo(conn, case.repo, "eval", case.base)
    conn.execute("DELETE FROM commits WHERE repo_id = %s", (repo_id,))
    pipeline.ingest_code(conn, repo_id, tree, case.repo)
    pipeline.ingest_history(conn, repo_id, tree)
    build_graph(conn, repo_id)
    embed_repo(conn, repo_id, embed_fn=embed)
    conn.commit()
    return repo_id


def _files_by_changes(conn: psycopg.Connection, repo_id: int) -> list[str]:
    """Baseline that ignores the question: files by number of past commits."""
    return [r["path"] for r in conn.execute(
        """SELECT f.path FROM files f
           LEFT JOIN commit_files cf ON cf.repo_id = f.repo_id AND cf.path = f.path
           WHERE f.repo_id = %s GROUP BY f.path ORDER BY count(cf.sha) DESC, f.path""", (repo_id,))]


def _localize(conn: psycopg.Connection, case: Case) -> dict[str, list[str]]:
    query = f"{case.title}\n{case.body[:QUERY_CHARS]}"
    out = {}
    for name, kw in SEARCH_VARIANTS.items():
        hits = search(conn, query, [case.repo], ("symbol",), SEARCH_K, **kw)
        files = [h["ref"].rsplit(":", 1)[0] for h in hits]
        out[name] = list(dict.fromkeys(f for f in files if is_lib(case.repo, f)))
    return out


def _impact_rankings(conn: psycopg.Connection, repo_id: int, seeds: set[int], seed_files: list[str],
                     symbol_path: dict[int, str], keep: Callable[[str], bool]) -> dict[str, list[str]]:
    best: dict[str, float] = {}
    for h in traverse(conn, repo_id, seeds).values():
        path = symbol_path[h.id]
        if h.depth and path not in seed_files and keep(path):
            best[path] = max(best.get(path, 0.0), h.score)
    graph = sorted(best, key=lambda p: (-best[p], p))
    history = [r["path"] for r in conn.execute(
        """SELECT path_b AS path, max(n_commits) AS n FROM file_cochange
           WHERE repo_id = %s AND path_a = ANY(%s) AND NOT (path_b = ANY(%s))
           GROUP BY path_b ORDER BY n DESC, path_b""", (repo_id, seed_files, seed_files)) if keep(r["path"])]
    return {"graph": graph, "git co-change": history, "graph + co-change": m.rrf(graph, history)}


def _run_case(conn: psycopg.Connection, settings: Settings, case: Case, embed) -> dict:
    repo_id = _snapshot(conn, settings, case, embed)
    by_changes = _files_by_changes(conn, repo_id)
    lib_files = [p for p in by_changes if is_lib(case.repo, p)]
    tests = [p for p in by_changes if is_test_module(p)]

    symbols = conn.execute(
        """SELECT s.id, s.start_line, s.end_line, f.path FROM symbols s
           JOIN files f ON f.id = s.file_id WHERE s.repo_id = %s""", (repo_id,)).fetchall()
    symbol_path = {s["id"]: s["path"] for s in symbols}
    seeds = {p: changed_symbols([s for s in symbols if s["path"] == p], case.hunks[p]) for p in case.lib_files}

    result = {k: v for k, v in asdict(case).items() if k not in ("hunks", "body")}
    result |= {"n_lib_files": len(lib_files), "n_test_files": len(tests),
               "issue_names_file": any(Path(p).name in case.title + case.body for p in case.lib_files
                                       if Path(p).name != "__init__.py"),
               "localization": {"most-changed files (baseline)": lib_files} | _localize(conn, case)}

    result["impact_code"] = []
    if len(case.lib_files) > 1:
        for p in case.lib_files:
            if seeds[p]:
                r = _impact_rankings(conn, repo_id, seeds[p], [p], symbol_path, lambda x: is_lib(case.repo, x))
                r["most-changed files (baseline)"] = [x for x in lib_files if x != p]
                result["impact_code"].append({"seed": p, "rankings": r})
    all_seeds = set().union(*seeds.values())
    result["impact_tests"] = None
    if case.test_files and all_seeds:
        r = _impact_rankings(conn, repo_id, all_seeds, case.lib_files, symbol_path, is_test_module)
        r["most-changed files (baseline)"] = tests
        result["impact_tests"] = r
    conn.commit()
    return result


def run(settings: Settings, limit: int | None = None, restart: bool = False,
        progress: Callable[[int, int, Case], None] | None = None) -> dict:
    """Run all cases. Finished cases are kept in data/eval/partial.jsonl until the
    run completes, so an interrupted run continues where it stopped."""
    with db.connect() as conn:
        cases, skipped = build_cases(conn, settings.repos_dir)
    if limit:
        cases = cases[:limit]
    partial = settings.data_dir / "eval" / "partial.jsonl"
    partial.parent.mkdir(parents=True, exist_ok=True)
    if restart:
        partial.unlink(missing_ok=True)
    done = {}
    if partial.exists():
        for line in partial.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            done[r["repo"], r["pr"]] = r

    with _connect() as conn, _connect() as cache_conn:
        cache_conn.autocommit = True
        embed = _cached_embed(cache_conn)
        for i, case in enumerate(cases, 1):
            if (case.repo, case.pr) in done:
                continue
            if progress:
                progress(i, len(cases), case)
            r = done[case.repo, case.pr] = _run_case(conn, settings, case, embed)
            with partial.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(r) + "\n")
    partial.unlink(missing_ok=True)
    return {"date": str(date.today()), "skipped": skipped,
            "cases": [done[c.repo, c.pr] for c in cases]}


# ---------------------------------------------------------------- report

ORDER = ["most-changed files (baseline)", *SEARCH_VARIANTS, "graph", "git co-change", "graph + co-change"]


def _rows(per_case: dict[str, list[list[float]]], n_cols: int) -> list[str]:
    """Markdown rows; the first metric also gets its 95% interval."""
    out = []
    for name in sorted(per_case, key=ORDER.index):
        cols = list(zip(*per_case[name]))
        lo, hi = m.bootstrap_ci(list(cols[0]))
        cells = [f"{m.mean(list(cols[0])):.0%} ({lo:.0%}-{hi:.0%})"]
        cells += [f"{m.mean(list(c)):.0%}" for c in cols[1:n_cols]]
        out.append(f"| {name} | " + " | ".join(cells) + " |")
    return out


def localization_scores(cases: list[dict]) -> dict[str, list[list[float]]]:
    out: dict[str, list[list[float]]] = {}
    for c in cases:
        truth = set(c["lib_files"])
        for name, ranked in c["localization"].items():
            out.setdefault(name, []).append(
                [m.hit_at(ranked, truth, 1), m.hit_at(ranked, truth, 3), m.hit_at(ranked, truth, 5),
                 m.recall_at(ranked, truth, 5), m.reciprocal_rank(ranked, truth)])
    return out


def impact_code_scores(cases: list[dict]) -> dict[str, list[list[float]]]:
    """Averaged over the seeds of a PR first, so large PRs don't dominate."""
    out: dict[str, list[list[float]]] = {}
    for c in cases:
        if not c["impact_code"]:
            continue
        for name in c["impact_code"][0]["rankings"]:
            per_seed = []
            for s in c["impact_code"]:
                truth, ranked = set(c["lib_files"]) - {s["seed"]}, s["rankings"][name]
                per_seed.append([m.hit_at(ranked, truth, 1), m.hit_at(ranked, truth, 3),
                                 m.recall_at(ranked, truth, 5)])
            out.setdefault(name, []).append([m.mean(list(col)) for col in zip(*per_seed)])
    return out


def impact_test_scores(cases: list[dict]) -> dict[str, list[list[float]]]:
    out: dict[str, list[list[float]]] = {}
    for c in cases:
        for name, ranked in (c["impact_tests"] or {}).items():
            truth = set(c["test_files"])
            out.setdefault(name, []).append(
                [m.hit_at(ranked, truth, 1), m.hit_at(ranked, truth, 3), m.recall_at(ranked, truth, 5),
                 m.recall_at(ranked, truth, len(ranked)), len(ranked) / c["n_test_files"]])
    return out


def report(data: dict) -> str:
    cases = data["cases"]
    repos = sorted({c["repo"] for c in cases})
    L = [f"_{len(cases)} issue/fix pairs ("
         + ", ".join(f"{r}: {sum(c['repo'] == r for c in cases)}" for r in repos)
         + f"), run {data['date']}. 95% bootstrap interval in brackets._", ""]
    head = "| | right file ranked 1st | in top 3 | in top 5 | share of changed files in top 5 | MRR |\n|---|---|---|---|---|---|"
    for label, subset in [("All", cases), *[(r, [c for c in cases if c["repo"] == r]) for r in repos]]:
        L += [f"### Finding the code from the issue: {label} (n={len(subset)})", "", head,
              *_rows(localization_scores(subset), 5), ""]
    code = impact_code_scores(cases)
    if code:
        L += [f"### Predicting the other library files a PR changes (n={len(next(iter(code.values())))} multi-file PRs)", "",
              "| | correct file ranked 1st | in top 3 | share found in top 5 |\n|---|---|---|---|", *_rows(code, 3), ""]
    tests = impact_test_scores(cases)
    if tests:
        L += [f"### Predicting the test files a PR changes (n={len(next(iter(tests.values())))} PRs)", "",
              "| | correct file ranked 1st | in top 3 | share found in top 5 | share found anywhere in list | test files listed |\n"
              "|---|---|---|---|---|---|", *_rows(tests, 5), ""]
    return "\n".join(L)


def save(data: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    (out_dir / "RESULTS.md").write_text("# Eval results\n\n" + report(data), encoding="utf-8")
