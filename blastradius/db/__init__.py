from __future__ import annotations

import os
from importlib import resources

import psycopg
from psycopg.rows import dict_row

from blastradius.config import get_settings


def connect(url: str | None = None) -> psycopg.Connection:
    """Connect; BLASTRADIUS_SCHEMA (set by the agent eval) selects another schema."""
    schema = os.environ.get("BLASTRADIUS_SCHEMA")
    kw = {"options": f"-c search_path={schema},public"} if schema else {}
    return psycopg.connect(url or get_settings().database_url, row_factory=dict_row, **kw)


def migrate(conn: psycopg.Connection) -> list[str]:
    """Apply db/*.sql files in name order, skipping ones already applied."""
    files = sorted(
        (f for f in resources.files("blastradius.db").iterdir() if f.name.endswith(".sql")),
        key=lambda f: f.name,
    )
    applied: list[str] = []
    with conn.transaction():
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        for f in files:
            if f.name in done:
                continue
            conn.execute(f.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
            applied.append(f.name)
    return applied
