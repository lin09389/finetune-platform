-- Durable, path-safe mutation intents for the Pi Build runtime.
-- Pre-image bytes live in the adjacent opaque backup store. The database keeps
-- only identity, ownership, hashes, and state.

CREATE TABLE IF NOT EXISTS agent_runtime_mutations (
    ledger_sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    mutation_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    mutation_kind TEXT NOT NULL CHECK (mutation_kind IN ('write', 'edit', 'delete')),
    status TEXT NOT NULL DEFAULT 'intent'
        CHECK (status IN ('intent', 'applied', 'no_change', 'manual_review', 'restored', 'failed')),
    before_existed INTEGER NOT NULL CHECK (before_existed IN (0, 1)),
    before_sha256 TEXT CHECK (before_sha256 IS NULL OR length(before_sha256) = 64),
    backup_ref TEXT,
    after_existed INTEGER CHECK (after_existed IS NULL OR after_existed IN (0, 1)),
    after_sha256 TEXT CHECK (after_sha256 IS NULL OR length(after_sha256) = 64),
    reason_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    applied_at TEXT,
    restored_at TEXT,
    UNIQUE (session_id, invocation_id, relative_path),
    CHECK (
        (before_existed = 0 AND before_sha256 IS NULL AND backup_ref IS NULL)
        OR
        (before_existed = 1 AND before_sha256 IS NOT NULL AND backup_ref IS NOT NULL)
    ),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_mutations_session_sequence
    ON agent_runtime_mutations(session_id, ledger_sequence DESC);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_mutations_recovery
    ON agent_runtime_mutations(status, updated_at);
