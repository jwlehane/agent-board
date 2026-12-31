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
    tier             TEXT NOT NULL DEFAULT 'notify',  -- gate | review | pair | notify | silent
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
    deliverables_json TEXT NOT NULL DEFAULT '[]',
    next_human_action TEXT NOT NULL DEFAULT '',
    shipped_at       INTEGER,
    shipped_by       TEXT,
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
    import_key       TEXT,                            -- stable key of a card imported from a plan (unique when set)
    parent_id        TEXT,                            -- optional parent task id for parallel swarm subtasks
    model_tier       TEXT NOT NULL DEFAULT 'auto',    -- auto | fast | standard | deep
    thinking_level   TEXT NOT NULL DEFAULT 'auto',    -- auto | low | medium | high
    workspace        TEXT NOT NULL DEFAULT '',        -- optional workspace / project grouping
    remote_ref       TEXT NOT NULL DEFAULT '',        -- optional federated remote reference
    -- v18 Phase 1: origin trail, capability/cost floors, reroute, S13 installs & S14 admin
    origin TEXT NOT NULL DEFAULT 'human', root_id TEXT, generation INTEGER NOT NULL DEFAULT 0,
    required_capabilities_json TEXT NOT NULL DEFAULT '[]', min_size TEXT NOT NULL DEFAULT '',
    allow_metered INTEGER NOT NULL DEFAULT 0, max_cost_usd REAL,
    reroute_count INTEGER NOT NULL DEFAULT 0, excluded_workers_json TEXT NOT NULL DEFAULT '[]',
    failure_class TEXT,
    install_request_json TEXT, install_requested_by TEXT, install_requested_origin TEXT,
    install_approval_state TEXT NOT NULL DEFAULT 'none', install_approved_by TEXT,
    install_approved_at INTEGER, install_approval_hash TEXT,
    install_approval_epoch INTEGER NOT NULL DEFAULT 0, install_consumed_run_id INTEGER,
    install_executed_at INTEGER,
    needs_admin INTEGER NOT NULL DEFAULT 0, admin_requested_by TEXT, admin_requested_origin TEXT,
    admin_approval_state TEXT NOT NULL DEFAULT 'none', admin_approved_by TEXT,
    admin_approved_at INTEGER, admin_approval_hash TEXT,
    admin_approval_epoch INTEGER NOT NULL DEFAULT 0,
    -- v19 Phase 2: split start approval, DAG step key & cross-agent output summaries
    start_approved_by TEXT, start_approved_at INTEGER,
    step_key TEXT NOT NULL DEFAULT '',
    result_summary TEXT NOT NULL DEFAULT '',
    verification_summary TEXT NOT NULL DEFAULT '',
    needs_input_locked INTEGER NOT NULL DEFAULT 0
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
    heartbeat_at INTEGER,
    session_name TEXT NOT NULL DEFAULT ''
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
    evidence_json       TEXT NOT NULL DEFAULT '{}',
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
    meta_json       TEXT NOT NULL DEFAULT '{}',
    pull_mode       TEXT NOT NULL DEFAULT 'auto',
    next_look_at    INTEGER,
    defer_reason    TEXT NOT NULL DEFAULT '',
    auth_state      TEXT NOT NULL DEFAULT 'ok',
    bench_until     INTEGER,
    bench_count     INTEGER NOT NULL DEFAULT 0,
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    degraded_reason TEXT NOT NULL DEFAULT ''
);

-- UI-managed specialist lanes / roles with alias resolution and policy defaults
CREATE TABLE IF NOT EXISTS lanes (
    name              TEXT PRIMARY KEY,
    display_name      TEXT NOT NULL DEFAULT '',
    description       TEXT NOT NULL DEFAULT '',
    aliases_json      TEXT NOT NULL DEFAULT '[]',
    alias_transforms_json TEXT NOT NULL DEFAULT '{}',
    color             TEXT NOT NULL DEFAULT '',
    default_tier      TEXT NOT NULL DEFAULT 'notify',
    default_prompt    TEXT NOT NULL DEFAULT '',
    min_mem_mb        INTEGER NOT NULL DEFAULT 512,
    stale_warn_hours  INTEGER,
    stale_expire_days INTEGER,
    archive_days      INTEGER,
    workspace         TEXT NOT NULL DEFAULT '',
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

-- Task DAG dependencies: task_id waits on depends_on_id reaching done/archived.
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id       TEXT NOT NULL,
    depends_on_id TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    PRIMARY KEY (task_id, depends_on_id)
);

-- Native recurring routines (proactive card spawning with anti-pileup).
CREATE TABLE IF NOT EXISTS schedules (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    cadence          TEXT NOT NULL,                   -- every:6h | daily@09:00 | weekdays@13:00 | weekly:mon@12:00 | monthly:1@08:00
    role             TEXT NOT NULL DEFAULT 'general',
    tier             TEXT NOT NULL DEFAULT 'notify',
    priority         INTEGER NOT NULL DEFAULT 1,
    assigned_harness TEXT,
    assigned_worker  TEXT,
    model_tier       TEXT NOT NULL DEFAULT 'auto',
    thinking_level   TEXT NOT NULL DEFAULT 'auto',
    repo             TEXT NOT NULL DEFAULT '',
    workspace        TEXT NOT NULL DEFAULT '',
    title_template   TEXT NOT NULL,
    body_template    TEXT NOT NULL DEFAULT '',
    acceptance       TEXT NOT NULL DEFAULT '',
    skip_if_open     INTEGER NOT NULL DEFAULT 1,
    enabled          INTEGER NOT NULL DEFAULT 1,
    last_run_at      INTEGER,
    next_run_at      INTEGER NOT NULL,
    last_task_id     TEXT,
    created_by       TEXT NOT NULL DEFAULT 'human',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status   ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_role     ON tasks(role);
CREATE INDEX IF NOT EXISTS idx_tasks_parent   ON tasks(parent_id);
CREATE INDEX IF NOT EXISTS idx_tasks_workspace ON tasks(workspace);
CREATE INDEX IF NOT EXISTS idx_comments_task  ON comments(task_id);
CREATE INDEX IF NOT EXISTS idx_runs_task      ON runs(task_id);
CREATE INDEX IF NOT EXISTS idx_handoffs_task  ON handoffs(task_id);
CREATE INDEX IF NOT EXISTS idx_events_task    ON events(task_id);
CREATE INDEX IF NOT EXISTS idx_workers_seen   ON workers(last_seen_at);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_access  ON oauth_tokens(access_hash);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_refresh ON oauth_tokens(refresh_hash);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_parent  ON oauth_tokens(parent_prefix);
CREATE INDEX IF NOT EXISTS idx_task_deps_upstream   ON task_dependencies(depends_on_id);
CREATE INDEX IF NOT EXISTS idx_schedules_due        ON schedules(enabled, next_run_at);

-- Multi-channel proactive push notifications & outbound webhooks.
CREATE TABLE IF NOT EXISTS notification_channels (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    kind             TEXT NOT NULL,                   -- telegram | slack | discord | ntfy | webhook
    config_json      TEXT NOT NULL DEFAULT '{}',
    events_json      TEXT NOT NULL DEFAULT '[]',
    roles_json       TEXT NOT NULL DEFAULT '["*"]',
    min_priority     INTEGER NOT NULL DEFAULT 0,
    enabled          INTEGER NOT NULL DEFAULT 1,
    last_sent_at     INTEGER,
    last_status      TEXT NOT NULL DEFAULT '',        -- ok | error | ''
    last_error       TEXT NOT NULL DEFAULT '',
    created_by       TEXT NOT NULL DEFAULT 'human',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id       TEXT NOT NULL,
    event            TEXT NOT NULL,
    task_id          TEXT NOT NULL DEFAULT '',
    ok               INTEGER NOT NULL,
    status_code      INTEGER,
    latency_ms       INTEGER NOT NULL DEFAULT 0,
    error            TEXT NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_notif_deliv_channel ON notification_deliveries(channel_id, created_at DESC);

-- Persistent worker join codes, enrollment knock requests, and redacted credential audit log.
CREATE TABLE IF NOT EXISTS worker_join_codes (
    id TEXT PRIMARY KEY, code_hash TEXT NOT NULL,
    roles_json TEXT NOT NULL, fallbacks_json TEXT NOT NULL,
    harness TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
    require_approval INTEGER NOT NULL DEFAULT 0, replace_tokens INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS enrollment_requests (
    request_id TEXT PRIMARY KEY, code TEXT NOT NULL, secret_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', worker_id TEXT NOT NULL,
    hostname TEXT NOT NULL DEFAULT 'unknown', client_ip TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT 'custom', agent_type TEXT NOT NULL DEFAULT 'cli',
    requested_roles_json TEXT NOT NULL, requested_fallbacks_json TEXT NOT NULL,
    assigned_roles_json TEXT NOT NULL, assigned_fallbacks_json TEXT NOT NULL,
    mem_avail_mb INTEGER, meta_json TEXT NOT NULL DEFAULT '{}',
    repo_dir TEXT NOT NULL DEFAULT '', token_prefix TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS credential_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '',
    client_ip TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_created ON credential_audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_join_codes_exp ON worker_join_codes(expires_at);
CREATE INDEX IF NOT EXISTS idx_enroll_req_exp ON enrollment_requests(expires_at);

-- Reusable parameterized Swarm Playbooks (DAG templates).
CREATE TABLE IF NOT EXISTS playbooks (
    id               TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    category         TEXT NOT NULL DEFAULT 'general',
    title_template   TEXT NOT NULL DEFAULT '',
    body_template    TEXT NOT NULL DEFAULT '',
    default_role     TEXT NOT NULL DEFAULT 'general',
    default_priority INTEGER NOT NULL DEFAULT 3,
    default_repo     TEXT NOT NULL DEFAULT '',
    params_json      TEXT NOT NULL DEFAULT '[]',
    steps_json       TEXT NOT NULL DEFAULT '[]',
    synthesis_json   TEXT,
    builtin          INTEGER NOT NULL DEFAULT 0,
    created_by       TEXT NOT NULL DEFAULT 'system',
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    origin           TEXT NOT NULL DEFAULT 'human',
    updated_by       TEXT NOT NULL DEFAULT '',
    approved_by      TEXT
);

-- Hub-and-spoke multi-board federation remote board registry.
CREATE TABLE IF NOT EXISTS remote_boards (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    url            TEXT NOT NULL,
    token          TEXT NOT NULL DEFAULT '',
    workspace      TEXT NOT NULL DEFAULT '',
    enabled        INTEGER NOT NULL DEFAULT 1,
    allow_dispatch INTEGER NOT NULL DEFAULT 0,
    last_sync_at   INTEGER,
    last_status    TEXT NOT NULL DEFAULT '',
    last_error     TEXT NOT NULL DEFAULT '',
    created_by     TEXT NOT NULL DEFAULT 'human',
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL
);

-- v18 Phase 1: server-authoritative worker profiles & append-only install/admin run logs.
CREATE TABLE IF NOT EXISTS worker_profiles (
    worker_id TEXT PRIMARY KEY,
    allowed_capabilities_json TEXT NOT NULL DEFAULT '[]', denied_capabilities_json TEXT NOT NULL DEFAULT '[]',
    size TEXT NOT NULL DEFAULT 'standard', budget_pool_id TEXT NOT NULL DEFAULT '',
    cost_model TEXT NOT NULL DEFAULT 'flat', board_access TEXT NOT NULL DEFAULT 'cli',
    allow_installs INTEGER NOT NULL DEFAULT 0, allow_sudo_installs INTEGER NOT NULL DEFAULT 0,
    admin_policy_json TEXT NOT NULL DEFAULT '{}', human_notes TEXT NOT NULL DEFAULT '',
    locked_by_human_json TEXT NOT NULL DEFAULT '[]', updated_by TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS install_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
    worker_id TEXT NOT NULL DEFAULT '', requested_by TEXT NOT NULL DEFAULT '',
    requested_origin TEXT NOT NULL DEFAULT 'human', approved_by TEXT NOT NULL DEFAULT '',
    approved_at INTEGER, approval_hash TEXT NOT NULL DEFAULT '',
    install_json TEXT NOT NULL DEFAULT '{}', resolved_versions_json TEXT NOT NULL DEFAULT '{}',
    sudo_used INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'consumed',
    executed_at INTEGER, exit_code INTEGER, outcome TEXT NOT NULL DEFAULT '',
    output_tail TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS admin_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER,
    worker_id TEXT NOT NULL DEFAULT '', requested_by TEXT NOT NULL DEFAULT '',
    requested_origin TEXT NOT NULL DEFAULT 'human', approved_by TEXT NOT NULL DEFAULT '',
    approved_at INTEGER, approval_hash TEXT NOT NULL DEFAULT '',
    policy_source TEXT NOT NULL DEFAULT '', command_summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'started', started_at INTEGER, ended_at INTEGER,
    exit_code INTEGER, outcome TEXT NOT NULL DEFAULT '', audit_ref TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tasks_root_id ON tasks(root_id);
CREATE INDEX IF NOT EXISTS idx_install_runs_task ON install_runs(task_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_install_runs_executed ON install_runs(executed_at DESC);
CREATE INDEX IF NOT EXISTS idx_admin_runs_task ON admin_runs(task_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_admin_runs_started ON admin_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS worker_card_quarantine (
    task_id          TEXT NOT NULL,
    worker_id        TEXT NOT NULL,
    http_status      INTEGER NOT NULL DEFAULT 403,
    reason           TEXT NOT NULL DEFAULT '',
    card_role        TEXT NOT NULL DEFAULT '',
    token_roles_json TEXT NOT NULL DEFAULT '[]',
    token_prefix     TEXT NOT NULL DEFAULT '',
    created_at       INTEGER NOT NULL,
    PRIMARY KEY (task_id, worker_id)
);
CREATE INDEX IF NOT EXISTS idx_quarantine_worker ON worker_card_quarantine(worker_id);
