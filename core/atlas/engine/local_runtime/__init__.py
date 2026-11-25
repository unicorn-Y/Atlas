"""Atlas-managed ``llama.cpp`` local runtime.

Public surface only: importing this package starts no process, reads no
configuration, and touches no filesystem path. Wiring lives in
:mod:`atlas.engine.local_runtime_adapter`.

Layout:
  ``binaries``    path/format/allowlist validation for the llama.cpp executable
  ``data_root``   the isolated ``DATA_ROOT/local-runtime`` tree + child env
  ``identity``    stable GGUF model identity (magic, size, head/tail digest)
  ``processes``   one managed process: spawn, masked logs, terminate → kill
  ``readiness``   bounded loopback readiness probes and completion touches
"""

from .binaries import (
    ALLOWED_BINARY_NAMES,
    BinarySpec,
    BinaryValidationError,
    detect_format,
    validate_llama_binary,
)
from .data_root import DataRootError, LocalRuntimePaths
from .identity import GGUFIdentity, GGUFIdentityError, model_identity
from .processes import (
    ManagedProcess,
    ProcessRunner,
    ProcessStartError,
    mask_argv,
    port_is_open,
)
from .readiness import (
    ProcessExitedError,
    ReadinessError,
    ReadinessTimeout,
    is_healthy,
    load_model,
    probe,
    server_root,
    touch,
    unload_model,
    wait_ready,
)

__all__ = [
    "ALLOWED_BINARY_NAMES",
    "BinarySpec",
    "BinaryValidationError",
    "DataRootError",
    "GGUFIdentity",
    "GGUFIdentityError",
    "LocalRuntimePaths",
    "ManagedProcess",
    "ProcessExitedError",
    "ProcessRunner",
    "ProcessStartError",
    "ReadinessError",
    "ReadinessTimeout",
    "detect_format",
    "is_healthy",
    "load_model",
    "mask_argv",
    "model_identity",
    "port_is_open",
    "probe",
    "server_root",
    "touch",
    "unload_model",
    "validate_llama_binary",
    "wait_ready",
]
