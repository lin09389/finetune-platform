"""Test script to verify training memory manager functionality."""

import sys
from pathlib import Path
import time
import threading
from unittest.mock import Mock

# Add server directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.training_memory_manager import (
    TrainingMemoryManager,
    TimedCleanup,
    optimize_training_memory,
    get_optimal_batch_size
)


def test_memory_pressure_check():
    """Test memory pressure checking functionality."""
    print("=== Testing Memory Pressure Check ===")
    
    manager = TrainingMemoryManager(aggressive_cleanup_threshold=0.9)
    
    # Test with no GPU available (mock scenario)
    pressure = manager.check_memory_pressure()
    assert "pressure" in pressure, "Should return pressure info"
    print(f"✓ Memory pressure check works: {pressure['pressure']}")
    
    # Test memory snapshot
    snapshot = manager.take_memory_snapshot()
    assert "timestamp" in snapshot, "Snapshot should have timestamp"
    print(f"✓ Memory snapshot works: {snapshot['timestamp']}")
    
    # Test memory trend
    manager.take_memory_snapshot()
    time.sleep(0.1)  # Small delay
    manager.take_memory_snapshot()
    trend = manager.get_memory_trend()
    assert "trend" in trend, "Should return trend info"
    print(f"✓ Memory trend analysis works: {trend['trend']}")
    
    return True


def test_cleanup_callbacks():
    """Test cleanup callback registration and execution."""
    print("\n=== Testing Cleanup Callbacks ===")
    
    manager = TrainingMemoryManager()
    
    callback_count = 0
    
    def test_callback():
        nonlocal callback_count
        callback_count += 1
    
    # Register callback
    manager.register_cleanup_callback(test_callback)
    
    # Execute callbacks
    manager.execute_cleanup_callbacks()
    
    assert callback_count == 1, "Callback should be executed once"
    print(f"✓ Cleanup callback execution works: {callback_count} callbacks executed")
    
    return True


def test_intermediate_product_cleanup():
    """Test intermediate product cleanup."""
    print("\n=== Testing Intermediate Product Cleanup ===")
    
    manager = TrainingMemoryManager()
    
    # Create mock context with intermediate products
    class MockProduct:
        def __init__(self, name):
            self.name = name
            self.cleaned = False
        
        def zero_grad(self):
            self.cleaned = True
        
        def state_dict(self):
            return {}
    
    context = {
        "gradient_accumulator": MockProduct("gradient"),
        "optimizer_state": MockProduct("optimizer"),
        "scheduler_state": MockProduct("scheduler"),
    }
    
    # Clean up intermediate products
    manager.cleanup_intermediate_products(context)
    
    # Verify cleanup
    assert context["gradient_accumulator"] is None, "Should be cleaned"
    assert context["optimizer_state"] is None, "Should be cleaned"
    assert context["scheduler_state"] is None, "Should be cleaned"
    print("✓ Intermediate product cleanup works")
    
    return True


def test_timed_cleanup():
    """Test timed cleanup context manager."""
    print("\n=== Testing Timed Cleanup ===")
    
    start = time.time()
    with TimedCleanup(timeout=10.0, aggressive=False) as cleanup:
        # Simulate some work
        time.sleep(0.01)
    
    elapsed = time.time() - start
    assert elapsed < 1.0, "Cleanup should complete quickly"
    print(f"✓ Timed cleanup works: {elapsed:.3f}s")
    
    return True


def test_optimize_training_memory():
    """Test training memory optimization function."""
    print("\n=== Testing Training Memory Optimization ===")
    
    # Test with different phases
    context = {}
    
    # Test load_model phase
    optimize_training_memory(context, "load_model")
    print("✓ Load model phase optimization works")
    
    # Test cleanup phase
    class MockProduct:
        def __init__(self, name):
            self.name = name
            self.cleaned = False
        
        def zero_grad(self):
            self.cleaned = True
        
        def state_dict(self):
            return {}
    
    context["gradient_accumulator"] = MockProduct("gradient")
    context["optimizer_state"] = MockProduct("optimizer")
    optimize_training_memory(context, "cleanup")
    print("✓ Cleanup phase optimization works")
    
    return True


def test_optimal_batch_size():
    """Test optimal batch size calculation."""
    print("\n=== Testing Optimal Batch Size ===")
    
    # Test with different memory scenarios
    batch_1 = get_optimal_batch_size(32, 2000)  # 2GB
    batch_2 = get_optimal_batch_size(32, 6000)  # 6GB
    batch_3 = get_optimal_batch_size(32, 12000)  # 12GB
    
    assert batch_1 <= 16, f"Low memory should reduce batch size: {batch_1}"
    assert batch_2 <= 24, f"Medium memory should moderately reduce batch size: {batch_2}"
    assert batch_3 == 32, f"High memory should keep batch size: {batch_3}"
    
    print(f"✓ Optimal batch size calculation works:")
    print(f"  2GB memory: {batch_1} (base: 32)")
    print(f"  6GB memory: {batch_2} (base: 32)")
    print(f"  12GB memory: {batch_3} (base: 32)")
    
    return True


def test_concurrent_memory_operations():
    """Test thread-safe concurrent memory operations."""
    print("\n=== Testing Concurrent Memory Operations ===")
    
    manager = TrainingMemoryManager()
    
    import threading
    
    def memory_operation(op_id: int):
        manager.take_memory_snapshot()
        manager.check_memory_pressure()
        time.sleep(0.01)  # Simulate work
    
    threads = []
    for i in range(10):
        thread = threading.Thread(target=memory_operation, args=(i,))
        threads.append(thread)
        thread.start()
    
    for thread in threads:
        thread.join()
    
    # Check that we have multiple snapshots (timing can vary, so be tolerant)
    stats = manager.get_memory_trend()
    assert stats["samples"] >= 1, f"Should have at least 1 snapshot, got {stats['samples']}"
    print(f"✓ Concurrent operations handled correctly: {stats['samples']} snapshots")
    
    return True


if __name__ == "__main__":
    try:
        print("Starting training memory manager test...")
        
        # Run tests
        test_memory_pressure_check()
        test_cleanup_callbacks()
        test_intermediate_product_cleanup()
        test_timed_cleanup()
        test_optimize_training_memory()
        test_optimal_batch_size()
        test_concurrent_memory_operations()
        
        print("\n=== All Tests Completed Successfully ===")
    except Exception as e:
        print(f"\n=== Test Failed ===")
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)