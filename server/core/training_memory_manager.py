"""Enhanced training pipeline memory management utilities.

This module provides improved intermediate product cleanup and memory management
for the training pipeline to reduce memory fragmentation and improve GPU utilization.
"""

import gc
import logging
import threading
import time
from typing import Any, Callable, Optional

from core.logging import get_logger
from core.utils import cleanup_gpu_memory, safe_cleanup_model

logger = get_logger(__name__)


class TrainingMemoryManager:
    """Enhanced memory manager for training pipeline."""
    
    def __init__(self, aggressive_cleanup_threshold: float = 0.9):
        """
        Initialize training memory manager.
        
        Args:
            aggressive_cleanup_threshold: GPU memory usage threshold for aggressive cleanup (0.0-1.0)
        """
        self.aggressive_cleanup_threshold = aggressive_cleanup_threshold
        self._memory_snapshots = []
        self._cleanup_callbacks = []
        self._lock = threading.RLock()
    
    def check_memory_pressure(self) -> dict[str, Any]:
        """
        Check current memory pressure and return cleanup recommendations.
        
        Returns:
            Dictionary with memory pressure information
        """
        try:
            import torch
            if not torch.cuda.is_available():
                return {"pressure": "none", "gpu_available": False}
            
            device_index = torch.cuda.current_device()
            allocated = torch.cuda.memory_allocated(device_index)
            reserved = torch.cuda.memory_reserved(device_index)
            total = torch.cuda.get_device_properties(device_index).total_memory
            
            usage_ratio = allocated / total if total > 0 else 0
            
            pressure = "low"
            if usage_ratio > 0.7:
                pressure = "medium"
            if usage_ratio > self.aggressive_cleanup_threshold:
                pressure = "high"
            
            return {
                "pressure": pressure,
                "gpu_available": True,
                "allocated_mb": allocated / (1024 ** 2),
                "reserved_mb": reserved / (1024 ** 2),
                "total_mb": total / (1024 ** 2),
                "usage_ratio": usage_ratio,
                "cleanup_recommended": pressure in ["medium", "high"]
            }
        except Exception as e:
            logger.warning(f"Failed to check memory pressure: {e}")
            return {"pressure": "unknown", "gpu_available": False}
    
    def take_memory_snapshot(self) -> dict[str, Any]:
        """
        Take a snapshot of current memory usage for tracking.
        
        Returns:
            Dictionary with memory snapshot data
        """
        try:
            import torch
            if not torch.cuda.is_available():
                return {"timestamp": time.time(), "gpu_available": False}
            
            snapshot = {
                "timestamp": time.time(),
                "gpu_available": True,
                "allocated": torch.cuda.memory_allocated(),
                "reserved": torch.cuda.memory_reserved(),
                "device_index": torch.cuda.current_device(),
            }
            
            with self._lock:
                self._memory_snapshots.append(snapshot)
                # Keep only last 10 snapshots
                if len(self._memory_snapshots) > 10:
                    self._memory_snapshots = self._memory_snapshots[-10:]
            
            return snapshot
        except Exception as e:
            logger.warning(f"Failed to take memory snapshot: {e}")
            return {"timestamp": time.time(), "gpu_available": False}
    
    def get_memory_trend(self) -> dict[str, Any]:
        """
        Analyze memory usage trend from snapshots.
        
        Returns:
            Dictionary with trend analysis
        """
        with self._lock:
            if len(self._memory_snapshots) < 2:
                return {"trend": "insufficient_data"}
            
            # Calculate trend
            recent = self._memory_snapshots[-5:] if len(self._memory_snapshots) >= 5 else self._memory_snapshots
            allocations = [s["allocated"] for s in recent]
            
            if len(allocations) >= 2:
                trend = "stable"
                if allocations[-1] > allocations[0] * 1.1:
                    trend = "increasing"
                elif allocations[-1] < allocations[0] * 0.9:
                    trend = "decreasing"
                
                return {
                    "trend": trend,
                    "change_mb": (allocations[-1] - allocations[0]) / (1024 ** 2),
                    "samples": len(allocations)
                }
            
            return {"trend": "stable", "samples": len(allocations)}
    
    def register_cleanup_callback(self, callback: Callable[[], None]):
        """
        Register a callback function to be called during cleanup.
        
        Args:
            callback: Function to call during cleanup
        """
        with self._lock:
            self._cleanup_callbacks.append(callback)
    
    def execute_cleanup_callbacks(self):
        """Execute all registered cleanup callbacks."""
        with self._lock:
            for callback in self._cleanup_callbacks:
                try:
                    callback()
                except Exception as e:
                    logger.warning(f"Cleanup callback failed: {e}")
    
    def cleanup_intermediate_products(self, context: dict[str, Any]):
        """
        Clean up intermediate training products to free memory.
        
        Args:
            context: Training context with references to intermediate products
        """
        products_to_clean = []
        
        # Identify intermediate products
        if "gradient_accumulator" in context:
            products_to_clean.append(("gradient_accumulator", context["gradient_accumulator"]))
        
        if "optimizer_state" in context:
            products_to_clean.append(("optimizer_state", context["optimizer_state"]))
        
        if "scheduler_state" in context:
            products_to_clean.append(("scheduler_state", context["scheduler_state"]))
        
        # Clean up each product
        for name, product in products_to_clean:
            try:
                if hasattr(product, 'zero_grad'):
                    product.zero_grad()
                if hasattr(product, 'state_dict'):
                    # For objects with state_dict method, we can't delete the method itself
                    # but we can clear its contents if it returns a dict
                    state = product.state_dict()
                    if isinstance(state, dict):
                        state.clear()
                logger.debug(f"Cleaned intermediate product: {name}")
            except Exception as e:
                logger.warning(f"Failed to clean intermediate product {name}: {e}")
        
        # Clear references from context
        for name, _ in products_to_clean:
            context[name] = None
        
        # Force garbage collection
        gc.collect()
        logger.debug("Intermediate products cleaned up")


class TimedCleanup:
    """Context manager for timed cleanup operations."""
    
    def __init__(self, timeout: float = 30.0, aggressive: bool = False):
        """
        Initialize timed cleanup context manager.
        
        Args:
            timeout: Maximum time to wait for cleanup
            aggressive: Whether to use aggressive GPU memory cleanup
        """
        self.timeout = timeout
        self.aggressive = aggressive
        self._start_time = None
    
    def __enter__(self):
        self._start_time = time.time()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        elapsed = time.time() - self._start_time
        logger.debug(f"Cleanup operation took {elapsed:.2f}s")
        
        # Perform GPU cleanup
        try:
            cleanup_gpu_memory(aggressive=self.aggressive)
        except Exception as e:
            logger.warning(f"GPU cleanup failed: {e}")
        
        return False


def optimize_training_memory(context: dict[str, Any], phase: str) -> None:
    """
    Optimize memory usage based on training phase.
    
    Args:
        context: Training context
        phase: Current training phase
    """
    manager = TrainingMemoryManager()
    
    # Take memory snapshot
    manager.take_memory_snapshot()
    
    # Check memory pressure
    pressure_info = manager.check_memory_pressure()
    logger.debug(f"Memory pressure: {pressure_info['pressure']}")
    
    # Phase-specific optimizations
    if phase == "load_model":
        # Before loading model, ensure clean state
        cleanup_gpu_memory(aggressive=True)
        gc.collect()
    
    elif phase == "load_dataset":
        # After loading dataset, clean any temporary data
        if "temp_dataset" in context:
            del context["temp_dataset"]
        gc.collect()
    
    elif phase == "train":
        # During training, periodically check memory
        if pressure_info["cleanup_recommended"]:
            logger.info("High memory pressure detected, performing cleanup")
            manager.cleanup_intermediate_products(context)
            cleanup_gpu_memory(aggressive=False)
    
    elif phase == "cleanup":
        # Final cleanup phase
        manager.execute_cleanup_callbacks()
        manager.cleanup_intermediate_products(context)
        cleanup_gpu_memory(aggressive=True)
        gc.collect()
        
        # Report final memory state
        final_snapshot = manager.take_memory_snapshot()
        logger.info(f"Final memory state: {final_snapshot}")


def get_optimal_batch_size(base_batch_size: int, available_memory_mb: float) -> int:
    """
    Calculate optimal batch size based on available memory.
    
    Args:
        base_batch_size: Default batch size
        available_memory_mb: Available GPU memory in MB
    
    Returns:
        Optimized batch size
    """
    # Simple heuristic: use smaller batch size when memory is limited
    if available_memory_mb < 4000:  # < 4GB
        return max(1, base_batch_size // 2)
    elif available_memory_mb < 8000:  # < 8GB
        return max(1, base_batch_size // 4 * 3)
    else:
        return base_batch_size