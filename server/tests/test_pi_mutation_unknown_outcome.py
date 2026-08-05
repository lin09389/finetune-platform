from __future__ import annotations

from pathlib import Path

from agent_runtime.mutation_ledger import MutationLedger
from agent_runtime.repository import AgentRuntimeRepository
from agent_session.repository import AgentSessionRepository


def test_crash_after_write_is_manual_review_and_not_automatically_restored(tmp_path: Path) -> None:
    db_path = str(tmp_path / "unknown.db")
    AgentSessionRepository(db_path).create_session(
        {"id": "session-1", "agent_id": "build", "status": "running", "title": "unknown", "metadata": {}}
    )
    repository = AgentRuntimeRepository(db_path)
    ledger = MutationLedger(repository, workspace_root=tmp_path, workspace_id="workspace-1")
    record = ledger.begin_intent(
        session_id="session-1",
        operation_id="operation-1",
        invocation_id="invocation-1",
        path="unknown.txt",
        mutation_kind="write",
    )
    (tmp_path / "unknown.txt").write_text("maybe applied", encoding="utf-8")

    recovered = ledger.recover_pending("session-1")

    assert recovered[0].mutation_id == record.mutation_id
    assert recovered[0].status == "manual_review"
    assert (tmp_path / "unknown.txt").read_text(encoding="utf-8") == "maybe applied"
    assert ledger.restore_session("session-1", approved=True) == ()
