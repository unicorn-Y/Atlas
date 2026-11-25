"""Typed failures shared by the subagent provider seam.

Every error carries a stable ``code`` so a host, a tool result or a REST handler
can branch on it without matching message text. The family is deliberately
small: registration, lookup, permission, worktree and lifecycle failures are the
only things a caller can act on differently.
"""

from __future__ import annotations

from typing import Any


class SubagentError(Exception):
    """Base subagent failure with a stable machine code."""

    code = "subagent_error"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        text = message or code or type(self).code
        super().__init__(text)
        self.message = text
        self.code = code or type(self).code


class ProviderRegistrationError(SubagentError):
    """A provider spec is malformed or its factory does not honour the seam."""

    code = "provider_registration_invalid"


class ProviderConflictError(SubagentError):
    """A provider id is already registered with different behaviour."""

    code = "provider_already_registered"


class ProviderNotFoundError(SubagentError):
    """No provider is registered under the requested stable id."""

    code = "provider_not_found"

    def __init__(self, provider_id: str, available: Any = ()) -> None:
        ids = ", ".join(sorted(str(item) for item in available)) or "none"
        super().__init__(
            f"subagent provider not registered: {provider_id} (available: {ids})",
            code="provider_not_found",
        )
        self.provider_id = provider_id


class ProviderUnavailableError(SubagentError):
    """A registered provider has no usable execution seam in this process."""

    code = "provider_unavailable"


class PermissionEscalationError(SubagentError):
    """A child asked for authority its parent does not hold.

    Child permissions may only narrow: a wider mode, a tool outside the
    parent's allow-list, or an aliased worktree is an escalation attempt and is
    refused rather than silently clamped, so the caller learns the request was
    invalid instead of believing it was granted.
    """

    code = "permission_escalation"

    def __init__(
        self,
        message: str,
        *,
        field: str = "",
        requested: Any = None,
        parent: Any = None,
    ) -> None:
        super().__init__(message, code="permission_escalation")
        self.field = field
        self.requested = requested
        self.parent = parent


class WorktreeBindingError(SubagentError):
    """A worktree binding is unsafe: outside its base, or the repo itself."""

    code = "worktree_binding_invalid"


class SubagentLifecycleError(SubagentError):
    """A lifecycle call is invalid for the handle's current state."""

    code = "subagent_lifecycle_error"
