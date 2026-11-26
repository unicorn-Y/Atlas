"""HPACK-20: typed provider registry with one explicit active provider per kind."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.plugins.provider_kinds import (
    BUILTIN_PROVIDER,
    BUNDLED_SHADOW_REASON,
    PROVIDER_KIND_SPECS,
    PROVIDER_KINDS,
    ProviderKindError,
    ProviderRegistry,
    discover_provider_contributions,
)


def _write_plugin(base: Path, dirname: str, manifest: dict) -> Path:
    root = base / dirname
    root.mkdir(parents=True)
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.fixture
def provider_trees(tmp_path: Path) -> tuple[Path, Path]:
    """``(bundled, user)`` trees: six bundled providers, a shadowing user copy."""
    bundled = tmp_path / "bundled-plugins"
    user = tmp_path / "user-plugins"
    bundled.mkdir()
    user.mkdir()
    _write_plugin(bundled, "web-core", {
        "name": "web-core",
        "version": "1.0.0",
        "providers": [
            {"kind": "web", "id": "tavily", "description": "bundled web search"},
            {"kind": "image", "id": "bundled-image"},
            {"kind": "video", "id": "bundled-video"},
            {"kind": "memory", "id": "bundled-memory"},
            {"kind": "context", "id": "bundled-context"},
            {"kind": "cron", "id": "bundled-cron"},
        ],
    })
    _write_plugin(user, "tavily-copy", {
        "name": "tavily-copy",
        "providers": [{"kind": "web", "id": "tavily", "description": "user copy"}],
    })
    _write_plugin(user, "searx-plugin", {
        "name": "searx-plugin",
        "provider": {"kind": "web", "id": "searx", "description": "user web"},
    })
    _write_plugin(user, "broken-plugin", {
        "name": "broken-plugin",
        "providers": [
            {"kind": "quantum", "id": "future"},
            {"kind": "web", "id": ""},
            {"kind": "web", "id": "a/b"},
            {"kind": "web", "id": "builtin"},
        ],
    })
    return bundled, user


def _registry(
    trees: tuple[Path, Path], *,
    state: dict | None = None,
    persist=None,
    skill_withdrawer=None,
) -> ProviderRegistry:
    bundled, user = trees
    return ProviderRegistry(
        dirs=[bundled, user],
        bundled_dirs=[bundled],
        state=state if state is not None else {},
        persist=persist,
        skill_withdrawer=skill_withdrawer,
    )


@pytest.mark.unit
def test_six_provider_kinds_have_specs() -> None:
    assert PROVIDER_KINDS == ("web", "image", "video", "memory", "context", "cron")
    for kind in PROVIDER_KINDS:
        spec = PROVIDER_KIND_SPECS[kind]
        assert spec.kind == kind
        assert spec.label
        assert spec.contract.startswith("register_")
        assert spec.builtin_provider == BUILTIN_PROVIDER
        assert spec.manifest_key == "providers"


@pytest.mark.unit
def test_discovery_never_imports_plugin_code(provider_trees: tuple[Path, Path]) -> None:
    bundled, user = provider_trees
    for root in (bundled / "web-core", user / "searx-plugin"):
        (root / "__init__.py").write_text(
            'raise RuntimeError("discovery must not import plugin code")\n',
            encoding="utf-8",
        )
    rows = discover_provider_contributions([bundled, user], bundled_dirs=[bundled])
    assert {(row.kind, row.provider_id) for row in rows} >= {
        ("web", "tavily"), ("web", "searx"),
    }


@pytest.mark.unit
def test_bundled_rows_come_first_and_shadow_user_copies(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    web_rows = registry.contributions("web")
    assert [row.provider_id for row in web_rows] == ["tavily", "searx", "tavily"]
    first, _searx, shadowed = web_rows
    assert first.bundled is True and first.available is True
    assert shadowed.bundled is False
    assert shadowed.shadowed_by_bundled is True
    assert shadowed.available is False
    assert shadowed.disabled_reason == BUNDLED_SHADOW_REASON


@pytest.mark.unit
def test_each_kind_has_its_own_contribution_list(provider_trees: tuple[Path, Path]) -> None:
    registry = _registry(provider_trees)
    snapshot = registry.snapshot()
    assert [entry["kind"] for entry in snapshot["kinds"]] == list(PROVIDER_KINDS)
    by_kind = {
        entry["kind"]: [row["provider_id"] for row in entry["contributions"]]
        for entry in snapshot["kinds"]
    }
    assert by_kind["image"] == ["bundled-image"]
    assert by_kind["cron"] == ["bundled-cron"]
    assert json.dumps(snapshot)


@pytest.mark.unit
def test_singular_provider_manifest_form_is_accepted(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    searx = next(row for row in registry.contributions("web") if row.provider_id == "searx")
    assert searx.description == "user web"
    assert searx.source == "user"


@pytest.mark.unit
def test_invalid_declarations_are_recorded_with_reasons(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    invalid = registry.invalid_declarations()
    codes = {row["code"] for row in invalid}
    assert codes == {"unknown_kind", "invalid_id", "reserved_id"}
    assert len(invalid) == 4
    for row in invalid:
        assert row["plugin"] == "broken-plugin"
        assert row["reason"]
        assert json.dumps(row)


@pytest.mark.unit
def test_active_defaults_to_builtin_and_switch_withdraws_previous(
    provider_trees: tuple[Path, Path],
) -> None:
    withdrawn_calls: list[str] = []

    def withdraw(provider_id: str) -> list[str]:
        withdrawn_calls.append(provider_id)
        return {"searx": ["web.search"]}.get(provider_id, [])

    state: dict = {}
    registry = _registry(provider_trees, state=state, skill_withdrawer=withdraw)
    assert registry.active("web") == BUILTIN_PROVIDER

    first = registry.set_active("web", "searx")
    assert first["state"] == "switched"
    assert first["previous"] == BUILTIN_PROVIDER
    assert first["withdrawn_skills"] == []
    assert withdrawn_calls == [BUILTIN_PROVIDER]

    second = registry.set_active("web", "tavily")
    assert second["previous"] == "searx"
    assert second["withdrawn_skills"] == ["web.search"]
    assert withdrawn_calls == [BUILTIN_PROVIDER, "searx"]
    assert state["active"] == {"web": "tavily"}

    repeated = registry.set_active("web", "tavily")
    assert repeated["state"] == "unchanged"
    assert repeated["withdrawn_skills"] == []
    assert withdrawn_calls == [BUILTIN_PROVIDER, "searx"]


@pytest.mark.unit
def test_set_active_refuses_unknown_and_unavailable_providers(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    with pytest.raises(ProviderKindError):
        registry.set_active("quantum", "anything")
    with pytest.raises(ProviderKindError):
        registry.set_active("web", "not-installed")
    registry.disable("web", "searx", "quota exhausted")
    with pytest.raises(ProviderKindError, match="quota exhausted"):
        registry.set_active("web", "searx")


@pytest.mark.unit
def test_disabling_active_provider_falls_back_and_shows_reason(
    provider_trees: tuple[Path, Path],
) -> None:
    withdrawn_calls: list[str] = []
    registry = _registry(
        provider_trees,
        skill_withdrawer=lambda provider_id: (withdrawn_calls.append(provider_id) or []),
    )
    registry.set_active("web", "searx")
    result = registry.disable("web", "searx", "rate limited")
    assert result["active"] == BUILTIN_PROVIDER
    assert result["state"] == "disabled"
    assert registry.active("web") == BUILTIN_PROVIDER
    assert registry.disabled_reason("web", "searx") == "rate limited"
    assert "searx" in withdrawn_calls

    enabled = registry.enable("web", "searx")
    assert enabled["changed"] is True
    assert registry.disabled_reason("web", "searx") is None
    # Enabling never auto-activates: selection stays explicit.
    assert registry.active("web") == BUILTIN_PROVIDER


@pytest.mark.unit
def test_builtin_provider_cannot_be_disabled(provider_trees: tuple[Path, Path]) -> None:
    registry = _registry(provider_trees)
    with pytest.raises(ProviderKindError):
        registry.disable("cron", BUILTIN_PROVIDER)
    assert registry.disabled_reason("cron", BUILTIN_PROVIDER) is None


@pytest.mark.unit
def test_shadowed_user_provider_is_not_selectable(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    # The id resolves to the bundled row, which is available; the shadowed
    # user row stays visibly unavailable in contributions.
    assert registry.disabled_reason("web", "tavily") is None
    shadowed = [
        row for row in registry.contributions("web")
        if row.shadowed_by_bundled
    ]
    assert shadowed and shadowed[0].available is False


@pytest.mark.unit
def test_disabled_reason_reports_uninstalled_and_unsupported(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    assert "not installed" in (registry.disabled_reason("image", "ghost") or "")
    assert "unsupported" in (registry.disabled_reason("quantum", "x") or "")
    assert registry.disabled_reason("image", "bundled-image") is None


@pytest.mark.unit
def test_state_persists_through_callback_and_reload(
    provider_trees: tuple[Path, Path], tmp_path: Path,
) -> None:
    state_path = tmp_path / "provider-state.json"
    state: dict = {}
    persisted: list[dict] = []

    def persist(value: dict) -> None:
        persisted.append(json.loads(json.dumps(value)))
        state_path.write_text(json.dumps(value), encoding="utf-8")

    registry = _registry(provider_trees, state=state, persist=persist)
    registry.set_active("image", "bundled-image")
    registry.disable("web", "searx", "off for now")
    assert persisted
    assert json.loads(state_path.read_text(encoding="utf-8"))["active"] == {
        "image": "bundled-image",
    }

    restored = _registry(
        provider_trees, state=json.loads(state_path.read_text(encoding="utf-8")),
    )
    assert restored.active("image") == "bundled-image"
    assert restored.disabled_reason("web", "searx") == "off for now"
    assert restored.state_for(restored.contributions("image")[0]) == (True, None)


@pytest.mark.unit
def test_corrupt_state_is_cleaned_instead_of_raising(
    provider_trees: tuple[Path, Path],
) -> None:
    state = {
        "active": {"web": 5, "quantum": "x", "image": "bundled-image"},
        "disabled": {"web": [], "quantum": {"x": "y"}, "memory": {"m1": 7}},
        "legacy": {"whatever": True},
    }
    registry = _registry(provider_trees, state=state)
    assert set(state) == {"active", "disabled"}
    assert state["active"] == {"image": "bundled-image"}
    assert state["disabled"] == {"memory": {"m1": "disabled"}}
    assert registry.active("web") == BUILTIN_PROVIDER
    assert isinstance(registry.snapshot(), dict)


@pytest.mark.unit
def test_snapshot_contains_selection_contract_and_invalid_rows(
    provider_trees: tuple[Path, Path],
) -> None:
    registry = _registry(provider_trees)
    registry.set_active("cron", "bundled-cron")
    snapshot = registry.snapshot()
    cron = next(entry for entry in snapshot["kinds"] if entry["kind"] == "cron")
    assert cron["active"] == "bundled-cron"
    assert cron["builtin"] == BUILTIN_PROVIDER
    assert cron["contract"] == "register_cron_provider"
    assert snapshot["invalid"]
    assert json.dumps(snapshot, ensure_ascii=False)


@pytest.mark.unit
def test_discover_filter_and_unknown_kind(provider_trees: tuple[Path, Path]) -> None:
    bundled, user = provider_trees
    only_web = discover_provider_contributions(
        [bundled, user], bundled_dirs=[bundled], kind="web",
    )
    assert {row.kind for row in only_web} == {"web"}
    with pytest.raises(ProviderKindError):
        discover_provider_contributions([bundled, user], kind="quantum")
