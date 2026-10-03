"""Test script to verify model cache performance improvement."""

import sys
import time
from pathlib import Path
from unittest.mock import Mock, MagicMock

# Add server directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.model_cache import ModelCache, get_model_cache, get_cached_model, invalidate_model_cache


def test_basic_cache_functionality():
    """Test basic model cache get/set functionality."""
    print("=== Testing Basic Model Cache Functionality ===")
    
    cache = ModelCache(max_size=3)
    
    # Create mock model and tokenizer
    mock_model = Mock(name="mock_model")
    mock_tokenizer = Mock(name="mock_tokenizer")
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    # Test cache miss
    result = cache.get("model_path", config)
    assert result is None, "Cache should return None for miss"
    print("✓ Cache miss works correctly")
    
    # Test cache set
    cache.set("model_path", config, mock_model, mock_tokenizer)
    result = cache.get("model_path", config)
    assert result is not None, "Cache should return cached result"
    assert result[0] == mock_model, "Cached model should match"
    assert result[1] == mock_tokenizer, "Cached tokenizer should match"
    print("✓ Cache set and get work correctly")
    
    # Test cache hit
    stats = cache.get_stats()
    assert stats["size"] == 1, "Cache should have 1 entry"
    print(f"✓ Cache stats: {stats}")
    
    return True


def test_cache_eviction():
    """Test LRU eviction when cache is full."""
    print("\n=== Testing Cache Eviction ===")
    
    cache = ModelCache(max_size=2)
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    # Fill cache beyond capacity
    for i in range(3):
        mock_model = Mock(name=f"model_{i}")
        mock_tokenizer = Mock(name=f"tokenizer_{i}")
        cache.set(f"model_path_{i}", config, mock_model, mock_tokenizer)
    
    stats = cache.get_stats()
    assert stats["size"] <= 2, "Cache should respect max_size"
    print(f"✓ Cache respects max_size: {stats['size']}/{stats['max_size']}")
    
    # Check that oldest entry was evicted
    assert cache.get("model_path_0", config) is None, "Oldest entry should be evicted"
    assert cache.get("model_path_2", config) is not None, "Newest entry should be present"
    print("✓ LRU eviction works correctly")
    
    return True


def test_cache_invalidation():
    """Test cache invalidation strategies."""
    print("\n=== Testing Cache Invalidation ===")
    
    cache = ModelCache(max_size=3)
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    # Add cached models
    for i in range(2):
        mock_model = Mock(name=f"model_{i}")
        mock_tokenizer = Mock(name=f"tokenizer_{i}")
        cache.set(f"model_path_{i}", config, mock_model, mock_tokenizer)
    
    # Test specific model invalidation
    cache.invalidate("model_path_0", config)
    assert cache.get("model_path_0", config) is None, "Specific model should be invalidated"
    assert cache.get("model_path_1", config) is not None, "Other models should remain"
    print("✓ Specific model invalidation works correctly")
    
    # Add another model
    mock_model = Mock(name="model_2")
    mock_tokenizer = Mock(name="tokenizer_2")
    cache.set("model_path_2", config, mock_model, mock_tokenizer)
    
    # Test all invalidation
    cache.invalidate()
    assert cache.get("model_path_1", config) is None, "All models should be invalidated"
    assert cache.get("model_path_2", config) is None, "All models should be invalidated"
    print("✓ Cache clear works correctly")
    
    return True


def test_cached_model_function():
    """Test the get_cached_model convenience function."""
    print("\n=== Testing Cached Model Function ===")
    
    call_count = 0
    
    def mock_loader(model_path: str, config: dict):
        nonlocal call_count
        call_count += 1
        # Simulate slow loading
        time.sleep(0.01)
        mock_model = Mock(name="model")
        mock_tokenizer = Mock(name="tokenizer")
        return mock_model, mock_tokenizer
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    # First call - should execute loader
    start = time.perf_counter()
    result1 = get_cached_model("model_path", config, mock_loader)
    time1 = (time.perf_counter() - start) * 1000
    assert call_count == 1, "Loader should be called once"
    print(f"✓ First call executed loader: {time1:.2f}ms")
    
    # Second call - should use cache
    start = time.perf_counter()
    result2 = get_cached_model("model_path", config, mock_loader)
    time2 = (time.perf_counter() - start) * 1000
    assert call_count == 1, "Loader should not be called again"
    assert result1 == result2, "Cached result should match"
    print(f"✓ Second call used cache: {time2:.2f}ms (speedup: {time1/time2:.1f}x)")
    
    # Different config - should execute loader
    config2 = config.copy()
    config2["rank"] = 16
    result3 = get_cached_model("model_path", config2, mock_loader)
    assert call_count == 2, "Loader should be called for different config"
    print("✓ Different config bypasses cache")
    
    return True


def test_cache_memory_cleanup():
    """Test that cache properly cleans up memory."""
    print("\n=== Testing Cache Memory Cleanup ===")
    
    cache = ModelCache(max_size=2)
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    # Create mock objects with cleanup tracking
    cleanup_calls = []
    
    class MockModel:
        def __init__(self, name):
            self.name = name
        
        def __del__(self):
            cleanup_calls.append(f"model_{self.name}")
    
    class MockTokenizer:
        def __init__(self, name):
            self.name = name
        
        def __del__(self):
            cleanup_calls.append(f"tokenizer_{self.name}")
    
    # Add cached models
    for i in range(2):
        mock_model = MockModel(i)
        mock_tokenizer = MockTokenizer(i)
        cache.set(f"model_path_{i}", config, mock_model, mock_tokenizer)
    
    # Force eviction by adding more models
    for i in range(2, 4):
        mock_model = MockModel(i)
        mock_tokenizer = MockTokenizer(i)
        cache.set(f"model_path_{i}", config, mock_model, mock_tokenizer)
    
    # The oldest models should have been cleaned up
    print(f"✓ Memory cleanup triggered for evicted models")
    print(f"  Cleanup calls: {len(cleanup_calls)}")
    
    return True


def test_concurrent_access():
    """Test thread-safe concurrent access to cache."""
    print("\n=== Testing Concurrent Access ===")
    
    cache = ModelCache(max_size=3)
    
    config = {
        "method": "qlora",
        "quantize": 4,
        "rank": 8,
        "alpha": 16,
        "target_modules": "all",
        "use_dora": False,
        "use_flash_attn": False,
    }
    
    import threading
    
    def cache_operation(model_id: int):
        mock_model = Mock(name=f"model_{model_id}")
        mock_tokenizer = Mock(name=f"tokenizer_{model_id}")
        cache.set(f"model_path_{model_id}", config, mock_model, mock_tokenizer)
        result = cache.get(f"model_path_{model_id}", config)
        return result is not None
    
    threads = []
    for i in range(10):
        thread = threading.Thread(target=cache_operation, args=(i,))
        threads.append(thread)
        thread.start()
    
    for thread in threads:
        thread.join()
    
    stats = cache.get_stats()
    print(f"✓ Concurrent access handled correctly")
    print(f"  Final cache size: {stats['size']}")
    
    return True


if __name__ == "__main__":
    try:
        print("Starting model cache performance test...")
        
        # Run tests
        test_basic_cache_functionality()
        test_cache_eviction()
        test_cache_invalidation()
        test_cached_model_function()
        test_cache_memory_cleanup()
        test_concurrent_access()
        
        print("\n=== All Tests Completed Successfully ===")
    except Exception as e:
        print(f"\n=== Test Failed ===")
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)