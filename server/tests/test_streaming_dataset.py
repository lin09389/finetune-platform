"""Test script to verify streaming dataset loader functionality."""

import json
import sys
import tempfile
from pathlib import Path

# Add server directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from core.streaming_dataset import (
    StreamingDatasetLoader,
    stream_dataset,
    estimate_dataset_memory
)


def create_test_dataset(path: Path, num_samples: int = 100):
    """Create a test dataset file."""
    samples = []
    for i in range(num_samples):
        samples.append({
            "id": f"sample_{i}",
            "text": f"This is sample text number {i}. " * 10,
            "content": f"Content for sample {i}"
        })
    
    # Write as JSONL
    with open(path, 'w', encoding='utf-8') as f:
        for sample in samples:
            f.write(json.dumps(sample) + '\n')
    
    return samples


def test_streaming_dataset_loader():
    """Test basic streaming dataset loader functionality."""
    print("=== Testing Streaming Dataset Loader ===")
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        test_path = Path(f.name)
        create_test_dataset(test_path, num_samples=50)
    
    try:
        # Test total samples
        with StreamingDatasetLoader(test_path, batch_size=10) as loader:
            total = loader.get_total_samples()
            assert total == 50, f"Expected 50 samples, got {total}"
            print(f"✓ Total samples: {total}")
        
        # Test sample iteration
        with StreamingDatasetLoader(test_path, batch_size=10) as loader:
            sample_count = 0
            for sample in loader.iter_samples():
                sample_count += 1
                if sample_count >= 5:  # Test first 5 samples
                    assert "text" in sample, "Sample should have text field"
                    assert "id" in sample, "Sample should have id field"
            
            assert sample_count == 50, f"Expected 50 samples, got {sample_count}"
            print(f"✓ Sample iteration: {sample_count} samples")
        
        # Test batch iteration with fresh loader
        with StreamingDatasetLoader(test_path, batch_size=10) as loader:
            batch_count = 0
            total_samples_in_batches = 0
            for batch in loader.iter_batches():
                batch_count += 1
                total_samples_in_batches += len(batch)
                if batch_count == 1:
                    assert len(batch) == 10, f"First batch should have 10 samples, got {len(batch)}"
            
            assert batch_count == 5, f"Expected 5 batches, got {batch_count}"
            assert total_samples_in_batches == 50, f"Expected 50 total samples, got {total_samples_in_batches}"
            print(f"✓ Batch iteration: {batch_count} batches, {total_samples_in_batches} total samples")
    
    finally:
        test_path.unlink()
    
    return True


def test_stream_dataset_convenience():
    """Test the stream_dataset convenience function."""
    print("\n=== Testing Stream Dataset Convenience Function ===")
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        test_path = Path(f.name)
        create_test_dataset(test_path, num_samples=25)
    
    try:
        batch_count = 0
        total_samples = 0
        
        for batch in stream_dataset(str(test_path), batch_size=5):
            batch_count += 1
            total_samples += len(batch)
        
        assert batch_count == 5, f"Expected 5 batches, got {batch_count}"
        assert total_samples == 25, f"Expected 25 samples, got {total_samples}"
        print(f"✓ Convenience function works: {batch_count} batches, {total_samples} samples")
    
    finally:
        test_path.unlink()
    
    return True


def test_memory_estimation():
    """Test dataset memory estimation."""
    print("\n=== Testing Memory Estimation ===")
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        test_path = Path(f.name)
        create_test_dataset(test_path, num_samples=100)
    
    try:
        estimation = estimate_dataset_memory(str(test_path), sample_size=10)
        
        assert estimation["total_samples"] == 100, f"Expected 100 samples, got {estimation['total_samples']}"
        assert estimation["estimated_memory_mb"] > 0, "Estimated memory should be positive"
        print(f"✓ Memory estimation works:")
        print(f"  Total samples: {estimation['total_samples']}")
        print(f"  Estimated memory: {estimation['estimated_memory_mb']:.2f} MB")
        print(f"  Sample size: {estimation['sample_size_bytes']:.2f} bytes")
    
    finally:
        test_path.unlink()
    
    return True


def test_large_dataset_handling():
    """Test handling of larger datasets to verify memory efficiency."""
    print("\n=== Testing Large Dataset Handling ===")
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.jsonl', delete=False) as f:
        test_path = Path(f.name)
        create_test_dataset(test_path, num_samples=1000)
    
    try:
        # Test that we can iterate without loading everything into memory
        with StreamingDatasetLoader(test_path, batch_size=50) as loader:
            # Process only first few batches to test streaming
            batch_count = 0
            for batch in loader.iter_batches():
                batch_count += 1
                if batch_count >= 5:  # Only process first 5 batches
                    break
            
            assert batch_count == 5, f"Expected 5 batches, got {batch_count}"
            print(f"✓ Large dataset streaming works (processed {batch_count} batches)")
        
        # Verify we can still get total count
        with StreamingDatasetLoader(test_path, batch_size=50) as loader:
            total = loader.get_total_samples()
            assert total == 1000, f"Expected 1000 samples, got {total}"
            print(f"✓ Total count still accessible: {total}")
    
    finally:
        test_path.unlink()
    
    return True


if __name__ == "__main__":
    try:
        print("Starting streaming dataset loader test...")
        
        # Run tests
        test_streaming_dataset_loader()
        test_stream_dataset_convenience()
        test_memory_estimation()
        test_large_dataset_handling()
        
        print("\n=== All Tests Completed Successfully ===")
    except Exception as e:
        print(f"\n=== Test Failed ===")
        print(f"Error: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)