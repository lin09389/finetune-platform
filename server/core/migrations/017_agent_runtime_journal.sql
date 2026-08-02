-- Pi runtime durability substrate.
--
-- This migration intentionally starts at 017: 015_training_worker.sql and
-- 016_training_logs.sql are already part of the checksum-managed history.
-- The Python migration runner owns ordering, checksums, and idempotence.

CREATE TABLE IF NOT EXISTS agent_runtime_bindings (
    binding_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    runtime_name TEXT NOT NULL CHECK (runtime_name = 'pi'),
    runtime_version TEXT NOT NULL,
    instance_id TEXT NOT NULL,
    process_binding_id TEXT NOT NULL,
    protocol_version TEXT NOT NULL CHECK (protocol_version = 'agent.pi.runtime.v1'),
    task_mode TEXT NOT NULL CHECK (task_mode = 'build'),
    capabilities_json TEXT NOT NULL DEFAULT '{}',
    bound_at TEXT NOT NULL,
    UNIQUE (session_id),
    UNIQUE (process_binding_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_bindings_session
    ON agent_runtime_bindings(session_id);

CREATE TABLE IF NOT EXISTS agent_runtime_operations (
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    frame_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    operation_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    status TEXT NOT NULL DEFAULT 'accepted'
        CHECK (status IN ('accepted', 'completed', 'failed', 'cancelled')),
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, operation_id),
    UNIQUE (session_id, frame_id),
    UNIQUE (session_id, idempotency_key),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_operations_session_created
    ON agent_runtime_operations(session_id, created_at);

CREATE TABLE IF NOT EXISTS agent_runtime_journal (
    journal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    frame_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    occurred_at TEXT NOT NULL,
    UNIQUE (session_id, sequence),
    UNIQUE (session_id, frame_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_journal_session_sequence
    ON agent_runtime_journal(session_id, sequence);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_journal_operation
    ON agent_runtime_journal(session_id, operation_id, sequence);

CREATE TABLE IF NOT EXISTS agent_runtime_model_requests (
    request_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    model_ref TEXT NOT NULL,
    messages_json TEXT NOT NULL DEFAULT '[]',
    tools_json TEXT NOT NULL DEFAULT '[]',
    idempotency_key TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    status TEXT NOT NULL DEFAULT 'requested'
        CHECK (status IN ('requested', 'completed', 'failed', 'interrupted')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, idempotency_key),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_model_requests_session_sequence
    ON agent_runtime_model_requests(session_id, sequence);

CREATE TABLE IF NOT EXISTS agent_runtime_queue (
    queue_entry_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('steering', 'followup')),
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'accepted'
        CHECK (state IN ('accepted', 'consumed', 'cancelled')),
    accepted_sequence INTEGER NOT NULL CHECK (accepted_sequence >= 0),
    consumed_sequence INTEGER CHECK (consumed_sequence IS NULL OR consumed_sequence >= accepted_sequence),
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    UNIQUE (session_id, command_id),
    UNIQUE (session_id, idempotency_key),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_queue_pending
    ON agent_runtime_queue(session_id, state, accepted_sequence);

CREATE TABLE IF NOT EXISTS agent_runtime_invocations (
    invocation_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    canonical_tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL DEFAULT '{}',
    idempotency_key TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    attempt INTEGER NOT NULL DEFAULT 1 CHECK (attempt >= 1),
    status TEXT NOT NULL DEFAULT 'requested'
        CHECK (status IN ('requested', 'pending_approval', 'running', 'success', 'error', 'cancelled', 'unknown')),
    recovery_class TEXT,
    retry_attempts INTEGER NOT NULL DEFAULT 0 CHECK (retry_attempts >= 0),
    max_retry_attempts INTEGER NOT NULL DEFAULT 1 CHECK (max_retry_attempts >= 0),
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, idempotency_key),
    UNIQUE (session_id, invocation_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_invocations_recovery
    ON agent_runtime_invocations(session_id, status, recovery_class);

CREATE TABLE IF NOT EXISTS agent_runtime_approvals (
    approval_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    invocation_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT 'pending'
        CHECK (decision IN ('pending', 'approve', 'reject')),
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE (session_id, invocation_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, invocation_id)
        REFERENCES agent_runtime_invocations(session_id, invocation_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_approvals_pending
    ON agent_runtime_approvals(session_id, decision, created_at);

CREATE TABLE IF NOT EXISTS agent_runtime_workbench_projection (
    session_id TEXT PRIMARY KEY,
    schema_version TEXT NOT NULL DEFAULT 'agent.pi.workbench.projection.v1',
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    state_json TEXT NOT NULL DEFAULT '{}',
    state_digest TEXT NOT NULL CHECK (length(state_digest) = 64),
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, sequence)
        REFERENCES agent_runtime_journal(session_id, sequence) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS agent_runtime_public_outbox (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_digest TEXT NOT NULL CHECK (length(payload_digest) = 64),
    projection_sequence INTEGER NOT NULL CHECK (projection_sequence >= 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'leased', 'delivered', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    lease_owner TEXT,
    lease_expires_at TEXT,
    delivered_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, sequence),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, sequence)
        REFERENCES agent_runtime_journal(session_id, sequence) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_public_outbox_delivery
    ON agent_runtime_public_outbox(status, lease_expires_at, created_at);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_public_outbox_session_sequence
    ON agent_runtime_public_outbox(session_id, sequence);

CREATE TABLE IF NOT EXISTS agent_runtime_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    schema_version TEXT NOT NULL DEFAULT 'agent.pi.runtime.snapshot.v1',
    sequence INTEGER NOT NULL CHECK (sequence >= 0),
    state_json TEXT NOT NULL DEFAULT '{}',
    state_digest TEXT NOT NULL CHECK (length(state_digest) = 64),
    created_at TEXT NOT NULL,
    UNIQUE (session_id, sequence),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
    FOREIGN KEY (session_id, sequence)
        REFERENCES agent_runtime_journal(session_id, sequence) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_agent_runtime_snapshots_latest
    ON agent_runtime_snapshots(session_id, sequence DESC);
