-- board/schema.sql
-- Vendor-agnostic multi-agent task board schema (SQLite WAL mode).
-- Zero external dependencies; any CLI or MCP-capable agent interacts via HTTP/CLI/MCP.
--
-- Provenance:
--   Assistant Involvement: Created with Google Antigravity Assistant
--   Timestamp: 2026-12-05T18:42:00Z
--   Origin Host: workstation
--   Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612

CREATE TABLE IF NOT EXISTS tasks (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    body             TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'ready',   -- ready | running | review | blocked | done | archived
    role             TEXT NOT NULL DEFAULT 'general', -- target lane / specialist role
    assigned_harness TEXT,                            -- optional agent type (harness id): any available worker of this type may claim
    assigned_worker  TEXT,                            -- optional specific worker id: only this worker may claim
    harness          TEXT,                            -- worker harness that claimed it
    worker_id        TEXT,                            -- worker instance that claimed it
    tier             TEXT NOT NULL DEFAULT 'notify',  -- gate | pair | notify | silent
    priority         INTEGER NOT NULL DEFAULT 1,      -- 0 (low) .. 5 (critical)
    repo             TEXT,                            -- optional target repo hint
    branch_name      TEXT,
    acceptance       TEXT,                            -- optional acceptance criteria
    block_kind       TEXT,                            -- dependency | needs_input | capability | transient | stale
    block_reason     TEXT,
    approved_by      TEXT,                            -- human approval (gate) or builder+reviewer agreement (pair)
    approved_at      INTEGER,
    created_by       TEXT NOT NULL DEFAULT 'human',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER,
    status_changed_at INTEGER,
    started_at       INTEGER,
    completed_at     INTEGER,
    archived_at      INTEGER,
    heartbeat_at     INTEGER,
    lease_expires_at INTEGER,
    -- pair tier: a builder agent hands off, a different reviewer agent must agree
    reviewer_type    TEXT,                            -- '' any other agent | harness id | 'other-type'
    claim_principal  TEXT,                            -- token prefix that claimed the build
    builder_worker   TEXT,
    builder_harness  TEXT,
    builder_principal TEXT,                           -- token prefix that handed off
    reviewer_worker  TEXT,
    reviewer_harness TEXT,
    reviewer_principal TEXT,
    review_lease_expires_at INTEGER,
    review_round     INTEGER NOT NULL DEFAULT 0,      -- count of 'changes requested' verdicts
    import_key       TEXT                             -- stable key of a card imported from a plan (unique when set)
);

CREATE TABLE IF NOT EXISTS comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id      TEXT NOT NULL,
    worker_id    TEXT,
    harness      TEXT,
    started_at   INTEGER NOT NULL,
    ended_at     INTEGER,
    outcome      TEXT,                                -- completed | review | blocked | failed | expired
    notes        TEXT,
    heartbeat_at INTEGER
);

CREATE TABLE IF NOT EXISTS handoffs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id             TEXT NOT NULL,
    run_id              INTEGER,
    harness             TEXT,
    author              TEXT,
    observation         TEXT NOT NULL,
    logic_chain         TEXT NOT NULL DEFAULT '',
    caveats             TEXT NOT NULL DEFAULT '',
    conclusion          TEXT NOT NULL,
    verification_method TEXT NOT NULL DEFAULT '',
    artifacts           TEXT NOT NULL DEFAULT '',
    verified_by         TEXT,
    verified_at         INTEGER,
    verify_outcome      TEXT,                         -- approved | rejected
    verify_notes        TEXT,
    created_at          INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dead_ends (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    harness    TEXT,
    author     TEXT,
    approach   TEXT NOT NULL,
    why_failed TEXT NOT NULL,
    evidence   TEXT,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    run_id     INTEGER,
    kind       TEXT NOT NULL,
    payload    TEXT,
    created_at INTEGER NOT NULL
);

-- Live worker registry & fleet monitor (pull-based heartbeat + server-side config overrides)
CREATE TABLE IF NOT EXISTS workers (
    id              TEXT PRIMARY KEY,
    hostname        TEXT NOT NULL,
    harness         TEXT NOT NULL,                    -- agy | claude | codex | aider | opencode | muse | cursor | windsurf | claude-duet | devin | etc.
    agent_type      TEXT NOT NULL DEFAULT 'cli',      -- cli | gui | cloud
    roles_json      TEXT NOT NULL DEFAULT '["general"]',
    fallbacks_json  TEXT NOT NULL DEFAULT '[]',
    status          TEXT NOT NULL DEFAULT 'idle',     -- idle | running | paused
    paused          INTEGER NOT NULL DEFAULT 0,       -- 1 = finish current card, do not claim new ones
    current_task_id TEXT,
    last_action     TEXT NOT NULL DEFAULT '',
    last_action_at  INTEGER,
    mem_avail_mb    INTEGER,
    version         TEXT NOT NULL DEFAULT '',
    started_at      INTEGER NOT NULL,
    last_seen_at    INTEGER NOT NULL,
    config_updated_at INTEGER NOT NULL DEFAULT 0,
    meta_json       TEXT NOT NULL DEFAULT '{}'
);

-- UI-managed specialist lanes / roles with alias resolution and policy defaults
CREATE TABLE IF NOT EXISTS lanes (
    name              TEXT PRIMARY KEY,
    display_name      TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    aliases_json      TEXT NOT NULL DEFAULT '[]',
    color             TEXT NOT NULL DEFAULT '',
    default_tier      TEXT NOT NULL DEFAULT 'notify',
    default_prompt    TEXT NOT NULL DEFAULT '',
    min_mem_mb        INTEGER NOT NULL DEFAULT 512,
    stale_warn_hours  INTEGER,
    stale_expire_days INTEGER,
    archive_days      INTEGER,
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

-- UI-managed agent harnesses / adapters catalog
CREATE TABLE IF NOT EXISTS harnesses (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    agent_type       TEXT NOT NULL DEFAULT 'cli',     -- cli | gui | cloud
    adapter          TEXT NOT NULL DEFAULT 'custom',
    default_cmd      TEXT NOT NULL DEFAULT '',
    description      TEXT NOT NULL DEFAULT '',
    default_env_json TEXT NOT NULL DEFAULT '{}',
    builtin          INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

-- Persistent OAuth 2.1 Dynamic Client Registrations & hashed access/refresh sessions
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id          TEXT PRIMARY KEY,
    client_name        TEXT NOT NULL DEFAULT 'MCP Client',
    redirect_uris_json TEXT NOT NULL DEFAULT '[]',
    created_at         INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    access_hash        TEXT NOT NULL UNIQUE,
    refresh_hash       TEXT NOT NULL UNIQUE,
    client_id          TEXT NOT NULL DEFAULT '',
    parent_prefix      TEXT NOT NULL DEFAULT '',
    identity_json      TEXT NOT NULL,
    access_expires_at  INTEGER NOT NULL,
    refresh_expires_at INTEGER NOT NULL,
    created_at         INTEGER NOT NULL
);

-- Recorded results of the board's own checks (backup, restore drill). Today turns a
-- failed or overdue check into an item, so an unverified backup is never silent.
CREATE TABLE IF NOT EXISTS health_checks (
    name        TEXT PRIMARY KEY,                     -- backup | restore_drill | ...
    label       TEXT NOT NULL DEFAULT '',
    ok          INTEGER NOT NULL,
    detail      TEXT NOT NULL DEFAULT '',
    max_age_sec INTEGER NOT NULL DEFAULT 0,           -- 0 = never overdue
    checked_at  INTEGER NOT NULL,
    last_ok_at  INTEGER
);

CREATE INDEX IF NOT EXISTS idx_tasks_status   ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_role     ON tasks(role);
CREATE INDEX IF NOT EXISTS idx_comments_task  ON comments(task_id);
CREATE INDEX IF NOT EXISTS idx_runs_task      ON runs(task_id);
CREATE INDEX IF NOT EXISTS idx_handoffs_task  ON handoffs(task_id);
CREATE INDEX IF NOT EXISTS idx_events_task    ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_workers_seen   ON workers(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_access  ON oauth_tokens(access_hash);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_refresh ON oauth_tokens(refresh_hash);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_parent  ON oauth_tokens(parent_prefix);
