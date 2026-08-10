-- Bind each public event sequence to the projection digest visible at that
-- sequence. Rows created before this migration remain NULL and require a
-- snapshot resync rather than accepting an unverifiable acknowledgement.
ALTER TABLE agent_runtime_public_outbox
    ADD COLUMN projection_digest TEXT
        CHECK (projection_digest IS NULL OR length(projection_digest) = 64);
