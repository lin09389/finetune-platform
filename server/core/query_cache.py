"""Query cache implementation for database performance optimization.

This module provides a configurable LRU cache for database query results
to reduce redundant database queries and improve response times.
"""

import hashlib
import json
import logging
import time
from collections import OrderedDict
from functools import wraps
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class QueryCache:
    """LRU cache for database query results with TTL support."""
    
    def __init__(self, max_size: int = 128, ttl: int = 300):
        """
        Initialize query cache.
        
        Args:
            max_size: Maximum number of cached results
            ttl: Time-to-live for cache entries in seconds
        """
        self.max_size = max_size
        self.ttl = ttl
        self._cache: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._hits = 0
        self._misses = 0
    
    def _make_key(self, query: str, params: tuple = ()) -> str:
        """Create a cache key from query and parameters."""
        key = f"{query}:{json.dumps(params, sort_keys=True)}"
        return hashlib.md5(key.encode()).hexdigest()
    
    def get(self, query: str, params: tuple = ()) -> Optional[Any]:
        """
        Get cached result if available and not expired.
        
        Args:
            query: SQL query string
            params: Query parameters tuple
        
        Returns:
            Cached result or None if not found/expired
        """
        key = self._make_key(query, params)
        
        if key in self._cache:
            result, timestamp = self._cache[key]
            
            # Check if expired
            if time.time() - timestamp < self.ttl:
                # Move to end (most recently used)
                self._cache.move_to_end(key)
                self._hits += 1
                logger.debug(f"Cache hit for query: {query[:50]}...")
                return result
            else:
                # Remove expired entry
                del self._cache[key]
                logger.debug(f"Cache expired for query: {query[:50]}...")
        
        self._misses += 1
        return None
    
    def set(self, query: str, params: tuple = (), result: Any = None) -> None:
        """
        Cache a query result.
        
        Args:
            query: SQL query string
            params: Query parameters tuple
            result: Query result to cache
        """
        key = self._make_key(query, params)
        
        # Evict oldest if at capacity
        if len(self._cache) >= self.max_size:
            self._cache.popitem(last=False)
        
        self._cache[key] = (result, time.time())
        logger.debug(f"Cached result for query: {query[:50]}...")
    
    def invalidate(self, query: str = None, params: tuple = ()) -> None:
        """
        Invalidate cache entries.
        
        Args:
            query: Specific query to invalidate (None for all)
            params: Specific parameters to invalidate (None for all)
        """
        if query is None:
            # Clear all cache
            self._cache.clear()
            logger.debug("Cleared entire query cache")
        else:
            # Invalidate specific query
            if params is None:
                # Invalidate all variations of this query
                keys_to_remove = [
                    key for key in self._cache.keys()
                    if key.startswith(hashlib.md5(query.encode()).hexdigest()[:16])
                ]
                for key in keys_to_remove:
                    del self._cache[key]
                logger.debug(f"Invalidated {len(keys_to_remove)} cache entries for query: {query[:50]}...")
            else:
                # Invalidate specific query+params combination
                key = self._make_key(query, params)
                if key in self._cache:
                    del self._cache[key]
                    logger.debug(f"Invalidated cache entry for query: {query[:50]}...")
    
    def get_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        total_requests = self._hits + self._misses
        hit_rate = self._hits / total_requests if total_requests > 0 else 0
        
        return {
            "size": len(self._cache),
            "max_size": self.max_size,
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": hit_rate,
            "ttl": self.ttl
        }
    
    def clear(self) -> None:
        """Clear all cached entries."""
        self._cache.clear()
        self._hits = 0
        self._misses = 0
        logger.debug("Query cache cleared")


# Global cache instance
_global_cache: Optional[QueryCache] = None


def get_query_cache(max_size: int = 128, ttl: int = 300) -> QueryCache:
    """Get or create the global query cache instance."""
    global _global_cache
    if _global_cache is None:
        _global_cache = QueryCache(max_size, ttl)
    return _global_cache


def cached_query(ttl: int = 300, cache_key: str = None):
    """
    Decorator for caching database query results.
    
    Args:
        ttl: Time-to-live for cached results in seconds
        cache_key: Optional custom cache key (function name used if None)
    
    Example:
        @cached_query(ttl=60)
        def get_user(user_id: int):
            return db.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    """
    def decorator(func: Callable) -> Callable:
        @wraps(func)
        def wrapper(*args, **kwargs):
            cache = get_query_cache()
            
            # Create cache key from function name and arguments
            key_parts = [cache_key or func.__name__]
            key_parts.extend(str(arg) for arg in args)
            key_parts.extend(f"{k}={v}" for k, v in sorted(kwargs.items()))
            cache_key_str = ":".join(key_parts)
            
            # Try to get from cache
            cached_result = cache.get(cache_key_str)
            if cached_result is not None:
                return cached_result
            
            # Execute function and cache result
            result = func(*args, **kwargs)
            cache.set(cache_key_str, result=result)
            
            return result
        
        return wrapper
    return decorator


def invalidate_cache(pattern: str = None) -> None:
    """
    Invalidate cache entries matching a pattern.
    
    Args:
        pattern: Pattern to match (None for all cache)
    """
    cache = get_query_cache()
    if pattern is None:
        cache.clear()
    else:
        # Simple pattern matching - invalidate keys containing the pattern
        keys_to_remove = [key for key in cache._cache.keys() if pattern in key]
        for key in keys_to_remove:
            del cache._cache[key]
        logger.debug(f"Invalidated {len(keys_to_remove)} cache entries matching pattern: {pattern}")


class CacheInvalidator:
    """Helper class for managing cache invalidation strategies."""
    
    @staticmethod
    def on_table_change(table_name: str) -> None:
        """Invalidate cache entries related to a table change."""
        patterns = {
            "chat_sessions": ["chat_sessions", "list_sessions", "get_session"],
            "chat_messages": ["chat_messages", "get_session", "list_sessions"],
            "training_jobs": ["training_jobs", "get_training", "list_training"],
            "training_events": ["training_events", "get_events"],
            "memory_items": ["memory_items", "get_memory", "list_memory"],
        }
        
        for pattern in patterns.get(table_name, []):
            invalidate_cache(pattern)
    
    @staticmethod
    def on_user_change(user_id: str) -> None:
        """Invalidate cache entries for a specific user."""
        invalidate_cache(f"user_{user_id}")
    
    @staticmethod
    def on_session_change(session_id: str) -> None:
        """Invalidate cache entries for a specific session."""
        invalidate_cache(f"session_{session_id}")