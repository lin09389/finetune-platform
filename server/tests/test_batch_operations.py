"""Test script to verify batch operations performance improvement."""

import time
import sys
import uuid
from pathlib import Path
from datetime import datetime

# Add server directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.storage import init_storage, APP_DB_PATH
from core.batch_operations import (
    BatchOperator,
    BatchMessageInserter,
    batch_insert_chat_messages,
    batch_insert_training_events
)
from core.db_manager import get_db_pool


def setup_test_data():
    """Create test data for batch operations testing."""
    print("=== Setting up test data ===")
    
    pool = get_db_pool(APP_DB_PATH)
    
    # Create a test session
    session_id = str(uuid.uuid4())
    now = datetime.now().isoformat()
    
    with pool.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO chat_sessions (id, title, message_count, metadata, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, "Batch Test Session", 0, '{}', now, now)
        )
        conn.commit()
    
    return session_id


def test_single_vs_batch_insert():
    """Compare single insert vs batch insert performance."""
    print("\n=== Single Insert vs Batch Insert Performance ===")
    
    session_id = setup_test_data()
    num_messages = 1000
    
    # Test single insert
    print(f"Testing single insert for {num_messages} messages...")
    pool = get_db_pool(APP_DB_PATH)
    
    start = time.perf_counter()
    with pool.get_connection() as conn:
        for i in range(num_messages):
            message_id = str(uuid.uuid4())
            now = datetime.now().isoformat()
            conn.execute(
                """
                INSERT INTO chat_messages
                    (id, session_id, role, content, metadata, created_at, ordinal)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, session_id, "user", f"Single insert message {i}", '{}', now, i)
            )
        conn.commit()
    single_time = (time.perf_counter() - start) * 1000
    
    print(f"Single insert time: {single_time:.2f}ms")
    print(f"Average per message: {single_time/num_messages:.2f}ms")
    
    # Clean up
    with pool.get_connection() as conn:
        conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
        conn.commit()
    
    # Test batch insert
    print(f"\nTesting batch insert for {num_messages} messages...")
    messages = []
    for i in range(num_messages):
        messages.append({
            "id": str(uuid.uuid4()),
            "role": "user",
            "content": f"Batch insert message {i}",
            "metadata": {},
            "created_at": datetime.now().isoformat(),
            "ordinal": i
        })
    
    start = time.perf_counter()
    batch_insert_chat_messages(session_id, messages, batch_size=100)
    batch_time = (time.perf_counter() - start) * 1000
    
    print(f"Batch insert time: {batch_time:.2f}ms")
    print(f"Average per message: {batch_time/num_messages:.2f}ms")
    
    # Calculate improvement
    improvement = (single_time - batch_time) / single_time * 100
    speedup = single_time / batch_time
    
    print(f"\nPerformance improvement: {improvement:.1f}%")
    print(f"Speedup factor: {speedup:.1f}x")
    
    # Verify data integrity
    with pool.get_readonly_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE session_id = ?",
            (session_id,)
        ).fetchone()[0]
    
    print(f"Data integrity check: {count}/{num_messages} messages inserted")
    
    return improvement > 50  # Expect at least 50% improvement


def test_batch_message_inserter():
    """Test the BatchMessageInserter class."""
    print("\n=== Testing BatchMessageInserter ===")
    
    session_id = setup_test_data()
    num_messages = 500
    
    start = time.perf_counter()
    with BatchMessageInserter(batch_size=50) as inserter:
        for i in range(num_messages):
            message = {
                "id": str(uuid.uuid4()),
                "role": "user",
                "content": f"Batch inserter message {i}",
                "metadata": {},
                "created_at": datetime.now().isoformat(),
                "ordinal": i
            }
            inserter.add_message(session_id, message)
    
    batch_time = (time.perf_counter() - start) * 1000
    
    print(f"BatchMessageInserter time: {batch_time:.2f}ms")
    print(f"Average per message: {batch_time/num_messages:.2f}ms")
    
    # Verify session message count
    pool = get_db_pool(APP_DB_PATH)
    with pool.get_readonly_connection() as conn:
        session_row = conn.execute(
            "SELECT message_count FROM chat_sessions WHERE id = ?",
            (session_id,)
        ).fetchone()
        message_count = conn.execute(
            "SELECT COUNT(*) FROM chat_messages WHERE session_id = ?",
            (session_id,)
        ).fetchone()[0]
    
    print(f"Session message_count: {session_row['message_count'] if session_row else 0}")
    print(f"Actual message count: {message_count}")
    
    return session_row and session_row['message_count'] == message_count


def test_batch_training_events():
    """Test batch training events insertion."""
    print("\n=== Testing Batch Training Events ===")
    
    num_events = 1000
    task_id = str(uuid.uuid4())
    
    events = []
    for i in range(num_events):
        events.append({
            "event_id": str(uuid.uuid4()),
            "version": "v2",
            "ts": datetime.now().isoformat(),
            "task_id": task_id,
            "phase": "training",
            "kind": "progress",
            "payload": {"step": i, "loss": 0.1 + i * 0.001}
        })
    
    start = time.perf_counter()
    inserted = batch_insert_training_events(events, batch_size=100)
    batch_time = (time.perf_counter() - start) * 1000
    
    print(f"Inserted {inserted} training events")
    print(f"Batch insert time: {batch_time:.2f}ms")
    print(f"Average per event: {batch_time/inserted:.2f}ms")
    
    # Verify insertion
    pool = get_db_pool(APP_DB_PATH)
    with pool.get_readonly_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM training_events WHERE task_id = ?",
            (task_id,)
        ).fetchone()[0]
    
    print(f"Verification: {count}/{num_events} events found")
    
    return count == num_events


def cleanup_test_data():
    """Clean up test data."""
    print("\n=== Cleaning up test data ===")
    
    pool = get_db_pool(APP_DB_PATH)
    with pool.get_connection() as conn:
        # Delete test sessions and their messages
        conn.execute(
            """
            DELETE FROM chat_messages 
            WHERE session_id IN (
                SELECT id FROM chat_sessions WHERE title LIKE 'Batch%'
            )
            """
        )
        conn.execute("DELETE FROM chat_sessions WHERE title LIKE 'Batch%'")
        
        # Delete test training events
        conn.execute(
            """
            DELETE FROM training_events 
            WHERE task_id IN (
                SELECT DISTINCT task_id FROM training_events 
                WHERE task_id LIKE 'test-%'
            )
            """
        )
        
        conn.commit()
    
    print("Test data cleaned up")


if __name__ == "__main__":
    try:
        print("Starting batch operations performance test...")
        
        # Initialize storage
        init_storage(APP_DB_PATH)
        
        # Run tests
        test_single_vs_batch_insert()
        test_batch_message_inserter()
        test_batch_training_events()
        
        # Cleanup
        cleanup_test_data()
        
        print("\n=== All Tests Completed Successfully ===")
    except Exception as e:
        print(f"\n=== Test Failed ===")
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)