-- Phase 3: vector embeddings for hybrid search. Requires the pgvector extension.

CREATE EXTENSION IF NOT EXISTS vector;

-- One row per embedded item. Kept apart from `symbols` (whose rows are
-- recreated on every code ingest) so unchanged items are never re-embedded.
--   kind = symbol: key = qualified_name || '#' || symbols.content_hash
--   kind = pr | issue: key = the number
-- text_hash covers the exact text embedded (code + summary / title + body),
-- so an edited summary or PR body triggers a re-embed.
CREATE TABLE IF NOT EXISTS embeddings (
    repo_id     INT  NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    key         TEXT NOT NULL,
    model       TEXT NOT NULL,
    text_hash   TEXT NOT NULL,
    embedding   vector(768) NOT NULL,
    PRIMARY KEY (repo_id, kind, key, model)
);
CREATE INDEX IF NOT EXISTS embeddings_hnsw_idx ON embeddings
    USING hnsw (embedding vector_cosine_ops);
