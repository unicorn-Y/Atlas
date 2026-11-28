"""OpenAI-compatible runner permission policy is configurable and bounded."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.api.openai_compat_production import runner_policy

pytestmark = pytest.mark.unit


def test_default_is_backwards_compatible(monkeypatch) -> None:
    monkeypatch.delenv("ATLAS_OPENAI_COMPAT_PERMISSION", raising=False)
    monkeypatch.delenv("ATLAS_OPENAI_COMPAT_WORKSPACE_TRUSTED", raising=False)
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(raw={}),
    )
    assert runner_policy() == ("full_access", True)


def test_config_can_restrict_external_clients(monkeypatch) -> None:
    monkeypatch.delenv("ATLAS_OPENAI_COMPAT_PERMISSION", raising=False)
    monkeypatch.delenv("ATLAS_OPENAI_COMPAT_WORKSPACE_TRUSTED", raising=False)
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(raw={"openai_compat": {
            "permission_mode": "read_only", "workspace_trusted": False,
        }}),
    )
    assert runner_policy() == ("read_only", False)


def test_env_overrides_config_and_invalid_modes_fall_back(monkeypatch) -> None:
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(raw={"openai_compat": {"permission_mode": "plan"}}),
    )
    monkeypatch.setenv("ATLAS_OPENAI_COMPAT_PERMISSION", "ask_writes")
    monkeypatch.setenv("ATLAS_OPENAI_COMPAT_WORKSPACE_TRUSTED", "0")
    assert runner_policy() == ("full_access", False)