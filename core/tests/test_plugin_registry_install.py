"""Plan-driven registry attempt tests (mock runners only; no network)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from atlas.plugins.registry_install import (
    build_install_plan,
    classify_registry_failure,
    raw_registry_urls,
    redact_output,
    run_registry_attempts,
)
from atlas.plugins.registry_plan import (
    NPMMIRROR_REGISTRY,
    OFFICIAL_NPM_REGISTRY,
    RegistryConfig,
    registry_plan,
)

pytestmark = pytest.mark.unit

PRIVATE_REGISTRY = "https://npm.private.example.invalid/repository/"
SPEC_HOST = "https://git.example.invalid/plugins/demo.tgz"


def _plan(
    registry: str | None,
    fallbacks: tuple[str, ...] = (),
    *,
    spec: str = "npm:fixture-plugin",
):
    configured = RegistryConfig(
        registry=OFFICIAL_NPM_REGISTRY, fallback_registries=fallbacks,
    )
    return registry_plan(registry, configured=configured, spec=spec)


def _urls(plan, *, requested: str | None = None) -> tuple[str | None, ...]:
    configured = RegistryConfig(
        registry=OFFICIAL_NPM_REGISTRY,
        fallback_registries=tuple(item for item in plan.registries if item is not None),
    )
    return raw_registry_urls(plan, requested=requested, configured=configured)


def test_public_primary_success_uses_one_registry() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))
    calls: list[str | None] = []

    async def run():
        return await run_registry_attempts(
            plan,
            lambda url: _record(calls, url, 0, "added 1 package"),
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert outcome.ok is True
    assert calls == [OFFICIAL_NPM_REGISTRY]
    assert outcome.final_registry == OFFICIAL_NPM_REGISTRY
    assert [item.registry for item in outcome.attempts] == [OFFICIAL_NPM_REGISTRY]
    assert outcome.fallback_attempted is False


def test_public_failure_falls_back_to_configured_mirror() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        if url == OFFICIAL_NPM_REGISTRY:
            return 1, (
                "npm ERR! code ENOTFOUND\n"
                "npm ERR! network request to https://registry.npmjs.org/ failed"
            )
        return 0, "added 1 package"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY, NPMMIRROR_REGISTRY]
    assert outcome.ok is True
    assert outcome.final_registry == NPMMIRROR_REGISTRY
    assert [item.attribution for item in outcome.attempts] == ["registry", None]
    assert outcome.fallback_attempted is True


def test_private_request_stays_single_source_despite_public_fallback() -> None:
    plan = _plan(PRIVATE_REGISTRY, (NPMMIRROR_REGISTRY,))
    assert plan.registries == (PRIVATE_REGISTRY,)
    assert plan.decision == "requested-custom"
    assert plan.registry_refusal == "requested-registry-not-configured"
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, "npm ERR! code E404\nnpm ERR! 404 Not Found - GET /fixture-plugin"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=PRIVATE_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert calls == [PRIVATE_REGISTRY]
    assert outcome.ok is False
    assert outcome.attribution == "registry"
    assert plan.retry_allowed("registry") is False
    assert outcome.fallback_attempted is False
    assert NPMMIRROR_REGISTRY not in calls


def test_pnpm_own_unknown_registry_does_not_fall_back() -> None:
    plan = _plan(None, (NPMMIRROR_REGISTRY,))
    assert plan.registries == (None,)
    assert plan.decision == "pnpm-own-unknown"
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, "ERR_PNPM_META_FETCH_FAIL GET /fixture-plugin"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan),
        )

    outcome = asyncio.run(run())
    assert calls == [None]
    assert outcome.attribution == "registry"
    assert outcome.fallback_refused is False


def test_spec_host_failure_does_not_fall_back_to_public_registry() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,), spec=SPEC_HOST)
    assert plan.spec_host == "git.example.invalid"
    assert plan.direct_source == "tarball"
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, (
            "fatal: unable to access 'https://git.example.invalid/plugins/demo.tgz': "
            "Could not resolve host"
        )

    async def run():
        return await run_registry_attempts(
            plan, runner, spec=SPEC_HOST,
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY]
    assert outcome.attribution == "spec-host"
    assert outcome.failure_kind == "network"
    assert outcome.fallback_refused is True
    assert NPMMIRROR_REGISTRY not in calls


def test_non_retryable_failure_does_not_fall_back() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, "npm ERR! code EACCES\npermission denied writing cache"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY]
    assert outcome.failure_kind == "other"
    assert outcome.attribution == "other"
    assert outcome.fallback_refused is True


def test_timeout_falls_back_to_mirror() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        if url == OFFICIAL_NPM_REGISTRY:
            return 124, "npm ERR! code ETIMEDOUT\nnpm ERR! network timeout"
        return 0, "added 1 package"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY, NPMMIRROR_REGISTRY]
    assert outcome.ok is True
    assert outcome.attempts[0].failure_kind == "timeout"


def test_credentials_are_issued_but_never_stored(tmp_path: Path) -> None:
    raw = "https://build:topsecret@npm.private.example.invalid/repository/"
    plan = _plan(raw, (NPMMIRROR_REGISTRY,))
    assert plan.registries == (PRIVATE_REGISTRY,)
    sent: list[str | None] = []

    async def runner(url):
        sent.append(url)
        return 1, (
            f"npm ERR! request to {raw} failed\n"
            "npm ERR! //npm.private.example.invalid/repository/:_authToken=hidden-token\n"
            "npm ERR! cache C:\\Users\\alice\\private\\npm-cache"
        )

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=raw),
            sensitive_paths=(tmp_path / "private-work",),
        )

    outcome = asyncio.run(run())
    # The command gets the credential-bearing URL the caller supplied.
    assert sent == [raw]
    # Stored identity and output are credential-free.
    payload = json.dumps(outcome.to_dict(), ensure_ascii=False)
    assert outcome.attempts[0].registry == PRIVATE_REGISTRY
    for secret in ("topsecret", "hidden-token", "alice", "build:"):
        assert secret not in payload
    assert "<redacted>@" in outcome.attempts[0].output
    assert "_authToken=<redacted>" in outcome.attempts[0].output
    assert "C:\\Users\\<redacted>" in outcome.attempts[0].output


def test_sensitive_paths_are_replaced_before_state_is_written(tmp_path: Path) -> None:
    root = tmp_path / "private-work"
    output = (
        f"fatal: could not read {root / 'stage' / 'secret.txt'}\n"
        "also C:\\Users\\alice\\AppData\\Local\\Temp\\atlas-pnpm-x"
    )
    redacted = redact_output(output, sensitive_paths=(root, tmp_path))
    assert str(root) not in redacted
    assert "alice" not in redacted
    assert "<private-path>" in redacted
    assert "C:\\Users\\<redacted>" in redacted
    assert redact_output(redacted, sensitive_paths=(root, tmp_path)) == redacted


def test_build_install_plan_public_private_and_pnpm_own() -> None:
    public_plan, public_urls = build_install_plan(
        "npm:fixture-plugin",
        registry=OFFICIAL_NPM_REGISTRY,
        fallback_registries=[NPMMIRROR_REGISTRY, "  "],
    )
    assert public_plan.registries == (OFFICIAL_NPM_REGISTRY, NPMMIRROR_REGISTRY)
    assert public_urls == (OFFICIAL_NPM_REGISTRY, NPMMIRROR_REGISTRY)

    private_plan, private_urls = build_install_plan(
        "npm:fixture-plugin",
        registry=PRIVATE_REGISTRY,
        fallback_registries=[NPMMIRROR_REGISTRY],
    )
    assert private_plan.registries == (PRIVATE_REGISTRY,)
    assert private_urls == (PRIVATE_REGISTRY,)

    own_plan, own_urls = build_install_plan(
        "npm:fixture-plugin",
        registry=None,
        fallback_registries=[NPMMIRROR_REGISTRY],
    )
    assert own_plan.registries == (None,)
    assert own_urls == (None,)


def test_build_install_plan_rejects_invalid_fallback() -> None:
    with pytest.raises(ValueError):
        build_install_plan(
            "npm:fixture-plugin",
            registry=OFFICIAL_NPM_REGISTRY,
            fallback_registries=["not-a-registry"],
        )
    with pytest.raises(ValueError):
        build_install_plan(
            "npm:fixture-plugin",
            registry=OFFICIAL_NPM_REGISTRY,
            fallback_registries=NPMMIRROR_REGISTRY,  # type: ignore[arg-type]
        )


def test_succeeded_callback_can_accept_ignored_build_report() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY)
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, "ERR_PNPM_IGNORED_BUILDS Ignored build scripts for 1 package"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
            succeeded=lambda code, output: "ERR_PNPM_IGNORED_BUILDS" in output,
        )

    outcome = asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY]
    assert outcome.ok is True
    assert outcome.returncode == 1
    assert outcome.attempts[0].ok is True
    assert outcome.attempts[0].failure_kind is None


def test_cancellation_between_attempts_stops_before_public_fallback() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))
    calls: list[str | None] = []

    async def runner(url):
        calls.append(url)
        return 1, "npm ERR! code ENOTFOUND"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
            cancelled=lambda: len(calls) >= 1,
        )

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run())
    assert calls == [OFFICIAL_NPM_REGISTRY]


def test_attempt_urls_must_align_with_plan() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))

    async def runner(_url):
        return 0, ""

    async def run():
        return await run_registry_attempts(
            plan, runner, attempt_urls=(OFFICIAL_NPM_REGISTRY,),
        )

    with pytest.raises(ValueError):
        asyncio.run(run())


def test_classify_registry_failure_matrix() -> None:
    assert classify_registry_failure(0, "anything") == "other"
    assert classify_registry_failure(1, "npm ERR! code ETIMEDOUT") == "timeout"
    assert classify_registry_failure(1, "npm ERR! code ENOTFOUND") == "network"
    assert classify_registry_failure(1, "npm ERR! 404 Not Found") == "not-found"
    assert classify_registry_failure(1, "npm ERR! code ETARGET") == "no-matching-version"
    assert classify_registry_failure(1, "npm ERR! code EACCES") == "other"
    assert classify_registry_failure(1, "") == "other"


async def _record(calls: list[str | None], url: str | None, code: int, output: str):
    calls.append(url)
    return code, output


def test_failure_summary_is_the_error_line_not_the_token_line() -> None:
    plan = _plan(OFFICIAL_NPM_REGISTRY, (NPMMIRROR_REGISTRY,))

    async def runner(_url):
        return 1, "fetching metadata\nnpm ERR! 404 Not Found - GET /missing\n_authToken=leak"

    async def run():
        return await run_registry_attempts(
            plan, runner, spec="npm:fixture-plugin",
            attempt_urls=_urls(plan, requested=OFFICIAL_NPM_REGISTRY),
        )

    outcome = asyncio.run(run())
    assert "404 Not Found" in outcome.failure_summary
    assert "leak" not in json.dumps(outcome.to_dict())
    assert re.search(r"_authToken=<redacted>", outcome.failure_summary) is None
