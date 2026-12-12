"""Blast radius of changing a symbol (or a whole file).

Walks dependency edges backwards from the changed symbols: whoever calls,
subclasses, overrides or uses (as a fixture) something affected is affected
too. Each hop multiplies the score by the edge's confidence and a decay
factor, so distant and guessed dependencies rank lower. History adds what
the static graph can't see: files that usually change together with the
target, and past PRs (bug fixes especially) that touched it.
"""
from __future__ import annotations

import heapq
from collections import defaultdict
from dataclasses import dataclass

import psycopg

DECAY = 0.85


@dataclass
class Hit:
    id: int
    depth: int
    score: float
    via_id: int | None
    via_kind: str | None


def is_test_path(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return path.startswith("tests/") or "/tests/" in path or name.startswith("test_")


def find_targets(conn: psycopg.Connection, query: str, repo: str | None = None) -> list[dict]:
    """Symbols matching a qualified name, a dotted suffix of one, or a file path."""
    q = query.strip().replace("\\", "/")
    base = """SELECT s.id, s.repo_id, r.full_name AS repo, s.kind, s.qualified_name, s.name,
                     s.parent_qualified_name, f.path, s.start_line, s.end_line
              FROM symbols s JOIN files f ON f.id = s.file_id JOIN repos r ON r.id = s.repo_id
              WHERE (%(repo)s::text IS NULL OR r.full_name = %(repo)s) AND """
    args = {"repo": repo, "q": q}
    if q.endswith(".py"):
        return conn.execute(base + "(f.path = %(q)s OR f.path LIKE '%%/' || %(q)s) ORDER BY s.start_line",
                            args).fetchall()
    rows = conn.execute(base + "s.qualified_name = %(q)s", args).fetchall()
    if not rows:
        rows = conn.execute(base + "s.qualified_name LIKE '%%.' || %(q)s ORDER BY length(s.qualified_name)",
                            args).fetchall()
    return rows


def _seed_ids(conn: psycopg.Connection, targets: list[dict]) -> set[int]:
    """Targets, plus the members of target classes (changing a class changes its methods)."""
    ids = {t["id"] for t in targets}
    for t in targets:
        if t["kind"] == "class":
            ids |= {r["id"] for r in conn.execute(
                "SELECT id FROM symbols WHERE repo_id = %s AND qualified_name LIKE %s",
                (t["repo_id"], t["qualified_name"] + ".%"))}
    return ids


def reverse_adjacency(edges) -> dict[int, list[tuple[int, str, float]]]:
    """dst -> [(src, kind, confidence)]: who depends on each symbol.

    Edges are (src_id, dst_id, kind, confidence), src depending on dst.
    """
    rev: dict[int, list[tuple[int, str, float]]] = defaultdict(list)
    for src, dst, kind, conf in edges:
        rev[dst].append((src, kind, conf))
        if kind == "overrides":
            # Calls are resolved to the method the receiver's declared type has,
            # often a base class method (self.session_interface.save_session ->
            # SessionInterface.save_session). At runtime they reach the override,
            # so an affected override makes its base method's callers affected.
            rev[src].append((dst, "dispatch", conf))
    return rev


def walk(rev: dict[int, list[tuple[int, str, float]]], seeds: set[int],
         max_depth: int = 3, min_score: float = 0.05) -> dict[int, Hit]:
    """Best-first reverse traversal; each symbol keeps its highest-scoring path."""
    best: dict[int, Hit] = {s: Hit(s, 0, 1.0, None, None) for s in seeds}
    heap = [(-1.0, s) for s in seeds]
    while heap:
        neg, node = heapq.heappop(heap)
        cur = best[node]
        if -neg < cur.score or cur.depth >= max_depth:
            continue
        for src, kind, conf in rev.get(node, []):
            if cur.via_kind == "dispatch" and kind == "overrides":
                continue  # reached a base method via one override: siblings aren't affected
            score = cur.score * conf * DECAY
            if score < min_score:
                continue
            old = best.get(src)
            if old is None or score > old.score:
                best[src] = Hit(src, cur.depth + 1, score, node, kind)
                heapq.heappush(heap, (-score, src))
    return best


def traverse(conn: psycopg.Connection, repo_id: int, seeds: set[int],
             max_depth: int = 3, min_score: float = 0.05) -> dict[int, Hit]:
    edges = conn.execute("SELECT src_id, dst_id, kind, confidence FROM edges WHERE repo_id = %s",
                         (repo_id,)).fetchall()
    rev = reverse_adjacency((e["src_id"], e["dst_id"], e["kind"], e["confidence"]) for e in edges)
    return walk(rev, seeds, max_depth, min_score)


def analyze(conn: psycopg.Connection, targets: list[dict], max_depth: int = 3,
            limit: int = 25) -> dict:
    repo_id = targets[0]["repo_id"]
    targets = [t for t in targets if t["repo_id"] == repo_id]
    seeds = _seed_ids(conn, targets)
    hits = traverse(conn, repo_id, seeds, max_depth)
    affected_ids = [h.id for h in hits.values() if h.id not in seeds]

    info = {r["id"]: r for r in conn.execute(
        """SELECT s.id, s.kind, s.qualified_name, f.path, s.start_line, s.summary
           FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.id = ANY(%s)""",
        (list(hits),))}

    def row(h: Hit) -> dict:
        i = info[h.id]
        return {"qualified_name": i["qualified_name"], "kind": i["kind"],
                "location": f"{i['path']}:{i['start_line']}", "depth": h.depth,
                "score": round(h.score, 3), "via": info[h.via_id]["qualified_name"] if h.via_id else None,
                "edge": h.via_kind, "summary": i["summary"]}

    ranked = sorted((hits[i] for i in affected_ids), key=lambda h: (-h.score, h.depth))
    code = [row(h) for h in ranked if not is_test_path(info[h.id]["path"])]
    tests = [row(h) for h in ranked if is_test_path(info[h.id]["path"])]
    test_files = sorted({t["location"].split(":")[0] for t in tests})

    paths = sorted({t["path"] for t in targets})
    cochange = conn.execute(
        """WITH touches AS (
               SELECT path, count(DISTINCT sha) AS n FROM commit_files
               WHERE repo_id = %(r)s AND path = ANY(%(p)s) GROUP BY path)
           SELECT c.path_b AS path, max(c.n_commits) AS together,
                  round(max(c.n_commits)::numeric / max(t.n), 2) AS ratio
           FROM file_cochange c JOIN touches t ON t.path = c.path_a
           WHERE c.repo_id = %(r)s AND c.path_a = ANY(%(p)s) AND NOT (c.path_b = ANY(%(p)s))
           GROUP BY c.path_b ORDER BY together DESC LIMIT 8""",
        {"r": repo_id, "p": paths}).fetchall()

    prs = conn.execute(
        """SELECT p.number, p.title, p.merged_at::date AS merged, p.url,
                  coalesce(array_agg(DISTINCT l.issue_number) FILTER (WHERE i.is_bug), '{}') AS bug_issues
           FROM pull_requests p
           JOIN pr_files pf ON pf.repo_id = p.repo_id AND pf.number = p.number
           LEFT JOIN pr_issue_links l ON l.repo_id = p.repo_id AND l.pr_number = p.number
                                      AND l.link_type = 'closes'
           LEFT JOIN issues i ON i.repo_id = l.repo_id AND i.number = l.issue_number
           WHERE p.repo_id = %s AND pf.path = ANY(%s)
           GROUP BY p.number, p.title, p.merged_at, p.url
           ORDER BY p.merged_at DESC NULLS LAST""",
        (repo_id, paths)).fetchall()
    churn = conn.execute(
        "SELECT coalesce(sum(churn_90d), 0) AS n FROM files WHERE repo_id = %s AND path = ANY(%s)",
        (repo_id, paths)).fetchone()["n"]

    direct = sum(1 for c in code if c["depth"] == 1)
    bugfix_prs = sum(1 for p in prs if p["bug_issues"])
    if direct >= 10 or len(code) >= 40 or bugfix_prs >= 3:
        risk = "high"
    elif direct >= 3 or len(code) >= 10 or len(test_files) >= 5:
        risk = "medium"
    else:
        risk = "low"

    return {
        "repo": targets[0]["repo"],
        "targets": [f"{t['qualified_name']} ({t['path']}:{t['start_line']})" for t in targets],
        "risk": risk,
        "counts": {"affected_code": len(code), "direct_dependents": direct,
                   "affected_tests": len(tests), "affected_test_files": len(test_files),
                   "prs_touching_file": len(prs), "bugfix_prs": bugfix_prs, "file_churn_90d": churn},
        "affected_code": code[:limit],
        "affected_tests": tests[:limit],
        "test_files": test_files,
        "cochanged_files": [dict(r) | {"ratio": float(r["ratio"])} for r in cochange],
        "recent_prs": [dict(p) | {"merged": str(p["merged"])} for p in prs[:8]],
    }
