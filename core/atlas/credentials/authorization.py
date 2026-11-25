"""Authorization seam: obtaining a connector credential that configuration alone
cannot supply.

Port of the DSH ``authorization`` package (``packages/credentials/authorization``)
to Atlas' async, non-cordis runtime.  The seam owns the *conversation and the
lifecycle*; it never owns the protocol:

* a connector registers **one flow per connector id**, and the flow is the only
  writer — it commits through the unified credential lifecycle
  (:class:`atlas.credentials.connector_credentials.ConnectorCredentialStore`),
* notices and prompts are one neutral vocabulary, so a router, a desktop sheet
  and a headless smoke all render the same flow,
* one attempt per connector id at a time; a second caller is refused rather
  than joined (the two would answer each other's prompts),
* a run that resolves without committing a credential is a failure
  (``NOT_COMMITTED``), and a human saying "no" is an outcome (``cancelled``),
  not a breakage,
* every terminal outcome fans out to subscribers with contained failures, so a
  broken watcher can never turn a finished attempt into a failure.

Nothing here stores a secret: the flow commits through the credential lifecycle,
and no notice, prompt or outcome carries credential material.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

import structlog

log = structlog.get_logger()


class AuthorizationError(RuntimeError):
    """One authorization attempt failed or was refused."""

    def __init__(
        self, message: str, code: str = "authorization_error", status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = int(status_code)

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": str(self)}


class AuthorizationDeclinedError(AuthorizationError):
    """The human declined a prompt (dismissed it or chose not to answer).

    Only a human's "no" may raise this: a prompt withdrawn by a racing flow must
    reject with something else, or a later genuine failure would be misread as a
    decline.
    """

    def __init__(self, message: str = "the authorization prompt was declined") -> None:
        super().__init__(message, "declined", 409)


@dataclass(frozen=True)
class AuthorizationMethod:
    """One way a flow can obtain its credential."""

    id: str
    label: str


@dataclass(frozen=True)
class AuthorizationNotice:
    """A running flow's progress report; never carries a secret."""

    message: str
    url: str | None = None
    code: str | None = None


@dataclass(frozen=True)
class AuthorizationPromptOption:
    """One choice a ``select`` prompt offers."""

    id: str
    label: str
    description: str | None = None


@dataclass(frozen=True)
class AuthorizationPrompt:
    """A question the flow cannot answer for itself."""

    kind: str  # "text" | "secret" | "select"
    message: str
    placeholder: str | None = None
    options: tuple[AuthorizationPromptOption, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in {"text", "secret", "select"}:
            raise ValueError("authorization prompt kind must be text, secret, or select")
        if self.kind == "select" and not self.options:
            raise ValueError("a select prompt needs at least one option")


@dataclass(frozen=True)
class AuthorizationOutcome:
    """How one attempt ended, from its own caller's point of view."""

    status: str  # "authorized" | "cancelled"
    #: Provider-verified facts the flow observed (viewer, teams, catalog version).
    #: Never credential material: a flow records only what its verification
    #: returned, and the credential lifecycle refuses metadata carrying a secret.
    data: Mapping[str, Any] | None = None

    @property
    def authorized(self) -> bool:
        return self.status == "authorized"

    def to_dict(self) -> dict[str, Any]:
        view: dict[str, Any] = {"status": self.status}
        if self.data is not None:
            view["data"] = dict(self.data)
        return view


@dataclass(frozen=True)
class AuthorizationEntry:
    """A registered flow as a surface sees it."""

    key: str
    label: str
    methods: tuple[AuthorizationMethod, ...]
    in_flight: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "methods": [{"id": m.id, "label": m.label} for m in self.methods],
            "in_flight": self.in_flight,
        }


class AuthorizationInteraction(Protocol):
    """The surface half of one attempt, supplied with the request."""

    def notify(self, notice: AuthorizationNotice) -> None: ...

    async def prompt(self, prompt: AuthorizationPrompt) -> str: ...


class HeadlessInteraction:
    """A surface that answers one known secret and declines anything else.

    Routers use this to turn an HTTP payload into an attempt: the endpoint
    already knows the value the human typed, so the flow must still go through
    the seam (and through its own verification/commit), without a second copy
    of the prompt/reply protocol.
    """

    def __init__(
        self,
        secret: str | None = None,
        *,
        on_notice: Callable[[AuthorizationNotice], None] | None = None,
        answers: dict[str, str] | None = None,
    ) -> None:
        self._secret = secret
        self._on_notice = on_notice
        self._answers = dict(answers or {})

    def notify(self, notice: AuthorizationNotice) -> None:
        if self._on_notice is not None:
            self._on_notice(notice)

    async def prompt(self, prompt: AuthorizationPrompt) -> str:
        if prompt.kind == "secret" and self._secret is not None:
            return self._secret
        if prompt.message in self._answers:
            return self._answers[prompt.message]
        raise AuthorizationDeclinedError(
            f"the {prompt.kind} prompt cannot be answered without a human",
        )


class AuthorizationSession:
    """What a running flow receives; every member is scoped to one attempt."""

    def __init__(
        self,
        *,
        key: str,
        method: str,
        interaction: AuthorizationInteraction,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        self.key = key
        self.method = method
        self._interaction = interaction
        #: Per-attempt scope (workspace/profile) the flow writes into.
        self.context: Mapping[str, Any] = dict(context or {})
        #: What the flow's verification observed, handed back on success.
        self.result: Mapping[str, Any] | None = None
        self.cancelled = False
        self.committed = False

    def _raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise AuthorizationError(
                f"the authorization attempt for {self.key!r} was cancelled",
                "cancelled", 409,
            )

    async def commit(self, commit: Callable[[], Awaitable[Any] | Any]) -> Any:
        """Run the flow's durable write through the unified credential lifecycle.

        Once the write is admitted, cancellation waits for it: a credential the
        human already supplied must not be left half-written.
        """
        self._raise_if_cancelled()
        result = commit()
        if inspect.isawaitable(result):
            result = await result
        self.committed = True
        return result

    def notify(self, notice: AuthorizationNotice) -> None:
        """Report progress; a surface that cannot render it never stalls the flow."""
        try:
            self._interaction.notify(notice)
        except Exception as exc:  # noqa: BLE001 - fire-and-forget by contract
            log.warning("authorization.notice_failed", key=self.key, error=type(exc).__name__)

    async def prompt(self, prompt: AuthorizationPrompt) -> str:
        """Ask the human; a decline raises :class:`AuthorizationDeclinedError`."""
        self._raise_if_cancelled()
        return await self._interaction.prompt(prompt)


@dataclass
class AuthorizationFlow:
    """A connector's knowledge of how to obtain one credential."""

    key: str
    label: str
    run: Callable[[AuthorizationSession], Awaitable[None] | None]
    methods: tuple[AuthorizationMethod, ...] = (AuthorizationMethod("api-key", "API key"),)
    #: Called after the run; must report whether the committed binding is still
    #: present for the attempt's scope.  A flow that committed nothing (or
    #: deleted it) is refused.
    verify: Callable[[AuthorizationSession], bool] | None = None

    def __post_init__(self) -> None:
        if not self.key:
            raise ValueError("an authorization flow needs a connector id")
        if not self.methods:
            raise ValueError("an authorization flow needs at least one method")


class AuthorizationService:
    """Registry of credential-obtaining flows, one attempt at a time per key."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        import time as _time

        self._clock = clock or _time.time
        self._flows: dict[str, AuthorizationFlow] = {}
        self._running: dict[str, AuthorizationSession] = {}
        self._listeners: list[Callable[[str, str], None]] = []

    # --- registry ---------------------------------------------------------

    def register_flow(self, flow: AuthorizationFlow) -> Callable[[], None]:
        """Offer a way to obtain one connector's credential.

        One flow per key: two flows writing the same binding in different
        formats would leave whichever ran last with a payload the other cannot
        interpret.
        """
        key = str(flow.key)
        if key in self._flows:
            raise AuthorizationError(
                f"an authorization flow for {key!r} is already registered",
                "duplicate_flow", 409,
            )
        self._flows[key] = flow

        def withdraw() -> None:
            if self._flows.get(key) is flow:
                self._flows.pop(key, None)
            # A flow leaving mid-attempt takes its attempt with it.
            self.cancel(key)

        return withdraw

    def unregister_flow(self, key: str) -> None:
        self._flows.pop(str(key), None)
        self.cancel(key)

    def list(self) -> list[AuthorizationEntry]:
        """Every registered flow, in registration order."""
        return [self._entry(flow) for flow in self._flows.values()]

    def describe(self, key: str) -> AuthorizationEntry | None:
        flow = self._flows.get(str(key))
        return None if flow is None else self._entry(flow)

    def subscribe(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        """Observe every settled attempt (``authorized``/``cancelled``/``failed``)."""
        self._listeners.append(listener)

        def withdraw() -> None:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

        return withdraw

    def cancel(self, key: str) -> None:
        """Withdraw the attempt running for one connector, if any."""
        session = self._running.get(str(key))
        if session is not None:
            session.cancelled = True

    # --- lifecycle --------------------------------------------------------

    async def begin(
        self,
        key: str,
        *,
        interaction: AuthorizationInteraction,
        method: str | None = None,
        context: Mapping[str, Any] | None = None,
    ) -> AuthorizationOutcome:
        """Run one attempt and report how it ended.

        ``authorized`` once the flow committed a record during this attempt (and
        the flow's verifier confirms it is still present); ``cancelled`` when the
        human declined or the attempt was withdrawn.  Anything else is the flow
        failing and reaches the caller as a thrown :class:`AuthorizationError`
        or the flow's own exception.
        """
        connector = str(key)
        flow = self._flows.get(connector)
        if flow is None:
            raise AuthorizationError(
                f"no authorization flow is registered for {connector!r}",
                "no_flow", 404,
            )
        chosen = method or flow.methods[0].id
        if not any(candidate.id == chosen for candidate in flow.methods):
            raise AuthorizationError(
                f"authorization flow for {connector!r} offers no method {chosen!r}",
                "unknown_method", 422,
            )
        if connector in self._running:
            raise AuthorizationError(
                f"an authorization attempt for {connector!r} is already running",
                "already_in_flight", 409,
            )
        session = AuthorizationSession(
            key=connector, method=chosen, interaction=interaction, context=context,
        )
        self._running[connector] = session
        settlement = "failed"
        try:
            result = flow.run(session)
            if inspect.isawaitable(result):
                await result
            if session.cancelled:
                settlement = "cancelled"
                return AuthorizationOutcome("cancelled")
            if not session.committed:
                raise AuthorizationError(
                    f"authorization flow for {connector!r} resolved without committing"
                    " a credential in this attempt",
                    "not_committed", 502,
                )
            if flow.verify is not None and not flow.verify(session):
                raise AuthorizationError(
                    f"authorization flow for {connector!r} committed nothing this build"
                    " can see",
                    "not_committed", 502,
                )
            settlement = "authorized"
            return AuthorizationOutcome("authorized", session.result)
        except AuthorizationDeclinedError:
            settlement = "cancelled"
            return AuthorizationOutcome("cancelled")
        except AuthorizationError:
            if session.cancelled:
                settlement = "cancelled"
                return AuthorizationOutcome("cancelled")
            raise
        finally:
            self._running.pop(connector, None)
            # After the slot is released, so a listener that reacts by starting
            # the next attempt is not refused by the one that just finished.
            self._settle(connector, settlement)

    # --- internals -------------------------------------------------------

    def _entry(self, flow: AuthorizationFlow) -> AuthorizationEntry:
        return AuthorizationEntry(
            key=flow.key,
            label=flow.label,
            methods=flow.methods,
            in_flight=flow.key in self._running,
        )

    def _settle(self, key: str, settlement: str) -> None:
        """Fan a settlement out with contained listener failures."""
        for listener in list(self._listeners):
            try:
                listener(key, settlement)
            except Exception as exc:  # noqa: BLE001 - a watcher never breaks an attempt
                log.warning(
                    "authorization.settled_listener_failed",
                    key=key, error=type(exc).__name__,
                )


_default_service: AuthorizationService | None = None


def authorization_service() -> AuthorizationService:
    """The process-wide flow registry used by the connector routers."""
    global _default_service
    if _default_service is None:
        _default_service = AuthorizationService()
    return _default_service


def set_authorization_service(service: AuthorizationService) -> None:
    """Install an explicit registry (tests, smoke, or a composed app)."""
    global _default_service
    _default_service = service


__all__ = [
    "AuthorizationDeclinedError",
    "AuthorizationEntry",
    "AuthorizationError",
    "AuthorizationFlow",
    "AuthorizationInteraction",
    "AuthorizationMethod",
    "AuthorizationNotice",
    "AuthorizationOutcome",
    "AuthorizationPrompt",
    "AuthorizationPromptOption",
    "AuthorizationService",
    "AuthorizationSession",
    "HeadlessInteraction",
    "authorization_service",
    "set_authorization_service",
]
