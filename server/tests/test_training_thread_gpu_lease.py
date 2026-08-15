"""GPU lease safety-net regression tests for training_thread (in_process mode).

Pipeline cleanup releases the training GPU lease on success/unrecoverable
failure but deliberately keeps it across RecoverableError retries. Retrying
exhaustion and stop-during-cooldown previously exited without releasing, so
the lease survived until TTL (default 3600s) and inference model loads were
refused for up to an hour. ``training_thread`` now wraps the retry loop in
try/finally and always releases the lease (idempotent per owner).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from core.gpu_coordination import (
    TRAINING_HOLDER,
    claim_training_gpu,
    get_gpu_coordinator,
    gpu_owner_identity,
    reset_gpu_coordinator,
)
from core.training_state import TrainingRecord, TrainingState
from training_engine import training_thread as training_thread_module
from training_engine.errors import RecoverableError, UnrecoverableError
from training_engine.training_thread import training_thread


def _make_config() -> SimpleNamespace:
    """Minimal config object; the loop only reads these retry-branch fields."""
    return SimpleNamespace(
        batch_size=1,
        gradient_accumulation=1,
        max_seq_length=128,
        resume_from_checkpoint=None,
        resume_from_adapter=None,
    )


def _make_record(tmp_path: Path) -> TrainingRecord:
    return TrainingRecord(
        id="gpu-lease-job-1",
        model_name="test-model",
        dataset_name="test-dataset",
        method="qlora",
        status="running",
        start_time="2026-08-15T00:00:00",
        config={"model_id": "test-model", "dataset_id": "test-dataset"},
        output_path=str(tmp_path / "outputs" / "gpu-lease-job-1"),
    )


def _install_failing_pipeline(monkeypatch, error: Exception) -> None:
    """Fake pipeline that fails and never releases the GPU lease itself."""

    class _FailingPipeline:
        def __init__(self, *, ctx, event_bus, **kwargs):
            self.ctx = ctx

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False  # propagate the exception, keep the lease held

        def run(self):
            raise error

    monkeypatch.setattr(training_thread_module, "TrainingPipeline", _FailingPipeline)


def _claim_training_lease(tmp_path: Path) -> None:
    """Simulate the lease the real pipeline claims before failing."""
    reset_gpu_coordinator(tmp_path / "gpu_lease.json")
    claim_training_gpu(owner=gpu_owner_identity(TRAINING_HOLDER))
    assert get_gpu_coordinator().get_state().holder == TRAINING_HOLDER


def test_unrecoverable_error_releases_gpu_lease(tmp_path, monkeypatch):
    _claim_training_lease(tmp_path)
    _install_failing_pipeline(monkeypatch, UnrecoverableError("dataset file corrupted"))

    state = TrainingState(tmp_path / "history.json")
    record = _make_record(tmp_path)

    training_thread(_make_config(), "/models/base", "/datasets/d1", state, record)

    assert get_gpu_coordinator().get_state().holder is None


def test_recoverable_error_retry_exhaustion_releases_gpu_lease(tmp_path, monkeypatch):
    # Skip the 30/60 second retry cooldown sleeps.
    monkeypatch.setattr("time.sleep", lambda *_args, **_kwargs: None)
    _claim_training_lease(tmp_path)
    _install_failing_pipeline(monkeypatch, RecoverableError("CUDA out of memory"))

    state = TrainingState(tmp_path / "history.json")
    record = _make_record(tmp_path)

    training_thread(_make_config(), "/models/base", "/datasets/d1", state, record)

    assert get_gpu_coordinator().get_state().holder is None
