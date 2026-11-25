"""Out-of-process execution for plugin Python.

The parent process talks to :mod:`atlas.plugins.isolation_host.worker` over
newline-delimited JSON-RPC on the child's stdin/stdout; the channel is
authenticated with a per-start token (``ATLAS_PLUGIN_HOST_TOKEN``) and the
worker only exposes capabilities the parent granted explicitly.

:class:`PluginHostManager` owns the process, its lifecycle and its failure
policy; :mod:`atlas.plugins.isolation_host.protocol` is the codec both sides
share. Nothing here is imported by the plugin worker's plugin code.
"""

from atlas.plugins.isolation_host.errors import (
    CapabilityDenied,
    HostCrashed,
    HostError,
    HostNotRunning,
    HostProtocolError,
    HostRestartExhausted,
    HostStartError,
    HostTimeout,
)
from atlas.plugins.isolation_host.manager import PluginHostManager

__all__ = [
    "CapabilityDenied",
    "HostCrashed",
    "HostError",
    "HostNotRunning",
    "HostProtocolError",
    "HostRestartExhausted",
    "HostStartError",
    "HostTimeout",
    "PluginHostManager",
]
