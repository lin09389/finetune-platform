"""Batch operations for optimized database writes.

This module provides batch insertion capabilities to reduce database round-trips
and improve write performance for bulk operations.
"""

import logging
import uuid
from datetime import datetime
from typing import Any

from core.db_manager import get_db_pool
from core.storage import _json_dumps, _utcnow

logger = logging.getLogger(__name__)


class BatchOperator:
    """Optimized batch database operations with automatic flushing."""
    
    def __init__(self, db_path: str | None = None, batch_size: int = 100):
        """
        Initialize batch operator.
        
        Args:
            db_path: Database path (uses default if None)
            batch_size: Number of operations to batch before auto-flush
        """
        self.db_path = db_path
        self.batch_size = batch_size
        self._buffer: list[tuple[str, list[tuple[Any, ...]]]] = []
        self._total_operations = 0
    
    def add(self, table: str, data: list[tuple[Any, ...]]) -> None:
        """
        Add a batch insert operation to the buffer.
        
        Args:
            table: Table name to insert into
            data: List of data tuples to insert
        """
        if not data:
            return
        
        self._buffer.append((table, data))
        self._total_operations += len(data)
        
        if len(self._buffer) >= self.batch_size:
            self.flush()
    
    def flush(self) -> int:
        """
        Flush all buffered operations to the database.
        
        Returns:
            Number of operations flushed
        """
        if not self._buffer:
            return 0
        
        pool = get_db_pool(self.db_path)
        total_flushed = 0
        
        try:
            with pool.get_connection() as conn:
                for table, batch in self._buffer:
                    if not batch:
                        continue
                    
                    # Get column count from first row
                    placeholders = ','.join(['?'] * len(batch[0]))
                    
                    # Execute batch insert
                    cursor = conn.executemany(
                        f"INSERT INTO {table} VALUES ({placeholders})",
                        batch
                    )
                    total_flushed += cursor.rowcount
                
                conn.commit()
                logger.debug(f"Flushed {total_flushed} operations across {len(self._buffer)} tables")
        
        except Exception as e:
            logger.error(f"Batch flush failed: {e}")
            raise
        
        finally:
            self._buffer.clear()
        
        return total_flushed
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.flush()
        else:
            logger.warning(f"Batch operation failed with {exc_type}, discarding {len(self._buffer)} buffered operations")
            self._buffer.clear()
        return False


class BatchMessageInserter:
    """Specialized batch inserter for chat messages."""
    
    def __init__(self, db_path: str | None = None, batch_size: int = 50):
        """
        Initialize batch message inserter.
        
        Args:
            db_path: Database path
            batch_size: Number of messages to batch
        """
        self.db_path = db_path
        self.batch_size = batch_size
        self._message_buffer: list[dict[str, Any]] = []
        self._session_updates: dict[str, int] = {}
    
    def add_message(self, session_id: str, message: dict[str, Any]) -> None:
        """
        Add a message to the batch buffer.
        
        Args:
            session_id: Session ID
            message: Message data dictionary
        """
        self._message_buffer.append((session_id, message))
        self._session_updates[session_id] = self._session_updates.get(session_id, 0) + 1
        
        if len(self._message_buffer) >= self.batch_size:
            self.flush()
    
    def flush(self) -> int:
        """
        Flush all buffered messages to the database.
        
        Returns:
            Number of messages inserted
        """
        if not self._message_buffer:
            return 0
        
        pool = get_db_pool(self.db_path)
        total_inserted = 0
        
        try:
            with pool.get_connection() as conn:
                # Batch insert messages
                message_data = []
                for session_id, msg in self._message_buffer:
                    message_data.append((
                        msg.get("id") or str(uuid.uuid4()),
                        session_id,
                        msg.get("role", ""),
                        msg.get("content", ""),
                        _json_dumps(msg.get("metadata", {})),
                        msg.get("created_at") or _utcnow(),
                        msg.get("ordinal", 0),
                    ))
                
                if message_data:
                    cursor = conn.executemany(
                        """
                        INSERT INTO chat_messages
                            (id, session_id, role, content, metadata, created_at, ordinal)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        message_data
                    )
                    total_inserted = cursor.rowcount
                
                # Update session message counts
                for session_id, count_delta in self._session_updates.items():
                    conn.execute(
                        """
                        UPDATE chat_sessions
                        SET message_count = message_count + ?,
                            updated_at = ?
                        WHERE id = ? AND deleted_at IS NULL
                        """,
                        (count_delta, _utcnow(), session_id)
                    )
                
                conn.commit()
                logger.debug(f"Flushed {total_inserted} messages for {len(self._session_updates)} sessions")
        
        except Exception as e:
            logger.error(f"Batch message flush failed: {e}")
            raise
        
        finally:
            self._message_buffer.clear()
            self._session_updates.clear()
        
        return total_inserted
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type is None:
            self.flush()
        else:
            logger.warning(f"Batch message operation failed, discarding {len(self._message_buffer)} buffered messages")
            self._message_buffer.clear()
            self._session_updates.clear()
        return False


def batch_insert_chat_messages(
    session_id: str,
    messages: list[dict[str, Any]],
    db_path: str | None = None,
    batch_size: int = 50
) -> int:
    """
    Convenience function for batch inserting chat messages.
    
    Args:
        session_id: Session ID
        messages: List of message dictionaries
        db_path: Database path
        batch_size: Batch size for insertion
    
    Returns:
        Number of messages inserted
    """
    with BatchMessageInserter(db_path, batch_size) as inserter:
        for message in messages:
            inserter.add_message(session_id, message)
        return len(messages)


def batch_insert_training_events(
    events: list[dict[str, Any]],
    db_path: str | None = None,
    batch_size: int = 100
) -> int:
    """
    Convenience function for batch inserting training events.
    
    Args:
        events: List of training event dictionaries
        db_path: Database path
        batch_size: Batch size for insertion
    
    Returns:
        Number of events inserted
    """
    pool = get_db_pool(db_path)
    total_inserted = 0
    
    # Process in batches
    for i in range(0, len(events), batch_size):
        batch = events[i:i + batch_size]
        event_data = []
        
        for event in batch:
            event_data.append((
                event.get("event_id") or str(uuid.uuid4()),
                event.get("version", "v2"),
                event.get("ts") or _utcnow(),
                event.get("task_id"),
                event.get("phase"),
                event.get("kind"),
                _json_dumps(event.get("payload", {})),
            ))
        
        with pool.get_connection() as conn:
            cursor = conn.executemany(
                """
                INSERT INTO training_events
                    (event_id, version, ts, task_id, phase, kind, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                event_data
            )
            total_inserted += cursor.rowcount
            conn.commit()
    
    logger.debug(f"Batch inserted {total_inserted} training events")
    return total_inserted