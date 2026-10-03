"""Model cache for training pipeline memory optimization.

This module provides an LRU cache for loaded models to reduce redundant
model loading and improve memory efficiency during training.
"""

import logging
import threading
from collections import OrderedDict
from typing import Any, Optional

from core.logging import get_logger
from core.utils import cleanup_gpu_memory, safe_cleanup_model

logger = get_logger(__name__)


class ModelCache:
    """LRU cache for loaded models with automatic memory management."""
    
    def __init__(self, max_size: int = 3):
        """
        Initialize model cache.
        
        Args:
            max_size: Maximum number of models to cache (default 3 to balance memory and performance)
        """
        self.max_size = max_size
        self._cache: OrderedDict[str, tuple[Any, Any, Any]] = OrderedDict()  # key -> (model, tokenizer, config)
        self._lock = threading.RLock()
        self._load_locks: dict[str, threading.Lock] = {}
        self._master_lock = threading.Lock()
    
    def _get_load_lock(self, cache_key: str) -> threading.Lock:
        """Get or create a load lock for a specific model."""
        with self._master_lock:
            if cache_key not in self._load_locks:
                self._load_locks[cache_key] = threading.Lock()
            return self._load_locks[cache_key]
    
    def _build_cache_key(self, model_path: str, config: dict) -> str:
        """Build cache key from model path and configuration."""
        parts = [
            model_path,
            str(config.get("method", "qlora")),
            str(config.get("quantize", 4)),
            str(config.get("rank", 8)),
            str(config.get("alpha", 16)),
            str(config.get("target_modules", "all")),
            str(config.get("use_dora", False)),
            str(config.get("use_flash_attn", False)),
        ]
        return "|".join(parts)
    
    def get(self, model_path: str, config: dict) -> Optional[tuple[Any, Any]]:
        """
        Get cached model and tokenizer if available.
        
        Args:
            model_path: Path to the model
            config: Model configuration dictionary
        
        Returns:
            Tuple of (model, tokenizer) or None if not cached
        """
        cache_key = self._build_cache_key(model_path, config)
        
        with self._lock:
            if cache_key in self._cache:
                model, tokenizer, cached_config = self._cache[cache_key]
                # Move to end (most recently used)
                self._cache.move_to_end(cache_key)
                logger.debug(f"Cache hit for model: {model_path}")
                return model, tokenizer
        
        logger.debug(f"Cache miss for model: {model_path}")
        return None
    
    def set(self, model_path: str, config: dict, model: Any, tokenizer: Any) -> None:
        """
        Cache a loaded model and tokenizer.
        
        Args:
            model_path: Path to the model
            config: Model configuration dictionary
            model: Loaded model
            tokenizer: Loaded tokenizer
        """
        cache_key = self._build_cache_key(model_path, config)
        
        with self._lock:
            # Evict oldest if at capacity
            if len(self._cache) >= self.max_size:
                self._evict_oldest()
            
            self._cache[cache_key] = (model, tokenizer, config)
            logger.debug(f"Cached model: {model_path} (cache size: {len(self._cache)})")
    
    def _evict_oldest(self) -> None:
        """Evict the oldest model from cache and clean up memory."""
        with self._lock:
            if not self._cache:
                return
            
            cache_key, (model, tokenizer, _) = self._cache.popitem(last=False)
            logger.info(f"Evicting model from cache: {cache_key}")
            
            # Clean up memory outside the lock
            self._cleanup_model(model, tokenizer)
    
    def _cleanup_model(self, model: Any, tokenizer: Any) -> None:
        """Clean up model and tokenizer memory."""
        try:
            if tokenizer is not None:
                del tokenizer
            if model is not None:
                safe_cleanup_model(model)
            cleanup_gpu_memory()
        except Exception as e:
            logger.warning(f"Error cleaning up cached model: {e}")
    
    def invalidate(self, model_path: str = None, config: dict = None) -> None:
        """
        Invalidate cached models.
        
        Args:
            model_path: Specific model path to invalidate (None for all)
            config: Specific config to invalidate (None for all)
        """
        with self._lock:
            if model_path is None:
                # Clear all cache
                keys_to_remove = list(self._cache.keys())
                for key in keys_to_remove:
                    model, tokenizer, _ = self._cache.pop(key)
                    self._cleanup_model(model, tokenizer)
                logger.debug("Cleared entire model cache")
            else:
                # Invalidate specific model
                if config is None:
                    # Invalidate all configurations of this model
                    keys_to_remove = [key for key in self._cache.keys() if model_path in key]
                    for key in keys_to_remove:
                        model, tokenizer, _ = self._cache.pop(key)
                        self._cleanup_model(model, tokenizer)
                    logger.debug(f"Invalidated {len(keys_to_remove)} cache entries for model: {model_path}")
                else:
                    # Invalidate specific configuration
                    cache_key = self._build_cache_key(model_path, config)
                    if cache_key in self._cache:
                        model, tokenizer, _ = self._cache.pop(cache_key)
                        self._cleanup_model(model, tokenizer)
                        logger.debug(f"Invalidated cache entry for model: {model_path}")
    
    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        with self._lock:
            return {
                "size": len(self._cache),
                "max_size": self.max_size,
                "cached_models": list(self._cache.keys())
            }
    
    def clear(self) -> None:
        """Clear all cached models and clean up memory."""
        with self._lock:
            keys_to_remove = list(self._cache.keys())
            for key in keys_to_remove:
                model, tokenizer, _ = self._cache.pop(key)
                self._cleanup_model(model, tokenizer)
            logger.debug("Model cache cleared")


# Global model cache instance
_global_model_cache: Optional[ModelCache] = None


def get_model_cache(max_size: int = 3) -> ModelCache:
    """Get or create the global model cache instance."""
    global _global_model_cache
    if _global_model_cache is None:
        _global_model_cache = ModelCache(max_size)
    return _global_model_cache


def get_cached_model(model_path: str, config: dict, loader_func) -> tuple[Any, Any]:
    """
    Get model from cache or load it using the provided loader function.
    
    Args:
        model_path: Path to the model
        config: Model configuration dictionary
        loader_func: Function to load the model if not cached
    
    Returns:
        Tuple of (model, tokenizer)
    """
    cache = get_model_cache()
    
    # Try to get from cache
    cached = cache.get(model_path, config)
    if cached is not None:
        return cached
    
    # Load model using provided function
    cache_key = cache._build_cache_key(model_path, config)
    load_lock = cache._get_load_lock(cache_key)
    
    with load_lock:
        # Double-check after acquiring lock
        cached = cache.get(model_path, config)
        if cached is not None:
            return cached
        
        # Load the model
        model, tokenizer = loader_func(model_path, config)
        
        # Cache the loaded model
        cache.set(model_path, config, model, tokenizer)
        
        return model, tokenizer


def invalidate_model_cache(model_path: str = None, config: dict = None) -> None:
    """
    Invalidate model cache entries.
    
    Args:
        model_path: Specific model path to invalidate (None for all)
        config: Specific config to invalidate (None for all)
    """
    cache = get_model_cache()
    cache.invalidate(model_path, config)