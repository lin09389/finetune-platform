-- Session-scoped prompt admission leases.
-- The migration runner owns ordering, checksums, and idempotence.

CREATE TABLE IF NOT EXISTS agent_prompt_leases (
    session_id TEXT PRIMARY KEY,
    prompt_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    owner_instance_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active'
        CHECK (state IN ('active', 'released', 'completed', 'failed', 'interrupted', 'cancelled', 'manual_review')),
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    acquired_at TEXT NOT NULL,
    renewed_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    terminal_at TEXT,
    UNIQUE (session_id, command_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_prompt_leases_expiry
    ON agent_prompt_leases(state, expires_at);
