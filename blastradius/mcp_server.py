"""MCP server: BlastRadius tools for any MCP client (Claude Code, Claude Desktop, ...).

Runs over stdio. Every tool is read-only. The search models are loaded once
in the background at startup, so only the very first search waits on them.

Nothing may be printed to stdout: on stdio it carries the protocol.
"""
from __future__ import annotations

import logging
import sys
import threading

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from blastradius import db
from blastradius.config import get_settings

log = logging.getLogger("blastradius.mcp")

MAX_READ_LINES = 300
MAX_BODY_CHARS = 4000

INSTRUCTIONS = """\
BlastRadius indexes Python repositories (code split by function/class, git
history, merged PRs, closed issues, a static dependency graph) to answer:
where is the code behind this bug/feature, and what breaks if it changes?

Typical investigation:
1. search: find candidate code, PRs and issues from a description or identifiers.
2. read_code: read the most promising symbols (by qualified name) to confirm.
3. impact: for the suspected root cause or planned change, get dependents,
   affected tests, co-changing files and past PRs.
4. get_pr / get_issue: read related history (past fixes in the same area).
Cite file:line and PR/issue numbers. The dependency graph is static: calls
made dynamically or through third-party libraries are not in it.
"""

server = MCPServer("blastradius", instructions=INSTRUCTIONS)
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=False)


def _repo_names(conn) -> list[str]:
    return [r["full_name"] for r in conn.execute("SELECT full_name FROM repos ORDER BY full_name")]


@server.tool(annotations=READ_ONLY)
def list_repos() -> list[dict]:
    """Repositories that are indexed, with counts of what is available for each."""
    with db.connect() as conn:
        return conn.execute(
            """SELECT r.full_name AS repo, r.head_sha,
                 (SELECT count(*) FROM files f WHERE f.repo_id = r.id) AS files,
                 (SELECT count(*) FROM symbols s WHERE s.repo_id = r.id) AS symbols,
                 (SELECT count(*) FROM pull_requests p WHERE p.repo_id = r.id) AS prs,
                 (SELECT count(*) FROM issues i WHERE i.repo_id = r.id) AS issues
               FROM repos r ORDER BY r.full_name""").fetchall()


@server.tool(annotations=READ_ONLY)
def search(query: str, repo: str | None = None, kinds: list[str] | None = None, k: int = 8) -> list[dict]:
    """Hybrid search (full-text + vector, fused, cross-encoder reranked) over code
    symbols, merged PRs and closed issues.

    query: natural language ("session cookie not saved") or identifiers ("max_redirects").
    repo: owner/name to restrict to, e.g. "pallets/flask". Default: all repos.
    kinds: any of "symbol", "pr", "issue". Default: all three.
    k: number of results (max 25).
    Symbol results have `title` = qualified name (pass it to read_code / impact)
    and `ref` = file:start-end.
    """
    from blastradius.search.hybrid import KINDS
    from blastradius.search.hybrid import search as hybrid_search
    kinds_t = tuple(kinds) if kinds else KINDS
    if bad := [x for x in kinds_t if x not in KINDS]:
        raise ValueError(f"unknown kinds {bad}; use symbol, pr, issue")
    with db.connect() as conn:
        results = hybrid_search(conn, query, [repo] if repo else None, kinds_t, max(1, min(k, 25)))
    for r in results:
        r.pop("ranks", None)
        r.pop("rrf", None)
    return results


@server.tool(annotations=READ_ONLY)
def impact(target: str, repo: str | None = None, depth: int = 3, limit: int = 15) -> dict:
    """Blast radius of changing `target`: code and tests that depend on it
    (through calls, inheritance, overrides, pytest fixtures), test files to run,
    files that historically change in the same commits, and recent PRs that
    touched its file (with bug issues they fixed).

    target: a qualified name ("flask.sessions.SecureCookieSessionInterface.save_session"),
      a unique dotted suffix ("SecureCookieSessionInterface.save_session"), or a
      repo-relative file path ending in .py (all symbols in that file).
    depth: max hops through the dependency graph (1-5).
    If the name is ambiguous, returns {"ambiguous": [...]} to choose from.
    """
    from blastradius.graph.impact import analyze, find_targets
    with db.connect() as conn:
        targets = find_targets(conn, target, repo)
        if not targets:
            return {"error": f"no symbol or file matches {target!r}",
                    "hint": "use search to find the qualified name"}
        names = {t["qualified_name"] for t in targets}
        if not target.endswith(".py") and len(names) > 1:
            return {"ambiguous": [{"qualified_name": t["qualified_name"], "repo": t["repo"],
                                   "location": f"{t['path']}:{t['start_line']}"} for t in targets[:30]]}
        return analyze(conn, targets, max(1, min(depth, 5)), max(1, min(limit, 50)))


@server.tool(annotations=READ_ONLY)
def read_code(repo: str, symbol: str | None = None, path: str | None = None,
              start_line: int | None = None, end_line: int | None = None) -> dict:
    """Read source from an indexed repo, with line numbers.

    Either `symbol` (qualified name or unique dotted suffix: returns that
    function/class), or `path` (repo-relative) with optional start_line/end_line.
    At most 300 lines are returned per call.
    """
    settings = get_settings()
    with db.connect() as conn:
        if repo not in _repo_names(conn):
            return {"error": f"unknown repo {repo!r}", "repos": _repo_names(conn)}
        if symbol:
            from blastradius.graph.impact import find_targets
            hits = find_targets(conn, symbol, repo)
            names = {h["qualified_name"] for h in hits}
            if not hits:
                return {"error": f"no symbol matches {symbol!r} in {repo}"}
            if len(names) > 1:
                return {"ambiguous": sorted(names)[:30]}
            path, start_line, end_line = hits[0]["path"], hits[0]["start_line"], hits[0]["end_line"]
    if not path:
        return {"error": "give either symbol or path"}

    root = (settings.repos_dir / repo.replace("/", "__")).resolve()
    file = (root / path).resolve()
    if not file.is_relative_to(root) or not file.is_file():
        return {"error": f"{path!r} is not a file in {repo}"}
    lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
    start = max(1, start_line or 1)
    end = min(len(lines), end_line or start + MAX_READ_LINES - 1, start + MAX_READ_LINES - 1)
    width = len(str(end))
    return {
        "repo": repo, "path": path, "start_line": start, "end_line": end, "total_lines": len(lines),
        "truncated": bool(end_line and end_line > end),
        "code": "\n".join(f"{n:>{width}}  {lines[n - 1]}" for n in range(start, end + 1)),
    }


def _cap(text: str | None) -> str:
    text = text or ""
    return text if len(text) <= MAX_BODY_CHARS else text[:MAX_BODY_CHARS] + "\n...(truncated)"


@server.tool(annotations=READ_ONLY)
def get_pr(repo: str, number: int) -> dict:
    """A merged pull request: title, description, files changed, and the issues
    it closes or references."""
    with db.connect() as conn:
        pr = conn.execute(
            """SELECT p.number, p.title, p.body, p.author, p.merged_at::date AS merged, p.url,
                      p.labels, p.summary
               FROM pull_requests p JOIN repos r ON r.id = p.repo_id
               WHERE r.full_name = %s AND p.number = %s""", (repo, number)).fetchone()
        if not pr:
            return {"error": f"PR #{number} is not indexed for {repo} (only recent merged PRs are)"}
        files = conn.execute(
            """SELECT pf.path, pf.additions, pf.deletions FROM pr_files pf JOIN repos r ON r.id = pf.repo_id
               WHERE r.full_name = %s AND pf.number = %s ORDER BY pf.path""", (repo, number)).fetchall()
        issues = conn.execute(
            """SELECT l.issue_number, l.link_type, i.title, i.is_bug
               FROM pr_issue_links l JOIN repos r ON r.id = l.repo_id
               LEFT JOIN issues i ON i.repo_id = l.repo_id AND i.number = l.issue_number
               WHERE r.full_name = %s AND l.pr_number = %s ORDER BY l.link_type, l.issue_number""",
            (repo, number)).fetchall()
    return {**pr, "merged": str(pr["merged"]), "body": _cap(pr["body"]), "files": files, "issues": issues}


@server.tool(annotations=READ_ONLY)
def get_issue(repo: str, number: int) -> dict:
    """A closed issue: title, description, labels, and the merged PRs that
    close or reference it."""
    with db.connect() as conn:
        issue = conn.execute(
            """SELECT i.number, i.title, i.body, i.author, i.labels, i.is_bug,
                      i.closed_at::date AS closed, i.url
               FROM issues i JOIN repos r ON r.id = i.repo_id
               WHERE r.full_name = %s AND i.number = %s""", (repo, number)).fetchone()
        prs = conn.execute(
            """SELECT l.pr_number, l.link_type, p.title, p.merged_at::date AS merged
               FROM pr_issue_links l JOIN repos r ON r.id = l.repo_id
               LEFT JOIN pull_requests p ON p.repo_id = l.repo_id AND p.number = l.pr_number
               WHERE r.full_name = %s AND l.issue_number = %s ORDER BY l.pr_number""",
            (repo, number)).fetchall()
    if not issue:
        return {"error": f"issue #{number} is not indexed for {repo} (only recent closed issues are)",
                "linked_prs": [dict(p) | {"merged": str(p["merged"])} for p in prs]}
    return {**issue, "closed": str(issue["closed"]), "body": _cap(issue["body"]),
            "linked_prs": [dict(p) | {"merged": str(p["merged"])} for p in prs]}


def _warm_models() -> None:
    try:
        from blastradius.search.models import embed_query, rerank
        # Real calls, not just loads: ONNX's first inference is several times
        # slower than later ones, so pay that here rather than on the first search.
        embed_query("warm up")
        rerank("warm up", ["def warm_up():\n    return 'model'" * 20] * 16)
    except Exception:  # noqa: BLE001 - search will report the real error when called
        log.exception("model warm-up failed")


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    get_settings()  # fail fast, on stderr, if .env is missing
    threading.Thread(target=_warm_models, daemon=True).start()
    server.run("stdio")


if __name__ == "__main__":
    main()
