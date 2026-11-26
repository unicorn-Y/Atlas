"""Isolated data layout for the Atlas-managed llama.cpp runtime.

Every runtime artifact (logs, pid/run scratch, caches, staged models) lives under
``DATA_ROOT/local-runtime`` so a managed server can never write into the install
tree, the repository, or another product's cache. ``HOME``/``USERPROFILE`` are
left untouched (breaking them breaks the user's own tools); only the environment
variables a native child uses for temp/cache storage are redirected.

The layout is injectable (``LocalRuntimePaths.resolve(data_root=...)``) so tests
can use a temporary tree, and every path helper proves containment before use.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

BASE_DIR_NAME = "local-runtime"

# Credentials never belong in a native inference child: it talks to 127.0.0.1
# only, and on Windows the bundled OpenMP runtime has crashed with an inherited
# ``*_API_KEY`` present. Stripping them also makes "logs never contain a key"
# true by construction, independently of the masked argv logging below.
_CREDENTIAL_MARKERS = ("_API_KEY", "_TOKEN", "_SECRET", "PASSWORD", "_CREDENTIALS")


class DataRootError(RuntimeError):
    """A runtime artifact path escaped the isolated data root."""


@dataclass(frozen=True)
class LocalRuntimePaths:
    """The isolated directory tree owned by one Atlas process.

    ``base = <data_root>/local-runtime``; ``logs``/``run``/``cache`` are the three
    mandated subdirectories. ``models`` holds user-staged ``.gguf`` files (an
    Atlas-owned staging area, never the user's original model directory).
    """

    base: Path
    logs: Path
    run: Path
    cache: Path
    models: Path

    @classmethod
    def resolve(cls, data_root: str | os.PathLike[str] | None = None) -> LocalRuntimePaths:
        """Build the layout for *data_root*, defaulting to ``atlas.config.DATA_ROOT``."""
        if data_root is None:
            from atlas.config import DATA_ROOT  # lazy: importing this module must not read config

            root = Path(DATA_ROOT)
        else:
            root = Path(data_root)
        base = (root / BASE_DIR_NAME).resolve()
        return cls(
            base=base,
            logs=base / "logs",
            run=base / "run",
            cache=base / "cache",
            models=base / "models",
        )

    def ensure(self) -> LocalRuntimePaths:
        """Create the tree; called on the write paths only (never on reads)."""
        for path in (self.logs, self.run, self.cache, self.models):
            path.mkdir(parents=True, exist_ok=True)
        return self

    def assert_inside(self, path: str | os.PathLike[str]) -> Path:
        """Return *path* resolved, proving it stays under :attr:`base`."""
        resolved = Path(path).resolve()
        try:
            resolved.relative_to(self.base)
        except ValueError as exc:
            raise DataRootError(f"运行期文件路径逃逸了隔离数据目录：{resolved}") from exc
        return resolved

    def log_path(self, name: str = "llama-server.log") -> Path:
        """A log file inside ``logs/``; *name* must be a bare file name."""
        if not name or Path(name).name != name or name in {".", ".."}:
            raise DataRootError(f"非法日志文件名：{name!r}")
        path = self.logs / name
        self.assert_inside(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def subdir(self, name: str) -> Path:
        """A contained scratch directory (e.g. a per-process run dir)."""
        allowed = {"run", "cache", "logs", "models"}
        if name not in allowed:
            raise DataRootError(f"未知的隔离子目录：{name!r}")
        path = getattr(self, name)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def child_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        """The environment for the managed server.

        Credential-shaped variables are removed and temp/cache locations point at
        this tree. ``HOME``/``USERPROFILE``/``PATH`` are passed through unchanged.
        """
        env = dict(os.environ if base_env is None else base_env)
        for key in list(env):
            if any(marker in key.upper() for marker in _CREDENTIAL_MARKERS):
                env.pop(key, None)
        run = str(self.run)
        cache = str(self.cache)
        env.update({
            "TEMP": run,
            "TMP": run,
            "TMPDIR": run,
            "LLAMA_CACHE": cache,
        })
        return env

    def describe(self) -> dict[str, str]:
        return {
            "base": str(self.base),
            "logs": str(self.logs),
            "run": str(self.run),
            "cache": str(self.cache),
            "models": str(self.models),
        }
