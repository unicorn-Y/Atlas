"""Background process registry with a cross-process identity ledger.

Public surface::

    from atlas.execution.process_registry import ProcessRegistry, ProcessState
    from atlas.execution.process_registry import IdentityLedger, IdentityMatch
    from atlas.execution.process_registry import kill_tree, restore_from_checkpoint

Everything else (output logs, prompt detection, checkpoint layout, termination
backends) is internal and may be reorganized without notice.
"""

from atlas.execution.process_registry.awaiting import AwaitingInputDetector
from atlas.execution.process_registry.checkpoint import (
    CHECKPOINT_VERSION,
    checkpoint,
    checkpoint_payload,
    handoff,
    restore_from_checkpoint,
)
from atlas.execution.process_registry.identity_ledger import (
    IDENTITY_LEDGER_ENV,
    SPAWN_TAG_ENV,
    IdentityLedger,
    IdentityMatch,
    default_ledger_path,
)
from atlas.execution.process_registry.lifecycle import (
    TERMINAL_STATES,
    LifecycleError,
    ProcessRecord,
    ProcessState,
    StateTransition,
)
from atlas.execution.process_registry.output_log import (
    DEFAULT_MAX_LOG_BYTES,
    OutputChunk,
    OutputLog,
)
from atlas.execution.process_registry.registry import ProcessRegistry
from atlas.execution.process_registry.termination import (
    JobObject,
    OwnedGroupSupervisor,
    identity_alive,
    kill_tree,
    live_create_time,
)

__all__ = [
    "AwaitingInputDetector",
    "CHECKPOINT_VERSION",
    "DEFAULT_MAX_LOG_BYTES",
    "IDENTITY_LEDGER_ENV",
    "IdentityLedger",
    "IdentityMatch",
    "JobObject",
    "LifecycleError",
    "OutputChunk",
    "OutputLog",
    "OwnedGroupSupervisor",
    "ProcessRecord",
    "ProcessRegistry",
    "ProcessState",
    "SPAWN_TAG_ENV",
    "StateTransition",
    "TERMINAL_STATES",
    "checkpoint",
    "checkpoint_payload",
    "default_ledger_path",
    "handoff",
    "identity_alive",
    "kill_tree",
    "live_create_time",
    "restore_from_checkpoint",
]
