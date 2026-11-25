"""HPACK-20: staged generation installs, atomic rollback and bounded import locks."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from atlas.plugins import patch_layer
from atlas.plugins.registry_install import (
    GenerationPublishResult,
    ImportLockTimeout,
    PluginInstallRollback,
    plugin_import_lock,
    publish_generation,
    recover_generation,
)
from atlas.plugins.runtime import PluginRuntime


def _write_plugin(root: Path, *, body: str = "v1", version: str = "1.0.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": version}), encoding="utf-8",
    )
    skill = root / "skills" / "greet"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: greet\n---\n{body}", encoding="utf-8",
    )
    (root / "marker.txt").write_text(body, encoding="utf-8")
    return root


@pytest.fixture
def runtime(tmp_path: Path) -> tuple[PluginRuntime, Path]:
    plugins = tmp_path / "plugins"
    bundled = tmp_path / "bundled"
    plugins.mkdir()
    bundled.mkdir()
    store = PluginRuntime(
        [plugins, bundled], tmp_path / "state.json",
        bundled_plugin_dirs=[bundled],
    )
    # ``_installed_base`` is the last plugin directory.
    return store, bundled


@pytest.mark.unit
def test_install_local_publishes_the_first_generation(
    runtime: tuple[PluginRuntime, Path], tmp_path: Path,
) -> None:
    store, installed_base = runtime
    source = _write_plugin(tmp_path / "source" / "demo")
    result = store.install_local(source)

    target = installed_base / "demo"
    assert result == {"name": "demo", "path": str(target), "generation": 1}
    assert (target / "plugin.json").is_file()
    assert (target / "marker.txt").read_text(encoding="utf-8") == "v1"
    generation_file = installed_base / ".plugin-generations" / "demo.json"
    assert json.loads(generation_file.read_text(encoding="utf-8"))["generation"] == 1
    assert store._state["sources"]["demo"]["source"] == "local"


@pytest.mark.unit
def test_bad_manifest_rolls_back_and_leaves_previous_generation(
    runtime: tuple[PluginRuntime, Path], tmp_path: Path,
) -> None:
    store, installed_base = runtime
    source = _write_plugin(tmp_path / "source" / "demo")
    store.install_local(source)
    target = installed_base / "demo"
    state_before = (tmp_path / "state.json").read_text(encoding="utf-8")
    assert (target / "marker.txt").read_text(encoding="utf-8") == "v1"

    broken = tmp_path / "broken" / "demo"
    broken.mkdir(parents=True)
    (broken / "plugin.json").write_text("{ definitely not json", encoding="utf-8")
    (broken / "marker.txt").write_text("broken", encoding="utf-8")

    with pytest.raises(ValueError, match="回滚|校验"):
        store.install_local(broken)

    assert (target / "marker.txt").read_text(encoding="utf-8") == "v1"
    assert not list(installed_base.glob(".demo.staging-*"))
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == state_before
    generation_file = installed_base / ".plugin-generations" / "demo.json"
    assert json.loads(generation_file.read_text(encoding="utf-8"))["generation"] == 1


@pytest.mark.unit
def test_install_local_carries_the_patch_layer_across_generations(
    runtime: tuple[PluginRuntime, Path], tmp_path: Path,
) -> None:
    store, installed_base = runtime
    source = _write_plugin(tmp_path / "source" / "demo")
    store.install_local(source)
    target = installed_base / "demo"
    patch_layer.write(target, "marker.txt", "patched-by-user", row_id="text:marker")

    second = store.install_local(source)
    assert second["generation"] == 2
    assert patch_layer.effective_text(target, "marker.txt") == "patched-by-user"
    assert (installed_base / ".demo.previous-1").is_dir()


@pytest.mark.unit
def test_publish_generation_refuses_staging_outside_the_target_parent(
    tmp_path: Path,
) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    target = plugins / "demo"
    outside = tmp_path / "elsewhere" / "demo"
    outside.mkdir(parents=True)
    with pytest.raises(ValueError, match="direct child"):
        publish_generation(outside, target, name="demo")
    target.mkdir()
    with pytest.raises(ValueError, match="differ"):
        publish_generation(target, target, name="demo")
    with pytest.raises(ValueError):
        publish_generation(outside, target, name="../escape")


@pytest.mark.unit
def test_publish_generation_validation_failure_is_atomic(tmp_path: Path) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    target = _write_plugin(plugins / "demo", body="old")
    staging = plugins / ".demo.staging-test"
    _write_plugin(staging, body="new")

    def reject(_staged: Path) -> None:
        raise ValueError("manifest is not acceptable")

    with pytest.raises(PluginInstallRollback) as excinfo:
        publish_generation(staging, target, name="demo", validate=reject)

    assert "validation" in excinfo.value.reason
    assert (target / "marker.txt").read_text(encoding="utf-8") == "old"
    assert not staging.exists()
    assert not list(plugins.glob(".demo.previous-*"))


@pytest.mark.unit
def test_publish_generation_returns_result_and_keeps_previous(
    tmp_path: Path,
) -> None:
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    target = _write_plugin(plugins / "demo", body="old")
    staging = plugins / ".demo.staging-test"
    _write_plugin(staging, body="new")
    result = publish_generation(staging, target, name="demo")
    assert isinstance(result, GenerationPublishResult)
    assert result.generation == 1
    assert result.previous_generation == 0
    assert result.rolled_back is False
    assert result.staging is None
    assert (target / "marker.txt").read_text(encoding="utf-8") == "new"
    assert (plugins / ".demo.previous-0" / "marker.txt").read_text(
        encoding="utf-8",
    ) == "old"


@pytest.mark.unit
def test_recover_generation_restores_the_latest_previous(
    runtime: tuple[PluginRuntime, Path], tmp_path: Path,
) -> None:
    store, installed_base = runtime
    source = tmp_path / "source" / "demo"
    _write_plugin(source, body="v1")
    store.install_local(source)
    _write_plugin(source, body="v2", version="2.0.0")
    store.install_local(source)
    _write_plugin(source, body="v3", version="3.0.0")
    store.install_local(source)

    target = installed_base / "demo"
    assert (target / "marker.txt").read_text(encoding="utf-8") == "v3"
    PluginRuntime._rmtree(target)
    orphan_staging = installed_base / ".demo.staging-orphan"
    orphan_staging.mkdir()
    (installed_base / ".demo.incoming").mkdir()

    recovered = recover_generation(target, name="demo")
    assert recovered["recovered"] is True
    assert recovered["generation"] == 2
    assert recovered["restored_from"] == ".demo.previous-2"
    assert (target / "marker.txt").read_text(encoding="utf-8") == "v2"
    assert not orphan_staging.exists()
    assert not (installed_base / ".demo.incoming").exists()

    again = recover_generation(target, name="demo")
    assert again["recovered"] is False
    assert again["generation"] == 3


@pytest.mark.unit
def test_import_lock_serializes_four_threads() -> None:
    active = 0
    peak = 0
    guard = threading.Lock()
    errors: list[ImportLockTimeout] = []

    def worker() -> None:
        nonlocal active, peak
        try:
            with plugin_import_lock("demo", timeout=10.0):
                with guard:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.02)
                with guard:
                    active -= 1
        except ImportLockTimeout as exc:  # pragma: no cover - the deadline is generous
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert peak == 1


@pytest.mark.unit
def test_import_lock_timeout_is_bounded_and_does_not_block_other_names() -> None:
    finished = threading.Event()
    errors: list[BaseException] = []

    def waiter() -> None:
        try:
            with plugin_import_lock("demo", timeout=0.1):
                errors.append(AssertionError("lock should have timed out"))
        except ImportLockTimeout as exc:
            errors.append(exc)
        finally:
            finished.set()

    with plugin_import_lock("demo", timeout=1.0):
        thread = threading.Thread(target=waiter)
        thread.start()
        # A different plugin name must not be behind the first one's lock.
        started = time.monotonic()
        with plugin_import_lock("other-demo", timeout=0.2):
            assert time.monotonic() - started < 0.2
        assert finished.wait(timeout=5), "the bounded wait never returned"
        thread.join(timeout=5)

    assert len(errors) == 1
    timeout_error = errors[0]
    assert isinstance(timeout_error, ImportLockTimeout)
    assert "demo" in str(timeout_error)
    assert "0.1" in str(timeout_error)


@pytest.mark.unit
def test_import_lock_is_reentrant_in_one_thread() -> None:
    entered: list[int] = []
    with plugin_import_lock("demo", timeout=0.1):
        with plugin_import_lock("demo", timeout=0.1):
            entered.append(1)
    assert entered == [1]
    # The outer release freed the name for another thread.
    with plugin_import_lock("demo", timeout=0.2):
        assert True
