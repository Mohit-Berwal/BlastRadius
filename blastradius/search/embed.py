"""Embed symbols, PRs and issues into the `embeddings` table (incremental)."""
from __future__ import annotations

import hashlib
from collections.abc import Callable

import psycopg
from pgvector.psycopg import register_vector

from blastradius.config import EMBED_MODEL

MAX_CHARS = 2000  # ~500 tokens: keeps CPU embedding fast; the head carries the meaning


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def symbol_text(r: dict) -> str:
    parts = [f"{r['kind']} {r['qualified_name']}", r["summary"] or "", r["code"]]
    return "\n".join(p for p in parts if p)[:MAX_CHARS]


def pr_text(r: dict) -> str:
    return f"PR #{r['number']}: {r['title']}\n{r['summary'] or r['body'] or ''}"[:MAX_CHARS]


def issue_text(r: dict) -> str:
    return f"Issue #{r['number']}: {r['title']}\n{r['body'] or ''}"[:MAX_CHARS]


def _items(conn: psycopg.Connection, repo_id: int) -> list[tuple[str, str, str]]:
    """(kind, key, text) for everything that should have an embedding."""
    out = []
    for r in conn.execute(
        "SELECT qualified_name, content_hash, kind, summary, code FROM symbols WHERE repo_id = %s",
        (repo_id,),
    ):
        out.append(("symbol", f"{r['qualified_name']}#{r['content_hash']}", symbol_text(r)))
    for r in conn.execute(
        "SELECT number, title, summary, body FROM pull_requests WHERE repo_id = %s", (repo_id,)
    ):
        out.append(("pr", str(r["number"]), pr_text(r)))
    for r in conn.execute("SELECT number, title, body FROM issues WHERE repo_id = %s", (repo_id,)):
        out.append(("issue", str(r["number"]), issue_text(r)))
    return out


def embed_repo(conn: psycopg.Connection, repo_id: int, batch: int = 64,
               progress: Callable[[int, int], None] | None = None,
               embed_fn: Callable[[list[str]], list] | None = None) -> dict[str, int]:
    from blastradius.search.models import embed_documents

    embed_fn = embed_fn or embed_documents

    register_vector(conn)
    items = {(k, key): text for k, key, text in _items(conn, repo_id)}
    have = {(r["kind"], r["key"]): r["text_hash"] for r in conn.execute(
        "SELECT kind, key, text_hash FROM embeddings WHERE repo_id = %s AND model = %s",
        (repo_id, EMBED_MODEL))}

    stale = [k for k in have if k not in items]
    with conn.transaction():
        for kind, key in stale:
            conn.execute("DELETE FROM embeddings WHERE repo_id = %s AND kind = %s AND key = %s AND model = %s",
                         (repo_id, kind, key, EMBED_MODEL))

    todo = [(k, t) for k, t in items.items() if have.get(k) != _hash(t)]
    # Shortest first: batches of similar length waste less padding.
    todo.sort(key=lambda kt: len(kt[1]))
    for i in range(0, len(todo), batch):
        chunk = todo[i : i + batch]
        vectors = embed_fn([t for _, t in chunk])
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO embeddings (repo_id, kind, key, model, text_hash, embedding)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (repo_id, kind, key, model)
                   DO UPDATE SET text_hash = EXCLUDED.text_hash, embedding = EXCLUDED.embedding""",
                [(repo_id, kind, key, EMBED_MODEL, _hash(t), v) for ((kind, key), t), v in zip(chunk, vectors)],
            )
        if progress:
            progress(min(i + batch, len(todo)), len(todo))
    return {"items": len(items), "embedded": len(todo), "removed_stale": len(stale),
            "already_current": len(items) - len(todo)}
