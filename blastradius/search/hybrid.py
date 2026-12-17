"""Hybrid search over symbols, PRs and issues.

1. Two retrievers per kind: Postgres full-text (OR of the query's terms,
   ranked by ts_rank_cd) and pgvector cosine distance over embeddings.
2. Reciprocal Rank Fusion merges the ranked lists: score = sum 1/(60 + rank).
3. A cross-encoder rescores the fused top candidates against the query text.
"""
from __future__ import annotations

import re

import psycopg
from pgvector.psycopg import register_vector

from blastradius.config import EMBED_MODEL

RRF_K = 60
PER_LEG = 50          # candidates from each retriever
RERANK_POOL = 30      # fused candidates the cross-encoder sees
RERANK_CHARS = 800    # per candidate; longer barely changes the order but costs CPU
KINDS = ("symbol", "pr", "issue")

_STOP = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from",
    "how", "i", "if", "in", "is", "it", "of", "on", "or", "the", "this", "that", "to",
    "what", "when", "where", "which", "who", "why", "with", "get", "set", "code",
}


def query_terms(q: str) -> list[str]:
    """Search terms: words split on snake_case and camelCase, minus stopwords."""
    q = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", q).replace("_", " ")
    out: list[str] = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", q):
        w = w.lower()
        if len(w) > 1 and w not in _STOP and w not in out:
            out.append(w)
    return out


_FTS = {
    "symbol": """SELECT s.id::text AS key, ts_rank_cd(s.tsv, q) AS r
                 FROM symbols s, (SELECT to_tsquery('simple', %(t)s) || to_tsquery('english', %(t)s) AS q) x
                 WHERE s.repo_id = ANY(%(repos)s) AND s.tsv @@ x.q
                 ORDER BY r DESC LIMIT %(n)s""",
    "pr": """SELECT p.repo_id || ':' || p.number AS key, ts_rank_cd(p.tsv, q) AS r
             FROM pull_requests p, to_tsquery('english', %(t)s) q
             WHERE p.repo_id = ANY(%(repos)s) AND p.tsv @@ q ORDER BY r DESC LIMIT %(n)s""",
    "issue": """SELECT i.repo_id || ':' || i.number AS key, ts_rank_cd(i.tsv, q) AS r
                FROM issues i, to_tsquery('english', %(t)s) q
                WHERE i.repo_id = ANY(%(repos)s) AND i.tsv @@ q ORDER BY r DESC LIMIT %(n)s""",
}
_VEC = {
    "symbol": """SELECT s.id::text AS key FROM embeddings e
                 JOIN symbols s ON s.repo_id = e.repo_id AND e.key = s.qualified_name || '#' || s.content_hash
                 WHERE e.kind = 'symbol' AND e.model = %(m)s AND e.repo_id = ANY(%(repos)s)
                 ORDER BY e.embedding <=> %(v)s LIMIT %(n)s""",
    "pr": """SELECT e.repo_id || ':' || e.key AS key FROM embeddings e
             WHERE e.kind = 'pr' AND e.model = %(m)s AND e.repo_id = ANY(%(repos)s)
             ORDER BY e.embedding <=> %(v)s LIMIT %(n)s""",
    "issue": """SELECT e.repo_id || ':' || e.key AS key FROM embeddings e
                WHERE e.kind = 'issue' AND e.model = %(m)s AND e.repo_id = ANY(%(repos)s)
                ORDER BY e.embedding <=> %(v)s LIMIT %(n)s""",
}


def _details(conn: psycopg.Connection, kind: str, keys: list[str]) -> dict[str, dict]:
    if not keys:
        return {}
    if kind == "symbol":
        rows = conn.execute(
            """SELECT s.id::text AS key, r.full_name AS repo, s.kind AS symbol_kind, s.qualified_name,
                      f.path, s.start_line, s.end_line, s.summary, s.docstring, s.code
               FROM symbols s JOIN files f ON f.id = s.file_id JOIN repos r ON r.id = s.repo_id
               WHERE s.id = ANY(%s)""", ([int(k) for k in keys],)).fetchall()
        return {r["key"]: {
            "kind": "symbol", "repo": r["repo"], "title": r["qualified_name"],
            "ref": f"{r['path']}:{r['start_line']}-{r['end_line']}",
            "snippet": r["summary"] or (r["docstring"] or "").split("\n")[0],
            "rerank_text": f"{r['symbol_kind']} {r['qualified_name']}\n{r['summary'] or ''}\n{r['code']}"[:RERANK_CHARS],
        } for r in rows}
    table = "pull_requests" if kind == "pr" else "issues"
    extra = "summary" if kind == "pr" else "NULL::text AS summary"
    pairs = [tuple(map(int, k.split(":"))) for k in keys]
    rows = conn.execute(
        f"""SELECT t.repo_id || ':' || t.number AS key, r.full_name AS repo, t.number, t.title,
                   t.body, t.url, {extra}
            FROM {table} t JOIN repos r ON r.id = t.repo_id
            WHERE (t.repo_id, t.number) IN (SELECT * FROM unnest(%s::int[], %s::int[]))""",
        ([p[0] for p in pairs], [p[1] for p in pairs])).fetchall()
    label = "PR" if kind == "pr" else "Issue"
    return {r["key"]: {
        "kind": kind, "repo": r["repo"], "title": f"{label} #{r['number']}: {r['title']}",
        "ref": r["url"],
        "snippet": (r["summary"] or (r["body"] or "").strip().split("\n")[0])[:200],
        "rerank_text": f"{r['title']}\n{r['summary'] or ''}\n{r['body'] or ''}"[:RERANK_CHARS],
    } for r in rows}


def search(conn: psycopg.Connection, query: str, repos: list[str] | None = None,
           kinds: tuple[str, ...] = KINDS, k: int = 10, use_rerank: bool = True,
           retrievers: tuple[str, ...] = ("fts", "vec")) -> list[dict]:
    """Top k results. `retrievers` switches a leg off for ablations (see evals/)."""
    from blastradius.search.models import embed_query, rerank

    register_vector(conn)
    repo_ids = [r["id"] for r in conn.execute(
        "SELECT id FROM repos WHERE %(r)s::text[] IS NULL OR full_name = ANY(%(r)s)", {"r": repos})]
    terms = query_terms(query)
    tsq = " | ".join(terms)
    qv = embed_query(query) if "vec" in retrievers else None

    fused: dict[tuple[str, str], dict] = {}
    for kind in kinds:
        legs = []
        if tsq and "fts" in retrievers:
            legs.append(("fts", conn.execute(_FTS[kind], {"t": tsq, "repos": repo_ids, "n": PER_LEG}).fetchall()))
        if qv is not None:
            legs.append(("vec", conn.execute(_VEC[kind], {"v": qv, "m": EMBED_MODEL, "repos": repo_ids,
                                                          "n": PER_LEG}).fetchall()))
        for leg, rows in legs:
            for rank, row in enumerate(rows, 1):
                c = fused.setdefault((kind, row["key"]), {"rrf": 0.0, "ranks": {}})
                c["rrf"] += 1.0 / (RRF_K + rank)
                c["ranks"][leg] = rank

    pool = sorted(fused.items(), key=lambda kv: -kv[1]["rrf"])[: RERANK_POOL if use_rerank else k]
    details: dict[tuple[str, str], dict] = {}
    for kind in kinds:
        keys = [key for (kd, key), _ in pool if kd == kind]
        details |= {(kind, key): d for key, d in _details(conn, kind, keys).items()}

    results = []
    for ck, c in pool:
        if ck in details:
            results.append(details[ck] | {"rrf": round(c["rrf"], 4), "ranks": c["ranks"]})
    if use_rerank and results:
        scores = rerank(query, [r["rerank_text"] for r in results])
        for r, s in zip(results, scores):
            r["rerank"] = round(s, 3)
        results.sort(key=lambda r: -r["rerank"])
    for r in results:
        r.pop("rerank_text", None)
    return results[:k]
