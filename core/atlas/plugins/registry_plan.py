"""Registry plans and failure attribution for plugin installs.

The rules are a Python port of DSH's ``@deepseek-ai/dsh-plugin-manager/registry``
(``registry.ts``), expressed with plain data so the module runs without Node,
network access, or credentials:

* :func:`registry_plan` answers *which registries one package operation asks,
  in order*. The configured set is the configured primary followed by its
  fallbacks. A requested registry that is one of them is asked first; any other
  requested registry is asked alone, so a private or explicitly chosen custom
  registry never silently falls through to a public one. pnpm's own registry
  (represented by ``None``) belongs to the set only when the URL it resolves to
  is known to be public: npm's official registry, or one of the configured
  fallbacks. While it names anything else, or nothing is known, it is asked
  alone as well.
* :func:`attribute_failure` answers *what a failed attempt could not reach*:
  ``registry`` for failures another registry can change, ``spec-host`` when an
  error line names the host a git or tarball spec is fetched from, and
  ``other`` for everything else.

Registry URL normalization (used for ordering, deduplication, and comparisons)
follows these rules:

1. Only ``http`` and ``https`` URLs with a host are registries. Anything else
   raises :class:`ValueError`; a registry is never guessed from a bare host.
2. The scheme and host are lower-cased, including hosts written with upper-case
   letters.
3. The default port is dropped (``:80`` for http, ``:443`` for https) while a
   non-default port is kept.
4. The path is collapsed (repeated slashes become one), ``.`` and ``..``
   segments are resolved, and exactly one trailing slash is kept. A URL without
   a path becomes ``/``.
5. A query string and fragment are kept as written because they can carry
   meaning; they are not part of the "same registry" rule beyond exact equality.
6. User information (``user:token@``) is removed from the normalized form, so a
   plan or install state never stores registry credentials. The normalized URL
   is for identity, ordering, and deduplication only; the runtime must issue the
   registry URL it was given, credentials included, when it actually calls npm
   or pnpm.

Normalization is idempotent: normalizing an already normalized URL returns it
unchanged. Two registry URLs are the same registry exactly when their normalized
forms are equal.
"""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Final
from urllib.parse import urlsplit, urlunsplit

#: npm's own registry: what pnpm names without configuration, and the one public
#: registry a plan always trusts as public.
OFFICIAL_NPM_REGISTRY: Final = "https://registry.npmjs.org/"

#: The public mirror shipped by DSH as its fallback. Atlas only treats it as
#: public when it is configured as the primary or as one of the fallbacks.
NPMMIRROR_REGISTRY: Final = "https://registry.npmmirror.com/"

#: Failure kinds after which another registry can answer differently.
RETRYABLE_FAILURE_KINDS: Final = frozenset(
    {"network", "timeout", "not-found", "no-matching-version"},
)

#: A line of pnpm or git output that reports a failure, not a warning or progress.
_ERROR_LINE: Final = re.compile(
    r"ERR_|ERROR|\berror\b|fatal:|Could not resolve|unable to access|ssh:|\bE[A-Z]{4,}\b",
)

_GIT_SHORTHANDS: Final = {
    "github": "github.com",
    "gitlab": "gitlab.com",
    "bitbucket": "bitbucket.org",
    "gist": "gist.github.com",
}
_GIT_SHORTHAND: Final = re.compile(r"^(github|gitlab|bitbucket|gist):", re.IGNORECASE)
_GIT_URL: Final = re.compile(r"^git(?:\+[a-z]+)?://|^git@[^:]+:|^ssh://", re.IGNORECASE)
_TARBALL_SPEC: Final = re.compile(r"\.(?:tgz|tar\.gz)(?:#.*)?$", re.IGNORECASE)
_OWNER_REPO: Final = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_PACKAGE_NAME: Final = re.compile(
    r"^(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$",
    re.IGNORECASE,
)
_WINDOWS_ABSOLUTE: Final = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_PACKAGE_NAME_MAX_LENGTH: Final = 214


class _Unset:
    """Sentinel distinguishing an omitted request from an explicit ``None``."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


#: ``requested=UNSET`` means "defer to the configured primary"; ``None`` means
#: "pnpm's own configured registry".
UNSET: Final = _Unset()


@dataclass(frozen=True)
class RegistryConfig:
    """The registries Atlas knows about before a request is made.

    ``registry`` is the configured primary. ``None`` means pnpm's own registry
    (the value pnpm names when no registry is passed). ``fallback_registries``
    are the configured public alternatives, in order. ``resolved`` is the URL
    pnpm's own configuration names, read from pnpm; ``None`` means it could not
    be read, so its publicness is unknown.
    """

    registry: str | None = None
    fallback_registries: tuple[str, ...] = ()
    resolved: str | None = None


@dataclass(frozen=True)
class InstallSpec:
    """One install source read into the parts registry decisions need.

    ``kind`` is one of ``registry``, ``git``, ``tarball``, ``path``, or
    ``unknown`` when a source cannot be read but the plan must still be built.
    ``host`` is set only for a git or tarball source fetched from a host; a
    registry spec has no host of its own because the registry is the host.
    """

    kind: str
    spec: str
    name: str | None = None
    host: str | None = None


@dataclass(frozen=True)
class RegistryPlan:
    """The registries one operation asks, in order, and why.

    ``registries`` contains normalized URLs and ``None`` for pnpm's own
    registry. It is never empty.

    ``registry_refusal`` is a stable code when registry fallback is denied,
    otherwise ``None``. ``spec_host``/``spec_kind``/``direct_source`` describe a
    spec that carries its own host: such a source is fetched from that host and
    is never replaced by a registry, public or otherwise. Registry fallbacks
    still apply to that source's dependencies, but a ``spec-host`` failure is
    never retried against another registry (see :meth:`retry_allowed`).
    """

    registries: tuple[str | None, ...]
    requested: str | None
    decision: str
    registry_refusal: str | None
    spec_kind: str | None
    spec_host: str | None
    direct_source: str

    @property
    def fallback_allowed(self) -> bool:
        """Whether a later registry exists at all, for a retryable failure."""
        return len(self.registries) > 1

    def retry_allowed(self, attribution: str) -> bool:
        """Whether a failure classified by :func:`attribute_failure` may retry.

        Only ``registry`` failures advance the plan; a failure at the spec's own
        host, or one no registry can change, never falls back to a public
        registry.
        """
        return attribution == "registry" and self.fallback_allowed

    def to_dict(self) -> dict[str, object]:
        """A JSON-ready form for install state and diagnostics."""
        return {
            "registries": list(self.registries),
            "requested": self.requested,
            "decision": self.decision,
            "registryRefusal": self.registry_refusal,
            "specKind": self.spec_kind,
            "specHost": self.spec_host,
            "directSource": self.direct_source,
            "fallbackAllowed": self.fallback_allowed,
        }


def normalize_registry(url: str) -> str:
    """Normalize an http(s) registry URL into the form plans compare.

    See the module docstring for the five rules. Raises :class:`ValueError` for
    anything that is not an http(s) URL with a host.
    """
    if not isinstance(url, str):
        raise ValueError(f"a registry must be an http(s) URL: {url!r}")
    parsed = urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"a registry must be an http(s) URL: {url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"a registry must be an http(s) URL: {url}") from exc
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 80 if scheme == "http" else 443
    port_part = "" if port is None or port == default_port else f":{port}"
    return urlunsplit(
        (scheme, f"{host}{port_part}", _normalize_path(parsed.path),
         parsed.query, parsed.fragment),
    )


def parse_install_spec(raw: str) -> InstallSpec:
    """Read an Atlas install source into a :class:`InstallSpec`.

    The accepted forms mirror what ``PluginRuntime`` accepts: local paths
    (absolute or ``./``/``../`` relative), ``npm:`` and bare package names, git
    shorthands (``github:owner/repo``), git URLs, any other http(s) URL (which
    Atlas clones as git), and ``.tgz``/``.tar.gz`` tarball URLs. Unlike DSH,
    which decides a URL's form in a browser dialog, Atlas cannot tell a git
    repository from another HTTP response without network I/O, so every
    non-tarball http(s) URL is read as git.
    """
    if not isinstance(raw, str):
        raise ValueError("an install spec must be a string")
    spec = raw.strip()
    if not spec:
        raise ValueError("the install spec must not be empty")
    if spec.lower().startswith("npm:"):
        value = spec[4:]
        name, _range = _split_package_name(value)
        return InstallSpec(kind="registry", spec=spec, name=name)
    local = re.sub(r"^(?:file|link):", "", spec, flags=re.IGNORECASE)
    relative = re.match(r"^\.{1,2}(?:[\\/]|$)", local)
    if local != spec or _is_absolute_path(local) or relative:
        kind = "tarball" if _TARBALL_SPEC.search(local) else "path"
        return InstallSpec(kind=kind, spec=spec)
    shorthand = _GIT_SHORTHAND.match(spec)
    if shorthand is not None:
        return InstallSpec(
            kind="git", spec=spec, host=_GIT_SHORTHANDS[shorthand.group(1).lower()],
        )
    if _GIT_URL.search(spec) and not _TARBALL_SPEC.search(spec):
        return InstallSpec(kind="git", spec=spec, host=_git_url_host(spec))
    if re.match(r"^https?://", spec, re.IGNORECASE):
        if _TARBALL_SPEC.search(spec):
            return InstallSpec(kind="tarball", spec=spec, host=_url_host(spec))
        # PluginRuntime treats any http(s) URL as a git clone target, so a
        # non-tarball URL is a git source even when it is not a forge path.
        return InstallSpec(kind="git", spec=spec, host=_url_host(spec))
    if _OWNER_REPO.match(spec):
        # PluginRuntime normalizes ``owner/repo`` to GitHub before cloning.
        return InstallSpec(kind="git", spec=spec, host="github.com")
    name, _range = _split_package_name(spec)
    return InstallSpec(kind="registry", spec=spec, name=name)


def registry_plan(
    requested: str | None | _Unset = UNSET,
    *,
    configured: RegistryConfig | None = None,
    spec: str | InstallSpec | None = None,
) -> RegistryPlan:
    """Build the ordered registry plan for one install operation.

    ``requested=UNSET`` defers to the configured primary; ``requested=None``
    asks pnpm's own registry; a URL asks that registry. A requested registry
    that is part of the configured set is asked first and the rest follow; one
    outside the set is asked alone. A private or unknown pnpm-owned registry is
    asked alone and never followed by a public fallback.
    """
    config = configured if configured is not None else RegistryConfig()
    parsed_spec = _parse_spec_for_plan(spec)
    own = normalize_registry(config.resolved) if config.resolved is not None else None
    fallbacks = tuple(normalize_registry(item) for item in config.fallback_registries)
    own_is_public = own is not None and (own == OFFICIAL_NPM_REGISTRY or own in fallbacks)

    def key_of(registry: str | None) -> str | None:
        return own if registry is None else normalize_registry(registry)

    known: list[str | None] = []
    keys: list[str | None] = []
    for registry in (config.registry, *fallbacks):
        if registry is None and not own_is_public:
            continue
        key = key_of(registry)
        if key in keys:
            continue
        known.append(None if registry is None else normalize_registry(registry))
        keys.append(key)

    first: str | None = config.registry if requested is UNSET else requested
    first_key = key_of(first)
    normalized_first = None if first is None else normalize_registry(first)

    decision: str
    registry_refusal: str | None = None
    if (first is None or first_key == own) and not own_is_public:
        registries = (normalized_first,)
        if own is None:
            decision = "pnpm-own-unknown"
            registry_refusal = "pnpm-own-registry-unknown"
        else:
            decision = "pnpm-own-private" if first is None else "requested-private-own"
            registry_refusal = "pnpm-own-registry-private"
    elif first_key not in keys:
        registries = (normalized_first,)
        if first is None:
            decision = "pnpm-own-not-configured"
            registry_refusal = "pnpm-own-registry-not-configured"
        else:
            decision = "requested-custom"
            registry_refusal = "requested-registry-not-configured"
    else:
        rest = tuple(
            registry for registry, key in zip(known, keys, strict=True) if key != first_key
        )
        registries = (normalized_first, *rest)
        if requested is UNSET or first is None:
            decision = (
                "pnpm-own-public" if first is None
                else "configured-primary"
            )
        else:
            decision = "requested-configured"

    spec_kind = parsed_spec.kind if parsed_spec is not None else None
    spec_host = parsed_spec.host if parsed_spec is not None else None
    if spec_kind in {"git", "tarball"} and spec_host is not None:
        direct_source = spec_kind
    elif spec_kind == "path":
        direct_source = "local"
    elif spec_kind == "unknown":
        direct_source = "unknown"
    else:
        direct_source = "registry"
    return RegistryPlan(
        registries=registries,
        requested=normalized_first,
        decision=decision,
        registry_refusal=registry_refusal,
        spec_kind=spec_kind,
        spec_host=spec_host,
        direct_source=direct_source,
    )


def attribute_failure(
    kind: str,
    log: str,
    spec: str | InstallSpec | None = None,
    *,
    registry: str | None = None,
) -> str:
    """Classify what a failed install attempt could not reach.

    Returns exactly one of ``registry``, ``spec-host``, or ``other``:

    * ``other`` when the failure kind is not one another registry can change,
      or when the spec cannot be read at all.
    * ``spec-host`` when a retryable failure's error line names the host a git
      or tarball spec is fetched from. Such a host is the source itself; no
      public registry stands in for it.
    * ``registry`` otherwise, including when no host is named. ``registry`` is
      the attempted registry URL, when known; an error line naming that
      registry is read as a registry failure even if it also names the spec
      host, because the registry attempt is the one that can be retried first.
    """
    canonical_kind = str(kind or "").strip().lower().replace("_", "-")
    if canonical_kind not in RETRYABLE_FAILURE_KINDS:
        return "other"
    parsed = _coerce_spec(spec)
    if parsed is None:
        # No spec supplied: the registry is the only retryable source. An
        # unreadable spec, in contrast, is a validation failure, not a registry
        # one.
        return "registry" if spec is None else "other"
    if parsed.kind not in {"git", "tarball"} or parsed.host is None:
        return "registry"
    host = parsed.host.lower()
    registry_host = _registry_host(registry)
    for line in str(log or "").splitlines():
        if _ERROR_LINE.search(line) is None:
            continue
        lowered = line.lower()
        if registry_host is not None and registry_host in lowered:
            continue
        if host in lowered:
            return "spec-host"
    return "registry"


def _normalize_path(path: str) -> str:
    path = re.sub(r"/+", "/", path or "/")
    if not path.startswith("/"):
        path = f"/{path}"
    normalized = posixpath.normpath(path)
    if not normalized.startswith("/"):
        normalized = f"/{normalized}"
    if not normalized.endswith("/"):
        normalized = f"{normalized}/"
    return normalized


def _is_absolute_path(value: str) -> bool:
    return (
        bool(_WINDOWS_ABSOLUTE.match(value))
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).is_absolute()
    )


def _split_package_name(value: str) -> tuple[str, str | None]:
    at = value.find("@", 1)
    name = value if at == -1 else value[:at]
    package_range = None if at == -1 else value[at + 1:]
    if len(name) > _PACKAGE_NAME_MAX_LENGTH or not _PACKAGE_NAME.match(name):
        raise ValueError("not a package name the registry accepts")
    if package_range == "":
        raise ValueError("a version after @ must not be empty")
    return name, package_range


def _url_host(url: str) -> str:
    parsed = urlsplit(url)
    if not parsed.hostname:
        raise ValueError(f"a URL spec must carry a host: {url}")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"a URL spec has an invalid port: {url}") from exc
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    return host if port is None or port == default_port else f"{host}:{port}"


def _git_url_host(spec: str) -> str:
    scp = re.match(r"^git@([^:]+):", spec, re.IGNORECASE)
    if scp is not None:
        return scp.group(1).lower()
    return _url_host(re.sub(r"^git\+", "", spec, flags=re.IGNORECASE))


def _registry_host(registry: str | None) -> str | None:
    if registry is None:
        return None
    parsed = urlsplit(registry.strip())
    if not parsed.hostname:
        return None
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return host
    default_port = 80 if parsed.scheme.lower() == "http" else 443
    return host if port is None or port == default_port else f"{host}:{port}"


def _parse_spec_for_plan(spec: str | InstallSpec | None) -> InstallSpec | None:
    if spec is None or isinstance(spec, InstallSpec):
        return spec
    try:
        return parse_install_spec(spec)
    except ValueError:
        # A plan must still exist for a source the runtime may accept even when
        # the pure parser cannot name its form; it simply carries no host.
        return InstallSpec(kind="unknown", spec=spec)


def _coerce_spec(spec: str | InstallSpec | None) -> InstallSpec | None:
    if spec is None or isinstance(spec, InstallSpec):
        return spec
    try:
        return parse_install_spec(spec)
    except ValueError:
        return None


__all__ = [
    "InstallSpec",
    "NPMMIRROR_REGISTRY",
    "OFFICIAL_NPM_REGISTRY",
    "RETRYABLE_FAILURE_KINDS",
    "RegistryConfig",
    "RegistryPlan",
    "UNSET",
    "attribute_failure",
    "normalize_registry",
    "parse_install_spec",
    "registry_plan",
]
