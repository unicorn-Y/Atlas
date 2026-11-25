#!/usr/bin/env python
"""Cross-surface command parity check for Atlas.

Every built-in command lives in ``atlas.runtime.command_registry.COMMAND_REGISTRY``.
This script parses the real implementation of each surface and reports drift in both
directions:

* a command the registry says a surface offers, which that surface's source does not
  implement (``missing-in-source``);
* a built-in command a surface implements, which the registry does not declare
  (``unregistered``). Genuinely dynamic commands can be allowlisted with
  ``--allow-unregistered <surface>:<command>``.

``--check`` writes nothing and exits 1 on any drift, so CI can gate it. Without
``--check`` the parity table is printed (or written with ``--output``).

Usage::

    python scripts/check_command_parity.py --check
    python scripts/check_command_parity.py --output artifacts/command-parity.md
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_SOURCE_PATHS: dict[str, str] = {
    "cli": "core/atlas/cli.py",
    "acp": "core/atlas/tools/app_server.py",
    "channel": "core/atlas/channels/burst_control.py",
}

# JSON-RPC messages the app-server SENDS to its client and then receives back; they are
# responses, not server commands, so they are not part of the command ledger.
ACP_CLIENT_RESPONSES: frozenset[str] = frozenset({"approval/response", "input/response"})

_ACP_METHOD_EQ = re.compile(r'method\s*==\s*"([^"]+)"')
_ACP_METHOD_SET = re.compile(r"method\s+in\s*\{([^}]*)\}", re.DOTALL)
_STRING = re.compile(r'"([^"]+)"')
_CHANNEL_CONTROLS = re.compile(
    r"_CONTROL_COMMANDS\s*=\s*frozenset\(\s*\{([^}]*)\}\s*\)", re.DOTALL
)


class ParitySourceError(RuntimeError):
    """A surface source could not be read or parsed; the verdict is unknown, not clean."""


@dataclass(frozen=True)
class Drift:
    surface: str
    command: str
    kind: str  # "missing-in-source" | "unregistered"
    detail: str


@dataclass(frozen=True)
class ParityReport:
    surface_commands: dict[str, frozenset[str]]
    registry_commands: dict[str, frozenset[str]]
    drift: tuple[Drift, ...]

    @property
    def ok(self) -> bool:
        return not self.drift

    def render(self) -> str:
        lines = [
            "# Atlas command parity",
            "",
            "Derived by `scripts/check_command_parity.py` from the registry and the real",
            "surface sources; do not edit by hand.",
            "",
        ]
        for surface in sorted(self.surface_commands):
            registered = self.registry_commands.get(surface, frozenset())
            implemented = self.surface_commands[surface]
            lines.append(f"## {surface}")
            lines.append("")
            lines.append("| Command | In registry | In source |")
            lines.append("|---|---|---|")
            for command in sorted(registered | implemented):
                lines.append(
                    f"| `{command}` | {'yes' if command in registered else 'no'} "
                    f"| {'yes' if command in implemented else 'no'} |"
                )
            lines.append("")
        if self.drift:
            lines.append("## Drift")
            lines.append("")
            for item in self.drift:
                lines.append(f"- {item.kind}: `{item.command}` on {item.surface} - {item.detail}")
        else:
            lines.append("No drift.")
        lines.append("")
        return "\n".join(lines)


def _clean(name: str) -> str:
    return str(name or "").strip().lower().lstrip("/").split("@", 1)[0]


def cli_commands(text: str) -> frozenset[str]:
    """Top-level ``main`` click commands plus explicit ``add_command`` aliases."""
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise ParitySourceError(f"cli source does not parse: {exc}") from exc
    found: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr in {"command", "group"}
                    and isinstance(decorator.func.value, ast.Name)
                    and decorator.func.value.id == "main"
                ):
                    continue
                if decorator.args and isinstance(decorator.args[0], ast.Constant):
                    name = str(decorator.args[0].value)
                else:
                    name = node.name.replace("_", "-")
                found.add(_clean(name))
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            continue
        call = node.value
        if not (
            isinstance(call.func, ast.Attribute)
            and call.func.attr == "add_command"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "main"
        ):
            continue
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
            found.add(_clean(str(call.args[1].value)))
    if not found:
        raise ParitySourceError("cli source yielded no top-level commands")
    return frozenset(found)


def acp_commands(text: str) -> frozenset[str]:
    """Server methods dispatched by the app-server (client responses excluded)."""
    found = {_clean(name) for name in _ACP_METHOD_EQ.findall(text)}
    for block in _ACP_METHOD_SET.findall(text):
        found.update(_clean(name) for name in _STRING.findall(block))
    found -= ACP_CLIENT_RESPONSES
    if not found:
        raise ParitySourceError("acp source yielded no methods")
    return frozenset(found)


def channel_commands(text: str) -> frozenset[str]:
    """Slash commands the channel barrier interprets itself."""
    match = _CHANNEL_CONTROLS.search(text)
    if match is None:
        raise ParitySourceError("channel source has no _CONTROL_COMMANDS table")
    found = {_clean(name) for name in _STRING.findall(match.group(1)) if _clean(name)}
    if not found:
        raise ParitySourceError("channel _CONTROL_COMMANDS is empty")
    return frozenset(found)


_EXTRACTORS = {
    "cli": cli_commands,
    "acp": acp_commands,
    "channel": channel_commands,
}


def extract_surface(surface: str, text: str) -> frozenset[str]:
    try:
        extractor = _EXTRACTORS[surface]
    except KeyError as exc:
        raise ParitySourceError(f"unknown surface {surface!r}") from exc
    return extractor(text)


def load_sources(
    root: Path | str = ROOT,
    paths: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Read every surface source; a missing or unreadable file is an unknown verdict."""
    base = Path(root)
    selected = dict(paths or DEFAULT_SOURCE_PATHS)
    texts: dict[str, str] = {}
    for surface, relative in selected.items():
        try:
            texts[surface] = (base / relative).read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ParitySourceError(f"{surface} source {relative} is unreadable: {exc}") from exc
    return texts


def _registry_names(registry: Sequence[Any], surface: str) -> frozenset[str]:
    names: set[str] = set()
    for spec in registry:
        if surface in spec.surfaces:
            names.update(_clean(name) for name in spec.names())
    return frozenset(names)


def _normalize_allowlist(
    allowlist: Mapping[str, Iterable[str]] | None,
) -> dict[str, frozenset[str]]:
    return {
        surface: frozenset(_clean(name) for name in names)
        for surface, names in (allowlist or {}).items()
    }


def check_parity(
    *,
    registry: Sequence[Any],
    sources: Mapping[str, str],
    allow_unregistered: Mapping[str, Iterable[str]] | None = None,
) -> ParityReport:
    """Compare a registry against already-loaded surface sources."""
    implemented = {
        surface: extract_surface(surface, text) for surface, text in sources.items()
    }
    surfaces = sorted(set(implemented) | {surface for spec in registry for surface in spec.surfaces})
    allowed = _normalize_allowlist(allow_unregistered)
    registry_commands: dict[str, frozenset[str]] = {}
    drift: list[Drift] = []
    for surface in surfaces:
        registered = _registry_names(registry, surface)
        found = implemented.get(surface, frozenset())
        registry_commands[surface] = registered
        for command in sorted(registered - found):
            drift.append(
                Drift(
                    surface,
                    command,
                    "missing-in-source",
                    f"the registry declares it on {surface}, but {surface} does not implement it",
                )
            )
        for command in sorted(found - registered - allowed.get(surface, frozenset())):
            drift.append(
                Drift(
                    surface,
                    command,
                    "unregistered",
                    f"{surface} implements it, but the registry does not declare it",
                )
            )
    return ParityReport(
        surface_commands={surface: implemented.get(surface, frozenset()) for surface in surfaces},
        registry_commands=registry_commands,
        drift=tuple(drift),
    )


def _default_registry() -> Sequence[Any]:
    core = ROOT / "core"
    if str(core) not in sys.path:
        sys.path.insert(0, str(core))
    from atlas.runtime.command_registry import COMMAND_REGISTRY

    return COMMAND_REGISTRY


def _parse_allowlist(values: Sequence[str]) -> dict[str, set[str]]:
    allow: dict[str, set[str]] = {}
    for raw in values:
        surface, separator, command = raw.partition(":")
        if not separator or not surface.strip() or not command.strip():
            raise ParitySourceError(
                f"--allow-unregistered expects <surface>:<command>, got {raw!r}"
            )
        allow.setdefault(surface.strip(), set()).add(command.strip())
    return allow


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="check_command_parity", description=__doc__)
    parser.add_argument("--check", action="store_true", help="write nothing; exit 1 on drift")
    parser.add_argument("--output", help="write the parity table to this path")
    parser.add_argument("--repo", default=str(ROOT), help="repository root to read sources from")
    parser.add_argument(
        "--allow-unregistered",
        action="append",
        default=[],
        metavar="SURFACE:COMMAND",
        help="acknowledge a dynamic command absent from the registry (repeatable)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        sources = load_sources(args.repo)
        report = check_parity(
            registry=_default_registry(),
            sources=sources,
            allow_unregistered=_parse_allowlist(args.allow_unregistered),
        )
    except ParitySourceError as exc:
        print(f"command parity: {exc}", file=sys.stderr)
        return 2
    if args.check:
        if report.ok:
            print("command parity: no drift")
            return 0
        print(report.render(), file=sys.stderr)
        print(
            f"command parity: {len(report.drift)} drift(s); update "
            "atlas/runtime/command_registry.py or the surface source",
            file=sys.stderr,
        )
        return 1
    rendered = report.render()
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
        print(f"wrote {target}")
    else:
        print(rendered)
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())