-- Phase 2: dependency graph and historical co-change.

-- Facts the graph builder uses to resolve calls (local variable types,
-- parameter annotations, return values, decorators). See ast_chunker.Symbol.meta.
ALTER TABLE symbols ADD COLUMN IF NOT EXISTS meta JSONB NOT NULL DEFAULT '{}';
-- Module-level variables (name -> annotation / assigned value), e.g. Flask's
-- `current_app: FlaskProxy = LocalProxy(...)`, so calls on them resolve.
ALTER TABLE files ADD COLUMN IF NOT EXISTS globals JSONB NOT NULL DEFAULT '{}';

-- Directed edge: src depends on dst.
--   calls      src calls dst (dst may be a class: instantiation)
--   inherits   class src subclasses class dst
--   overrides  method src overrides method dst of a base class
-- confidence: 1.0 resolved exactly through imports/scopes, lower for edges
-- resolved through inferred variable types or by unique method name.
-- Symbol ids are reassigned on every code ingest, so edges are rebuilt then.
CREATE TABLE IF NOT EXISTS edges (
    repo_id     INT  NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    src_id      INT  NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    dst_id      INT  NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    confidence  REAL NOT NULL,
    PRIMARY KEY (src_id, dst_id, kind)
);
CREATE INDEX IF NOT EXISTS edges_dst_idx ON edges (dst_id);
CREATE INDEX IF NOT EXISTS edges_repo_idx ON edges (repo_id);

-- How often two current Python files changed in the same commit.
-- Bulk commits (more than 30 Python files) are skipped as noise.
CREATE TABLE IF NOT EXISTS file_cochange (
    repo_id     INT  NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    path_a      TEXT NOT NULL,
    path_b      TEXT NOT NULL,
    n_commits   INT  NOT NULL,
    PRIMARY KEY (repo_id, path_a, path_b)
);
