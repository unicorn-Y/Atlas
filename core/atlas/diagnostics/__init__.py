"""Atlas diagnostics helpers (HPACK-30 opt-in live provider probes).

Importing this package performs no network I/O and no configuration writes.
Probes run only through an explicit ``live=True`` call to
:func:`run_provider_probes`; ``live=False`` is the default everywhere.
"""

from atlas.diagnostics.live_probe import (
    DEFAULT_PROBE_TIMEOUT_S,
    DEFAULT_TOTAL_DEADLINE_S,
    ProbeResult,
    ProbeSpec,
    classify_status_code,
    probe_endpoint,
    probe_specs_from_config,
    run_provider_probes,
)

__all__ = [
    "DEFAULT_PROBE_TIMEOUT_S",
    "DEFAULT_TOTAL_DEADLINE_S",
    "ProbeResult",
    "ProbeSpec",
    "classify_status_code",
    "probe_endpoint",
    "probe_specs_from_config",
    "run_provider_probes",
]
