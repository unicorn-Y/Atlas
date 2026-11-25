"""Vertex AI keyless authentication for Atlas model routes.

Two credential sources, both without an API key:

* **Service-account JSON** -- ``VERTEX_CREDENTIALS_PATH`` /
  ``GOOGLE_APPLICATION_CREDENTIALS`` (or an explicit ``credentials_path``).
* **Application Default Credentials (ADC)** -- the standard Google chain
  (``GOOGLE_APPLICATION_CREDENTIALS``, gcloud user credentials, workload
  identity, metadata server).

``VERTEX_PROJECT_ID`` / ``VERTEX_REGION`` override the project and location
embedded in the credentials; ``global`` is the default location.

The class distinguishes the **Gemini native** surface
(``…/v1beta1/projects/{p}/locations/{r}/publishers/google``) from the
**OpenAI-compatible** surface (``…/endpoints/openapi``) so a route can pick the
protocol it actually speaks.

Security rules enforced here:

* a credential-file path offered as an API key is refused
  (:func:`looks_like_credential_path` / :func:`validate_vertex_config`) instead
  of being shipped to Google as a bearer secret;
* error messages never echo key material or file contents.

``google.auth`` is optional and imported lazily: importing this module opens no
socket and requires no SDK.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlsplit

from atlas.models.cloud_transports.common import OptionalDependencyError, require_optional

DEFAULT_VERTEX_REGION = "global"
GOOGLE_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
#: ``auth_type`` value Atlas profiles persist for Vertex routes.
VERTEX_AUTH_TYPE = "vertex"
VERTEX_SURFACE_NATIVE = "gemini_native"
VERTEX_SURFACE_OPENAI = "openai_compat"
VERTEX_SURFACES = (VERTEX_SURFACE_NATIVE, VERTEX_SURFACE_OPENAI)
VERTEX_ENV_CREDENTIAL_VARS = ("VERTEX_CREDENTIALS_PATH", "GOOGLE_APPLICATION_CREDENTIALS")
_NATIVE_API_MODES = frozenset({"gemini_native", "generate_content", "generatecontent"})
_CREDENTIAL_SUFFIXES = (".json", ".pem", ".p12", ".pfx", ".key")
_INSTALL_HINT = "pip install google-auth"


class VertexAuthError(ValueError):
    """Vertex credentials or configuration are invalid."""


class VertexAuthUnavailableError(OptionalDependencyError):
    """google-auth (or a usable credential) is unavailable."""


def looks_like_credential_path(value: Any) -> bool:
    """True when ``value`` names a credential file rather than an API key.

    A path offered as an API key is a configuration mistake that would leak a
    local filename to the provider and fail authentication; callers refuse it
    instead. Conservative on purpose: key-shaped strings (``AQ.``, ``ya29.``,
    ``sk-``) are never paths, and a bare token without a credential suffix is
    never treated as one.
    """
    candidate = str(value or "").strip()
    if not candidate or any(char.isspace() for char in candidate):
        return False
    lowered = candidate.lower()
    if lowered.startswith(("aq.", "ya29.", "sk-", "data:", "bearer ")):
        return False
    if lowered.endswith(_CREDENTIAL_SUFFIXES):
        return True
    try:
        return os.path.isfile(os.path.expanduser(candidate))
    except (OSError, ValueError):
        return False


def _read_service_account_project(credentials_path: str) -> str | None:
    """``project_id`` embedded in a service-account JSON, or None.

    Only the project id is read; key material is never copied or logged.
    """
    try:
        with open(credentials_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    project = payload.get("project_id") if isinstance(payload, dict) else None
    return project.strip() if isinstance(project, str) and project.strip() else None


def validate_vertex_config(
    *,
    api_key: str | None = None,
    credentials_path: str | None = None,
    project_id: str | None = None,
    region: str | None = None,
) -> None:
    """Reject configurations that cannot authenticate safely.

    Raises :class:`VertexAuthError` when an API key is actually a credential
    path, when an explicit credentials file is unreadable, or when a supplied
    project/region field is blank. Never prints secret material.
    """
    if api_key is not None and looks_like_credential_path(api_key):
        raise VertexAuthError(
            "Vertex received a credential-file path where an API key belongs. Pass the file as "
            "credentials_path (service-account JSON) and leave the API key empty; the path is not "
            "sent to Google as a bearer credential."
        )
    if credentials_path is not None:
        path = os.path.expanduser(str(credentials_path).strip())
        if not path or not os.path.isfile(path):
            raise VertexAuthError(
                f"Vertex credentials file is not readable: {Path(str(credentials_path)).name or '(empty)'}. "
                "Point VERTEX_CREDENTIALS_PATH at an existing service-account JSON file."
            )
        if path.lower().endswith(".json"):
            try:
                json.loads(Path(path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise VertexAuthError(
                    f"Vertex credentials file is not valid JSON: {Path(path).name}"
                ) from exc
    for label, value in (("project_id", project_id), ("region", region)):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise VertexAuthError(f"Vertex {label} must be a non-empty string when provided.")


def surface_for_api_mode(api_mode: str | None) -> str:
    """Map an Atlas API mode onto the Vertex surface it speaks."""
    mode = str(api_mode or "").strip().lower()
    return VERTEX_SURFACE_NATIVE if mode in _NATIVE_API_MODES else VERTEX_SURFACE_OPENAI


def vertex_host(region: str | None) -> str:
    region = str(region or DEFAULT_VERTEX_REGION).strip() or DEFAULT_VERTEX_REGION
    return "aiplatform.googleapis.com" if region == "global" else f"{region}-aiplatform.googleapis.com"


@dataclass
class VertexAuth:
    """Vertex credential + endpoint resolution, with injectable token minting.

    ``token_provider`` is the test/agent seam: a zero-argument callable that
    returns a fresh access token. When omitted, a service-account file or ADC
    is used through lazily-imported ``google-auth``.
    """

    project_id: str | None = None
    region: str = DEFAULT_VERTEX_REGION
    credentials_path: str | None = None
    surface: str = VERTEX_SURFACE_NATIVE
    quota_project: str | None = None
    token_provider: Callable[[], str] | None = field(default=None, repr=False, compare=False)

    auth_type: ClassVar[str] = VERTEX_AUTH_TYPE

    def __post_init__(self) -> None:
        if self.surface not in VERTEX_SURFACES:
            raise VertexAuthError(f"unknown Vertex surface: {self.surface!r}")
        if self.region is None or not str(self.region).strip():
            self.region = DEFAULT_VERTEX_REGION
        else:
            self.region = str(self.region).strip()
        if self.project_id is not None:
            self.project_id = str(self.project_id).strip() or None
        validate_vertex_config(
            credentials_path=self.credentials_path, project_id=self.project_id, region=self.region,
        )

    # -- configuration -------------------------------------------------
    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        surface: str = VERTEX_SURFACE_NATIVE,
        token_provider: Callable[[], str] | None = None,
        credentials_path: str | None = None,
    ) -> VertexAuth:
        """Build from ``VERTEX_*`` / ``GOOGLE_APPLICATION_CREDENTIALS`` (env wins over nothing)."""
        values = os.environ if env is None else env
        resolved_path = credentials_path
        if not resolved_path:
            for name in VERTEX_ENV_CREDENTIAL_VARS:
                candidate = str(values.get(name) or "").strip()
                if candidate:
                    resolved_path = candidate
                    break
        return cls(
            project_id=str(values.get("VERTEX_PROJECT_ID") or "").strip() or None,
            region=str(values.get("VERTEX_REGION") or "").strip() or DEFAULT_VERTEX_REGION,
            credentials_path=resolved_path,
            surface=surface,
            quota_project=(
                str(values.get("VERTEX_QUOTA_PROJECT") or "").strip()
                or str(values.get("GOOGLE_CLOUD_QUOTA_PROJECT") or "").strip()
                or None
            ),
            token_provider=token_provider,
        )

    def resolved_project_id(self) -> str | None:
        """Explicit project > file-embedded project > ADC project."""
        if self.project_id:
            return self.project_id
        path = self.resolved_credentials_path()
        if path:
            embedded = _read_service_account_project(path)
            if embedded:
                return embedded
        try:
            _default_credentials, project = _google_default()
        except OptionalDependencyError:
            return None
        return project or None

    def resolved_credentials_path(self) -> str | None:
        """Credential file path: explicit arg first, then the two env variables."""
        if self.credentials_path:
            return self.credentials_path
        for name in VERTEX_ENV_CREDENTIAL_VARS:
            candidate = str(os.environ.get(name) or "").strip()
            if candidate:
                return candidate
        return None

    def resolved_quota_project(self) -> str | None:
        return (
            self.quota_project
            or str(os.environ.get("VERTEX_QUOTA_PROJECT") or "").strip()
            or str(os.environ.get("GOOGLE_CLOUD_QUOTA_PROJECT") or "").strip()
            or None
        )

    def resolved_surface(self) -> str:
        return self.surface

    def base_url(self, surface: str | None = None) -> str:
        """Project/location-scoped base URL for the requested Vertex surface."""
        surface = surface or self.surface
        if surface not in VERTEX_SURFACES:
            raise VertexAuthError(f"unknown Vertex surface: {surface!r}")
        project = self.resolved_project_id()
        if not project:
            raise VertexAuthError(
                "Vertex project id is required: set VERTEX_PROJECT_ID, put project_id in the "
                "service-account JSON, or configure application default credentials."
            )
        region = self.region or DEFAULT_VERTEX_REGION
        host = vertex_host(region)
        if surface == VERTEX_SURFACE_NATIVE:
            return f"https://{host}/v1beta1/projects/{project}/locations/{region}/publishers/google"
        return f"https://{host}/v1beta1/projects/{project}/locations/{region}/endpoints/openapi"

    # -- tokens / headers ----------------------------------------------
    def get_token(self) -> str:
        """A fresh access token from the injected provider, service account or ADC."""
        if self.token_provider is not None:
            token = self.token_provider()
            if not isinstance(token, str) or not token.strip():
                raise VertexAuthError("Vertex token provider returned an empty access token.")
            return token.strip()
        path = self.resolved_credentials_path()
        if path:
            return mint_service_account_token(path)
        return adc_access_token()

    def headers(self, token: str | None = None) -> dict[str, str]:
        """``Authorization: Bearer`` plus an optional ``x-goog-user-project``."""
        value = token if token is not None else self.get_token()
        if not isinstance(value, str) or not value.strip():
            raise VertexAuthError("Vertex access token is empty.")
        value = value.strip()
        if "\r" in value or "\n" in value:
            raise VertexAuthError("Vertex access token contains a newline; refusing to build headers.")
        headers = {"Authorization": f"Bearer {value}"}
        quota = self.resolved_quota_project()
        if quota:
            headers["x-goog-user-project"] = quota
        return headers


def _google_default() -> tuple[Any, str | None]:
    """``google.auth.default`` with the Cloud Platform scope (SDK imported lazily)."""
    auth = require_optional("google.auth", feature="Vertex ADC", install_hint=_INSTALL_HINT)
    try:
        return auth.default(scopes=[GOOGLE_CLOUD_PLATFORM_SCOPE])
    except Exception as exc:  # noqa: BLE001 - surface the SDK's own explanation
        raise VertexAuthUnavailableError(
            "Vertex application default credentials could not be resolved; set "
            f"VERTEX_CREDENTIALS_PATH to a service-account JSON. ({type(exc).__name__})"
        ) from exc


def _refresh_credentials(credentials: Any) -> str:
    try:
        from google.auth.transport.requests import Request
    except ImportError as exc:
        raise VertexAuthUnavailableError(
            f"google.auth.transport.requests is unavailable; Vertex token minting requires google-auth. "
            f"Install with: {_INSTALL_HINT}"
        ) from exc
    credentials.refresh(Request())
    token = getattr(credentials, "token", None)
    if not isinstance(token, str) or not token:
        raise VertexAuthError("Vertex credentials refresh returned no access token.")
    return token


def mint_service_account_token(
    credentials_path: str,
    *,
    scopes: list[str] | None = None,
) -> str:
    """Mint an access token from a service-account JSON via google-auth (lazy)."""
    validate_vertex_config(credentials_path=credentials_path)
    try:
        from google.oauth2 import service_account
    except ImportError as exc:
        raise VertexAuthUnavailableError(
            "google-auth is not installed; minting a Vertex service-account token requires it. "
            f"Install with: {_INSTALL_HINT}"
        ) from exc
    credentials = service_account.Credentials.from_service_account_file(
        os.path.expanduser(credentials_path), scopes=scopes or [GOOGLE_CLOUD_PLATFORM_SCOPE],
    )
    return _refresh_credentials(credentials)


def adc_access_token(*, scopes: list[str] | None = None) -> str:
    """Mint an ADC access token (lazy google-auth)."""
    auth = require_optional("google.auth", feature="Vertex ADC", install_hint=_INSTALL_HINT)
    try:
        credentials, _project = auth.default(scopes=scopes or [GOOGLE_CLOUD_PLATFORM_SCOPE])
    except Exception as exc:  # noqa: BLE001 - ADC chain failures are environment problems
        raise VertexAuthUnavailableError(
            "Vertex application default credentials are unavailable; set VERTEX_CREDENTIALS_PATH "
            f"or run `gcloud auth application-default login`. ({type(exc).__name__})"
        ) from exc
    return _refresh_credentials(credentials)


def vertex_route_host(base_url: str) -> str | None:
    """Host of a Vertex endpoint URL, or None when it is not an aiplatform host."""
    try:
        host = urlsplit(str(base_url or "")).hostname or ""
    except ValueError:
        return None
    return host if host.endswith("aiplatform.googleapis.com") else None
