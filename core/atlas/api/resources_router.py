"""Local resource manager snapshot.

Read-only view of what the Atlas backend and its child processes are using:
whole-machine CPU/memory, the current Python process itself, and the local
process tree with a coarse role per process. Nothing here starts, stops or
signals a process, and remote processes are never sampled -- the snapshot is
limited to ``psutil.Process(os.getpid()).children(recursive=True) + self``.

CPU is sampled twice: once to prime psutil's per-process counters and once
after a short interval, so the reported percentages describe real activity
rather than a meaningless first call.
"""

from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any

import psutil
from fastapi import APIRouter, Depends

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_optional_app_services

router = APIRouter()

log = logging.getLogger(__name__)

#: Seconds between the two CPU samples. Short enough for a 3 s UI poll.
SAMPLE_SECONDS = 0.1

#: Command lines can be arbitrarily long; the resource list only needs the
#: executable and its leading arguments.
CMDLINE_LIMIT = 320

#: Plugin ids come from user-supplied manifests; the process table only needs
#: enough of one to identify the owner.
PLUGIN_NAME_LIMIT = 120

#: Plugin-contributed MCP servers can be registered under a namespaced name so
#: two plugins may declare the same short server name.
PLUGIN_SERVER_PREFIX = "plugin:"

#: Display order. ``host`` (the Python backend) leads because it is the one
#: process this endpoint runs in; the rest follow the ZCode-style split.
ROLE_ORDER: tuple[str, ...] = (
    "host",
    "electron",
    "renderer",
    "mcp",
    "agent",
    "task",
    "other",
)

ROLE_LABELS: dict[str, str] = {
    "host": "基础服务",
    "electron": "Electron 主进程",
    "renderer": "渲染进程",
    "mcp": "MCP 服务",
    "agent": "Agent 进程",
    "task": "任务进程",
    "other": "其他进程",
}

_ROLE_INDEX = {role: index for index, role in enumerate(ROLE_ORDER)}

# Word boundaries for keyword roles. Dots and hyphens are separators too, so
# ``atlas.engine.agent.runner`` yields the ``agent`` token; compound names that
# must match exactly are checked on the raw folded text.
_TOKEN_SPLIT = re.compile(r"[^a-z0-9]+")
_GPU_HELPER = re.compile(r"--type=(?:gpu-process|utility|crashpad-handler|zygote)\b", re.IGNORECASE)
_RENDERER_FLAG = re.compile(r"--type=renderer\b", re.IGNORECASE)
_USER_AGENT = re.compile(r"(?:--user-agent[= ]|user-agent[=:]\s*)\S+", re.IGNORECASE)

_SHELL_NAMES = frozenset({
    "bash", "sh", "zsh", "fish", "dash", "ksh", "csh", "tcsh",
    "cmd", "powershell", "pwsh", "wsl", "wslhost", "conhost",
})
_MCP_TOKENS = frozenset({"mcp", "modelcontextprotocol", "fastmcp"})
_AGENT_TOKENS = frozenset({
    "agent", "agents", "subagent", "subagents",
    "codex", "aider", "cline", "goose",
})
_HOST_TOKENS = frozenset({"uvicorn", "hypercorn", "gunicorn"})

_PSUTIL_ERRORS = (
    psutil.Error,
    OSError,
    ValueError,
    TypeError,
    AttributeError,
)


def _tokens(name: str, cmdline: str) -> set[str]:
    """Lower-cased alphanumeric tokens (``cmd.exe`` -> ``cmd``)."""
    return {token for token in _TOKEN_SPLIT.split(f"{name} {cmdline}".casefold()) if token}


def classify_process_role(
    name: str,
    cmdline: str,
    *,
    pid: int,
    self_pid: int,
) -> str:
    """Map one process to a coarse role from its name and command line.

    The rules are keyword based and deliberately conservative: an unfamiliar
    process stays ``other`` instead of being forced into a bucket. ``pid``
    equal to ``self_pid`` always wins -- that process is the Atlas host.
    """
    if pid == self_pid:
        return "host"

    text = f"{name} {cmdline}"
    folded = text.casefold()
    tokens = _tokens(name, cmdline)

    # Electron/Chromium helpers are recognisable by their --type flag alone.
    if _RENDERER_FLAG.search(folded) or "renderer" in tokens:
        return "renderer"
    if "electron" in tokens or _GPU_HELPER.search(folded):
        return "electron"

    if tokens & _MCP_TOKENS or "mcp-server" in folded or "mcp_server" in folded:
        return "mcp"

    # A curl-style user agent is not an agent process; drop it before the
    # keyword test so ordinary HTTP helpers stay in ``other``.
    agent_haystack = _USER_AGENT.sub(" ", folded)
    agent_tokens = {token for token in _TOKEN_SPLIT.split(agent_haystack) if token}
    if agent_tokens & _AGENT_TOKENS or "claude-code" in agent_haystack:
        return "agent"

    if tokens & _SHELL_NAMES or "run_task" in folded or "task_runner" in folded:
        return "task"

    if (
        tokens & _HOST_TOKENS
        or "atlas.server" in folded
        or "atlas-host" in folded
        or "atlas-api" in folded
    ):
        return "host"

    return "other"


def _display_cmdline(parts: list[str]) -> str:
    """Join an argument vector for display, redacted and length capped."""
    text = " ".join(str(part) for part in parts if part)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    try:
        from atlas.secrets_store import scrub_bare_tokens

        text = scrub_bare_tokens(text)
    except (ImportError, OSError, ValueError, TypeError):
        # Display must not fail because the redactor could not be imported.
        pass
    return text[:CMDLINE_LIMIT]


def _plugin_name(value: Any) -> str:
    """A plugin id as it appears in the snapshot, capped to the display limit."""
    return str(value or "").strip()[:PLUGIN_NAME_LIMIT]


def _contribution_server_names(contribution: Mapping[str, Any]) -> list[str]:
    """MCP server names declared by one plugin contribution.

    ``enabled_contributions`` reports ``mcp_servers`` as a name->config map;
    older or third-party runtimes may report a plain name list instead.
    """
    servers = contribution.get("mcp_servers")
    if isinstance(servers, Mapping):
        values: Any = servers.keys()
    elif isinstance(servers, (list, tuple, set, frozenset)):
        values = servers
    else:
        return []
    return [str(name).strip() for name in values if str(name or "").strip()]


def _split_plugin_server(name: str) -> tuple[str, str]:
    """Split ``plugin:<plugin>:<server>`` into ``(plugin, server)``.

    Names without the namespace return ``("", name)``; the plain server name is
    always the useful match key because it is what the launched process carries.
    """
    if not name.startswith(PLUGIN_SERVER_PREFIX):
        return "", name
    owner, separator, tail = name[len(PLUGIN_SERVER_PREFIX):].partition(":")
    if not separator or not owner or not tail:
        return "", name
    return owner, tail


def plugin_mcp_owner_maps(
    plugin_runtime: Any | None,
) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Derive MCP server ownership from the plugin runtime's contributions.

    Returns ``(server_name -> plugin_name, plugin_name -> keywords)``. Keys are
    casefolded for substring matching; a namespaced server name contributes
    both its full form and its server tail. Any failure (runtime absent, API
    change, unreadable manifest) yields empty maps: process attribution is
    best-effort and must never take the snapshot down.
    """
    owners: dict[str, str] = {}
    keywords: dict[str, list[str]] = {}
    contributions = getattr(plugin_runtime, "enabled_contributions", None)
    if not callable(contributions):
        return owners, keywords
    try:
        rows = contributions(workspace=None)
    except Exception:  # noqa: BLE001 - provenance gaps must not break the snapshot
        log.debug("resources.plugin_contributions_unavailable", exc_info=True)
        return {}, {}
    if not isinstance(rows, (list, tuple)):
        return {}, {}

    for contribution in rows:
        if not isinstance(contribution, Mapping):
            continue
        owned: dict[str, set[str]] = {}
        for raw_name in _contribution_server_names(contribution):
            prefix_owner, tail = _split_plugin_server(raw_name)
            owner = _plugin_name(contribution.get("name")) or _plugin_name(prefix_owner)
            if not owner:
                continue
            for key in (raw_name, tail):
                folded = key.casefold()
                if len(folded) < 2:
                    # A one-character server name would label most of the
                    # process tree; it is not a usable attribution key.
                    continue
                owners.setdefault(folded, owner)
                owned.setdefault(owner, set()).add(key)
        for owner, server_names in owned.items():
            keywords[owner] = sorted(
                set(keywords.get(owner, [])) | server_names, key=str.casefold
            )
    return owners, keywords


def _attribute_plugin_owners(rows: list[dict[str, Any]], owners: dict[str, str]) -> None:
    """Attach ``row["plugin"]`` by case-insensitive substring match.

    Every row carries the field; ``None`` means "no plugin owns this process".
    Longer server names win so a specific server is not shadowed by a short
    name that happens to be its prefix.
    """
    table = sorted(owners.items(), key=lambda item: (-len(item[0]), item[0]))
    for row in rows:
        plugin: str | None = None
        if table:
            haystack = f"{row.get('name') or ''} {row.get('cmdline') or ''}".casefold()
            plugin = next((owner for key, owner in table if key in haystack), None)
        row["plugin"] = plugin


def aggregate_plugin_usage(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sum CPU/memory per owning plugin for the "MCP 插件" summary.

    Rows of every role are included, so a plugin's helper processes count even
    when they were classified as ``task`` or ``other``.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        plugin = row.get("plugin")
        if not isinstance(plugin, str) or not plugin:
            continue
        bucket = buckets.setdefault(
            plugin,
            {"name": plugin, "count": 0, "cpu_percent": 0.0, "memory_rss": 0},
        )
        bucket["count"] += 1
        bucket["cpu_percent"] += float(row.get("cpu_percent") or 0.0)
        bucket["memory_rss"] += int(row.get("memory_rss") or 0)
    return [
        {
            "name": bucket["name"],
            "count": bucket["count"],
            "cpu_percent": round(bucket["cpu_percent"], 1),
            "memory_rss": bucket["memory_rss"],
        }
        for _, bucket in sorted(buckets.items(), key=lambda item: item[0].casefold())
    ]


def _looks_like_electron(process: psutil.Process) -> bool:
    try:
        text = f"{process.name()} {' '.join(process.cmdline())}".casefold()
    except _PSUTIL_ERRORS:
        return False
    return "electron" in text or "atlas" in text


def _tree_processes(root: psutil.Process) -> list[psutil.Process]:
    """The backend, its descendants, and the desktop parent's process family.

    The backend is normally spawned by Electron, so renderer/GPU helpers are
    siblings, not descendants. Including the immediate parent's subtree makes
    the panel's "whole process tree" claim true for the desktop profile while
    staying local (no remote sampling).
    """
    found: dict[int, psutil.Process] = {root.pid: root}
    try:
        for child in root.children(recursive=True):
            found.setdefault(child.pid, child)
    except _PSUTIL_ERRORS:
        # A process that vanished mid-enumeration must not empty the snapshot.
        pass

    parent: psutil.Process | None
    try:
        parent = root.parent()
    except _PSUTIL_ERRORS:
        parent = None
    if parent is not None:
        found.setdefault(parent.pid, parent)
        try:
            for child in parent.children(recursive=True):
                found.setdefault(child.pid, child)
        except _PSUTIL_ERRORS:
            pass
        # Only climb one more level when it is clearly the Electron/Atlas shell;
        # climbing from a terminal would pull in unrelated sibling processes.
        try:
            grandparent = parent.parent()
        except _PSUTIL_ERRORS:
            grandparent = None
        if grandparent is not None and _looks_like_electron(grandparent):
            found.setdefault(grandparent.pid, grandparent)
            try:
                for child in grandparent.children(recursive=True):
                    found.setdefault(child.pid, child)
            except _PSUTIL_ERRORS:
                pass
    return list(found.values())


def _sample_rows() -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], psutil.Process]]]:
    """Collect metadata and prime each process' CPU counter."""
    rows: list[dict[str, Any]] = []
    sampled: list[tuple[dict[str, Any], psutil.Process]] = []
    root = psutil.Process(os.getpid())

    for process in _tree_processes(root):
        try:
            with process.oneshot():
                pid = int(process.pid)
                ppid = int(process.ppid())
                name = str(process.name() or "")
                cmdline = _display_cmdline(list(process.cmdline()))
                memory_rss = int(process.memory_info().rss)
                # First call establishes the counter baseline; the real value
                # is read after SAMPLE_SECONDS.
                process.cpu_percent(interval=None)
        except _PSUTIL_ERRORS:
            continue

        row = {
            "pid": pid,
            "ppid": ppid,
            "name": name,
            "cmdline": cmdline,
            "cpu_percent": None,
            "memory_rss": memory_rss,
            "role": classify_process_role(
                name, cmdline, pid=pid, self_pid=os.getpid()
            ),
            # Filled by the plugin-owner pass in build_snapshot; ``None`` means
            # no plugin-contributed MCP server matched this process.
            "plugin": None,
        }
        rows.append(row)
        sampled.append((row, process))
    return rows, sampled


def _read_final_samples(
    sampled: list[tuple[dict[str, Any], psutil.Process]],
) -> None:
    for row, process in sampled:
        try:
            row["cpu_percent"] = round(max(0.0, float(process.cpu_percent(interval=None))), 1)
        except _PSUTIL_ERRORS:
            row["cpu_percent"] = None
        try:
            row["memory_rss"] = int(process.memory_info().rss)
        except _PSUTIL_ERRORS:
            # Keep the first-pass RSS; an access denial after the fact should
            # not turn a known value into an unknown one.
            pass


def _group_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    buckets = {
        role: {
            "role": role,
            "label": ROLE_LABELS[role],
            "count": 0,
            "cpu_percent": 0.0,
            "memory_rss": 0,
        }
        for role in ROLE_ORDER
    }
    for row in rows:
        # A role the UI does not know about still appears in totals; attaching
        # it to ``other`` keeps every process represented in exactly one group.
        bucket = buckets.get(str(row.get("role")), buckets["other"])
        bucket["count"] += 1
        bucket["cpu_percent"] += float(row.get("cpu_percent") or 0.0)
        bucket["memory_rss"] += int(row.get("memory_rss") or 0)

    groups = []
    for role in ROLE_ORDER:
        bucket = buckets[role]
        groups.append({
            "role": role,
            "label": bucket["label"],
            "count": bucket["count"],
            "cpu_percent": round(bucket["cpu_percent"], 1),
            "memory_rss": bucket["memory_rss"],
        })

    totals = {
        "count": sum(group["count"] for group in groups),
        "cpu_percent": round(sum(group["cpu_percent"] for group in groups), 1),
        "memory_rss": sum(group["memory_rss"] for group in groups),
    }
    return groups, totals


def build_snapshot(*, plugin_runtime: Any | None = None) -> dict[str, Any]:
    """Build one local resource snapshot. Safe to call repeatedly.

    ``plugin_runtime`` is optional: attribution of MCP processes to the plugin
    that contributes them is best-effort, so a missing or failing runtime only
    leaves every ``plugin`` field ``None`` and ``plugins`` empty.
    """
    started = time.monotonic()
    self_pid = os.getpid()

    # Prime the module-level system counter before the tree walk.
    psutil.cpu_percent(interval=None)
    rows, sampled = _sample_rows()

    elapsed = time.monotonic() - started
    if elapsed < SAMPLE_SECONDS:
        time.sleep(SAMPLE_SECONDS - elapsed)

    system_cpu = round(max(0.0, float(psutil.cpu_percent(interval=None))), 1)
    _read_final_samples(sampled)

    owners, _keywords = plugin_mcp_owner_maps(plugin_runtime)
    _attribute_plugin_owners(rows, owners)

    virtual = psutil.virtual_memory()
    logical_cpus = psutil.cpu_count(logical=True) or 0

    rows.sort(key=lambda row: (_ROLE_INDEX.get(str(row["role"]), len(ROLE_ORDER)), int(row["pid"])))
    groups, totals = _group_rows(rows)
    plugins = aggregate_plugin_usage(rows)

    self_row = next((row for row in rows if row["pid"] == self_pid), None)
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "sample_seconds": SAMPLE_SECONDS,
        "scope": "local_process_tree",
        "remote_sampled": False,
        "system": {
            "cpu_percent": system_cpu,
            "memory_total": int(virtual.total),
            "memory_used": int(virtual.used),
            "logical_cpus": int(logical_cpus),
        },
        "atlas": {
            "pid": self_pid,
            "cpu_percent": self_row["cpu_percent"] if self_row else None,
            "memory_rss": self_row["memory_rss"] if self_row else None,
        },
        "processes": rows,
        "groups": groups,
        "totals": totals,
        "plugins": plugins,
    }


@router.get("/api/resources/snapshot")
def get_resources_snapshot(
    services: Annotated[AppServices | None, Depends(get_optional_app_services)],
) -> dict[str, Any]:
    """Local CPU/memory and process tree for the resource manager panel.

    Declared ``def`` (not ``async def``) so FastAPI runs the small blocking
    sample interval in its worker pool instead of on the event loop. The plugin
    runtime is read from this request's ``AppServices``; standalone mounts
    without a container still answer, just without plugin attribution.
    """
    return build_snapshot(plugin_runtime=getattr(services, "plugin_runtime", None))
