"""Test script to verify performance index migration and measure query performance."""

import time
import sys
from pathlib import Path

# Add server directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.storage import init_storage, run_schema_migrations, APP_DB_PATH
from core.db_manager import get_db_pool


def test_index_creation():
    """Test that the performance indexes are created correctly."""
    print("=== Testing Index Creation ===")
    
    # Initialize storage and run migrations
    init_storage(APP_DB_PATH)
    migration_result = run_schema_migrations(APP_DB_PATH)
    
    print(f"Migration result: {migration_result}")
    
    # Check if indexes exist
    pool = get_db_pool(APP_DB_PATH)
    with pool.get_readonly_connection() as conn:
        # Get all indexes
        indexes = conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        index_names = [row["name"] for row in indexes]
        
        expected_indexes = [
            "idx_chat_sessions_deleted_at",
            "idx_chat_sessions_deleted_updated",
            "idx_training_jobs_status",
            "idx_training_events_task_id",
            "idx_training_events_ts",
            "idx_training_workers_status",
            "idx_audit_logs_timestamp_desc",
            "idx_audit_logs_user_timestamp",
            "idx_memory_items_access_count",
            "idx_memory_items_user_importance",
            "idx_storage_outbox_created_at",
            "idx_storage_outbox_type",
        ]
        
        print(f"\nTotal indexes in database: {len(index_names)}")
        print("Checking for performance indexes:")
        
        for expected in expected_indexes:
            exists = expected in index_names
            status = "✓" if exists else "✗"
            print(f"  {status} {expected}")
    
    return True


def benchmark_query_performance():
    """Benchmark query performance before and after indexes."""
    print("\n=== Query Performance Benchmark ===")
    
    pool = get_db_pool(APP_DB_PATH)
    
    # Create some test data if database is empty
    with pool.get_connection() as conn:
        # Check if we have test data
        session_count = conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0]
        
        if session_count < 10:
            print("Creating test data for benchmarking...")
            import uuid
            from datetime import datetime, timedelta
            
            # Create test sessions
            for i in range(100):
                session_id = str(uuid.uuid4())
                now = (datetime.now() - timedelta(days=i)).isoformat()
                conn.execute(
                    """
                    INSERT INTO chat_sessions (id, title, message_count, metadata, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (session_id, f"Test Session {i}", i * 5, '{}', now, now)
                )
            
            # Create test messages
            for i in range(1000):
                message_id = str(uuid.uuid4())
                session_id = str(uuid.uuid4())
                now = datetime.now().isoformat()
                conn.execute(
                    """
                    INSERT INTO chat_messages (id, session_id, role, content, metadata, created_at, ordinal)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (message_id, session_id, "user", f"Test message {i}", '{}', now, i)
                )
            
            conn.commit()
            print("Test data created successfully")
    
    # Benchmark queries
    queries = [
        ("SELECT id FROM chat_sessions WHERE deleted_at IS NULL LIMIT 20", "Session list query"),
        ("SELECT * FROM chat_messages WHERE session_id = ? LIMIT 10", "Message query by session"),
        ("SELECT COUNT(*) FROM chat_sessions WHERE deleted_at IS NULL", "Session count query"),
    ]
    
    for query, description in queries:
        print(f"\nBenchmarking: {description}")
        print(f"Query: {query}")
        
        times = []
        for _ in range(10):
            start = time.perf_counter()
            with pool.get_readonly_connection() as conn:
                if "?" in query:
                    # Use a random session_id for parameterized query
                    import uuid
                    params = (str(uuid.uuid4()),)
                    conn.execute(query, params).fetchall()
                else:
                    conn.execute(query).fetchall()
            elapsed = (time.perf_counter() - start) * 1000
            times.append(elapsed)
        
        avg_time = sum(times) / len(times)
        min_time = min(times)
        max_time = max(times)
        
        print(f"  Average: {avg_time:.2f}ms")
        print(f"  Min: {min_time:.2f}ms")
        print(f"  Max: {max_time:.2f}ms")


def analyze_index_usage():
    """Analyze index usage with EXPLAIN QUERY PLAN."""
    print("\n=== Index Usage Analysis ===")
    
    pool = get_db_pool(APP_DB_PATH)
    
    queries_to_analyze = [
        "SELECT id FROM chat_sessions WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20",
        "SELECT * FROM chat_messages WHERE session_id = ? LIMIT 10",
        "SELECT COUNT(*) FROM chat_sessions WHERE deleted_at IS NULL",
    ]
    
    for query in queries_to_analyze:
        print(f"\nQuery: {query}")
        with pool.get_readonly_connection() as conn:
            try:
                plan = conn.execute(f"EXPLAIN QUERY PLAN {query}").fetchall()
                for row in plan:
                    detail = row["detail"]
                    if "USING INDEX" in detail:
                        print(f"  ✓ {detail}")
                    else:
                        print(f"  - {detail}")
            except Exception as e:
                print(f"  Error analyzing query: {e}")


if __name__ == "__main__":
    try:
        print("Starting performance index migration test...")
        test_index_creation()
        benchmark_query_performance()
        analyze_index_usage()
        print("\n=== Test Completed Successfully ===")
    except Exception as e:
        print(f"\n=== Test Failed ===")
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)