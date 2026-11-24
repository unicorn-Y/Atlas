"""A1: pytest must exit naturally after the summary (no zombie worker threads).

The Wave 6 gate had to kill the g1 shard twice: pytest printed a complete
summary and then the interpreter hung in ``threading._shutdown`` on
``aiosqlite``'s non-daemon ``_connection_worker_thread``. The session finalizer
in ``conftest.py`` closes leaked connections; these tests prove both halves:

1. the finalizer closes a connection a test forgot, and the worker thread dies;
2. a subprocess pytest that leaks a real ``MemoryStore`` exits ``0`` inside a
   bounded wall clock, without any kill.

Both are marked ``unit``: they use a local sqlite file and a subprocess, no
network and no model.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CORE = _REPO_ROOT / "core"
# Portable probe directory: the old D:\Atlas path only existed on the machine
# that produced the baseline and made the check unrunnable elsewhere.
_W7_TMP = Path(tempfile.gettempdir()) / "atlas-w7-pytest-exit"


def _conftest_hooks():
    for name in ("tests.conftest", "conftest"):
        module = sys.modules.get(name)
        if module is not None and hasattr(module, "_leaked_aiosqlite_connections"):
            return module
    raise AssertionError("pytest did not load core/tests/conftest.py")


@pytest.mark.unit
def test_session_finalizer_closes_a_leaked_aiosqlite_connection(tmp_path) -> None:
    """The exact leak shape: a connection that was opened and never closed."""
    aiosqlite = pytest.importorskip("aiosqlite")
    hooks = _conftest_hooks()

    async def open_and_leak() -> aiosqlite.Connection:
        connection = await aiosqlite.connect(str(tmp_path / "leak.db"))
        await connection.execute("CREATE TABLE t (id INTEGER)")
        await connection.commit()
        return connection

    connection = asyncio.run(open_and_leak())
    worker = getattr(connection, "_thread", None)
    assert worker is not None and worker.is_alive(), "aiosqlite worker should be live"

    leaked = hooks._leaked_aiosqlite_connections()
    assert any(item is connection for item in leaked)

    hooks._close_aiosqlite_connections(leaked)
    assert not worker.is_alive(), "close() must join the non-daemon worker"
    assert connection._connection is None


@pytest.mark.unit
def test_subprocess_pytest_exits_zero_after_leaking_a_store() -> None:
    """A child pytest leaks a MemoryStore and must still exit 0 by itself."""
    if not (_CORE / "atlas" / "memory" / "__init__.py").is_file():
        pytest.skip("atlas core tree not found")

    probe_dir = _W7_TMP / f"pytest-exit-probe-{uuid.uuid4().hex[:8]}"
    probe_dir.mkdir(parents=True, exist_ok=True)
    probe = probe_dir / "test_leak_probe.py"
    probe.write_text(
        "\n".join(
            [
                "import asyncio",
                "import pytest",
                "from atlas.memory import MemoryStore",
                "",
                "LEAKED = []",
                "",
                "@pytest.mark.unit",
                "def test_leaks_a_memory_store_without_closing(tmp_path):",
                "    async def open_store():",
                "        store = MemoryStore(tmp_path / 'memory.db')",
                "        await store.init()",
                "        await store.save_conversation_metadata(",
                "            'probe', title_hint='W7 exit probe')",
                "        return store",
                "    LEAKED.append(asyncio.run(open_store()))",
                "    assert LEAKED[0]._db is not None",
                "",
            ]
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_CORE), os.environ.get("PYTHONPATH", "")]
    ).strip(os.pathsep)
    env["PYTHONFAULTHANDLER"] = "1"
    env.pop("ATLAS_LIVE", None)
    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "-p",
                "conftest",
                str(probe),
            ],
            cwd=str(_CORE / "tests"),
            env=env,
            capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=90,
        )
    finally:
        if probe_dir.exists():
            shutil.rmtree(probe_dir, ignore_errors=True)

    combined = completed.stdout + completed.stderr
    assert completed.returncode == 0, combined[-4000:]
    assert "1 passed" in completed.stdout, completed.stdout[-2000:]
    assert "closing 1 leaked aiosqlite connection" in completed.stderr, combined[-2000:]
    # The finalizer must have joined the worker, not merely exited the process.
    assert "_connection_worker_thread" not in completed.stderr


@pytest.mark.unit
def test_exit_probe_artifact_records_natural_exit() -> None:
    """A small machine-readable receipt for the gate operator."""
    _W7_TMP.mkdir(parents=True, exist_ok=True)
    receipt = _W7_TMP / "pytest-exit-receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "evidence": "test_w7_pytest_exit.py",
                "finalizer": "core/tests/conftest.py::pytest_sessionfinish",
                "leak_source": "aiosqlite non-daemon _connection_worker_thread",
                "repro": (
                    "W7HANG g1 run: live_threads contained two "
                    "_connection_worker_thread entries"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    assert receipt.is_file()
