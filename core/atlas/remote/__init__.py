"""Remote delivery primitives shared by the remote-access HTTP/WS surface.

The modules in this package are framework-free so they can be unit tested and
reused by the API routers:

* :mod:`atlas.remote.connections` — live connection registry (address, role,
  connect time, device id) backing the owner's "online connections" panel;
* :mod:`atlas.remote.workspace` — remote workspace scope (workspace identity +
  ``remoteSessionId`` + ``generation``) used in routing keys and API payloads;
* :mod:`atlas.remote.ide` — SSH workspace file targets for VS Code Remote;
* :mod:`atlas.remote.delivery` — desktop-continuous / mobile-replayable
  delivery profiles and their per-client capability allowlists;
* :mod:`atlas.remote.attachments` — shared host attachment leases and the
  per-consumer selected attachment;
* :mod:`atlas.remote.prompt_attachments` — chunked prompt-attachment binary
  transfer with SHA-256 verification, resumable chunks and progress states;
* :mod:`atlas.remote.pairing` — one-time relay pairing tokens around the
  existing :class:`atlas.devices.pairing.PairingStore`;
* :mod:`atlas.remote.pairing_wizard` — desktop-driven LAN pairing tickets
  (device label, QR expiry, single-use claim);
* :mod:`atlas.remote.task_view` — mobile task-view projection with
  epoch/sequence deltas and unread/mark-read state;
* :mod:`atlas.remote.local_host` — window-scoped local host registration,
  heartbeat/generation and continuous desktop event subscriptions;
* :mod:`atlas.remote.relay_v2` — relay V2 control frames (auth_init,
  pair_status, heartbeat, kicked) and rpc-frame envelope/ack checks;
* :mod:`atlas.remote.shared_files` — guarded file selection on an attachment
  lease for the chunked binary transfer loop;
* :mod:`atlas.remote.source_server` — owner-registered source roots with
  probe, guarded directory listing and asset catalogue.
"""

from __future__ import annotations

__all__ = [
    "attachments",
    "connections",
    "delivery",
    "ide",
    "local_host",
    "pairing",
    "pairing_wizard",
    "prompt_attachments",
    "relay_v2",
    "shared_files",
    "source_server",
    "task_view",
    "workspace",
]
