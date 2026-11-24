"""Registry plans and failure attribution: pure, table-driven.

The fixtures are local data only: no registry is contacted, no npm/pnpm process
is started, and no account or credential is involved. The expected orders pin
the DSH ``registryPlan`` semantics and the Atlas additions around spec hosts.
"""

from __future__ import annotations

import json

import pytest

from atlas.plugins import registry_plan
from atlas.plugins.registry_plan import (
    NPMMIRROR_REGISTRY,
    OFFICIAL_NPM_REGISTRY,
    UNSET,
    RegistryConfig,
    attribute_failure,
    normalize_registry,
    parse_install_spec,
)
from atlas.plugins.registry_plan import (
    registry_plan as build_plan,
)

pytestmark = pytest.mark.unit

MIRROR = NPMMIRROR_REGISTRY
CORP = "https://npm.corp.example/"
SHIPPED = RegistryConfig(
    registry=None,
    fallback_registries=(MIRROR,),
    resolved=OFFICIAL_NPM_REGISTRY,
)


def test_normalization_uses_lower_host_one_trailing_slash_and_no_default_port():
    assert normalize_registry("https://REGISTRY.npmmirror.com") == MIRROR
    assert normalize_registry("http://npm.corp.example:80/prefix") == (
        "http://npm.corp.example/prefix/"
    )
    assert normalize_registry("https://npm.corp.example:443") == (
        "https://npm.corp.example/"
    )
    assert normalize_registry("https://npm.corp.example:4873/prefix") == (
        "https://npm.corp.example:4873/prefix/"
    )


def test_normalization_collapses_slashes_and_resolves_dot_segments():
    assert normalize_registry("https://npm.corp.example//a//b/../c") == (
        "https://npm.corp.example/a/c/"
    )
    assert normalize_registry("https://npm.corp.example") == "https://npm.corp.example/"
    assert normalize_registry("https://npm.corp.example/a/.") == "https://npm.corp.example/a/"


def test_normalization_is_idempotent():
    for url in (MIRROR, "http://npm.corp.example:4873/prefix/", OFFICIAL_NPM_REGISTRY):
        assert normalize_registry(normalize_registry(url)) == normalize_registry(url)


def test_normalization_keeps_query_and_fragment_as_written():
    assert normalize_registry("https://npm.corp.example?page=2#v1") == (
        "https://npm.corp.example/?page=2#v1"
    )


def test_normalization_strips_userinfo_so_credentials_never_enter_a_plan():
    assert normalize_registry("https://user:example-token@npm.corp.example/") == CORP
    plan = build_plan(
        "https://user:example-token@npm.corp.example/",
        configured=RegistryConfig(registry=CORP),
    )
    assert plan.registries == (CORP,)
    assert "example-token" not in json.dumps(plan.to_dict())


@pytest.mark.parametrize(
    "url",
    [
        "registry.npmmirror.com",
        "ftp://npm.corp.example/",
        "file:///tmp/registry",
        "",
        "https://",
        "https://:443/",
    ],
)
def test_normalization_refuses_anything_but_an_http_url_with_a_host(url: str) -> None:
    with pytest.raises(ValueError, match="http\\(s\\) URL"):
        normalize_registry(url)


def test_parse_install_spec_distinguishes_registry_git_tarball_and_local():
    name = parse_install_spec("dsh-x")
    assert (name.kind, name.name, name.host) == ("registry", "dsh-x", None)
    scoped = parse_install_spec("@acme/dsh-x@1.2.3")
    assert (scoped.kind, scoped.name) == ("registry", "@acme/dsh-x")
    npm_prefixed = parse_install_spec("npm:dsh-x")
    assert (npm_prefixed.kind, npm_prefixed.name) == ("registry", "dsh-x")

    shorthand = parse_install_spec("github:acme/dsh-x")
    assert (shorthand.kind, shorthand.host) == ("git", "github.com")
    owner_repo = parse_install_spec("acme/dsh-x")
    assert (owner_repo.kind, owner_repo.host) == ("git", "github.com")
    scp = parse_install_spec("git@GITHUB.COM:acme/dsh-x.git")
    assert (scp.kind, scp.host) == ("git", "github.com")
    git_url = parse_install_spec("git+https://gitlab.com/acme/dsh-x.git")
    assert (git_url.kind, git_url.host) == ("git", "gitlab.com")
    hosted = parse_install_spec("https://github.com/acme/dsh-x")
    assert (hosted.kind, hosted.host) == ("git", "github.com")
    other_http = parse_install_spec("https://cdn.example.com/not-a-forge-path")
    assert (other_http.kind, other_http.host) == ("git", "cdn.example.com")

    tarball = parse_install_spec("https://CDN.example.com:443/dsh-x-1.0.0.tgz")
    assert (tarball.kind, tarball.host) == ("tarball", "cdn.example.com")
    local_tarball = parse_install_spec(r"C:\plugins\dsh-x-1.0.0.tgz")
    assert (local_tarball.kind, local_tarball.host) == ("tarball", None)
    local = parse_install_spec("/tmp/dsh-x")
    assert (local.kind, local.host) == ("path", None)
    relative = parse_install_spec("./fixture-plugin")
    assert (relative.kind, relative.host) == ("path", None)


def test_parse_install_spec_refuses_only_forms_it_cannot_read():
    with pytest.raises(ValueError):
        parse_install_spec("")
    with pytest.raises(ValueError):
        parse_install_spec("not a package name")


def test_public_plan_asks_pnpm_own_then_the_configured_fallbacks():
    plan = build_plan(configured=SHIPPED)
    assert plan.registries == (None, MIRROR)
    assert plan.decision == "pnpm-own-public"
    assert plan.registry_refusal is None
    assert plan.fallback_allowed is True
    assert build_plan(None, configured=SHIPPED).registries == (None, MIRROR)


def test_requested_registry_in_the_configured_set_moves_to_the_front():
    plan = build_plan(MIRROR, configured=SHIPPED)
    assert plan.registries == (MIRROR, None)
    assert plan.decision == "requested-configured"
    upper = build_plan("https://REGISTRY.npmmirror.com", configured=SHIPPED)
    assert upper.registries == (MIRROR, None)


def test_requested_registry_outside_the_configured_set_is_asked_alone():
    plan = build_plan(CORP, configured=SHIPPED)
    assert plan.registries == (CORP,)
    assert plan.decision == "requested-custom"
    assert plan.registry_refusal == "requested-registry-not-configured"
    assert plan.fallback_allowed is False


def test_configured_private_primary_keeps_its_explicit_public_fallbacks():
    configured = RegistryConfig(
        registry=CORP, fallback_registries=(MIRROR,), resolved=OFFICIAL_NPM_REGISTRY
    )
    plan = build_plan(configured=configured)
    # The fallback was configured explicitly; this is not a silent public fallback.
    assert plan.registries == (CORP, MIRROR)
    assert plan.decision == "configured-primary"
    assert plan.registry_refusal is None
    assert plan.fallback_allowed is True


def test_private_pnpm_own_registry_is_asked_alone_and_never_falls_back():
    configured = RegistryConfig(resolved=CORP, fallback_registries=(MIRROR,))
    for requested in (UNSET, None):
        plan = build_plan(requested, configured=configured)
        assert plan.registries == (None,)
        assert plan.decision == "pnpm-own-private"
        assert plan.registry_refusal == "pnpm-own-registry-private"
        assert plan.fallback_allowed is False
    same_private = build_plan(CORP, configured=configured)
    assert same_private.registries == (CORP,)
    assert same_private.decision == "requested-private-own"
    assert same_private.registry_refusal == "pnpm-own-registry-private"
    # A public mirror picked over a private default is asked alone.
    assert build_plan(MIRROR, configured=configured).registries == (MIRROR,)


def test_unknown_pnpm_own_registry_is_asked_alone():
    plan = build_plan(configured=RegistryConfig())
    assert plan.registries == (None,)
    assert plan.decision == "pnpm-own-unknown"
    assert plan.registry_refusal == "pnpm-own-registry-unknown"
    assert build_plan(MIRROR, configured=RegistryConfig()).registries == (MIRROR,)


def test_pnpm_own_registry_naming_a_configured_fallback_is_asked_once():
    configured = RegistryConfig(
        registry=None, fallback_registries=(MIRROR,), resolved=MIRROR
    )
    assert build_plan(configured=configured).registries == (None,)
    assert build_plan(MIRROR, configured=configured).registries == (MIRROR,)
    both = RegistryConfig(
        registry=None, fallback_registries=(MIRROR, CORP), resolved=MIRROR
    )
    assert build_plan(configured=both).registries == (None, CORP)


def test_plan_deduplicates_normalized_urls_and_is_never_empty():
    configured = RegistryConfig(
        registry=MIRROR, fallback_registries=(MIRROR, CORP), resolved=OFFICIAL_NPM_REGISTRY
    )
    assert build_plan(configured=configured).registries == (MIRROR, CORP)

    variants = RegistryConfig(
        registry="https://Registry.NPMJS.org",
        fallback_registries=("https://registry.npmjs.org:443/",),
        resolved=None,
    )
    assert build_plan(configured=variants).registries == (OFFICIAL_NPM_REGISTRY,)

    empty = build_plan(configured=RegistryConfig())
    assert empty.registries == (None,)


def test_pnpm_own_registry_not_in_a_configured_url_set_is_asked_alone():
    configured = RegistryConfig(
        registry=MIRROR, fallback_registries=(), resolved=OFFICIAL_NPM_REGISTRY
    )
    plan = build_plan(None, configured=configured)
    assert plan.registries == (None,)
    assert plan.decision == "pnpm-own-not-configured"
    assert plan.registry_refusal == "pnpm-own-registry-not-configured"


def test_spec_host_is_the_direct_source_and_never_a_registry_fallback():
    git = build_plan("https://registry.npmmirror.com/", configured=SHIPPED,
                     spec="github:acme/dsh-x")
    assert git.registries == (MIRROR, None)
    assert (git.spec_kind, git.spec_host, git.direct_source) == ("git", "github.com", "git")
    assert git.retry_allowed("spec-host") is False
    assert git.retry_allowed("other") is False
    assert git.retry_allowed("registry") is True

    tarball = build_plan(configured=SHIPPED, spec="https://cdn.example.com/x.tgz")
    assert (tarball.spec_kind, tarball.spec_host, tarball.direct_source) == (
        "tarball", "cdn.example.com", "tarball"
    )
    assert tarball.retry_allowed("spec-host") is False

    registry_source = build_plan(configured=SHIPPED, spec="dsh-x")
    assert (registry_source.spec_kind, registry_source.spec_host) == ("registry", None)
    assert registry_source.direct_source == "registry"

    local = build_plan(configured=SHIPPED, spec="/tmp/dsh-x")
    assert local.direct_source == "local"


def test_plan_keeps_the_original_registry_order_for_a_spec_host():
    plan = build_plan(configured=SHIPPED, spec="github:acme/dsh-x")
    assert plan.direct_source == "git"
    assert plan.registries == (None, MIRROR)
    assert plan.retry_allowed("registry") is True


def test_an_unreadable_spec_still_yields_a_plan_without_a_host():
    plan = build_plan(configured=SHIPPED, spec="not a package name")
    assert plan.registries == (None, MIRROR)
    assert (plan.spec_kind, plan.spec_host, plan.direct_source) == (
        "unknown", None, "unknown"
    )


def test_plan_serializes_to_json_stable_fields():
    plan = build_plan(configured=SHIPPED, spec="github:acme/dsh-x")
    payload = json.loads(json.dumps(plan.to_dict()))
    assert payload == {
        "registries": [None, MIRROR],
        "requested": None,
        "decision": "pnpm-own-public",
        "registryRefusal": None,
        "specKind": "git",
        "specHost": "github.com",
        "directSource": "git",
        "fallbackAllowed": True,
    }


@pytest.mark.parametrize("kind", ["network", "timeout", "not-found", "no-matching-version"])
def test_registry_retryable_failures_are_laid_at_the_registry(kind: str) -> None:
    log = (
        "ERR_PNPM_META_FETCH_FAIL  GET https://registry.npmjs.org/dsh-x: "
        "getaddrinfo ENOTFOUND registry.npmjs.org"
    )
    assert attribute_failure(kind, log, "dsh-x") == "registry"


@pytest.mark.parametrize(
    "kind",
    ["build-blocked", "disk-full", "permission", "integrity", "pnpm-missing", "unknown"],
)
def test_failures_no_registry_would_change_are_other(kind: str) -> None:
    log = "ERR_PNPM_META_FETCH_FAIL  GET https://registry.npmjs.org/dsh-x: ENOTFOUND"
    assert attribute_failure(kind, log, "dsh-x") == "other"


def test_error_line_naming_a_git_host_is_laid_at_the_spec_host():
    log = (
        "fatal: unable to access 'https://github.com/acme/dsh-x/': "
        "Could not resolve host: github.com"
    )
    assert attribute_failure("network", log, "github:acme/dsh-x") == "spec-host"
    uppercase = "ssh: Could not resolve hostname GITHUB.COM: nodename nor servname provided"
    assert attribute_failure("network", uppercase, "git@github.com:acme/dsh-x.git") == (
        "spec-host"
    )


def test_error_line_naming_a_tarball_host_is_laid_at_the_spec_host():
    log = "ERR_PNPM_FETCH_502  GET https://cdn.example.com/dsh-x-1.0.0.tgz: Bad Gateway"
    assert attribute_failure(
        "network", log, "https://cdn.example.com/dsh-x-1.0.0.tgz"
    ) == "spec-host"


def test_a_warning_naming_the_spec_host_does_not_hide_a_registry_failure():
    log = "\n".join(
        [
            "WARN  deprecated left-pad@1.0.0: see https://github.com/acme/dsh-x#readme",
            "ERR_PNPM_META_FETCH_FAIL  GET https://registry.npmjs.org/left-pad: ETIMEDOUT",
        ]
    )
    assert attribute_failure("network", log, "github:acme/dsh-x") == "registry"


def test_registry_errors_for_a_git_spec_are_laid_at_the_registry():
    log = "ERR_PNPM_META_FETCH_FAIL  GET https://registry.npmjs.org/left-pad: 404"
    assert attribute_failure("not-found", log, "github:acme/dsh-x") == "registry"
    assert attribute_failure("network", "ECONNRESET", "github:acme/dsh-x") == "registry"


def test_an_error_line_naming_the_attempted_registry_is_not_a_spec_host():
    log = (
        "ERR_PNPM_FETCH_502  GET https://cache.github.com/dsh-x: "
        "Could not resolve host: github.com"
    )
    assert attribute_failure(
        "network", log, "github:acme/dsh-x", registry="https://cache.github.com/"
    ) == "registry"


def test_failure_kind_spelling_is_normalized_and_invalid_specs_are_other():
    assert attribute_failure("NETWORK", "", "dsh-x") == "registry"
    assert attribute_failure("no_matching_version", "", "dsh-x") == "registry"
    assert attribute_failure("network", "", "",) == "other"


def test_retry_allowed_requires_a_later_registry_and_a_registry_failure():
    assert build_plan(configured=SHIPPED).retry_allowed("registry") is True
    single = build_plan(configured=RegistryConfig(registry=CORP))
    assert single.retry_allowed("registry") is False
    assert single.retry_allowed("spec-host") is False
    assert build_plan(configured=SHIPPED).retry_allowed("other") is False


def test_module_exports_only_the_documented_surface():
    assert set(registry_plan.__all__) == {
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
    }
