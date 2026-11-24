"""Machine-routable failures for the unified Atlas browser-use runtime.

Mirrors the DSH ``BrowserSessionError`` contract
(``packages/experimental/browser-use-runtime/src/error.ts``): every ownership,
liveness, driver and navigation failure carries a stable ``code`` so the REST
surface, the tool lane and the tests route on the code instead of the message.
"""

from __future__ import annotations

from typing import Any, Final

#: Ownership/lifecycle codes shared with DSH.
OWNERSHIP_ERROR_CODES: Final[tuple[str, ...]] = (
    "BROWSER_FOREIGN_SESSION",  # the handle/tool belongs to another owner
    "BROWSER_LOCKED",  # an exclusive browser is reserved elsewhere
    "BROWSER_OWNER_NOT_LIVE",  # owner ended, or the runtime is disposing
    "BROWSER_CLOSED",  # closed while the operation was admitted
    "BROWSER_CLEANUP_FAILED",  # one or more resources failed to close
)

#: Atlas additions: driver selection, navigation policy and action support.
EXTRA_ERROR_CODES: Final[tuple[str, ...]] = (
    "BROWSER_DRIVER_UNAVAILABLE",  # playwright/CDP/extension driver cannot open
    "BROWSER_URL_REJECTED",  # file:/javascript:/data:/... fail-closed
    "BROWSER_IDLE_TIMEOUT",  # reclaimed because the owner stayed idle
    "BROWSER_UNSUPPORTED_ACTION",  # driver cannot perform the requested action
    "BROWSER_ACTION_FAILED",  # the driver/page rejected the action
)

BROWSER_ERROR_CODES: Final[tuple[str, ...]] = OWNERSHIP_ERROR_CODES + EXTRA_ERROR_CODES


class BrowserSessionError(RuntimeError):
    """One browser lifecycle/driver/policy failure with a stable ``code``.

    ``details`` carries the non-secret context a caller may surface: the
    offending URL, the owner ids, the driver name and a retry hint. Secret
    values never belong here.
    """

    def __init__(
        self,
        message: str,
        code: str,
        *,
        cause: BaseException | None = None,
        **details: Any,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details: dict[str, Any] = {
            key: value for key, value in details.items() if key not in {"code", "error"}
        }
        if cause is not None:
            self.__cause__ = cause

    def to_dict(self) -> dict[str, Any]:
        """JSON shape for the REST surface; never includes a secret."""
        return {"error": str(self), "code": self.code, **self.details}

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"{type(self).__name__}({str(self)!r}, code={self.code!r})"


__all__ = [
    "BROWSER_ERROR_CODES",
    "EXTRA_ERROR_CODES",
    "OWNERSHIP_ERROR_CODES",
    "BrowserSessionError",
]
