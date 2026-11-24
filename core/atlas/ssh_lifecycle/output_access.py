"""Bind SSH process control and output to host-supplied identities."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ProcessOutputAccess:
    authority_id: str
    owner_run_id: str | None
    conversation_id: str | None = None

    def handoff(self, *, authority_id: str, run_id: str | None, conversation_id: str | None) -> None:
        """Detach from the current run while keeping access inside its conversation."""
        if self.authority_id != authority_id:
            raise PermissionError("SSH process belongs to a different authority")
        if self.owner_run_id is None or self.owner_run_id != run_id:
            raise PermissionError("Only the owning run can hand off this SSH process")
        if not conversation_id or self.conversation_id != conversation_id:
            raise PermissionError("SSH handoff requires the owning conversation")
        self.owner_run_id = None

    def allows(
        self, *, authority_id: str, run_id: str | None, conversation_id: str | None = None,
    ) -> bool:
        if self.authority_id != authority_id:
            return False
        if self.owner_run_id is not None:
            return run_id == self.owner_run_id
        return self.conversation_id is not None and conversation_id == self.conversation_id
