"""Streaming dataset loader for memory-efficient training.

This module provides streaming dataset loading to avoid loading entire datasets
into memory, which is crucial for large datasets and memory-constrained environments.
"""

import json
import logging
from pathlib import Path
from typing import Any, Iterator, Optional

from core.logging import get_logger

logger = get_logger(__name__)


class StreamingDatasetLoader:
    """Memory-efficient streaming dataset loader."""
    
    def __init__(self, dataset_path: str, batch_size: int = 32):
        """
        Initialize streaming dataset loader.
        
        Args:
            dataset_path: Path to the dataset file
            batch_size: Number of samples per batch
        """
        self.dataset_path = Path(dataset_path)
        self.batch_size = batch_size
        self._file_handle = None
        self._current_line = 0
        self._total_lines = 0
    
    def _open_file(self):
        """Open the dataset file and count total lines."""
        if self._file_handle is None:
            self._file_handle = open(self.dataset_path, 'r', encoding='utf-8')
            # Count total lines
            self._total_lines = sum(1 for _ in self._file_handle)
            self._file_handle.seek(0)
            logger.info(f"Opened dataset with {self._total_lines} lines")
    
    def close(self):
        """Close the file handle."""
        if self._file_handle is not None:
            self._file_handle.close()
            self._file_handle = None
            logger.debug("Dataset file closed")
    
    def __enter__(self):
        self._open_file()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
    
    def iter_samples(self) -> Iterator[dict[str, Any]]:
        """
        Iterate over individual samples from the dataset.
        
        Yields:
            Individual dataset samples as dictionaries
        """
        self._open_file()
        
        if self.dataset_path.suffix == '.jsonl':
            for line in self._file_handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        yield item
                except json.JSONDecodeError as e:
                    logger.warning(f"Failed to parse line: {e}")
                    continue
        else:
            # Handle regular JSON files
            try:
                data = json.load(self._file_handle)
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            yield item
                elif isinstance(data, dict):
                    yield data
            except json.JSONDecodeError as e:
                logger.error(f"Failed to parse JSON file: {e}")
    
    def iter_batches(self) -> Iterator[list[dict[str, Any]]]:
        """
        Iterate over batches of samples from the dataset.
        
        Yields:
            Lists of dataset samples with size batch_size
        """
        self._open_file()
        batch = []
        for sample in self.iter_samples():
            batch.append(sample)
            if len(batch) >= self.batch_size:
                yield batch
                batch = []
        
        # Yield remaining samples
        if batch:
            yield batch
    
    def get_total_samples(self) -> int:
        """Get the total number of samples in the dataset."""
        if self._total_lines == 0:
            self._open_file()
        return self._total_lines
    
    def __len__(self) -> int:
        """Return the total number of samples."""
        return self.get_total_samples()


class MemoryEfficientDatasetFormatter:
    """Memory-efficient dataset formatting with streaming support."""
    
    def __init__(self, tokenizer, max_length: int = 512):
        """
        Initialize memory-efficient dataset formatter.
        
        Args:
            tokenizer: Tokenizer instance
            max_length: Maximum sequence length
        """
        self.tokenizer = tokenizer
        self.max_length = max_length
    
    def format_sample(self, sample: dict[str, Any]) -> dict[str, Any]:
        """
        Format a single sample for training.
        
        Args:
            sample: Raw dataset sample
        
        Returns:
            Formatted sample with tokenized inputs
        """
        # This is a simplified version - actual implementation would depend on
        # the specific dataset format and requirements
        try:
            # Extract text from sample
            text = sample.get("text", sample.get("content", ""))
            
            # Tokenize
            tokens = self.tokenizer(
                text,
                max_length=self.max_length,
                truncation=True,
                padding=False,  # Use dynamic padding
                return_tensors="pt"
            )
            
            # Handle different return formats from tokenizers
            input_ids = tokens.get("input_ids", tokens.get("input_ids"))
            attention_mask = tokens.get("attention_mask", tokens.get("attention_mask"))
            
            # Squeeze if needed
            if hasattr(input_ids, 'squeeze'):
                input_ids = input_ids.squeeze()
            if hasattr(attention_mask, 'squeeze'):
                attention_mask = attention_mask.squeeze()
            
            return {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
                "labels": input_ids,  # For language modeling
                "sample_id": sample.get("id"),
            }
        except Exception as e:
            logger.warning(f"Failed to format sample: {e}")
            return None
    
    def format_batch(self, samples: list[dict[str, Any]]) -> dict[str, Any]:
        """
        Format a batch of samples for training.
        
        Args:
            samples: List of raw dataset samples
        
        Returns:
            Formatted batch with padded tokenized inputs
        """
        formatted_samples = []
        for sample in samples:
            formatted = self.format_sample(sample)
            if formatted is not None:
                formatted_samples.append(formatted)
        
        if not formatted_samples:
            return {}
        
        # Pad sequences to same length
        max_len = max(len(s["input_ids"]) for s in formatted_samples)
        
        padded_input_ids = []
        padded_attention_mask = []
        padded_labels = []
        
        for sample in formatted_samples:
            input_ids = sample["input_ids"].tolist()
            attention_mask = sample["attention_mask"].tolist()
            labels = sample["labels"].tolist()
            
            # Pad
            pad_length = max_len - len(input_ids)
            input_ids.extend([self.tokenizer.pad_token_id] * pad_length)
            attention_mask.extend([0] * pad_length)
            labels.extend([self.tokenizer.pad_token_id] * pad_length)
            
            padded_input_ids.append(input_ids)
            padded_attention_mask.append(attention_mask)
            padded_labels.append(labels)
        
        return {
            "input_ids": padded_input_ids,
            "attention_mask": padded_attention_mask,
            "labels": padded_labels,
        }


def stream_dataset(dataset_path: str, batch_size: int = 32) -> Iterator[list[dict[str, Any]]]:
    """
    Convenience function to stream dataset in batches.
    
    Args:
        dataset_path: Path to the dataset file
        batch_size: Number of samples per batch
    
    Yields:
        Batches of dataset samples
    """
    with StreamingDatasetLoader(dataset_path, batch_size) as loader:
        for batch in loader.iter_batches():
            yield batch


def estimate_dataset_memory(dataset_path: str, sample_size: int = 10) -> dict[str, Any]:
    """
    Estimate memory requirements for a dataset.
    
    Args:
        dataset_path: Path to the dataset file
        sample_size: Number of samples to analyze for estimation
    
    Returns:
        Dictionary with memory estimation results
    """
    with StreamingDatasetLoader(dataset_path, batch_size=sample_size) as loader:
        sample_batch = next(loader.iter_batches(), None)
        
        if not sample_batch:
            return {"total_samples": 0, "estimated_memory_mb": 0}
        
        # Estimate memory per sample
        import sys
        sample_memory = sys.getsizeof(sample_batch) / len(sample_batch)
        
        total_samples = loader.get_total_samples()
        estimated_memory_mb = (sample_memory * total_samples) / (1024 * 1024)
        
        return {
            "total_samples": total_samples,
            "estimated_memory_mb": estimated_memory_mb,
            "sample_size_bytes": sample_memory,
        }