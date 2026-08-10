-- Public agent.client.v2 authentication and command-idempotency substrate.
-- Public events continue to use agent_runtime_public_outbox. This migration
-- intentionally does not create a second event log.

CREATE TABLE IF NOT EXISTS agent_client_tickets (
    ticket_digest TEXT PRIMARY KEY CHECK (length(ticket_digest) = 64),
    generation TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    session_id TEXT,
    intent TEXT NOT NULL CHECK (intent IN ('bind', 'create')),
    expires_at TEXT NOT NULL,
    consumed_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_client_tickets_expiry
    ON agent_client_tickets(expires_at, consumed_at);

CREATE TABLE IF NOT EXISTS agent_client_commands (
    command_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL,
    command_kind TEXT NOT NULL CHECK (command_kind IN (
        'session.create', 'session.bind', 'prompt', 'approval', 'steering',
        'follow_up', 'cancel', 'branch', 'compaction', 'diagnostics'
    )),
    user_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    session_id TEXT,
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    state TEXT NOT NULL DEFAULT 'begun' CHECK (state IN ('begun', 'completed', 'failed')),
    receipt_json TEXT NOT NULL DEFAULT '{}',
    receipt_digest TEXT CHECK (receipt_digest IS NULL OR length(receipt_digest) = 64),
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (user_id, workspace_id, idempotency_key),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_client_commands_scope
    ON agent_client_commands(user_id, workspace_id, session_id, created_at);
