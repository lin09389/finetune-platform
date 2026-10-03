-- Performance Optimization Migration: Add Missing Indexes
-- Version: 023_performance_indexes
-- Date: 2026-09-05
-- Purpose: Add missing indexes to improve query performance for hot query patterns

-- Index for chat_sessions deleted_at filtering
-- Hot query: SELECT ... FROM chat_sessions WHERE deleted_at IS NULL
CREATE INDEX IF NOT EXISTS idx_chat_sessions_deleted_at
ON chat_sessions(deleted_at);

-- Composite index for chat_sessions list queries with filtering
-- Hot query: SELECT ... FROM chat_sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC
CREATE INDEX IF NOT EXISTS idx_chat_sessions_deleted_updated
ON chat_sessions(deleted_at, updated_at DESC);

-- Index for training_jobs status filtering
-- Hot query: SELECT ... FROM training_jobs WHERE status = ?
CREATE INDEX IF NOT EXISTS idx_training_jobs_status
ON training_jobs(status);

-- Index for training_events task_id filtering
-- Hot query: SELECT ... FROM training_events WHERE task_id = ?
-- Note: idx_training_events_task_sequence already covers this, but we add a simpler one
CREATE INDEX IF NOT EXISTS idx_training_events_task_id
ON training_events(task_id);

-- Index for training_events timestamp filtering
-- Hot query: SELECT ... FROM training_events WHERE ts > ?
CREATE INDEX IF NOT EXISTS idx_training_events_ts
ON training_events(ts);

-- Index for training_workers status filtering
-- Hot query: SELECT ... FROM training_workers WHERE status = ?
CREATE INDEX IF NOT EXISTS idx_training_workers_status
ON training_workers(status);

-- Index for audit_logs timestamp filtering (if not exists)
-- Hot query: SELECT ... FROM audit_logs WHERE timestamp > ?
CREATE INDEX IF NOT EXISTS idx_audit_logs_timestamp_desc
ON audit_logs(timestamp DESC);

-- Composite index for audit_logs user filtering with timestamp
-- Hot query: SELECT ... FROM audit_logs WHERE user_id = ? ORDER BY timestamp DESC
CREATE INDEX IF NOT EXISTS idx_audit_logs_user_timestamp
ON audit_logs(user_id, timestamp DESC);

-- Index for memory_items access_count filtering
-- Hot query: SELECT ... FROM memory_items ORDER BY access_count DESC
CREATE INDEX IF NOT EXISTS idx_memory_items_access_count
ON memory_items(access_count DESC);

-- Composite index for memory_items user filtering with importance
-- Hot query: SELECT ... FROM memory_items WHERE user_id = ? ORDER BY importance DESC
CREATE INDEX IF NOT EXISTS idx_memory_items_user_importance
ON memory_items(user_id, importance DESC);

-- Index for storage_outbox created_at filtering
-- Hot query: SELECT ... FROM storage_outbox WHERE created_at > ?
CREATE INDEX IF NOT EXISTS idx_storage_outbox_created_at
ON storage_outbox(created_at);

-- Index for storage_outbox type filtering
-- Hot query: SELECT ... FROM storage_outbox WHERE type = ?
CREATE INDEX IF NOT EXISTS idx_storage_outbox_type
ON storage_outbox(type);