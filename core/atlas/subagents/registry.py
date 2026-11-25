"""Stable provider ids, validated specs, and deterministic lookup.

The registry is the seam the rest of Atlas talks to. It answers three
questions without leaking provider internals:

* **which providers exist** — :meth:`SubagentRegistry.provider_ids` returns the
  six canonical ids first, in a documented order, then any host-registered
  extras sorted lexicographically. Iteration order therefore never depends on
  registration order, dictionary insertion order, or ``PYTHONHASHSEED``.
* **what one provider can do** — :class:`ProviderSpec` carries a frozen
  :class:`~atlas.subagents.protocol.ProviderCapabilities` snapshot, so a caller can refuse
  a start (structured output, depth cap, cancellation) *before* spawning.
* **is it real** — :meth:`SubagentRegistry.build` calls the factory once and
  verifies that what came back actually honours the lifecycle protocol and the
  registered id. A mislabelled provider fails at registration/build time, not
  halfway through a child's work.

Live handles are tracked by ``provider_id:subtask_id`` so a shutdown can
``dispose_all()`` in a deterministic order and prove nothing was left behind.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from atlas.subagents.errors import (
    ProviderConflictError,
    ProviderNotFoundError,
    ProviderRegistrationError,
    SubagentLifecycleError,
)
from atlas.subagents.protocol import (
    ProviderCapabilities,
    SubagentCreateRequest,
    SubagentHandle,
    SubagentProvider,
)

__all__ = [
    "PROVIDER_IDS",
    "ProviderSpec",
    "SubagentRegistry",
    "build_default_registry",
    "get_default_registry",
    "reset_default_registry",
]

#: The six transport ids Atlas ships. Frozen contract: names are part of the
#: settings/REST surface, so they never change case or spelling.
PROVIDER_IDS: tuple[str, ...] = (
    "in-process-fork",
    "in-process-spawn",
    "claude-code",
    "codex",
    "acp",
    "sdk",
)
_CANONICAL_INDEX = {provider_id: index for index, provider_id in enumerate(PROVIDER_IDS)}
_HANDLE_METHODS = ("poll", "message", "wait", "cancel", "dispose")


def _order(provider_id: str) -> tuple[int, int, str]:
    """Canonical ids first in documented order, then extras alphabetically."""
    if provider_id in _CANONICAL_INDEX:
        return (0, _CANONICAL_INDEX[provider_id], provider_id)
    return (1, 0, provider_id)


@dataclass(frozen=True)
class ProviderSpec:
    """One registration: identity, capability snapshot, and a factory."""

    provider_id: str
    factory: Callable[[], SubagentProvider]
    capabilities: ProviderCapabilities
    description: str = ""

    def __post_init__(self) -> None:
        name = self.provider_id
        if not isinstance(name, str) or not name.strip():
            raise ProviderRegistrationError("provider_id is required", code="provider_id_invalid")
        if name != name.strip() or not all(
            char.isalnum() or char in "-_" for char in name
        ) or not name[0].isalpha():
            raise ProviderRegistrationError(
                f"provider_id must start with a letter and use letters, digits, '-' or '_': "
                f"{name!r}", code="provider_id_invalid",
            )
        if not callable(self.factory):
            raise ProviderRegistrationError(
                f"provider factory must be callable: {name}", code="factory_not_callable",
            )
        if not isinstance(self.capabilities, ProviderCapabilities):
            raise ProviderRegistrationError(
                f"provider capabilities must be ProviderCapabilities: {name}",
                code="capabilities_invalid",
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "description": self.description,
            "capabilities": self.capabilities.as_dict(),
        }


class SubagentRegistry:
    """Provider registry with deterministic ordering and live-handle tracking."""

    def __init__(self, specs: Iterable[ProviderSpec] = ()) -> None:
        self._specs: dict[str, ProviderSpec] = {}
        self._providers: dict[str, SubagentProvider] = {}
        self._active: dict[str, SubagentHandle] = {}
        for spec in specs:
            self.register(spec)

    # -- registration --

    def register(self, spec: ProviderSpec, *, replace: bool = False) -> ProviderSpec:
        """Add one provider; a duplicate id is a conflict unless ``replace``."""
        if not isinstance(spec, ProviderSpec):
            raise ProviderRegistrationError("registry accepts ProviderSpec instances")
        existing = self._specs.get(spec.provider_id)
        if existing is not None and not replace:
            raise ProviderConflictError(
                f"subagent provider already registered: {spec.provider_id}",
                code="provider_already_registered",
            )
        self._specs[spec.provider_id] = spec
        self._providers.pop(spec.provider_id, None)
        return spec

    def unregister(self, provider_id: str) -> bool:
        """Forget one provider; its already-created handles stay the caller's."""
        self._providers.pop(str(provider_id), None)
        return self._specs.pop(str(provider_id), None) is not None

    def __contains__(self, provider_id: object) -> bool:
        return provider_id in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    # -- lookup --

    def specs(self) -> tuple[ProviderSpec, ...]:
        """Every spec in deterministic order (canonical ids, then extras)."""
        return tuple(sorted(self._specs.values(), key=lambda spec: _order(spec.provider_id)))

    def provider_ids(self) -> tuple[str, ...]:
        return tuple(spec.provider_id for spec in self.specs())

    def capabilities(self, provider_id: str) -> ProviderCapabilities:
        return self.require(provider_id).capabilities

    def get(self, provider_id: str) -> ProviderSpec | None:
        return self._specs.get(str(provider_id))

    def require(self, provider_id: str) -> ProviderSpec:
        spec = self.get(provider_id)
        if spec is None:
            raise ProviderNotFoundError(str(provider_id), available=self._specs)
        return spec

    def describe_all(self) -> list[dict[str, Any]]:
        return [spec.as_dict() for spec in self.specs()]

    def describe(self, provider_id: str) -> dict[str, Any]:
        return self.require(provider_id).as_dict()

    def build(self, provider_id: str) -> SubagentProvider:
        """Instantiate and validate one provider through its factory."""
        spec = self.require(provider_id)
        cached = self._providers.get(spec.provider_id)
        if cached is not None:
            return cached
        try:
            provider = spec.factory()
        except (RuntimeError, ValueError, TypeError, OSError, ImportError) as exc:
            raise ProviderRegistrationError(
                f"provider factory failed for {spec.provider_id}: {type(exc).__name__}: {exc}",
                code="factory_failed",
            ) from exc
        if not isinstance(provider, SubagentProvider):
            raise ProviderRegistrationError(
                f"factory for {spec.provider_id} did not return a SubagentProvider",
                code="factory_shape_invalid",
            )
        provider_id_value = getattr(provider, "provider_id", "")
        if str(provider_id_value) != spec.provider_id:
            raise ProviderRegistrationError(
                f"factory returned provider_id {provider_id_value!r} for registration "
                f"{spec.provider_id!r}", code="provider_id_mismatch",
            )
        self._providers[spec.provider_id] = provider
        return provider

    # -- lifecycle --

    async def create(
        self, provider_id: str, request: SubagentCreateRequest,
    ) -> SubagentHandle:
        """Create one child through the named provider and track its handle."""
        if not isinstance(request, SubagentCreateRequest):
            raise ProviderRegistrationError("registry.create requires a SubagentCreateRequest")
        key = self._key(provider_id, request.subtask_id)
        if key in self._active:
            raise SubagentLifecycleError(
                f"a subagent for subtask {request.subtask_id!r} is already active on "
                f"{provider_id}", code="subtask_already_active",
            )
        provider = self.build(provider_id)
        handle = await provider.create(request)
        self._validate_handle(provider_id, request, handle)
        self._active[key] = handle
        return handle

    async def dispose_all(self) -> int:
        """Dispose every tracked handle in deterministic key order."""
        keys = sorted(self._active)
        handles = [self._active[key] for key in keys]
        self._active.clear()
        failures: list[BaseException] = []
        for handle in handles:
            try:
                await handle.dispose()
            except (RuntimeError, OSError, ValueError, TypeError, SubagentLifecycleError) as exc:
                failures.append(exc)
        if failures:  # pragma: no cover - teardown failures are reported, not hidden
            first = failures[0]
            raise SubagentLifecycleError(
                f"{len(failures)} subagent handle(s) failed to dispose: {first}",
                code="dispose_failed",
            ) from first
        return len(handles)

    def forget_handle(self, handle: SubagentHandle) -> bool:
        """Stop tracking a handle the caller disposes itself."""
        for key, tracked in list(self._active.items()):
            if tracked is handle:
                self._active.pop(key, None)
                return True
        return False

    def active_handles(self) -> tuple[tuple[str, SubagentHandle], ...]:
        return tuple((key, self._active[key]) for key in sorted(self._active))

    @property
    def live_count(self) -> int:
        return len(self._active)

    # -- internals --

    @staticmethod
    def _key(provider_id: str, subtask_id: str) -> str:
        return f"{provider_id}:{subtask_id}"

    @staticmethod
    def _validate_handle(
        provider_id: str, request: SubagentCreateRequest, handle: Any,
    ) -> None:
        if not isinstance(handle, SubagentHandle):
            raise ProviderRegistrationError(
                f"provider {provider_id} returned an object that is not a SubagentHandle",
                code="handle_shape_invalid",
            )
        missing = [name for name in _HANDLE_METHODS if not callable(getattr(handle, name, None))]
        if missing:
            raise ProviderRegistrationError(
                f"provider {provider_id} handle is missing: {', '.join(missing)}",
                code="handle_shape_invalid",
            )
        if str(getattr(handle, "subtask_id", "")) != request.subtask_id:
            raise ProviderRegistrationError(
                f"provider {provider_id} returned a handle for a different subtask",
                code="handle_subtask_mismatch",
            )


_default_registry: SubagentRegistry | None = None


def build_default_registry(
    *,
    runner: Callable[..., Any] | None = None,
    sdk_runner: Callable[..., Any] | None = None,
    argv_builders: Mapping[str, Callable[[SubagentCreateRequest], tuple[str, ...]]] | None = None,
    env: Mapping[str, str] | None = None,
    grace_s: float | None = None,
) -> SubagentRegistry:
    """Build the canonical six-provider registry.

    ``runner`` is the host's in-process child executor (normally
    ``AgentOrchestrator._run_atlas_subtask`` or a ``SubagentManager.run``). When
    it is absent the in-process providers stay registered but refuse a start
    with ``provider_unavailable`` — the id list is part of the public contract,
    so hiding a provider would break settings and REST surfaces that name it.
    """
    from atlas.subagents.providers import (
        AcpProvider,
        ClaudeCodeProvider,
        CodexProvider,
        InProcessForkProvider,
        InProcessSpawnProvider,
        SdkProvider,
    )

    builders = dict(argv_builders or {})
    common: dict[str, Any] = {"env": env}
    if grace_s is not None:
        common["grace_s"] = grace_s
    specs = [
        InProcessForkProvider(runner).spec(),
        InProcessSpawnProvider(runner).spec(),
        ClaudeCodeProvider(argv_builder=builders.get("claude-code"), **common).spec(),
        CodexProvider(argv_builder=builders.get("codex"), **common).spec(),
        AcpProvider(argv_builder=builders.get("acp"), **common).spec(),
        SdkProvider(sdk_runner).spec(),
    ]
    return SubagentRegistry(specs)


def get_default_registry() -> SubagentRegistry:
    """Return the process-wide registry, building it lazily."""
    global _default_registry
    if _default_registry is None:
        _default_registry = build_default_registry()
    return _default_registry


def reset_default_registry(registry: SubagentRegistry | None = None) -> SubagentRegistry | None:
    """Replace (or clear, with ``None``) the process-wide registry."""
    global _default_registry
    previous = _default_registry
    _default_registry = registry
    return previous
