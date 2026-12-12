-- Core schema: code symbols, git history, GitHub PRs/issues.
-- Needs only stock Postgres. Vector columns are added in a later migration
-- once pgvector is installed.

CREATE TABLE IF NOT EXISTS repos (
    id              SERIAL PRIMARY KEY,
    full_name       TEXT UNIQUE NOT NULL,          -- e.g. pallets/flask
    default_branch  TEXT,
    head_sha        TEXT,
    ingested_at     TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS files (
    id              SERIAL PRIMARY KEY,
    repo_id         INT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    path            TEXT NOT NULL,                  -- posix, repo-relative
    language        TEXT NOT NULL,
    module          TEXT,                           -- dotted module name for python
    imports         JSONB NOT NULL DEFAULT '[]',    -- [{module, name, alias, line}]
    last_commit_sha TEXT,
    churn_90d       INT NOT NULL DEFAULT 0,         -- commits touching file in last 90 days
    UNIQUE (repo_id, path)
);

CREATE TABLE IF NOT EXISTS symbols (
    id              SERIAL PRIMARY KEY,
    repo_id         INT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    file_id         INT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    kind            TEXT NOT NULL,                  -- function | method | class | module
    name            TEXT NOT NULL,
    qualified_name  TEXT NOT NULL,                  -- module.Class.method
    parent_qualified_name TEXT,
    start_line      INT NOT NULL,                   -- 1-based, inclusive
    end_line        INT NOT NULL,
    signature       TEXT,
    docstring       TEXT,
    code            TEXT NOT NULL,
    calls           JSONB NOT NULL DEFAULT '[]',    -- raw callee expressions, e.g. ["self.foo", "bar"]
    bases           JSONB NOT NULL DEFAULT '[]',    -- base classes for class symbols
    summary         TEXT,                           -- LLM-written 1-2 sentence summary
    summary_model   TEXT,
    content_hash    TEXT NOT NULL,                  -- invalidates summary when code changes
    tsv             TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', coalesce(qualified_name, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(summary, '') || ' ' || coalesce(docstring, '')), 'B') ||
        setweight(to_tsvector('simple', coalesce(code, '')), 'C')
    ) STORED,
    UNIQUE (repo_id, qualified_name, start_line)
);
CREATE INDEX IF NOT EXISTS symbols_tsv_idx  ON symbols USING GIN (tsv);
CREATE INDEX IF NOT EXISTS symbols_file_idx ON symbols (file_id);
CREATE INDEX IF NOT EXISTS symbols_name_idx ON symbols (repo_id, name);

CREATE TABLE IF NOT EXISTS commits (
    repo_id         INT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    sha             TEXT NOT NULL,
    author          TEXT,
    authored_at     TIMESTAMPTZ NOT NULL,
    message         TEXT NOT NULL,
    pr_number       INT,                            -- parsed from "(#123)" / merge messages
    PRIMARY KEY (repo_id, sha)
);
CREATE INDEX IF NOT EXISTS commits_pr_idx ON commits (repo_id, pr_number);

CREATE TABLE IF NOT EXISTS commit_files (
    repo_id         INT NOT NULL,
    sha             TEXT NOT NULL,
    path            TEXT NOT NULL,
    additions       INT,
    deletions       INT,
    PRIMARY KEY (repo_id, sha, path),
    FOREIGN KEY (repo_id, sha) REFERENCES commits(repo_id, sha) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS commit_files_path_idx ON commit_files (repo_id, path);

CREATE TABLE IF NOT EXISTS pull_requests (
    repo_id         INT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    number          INT NOT NULL,
    title           TEXT NOT NULL,
    body            TEXT,
    state           TEXT NOT NULL,
    author          TEXT,
    created_at      TIMESTAMPTZ,
    merged_at       TIMESTAMPTZ,
    merge_commit_sha TEXT,
    url             TEXT,
    labels          JSONB NOT NULL DEFAULT '[]',
    summary         TEXT,
    tsv             TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(summary, '') || ' ' || coalesce(body, '')), 'B')
    ) STORED,
    PRIMARY KEY (repo_id, number)
);
CREATE INDEX IF NOT EXISTS prs_tsv_idx ON pull_requests USING GIN (tsv);

CREATE TABLE IF NOT EXISTS pr_files (
    repo_id         INT NOT NULL,
    number          INT NOT NULL,
    path            TEXT NOT NULL,
    additions       INT,
    deletions       INT,
    PRIMARY KEY (repo_id, number, path),
    FOREIGN KEY (repo_id, number) REFERENCES pull_requests(repo_id, number) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS pr_files_path_idx ON pr_files (repo_id, path);

CREATE TABLE IF NOT EXISTS issues (
    repo_id         INT NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
    number          INT NOT NULL,
    title           TEXT NOT NULL,
    body            TEXT,
    state           TEXT NOT NULL,
    author          TEXT,
    created_at      TIMESTAMPTZ,
    closed_at       TIMESTAMPTZ,
    url             TEXT,
    labels          JSONB NOT NULL DEFAULT '[]',
    is_bug          BOOLEAN NOT NULL DEFAULT FALSE,
    tsv             TSVECTOR GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(body, '')), 'B')
    ) STORED,
    PRIMARY KEY (repo_id, number)
);
CREATE INDEX IF NOT EXISTS issues_tsv_idx ON issues USING GIN (tsv);

-- PR <-> issue links ("fixes #123", "closes #45", plain "#67" references).
CREATE TABLE IF NOT EXISTS pr_issue_links (
    repo_id         INT NOT NULL,
    pr_number       INT NOT NULL,
    issue_number    INT NOT NULL,
    link_type       TEXT NOT NULL,                  -- closes | references
    PRIMARY KEY (repo_id, pr_number, issue_number)
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    name            TEXT PRIMARY KEY,
    applied_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
