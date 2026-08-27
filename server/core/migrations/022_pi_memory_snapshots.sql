-- Private Python-owned turn image. Not a journal/outbox/session projection.
-- Source memory remains owned by MemoryFileStore. This freezes only bounded
-- snippets actually admitted for one turn, atomically with its command.
CREATE TABLE IF NOT EXISTS agent_runtime_memory_snapshots (
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    digest TEXT NOT NULL CHECK(length(digest) = 64),
    PRIMARY KEY (session_id, turn_id),
    FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE
);
