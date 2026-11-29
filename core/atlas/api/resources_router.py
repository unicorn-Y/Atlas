"""Local resource manager snapshots.

Read-only views of what the Atlas backend and its child processes are using:
whole-machine CPU/memory and the local process tree (``/snapshot``), the
on-disk footprint of Atlas' known data categories (``/storage``), and local
interface/connection counters (``/network``). Nothing here starts, stops or
signals a process, reads file contents, or samples a remote host.

CPU is sampled twice: once to prime psutil's per-process counters and once
after a short interval, so the reported percentages describe real activity
rather than a meaningless first call. Storage walks and the network counter
sample are bounded and run in the worker pool because they block briefly.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import psutil
from fastapi import APIRouter, Depends

from atlas.api.access_log import snapshot_requests
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_optional_app_services

router = APIRouter()

log = logging.getLogger(__name__)

#: Seconds between the two CPU samples. Short enough for a 1 s UI poll.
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
    "gpu",
    "utility",
    "mcp",
    "agent",
    "task",
    "other",
)

ROLE_LABELS: dict[str, str] = {
    "host": "基础服务",
    "electron": "Electron 主进程",
    "renderer": "渲染进程",
    "gpu": "GPU 进程",
    "utility": "Utility 进程",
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
_GPU_FLAG = re.compile(r"--type=gpu-process\b", re.IGNORECASE)
_UTILITY_FLAG = re.compile(r"--type=(?:utility|crashpad-handler|zygote)\b", re.IGNORECASE)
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
    # GPU and utility processes keep their own groups (matching Electron's
    # app.getAppMetrics roles) instead of being folded into the main process.
    if _RENDERER_FLAG.search(folded) or "renderer" in tokens:
        return "renderer"
    if _GPU_FLAG.search(folded):
        return "gpu"
    if _UTILITY_FLAG.search(folded):
        return "utility"
    if "electron" in tokens:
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


def configured_mcp_server_names() -> list[str]:
    """Names declared by the running configuration (``tools.servers``/``mcp.servers``).

    These are the servers Atlas itself launches, so their process command lines
    carry the declared name. Reading the config is best-effort: a broken file
    only leaves the attribution table without these keys.
    """
    names: set[str] = set()
    try:
        from atlas.config import get_config

        config = get_config()
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return []
    for key in ("tools.servers", "mcp.servers"):
        try:
            table = config.get(key, {})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        if not isinstance(table, Mapping):
            continue
        for raw in table:
            name = str(raw or "").strip()
            if name:
                names.add(name)
    return sorted(names, key=str.casefold)


def mcp_server_name_map(
    plugin_runtime: Any | None = None,
    configured_names: list[str] | None = None,
    *,
    plugin_keywords: Mapping[str, list[str]] | None = None,
) -> dict[str, str]:
    """Folded command-line token -> display server name.

    Sources are the configured ``tools.servers``/``mcp.servers`` tables and the
    plugin runtime's ``mcp_servers`` contributions. A plugin-namespaced server
    (``plugin:<plugin>:<server>``) contributes its tail as both key and display
    name, because the launched process only carries the short name.
    """
    table: dict[str, str] = {}

    def add(raw: str) -> None:
        name = str(raw or "").strip()
        if not name:
            return
        _prefix_owner, tail = _split_plugin_server(name)
        display = tail or name
        if len(name) >= 2:
            table.setdefault(name.casefold(), display)
        if len(display) >= 2:
            table.setdefault(display.casefold(), display)

    for name in configured_names if configured_names is not None else configured_mcp_server_names():
        add(name)
    if plugin_keywords is not None:
        for names in plugin_keywords.values():
            for name in names:
                add(name)
        return table
    contributions = getattr(plugin_runtime, "enabled_contributions", None)
    if callable(contributions):
        try:
            rows = contributions(workspace=None)
        except Exception:  # noqa: BLE001 - attribution must never break the snapshot
            rows = ()
        if isinstance(rows, (list, tuple)):
            for contribution in rows:
                if isinstance(contribution, Mapping):
                    for name in _contribution_server_names(contribution):
                        add(name)
    return table


def _attribute_mcp_servers(
    rows: list[dict[str, Any]],
    server_names: dict[str, str],
    owners: dict[str, str],
) -> None:
    """Attach ``row["mcp_server"]`` by longest case-insensitive name match.

    Every row carries the field (``None`` when unmatched). A match also fills
    ``plugin`` when the same key is a plugin contribution, so configured servers
    and plugin servers share one attribution pass.
    """
    table = sorted(server_names.items(), key=lambda item: (-len(item[0]), item[0]))
    for row in rows:
        server: str | None = None
        if table:
            haystack = f"{row.get('name') or ''} {row.get('cmdline') or ''}".casefold()
            for key, display in table:
                if key in haystack:
                    server = display
                    if row.get("plugin") is None:
                        row["plugin"] = owners.get(key)
                    break
        row["mcp_server"] = server


def aggregate_mcp_server_usage(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sum CPU/memory per named MCP server (with its owning plugin)."""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        server = row.get("mcp_server")
        if not isinstance(server, str) or not server:
            continue
        plugin = row.get("plugin") if isinstance(row.get("plugin"), str) else ""
        bucket = buckets.setdefault(
            (server, plugin),
            {"server": server, "plugin": plugin, "count": 0,
             "cpu_percent": 0.0, "memory_rss": 0, "pids": []},
        )
        bucket["count"] += 1
        bucket["cpu_percent"] += float(row.get("cpu_percent") or 0.0)
        bucket["memory_rss"] += int(row.get("memory_rss") or 0)
        pid = row.get("pid")
        if isinstance(pid, int):
            bucket["pids"].append(pid)
    return [
        {
            "server": bucket["server"],
            "plugin": bucket["plugin"] or None,
            "count": bucket["count"],
            "pids": sorted(bucket["pids"]),
            "cpu_percent": round(bucket["cpu_percent"], 1),
            "memory_rss": bucket["memory_rss"],
        }
        for _, bucket in sorted(buckets.items(), key=lambda item: (item[0][0].casefold(), item[0][1]))
    ]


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
            # Filled by the MCP-server pass: the configured/declared server name
            # whose command line token matched, or None.
            "mcp_server": None,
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


def _normalize_cpu_percent(rows: list[dict[str, Any]], logical_cpus: int) -> None:
    """Express psutil's per-core process CPU as a share of the whole machine.

    ``psutil.Process.cpu_percent`` returns 100 for one saturated core, so a
    four-core helper can report 400%. The system card is ``psutil.cpu_percent``
    (already 0–100 for the machine), and ZCode's resource manager normalizes
    the same way. Dividing keeps row/group/total percentages comparable to the
    system figure and to Electron's machine-level CPU.
    """
    divisor = logical_cpus if logical_cpus > 0 else 1
    if divisor == 1:
        return
    for row in rows:
        value = row.get("cpu_percent")
        if value is None:
            continue
        row["cpu_percent"] = round(max(0.0, float(value)) / divisor, 1)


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
    logical_cpus = psutil.cpu_count(logical=True) or 0
    _read_final_samples(sampled)
    _normalize_cpu_percent(rows, logical_cpus)

    owners, keywords = plugin_mcp_owner_maps(plugin_runtime)
    _attribute_plugin_owners(rows, owners)
    _attribute_mcp_servers(
        rows,
        mcp_server_name_map(configured_names=None, plugin_keywords=keywords),
        owners,
    )

    virtual = psutil.virtual_memory()

    rows.sort(key=lambda row: (_ROLE_INDEX.get(str(row["role"]), len(ROLE_ORDER)), int(row["pid"])))
    groups, totals = _group_rows(rows)
    plugins = aggregate_plugin_usage(rows)
    mcp_servers = aggregate_mcp_server_usage(rows)

    self_row = next((row for row in rows if row["pid"] == self_pid), None)
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "sample_seconds": SAMPLE_SECONDS,
        "scope": "local_process_tree",
        "remote_sampled": False,
        # Process, group and total CPU percentages are normalized to 0–100 for
        # the whole machine, matching `system.cpu_percent`.
        "cpu_scale": "whole_machine",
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
        "mcp_servers": mcp_servers,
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


# ---------------------------------------------------------------------------
# Storage (disk footprint by known data category)
# ---------------------------------------------------------------------------

#: A storage walk stops at whichever bound is hit first; the affected category
#: (and the global total) is flagged ``truncated`` instead of lying about a
#: complete count. 50k stat calls and a 5 s wall-clock budget keep the endpoint
#: responsive on a machine whose data root is a whole repository checkout.
STORAGE_MAX_FILES = 50_000
STORAGE_MAX_DEPTH = 12
STORAGE_DEADLINE_SECONDS = 5.0

#: SQLite WAL/SHM/journal files are transient; their bytes are reported under
#: the dedicated ``sqlite`` category so ``data`` describes durable files.
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

#: Known DATA_ROOT-relative roots per category, in display order. Only roots
#: that exist are reported. Nested roots (``data/logs``, ``engine/browser-profile``,
#: …) are claimed by their category, so the parent walk does not count them
#: twice. ``sqlite`` is derived from the ``data`` walk and is appended last.
_STORAGE_CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("engine", ("engine",)),
    ("data", ("data",)),
    ("logs", ("data/logs", "logs")),
    ("cache", ("cache", "data/cache")),
    ("artifacts", ("artifacts", "data/artifacts")),
    ("backups", ("data/backup", "backups")),
    ("browser", ("engine/browser-profile", "data/browser", "browser")),
    ("office", ("data/office", "office")),
    ("upstream", ("data/upstream",)),
)

_STORAGE_SCAN_ORDER: tuple[str, ...] = tuple(
    category for category, _roots in _STORAGE_CATEGORIES
    if category not in {"data", "upstream"}
) + ("data", "upstream")


def _data_root() -> Path:
    """Resolve DATA_ROOT at request time so tests can point it at a temp dir."""
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT)


def _normalized(path: Path) -> str:
    """Case-normalized absolute path for set membership, never resolving links."""
    return os.path.normcase(os.path.abspath(str(path)))


class _StorageBudget:
    """Shared file/time budget for one storage snapshot."""

    __slots__ = ("files", "max_files", "deadline", "exhausted")

    def __init__(self, max_files: int, deadline_seconds: float) -> None:
        self.max_files = max(0, int(max_files))
        self.files = 0
        self.deadline = time.monotonic() + max(0.0, float(deadline_seconds))
        self.exhausted = False

    def stop(self) -> bool:
        """Whether the walk must stop before counting the next entry."""
        if self.exhausted or self.files >= self.max_files:
            self.exhausted = True
            return True
        return time.monotonic() >= self.deadline

    def consume(self) -> None:
        self.files += 1
        if self.files >= self.max_files:
            self.exhausted = True


def _category_root(base: Path, relative: str) -> Path | None:
    """An existing, real directory for ``base / relative``; ``None`` otherwise.

    A symlinked root is not followed: the panel must not count a directory that
    lives outside DATA_ROOT (or duplicate a target shared between categories).
    """
    candidate = base.joinpath(*relative.split("/"))
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return None
    except OSError:
        return None
    return candidate


def _is_reparse_entry(entry: os.DirEntry[str]) -> bool:
    """Symlink or Windows junction: never descend, never count its target.

    Junctions are directory reparse points that ``is_symlink()`` does not
    report; following one would attribute files outside DATA_ROOT to Atlas.
    """
    try:
        if entry.is_symlink():
            return True
        probe = getattr(entry, "is_junction", None)
        return bool(probe()) if callable(probe) else False
    except OSError:
        return True


def _scan_tree(
    root: Path,
    *,
    category: str,
    claims: Mapping[str, str],
    budget: _StorageBudget,
    sidecar: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Walk one category root without following symlinks or reading contents.

    Returns ``{"bytes", "file_count", "truncated"}``. Directories claimed by a
    different category are skipped, and files with a SQLite sidecar suffix are
    accumulated into *sidecar* (when provided) instead of this category.
    """
    state = {"bytes": 0, "file_count": 0, "truncated": False}
    stack: list[tuple[Path, int]] = [(root, 0)]

    while stack:
        if budget.stop():
            state["truncated"] = True
            break
        directory, depth = stack.pop()
        try:
            entries = os.scandir(directory)
        except OSError:
            # An unreadable directory makes the count incomplete.
            state["truncated"] = True
            continue
        try:
            with entries as scanned:
                for entry in scanned:
                    if budget.stop():
                        state["truncated"] = True
                        break
                    try:
                        if _is_reparse_entry(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth >= STORAGE_MAX_DEPTH:
                                state["truncated"] = True
                                continue
                            path = Path(entry.path)
                            owner = claims.get(_normalized(path))
                            if owner is not None and owner != category:
                                continue
                            stack.append((path, depth + 1))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        budget.consume()
                        size = int(entry.stat(follow_symlinks=False).st_size)
                    except OSError:
                        continue
                    if sidecar is not None and entry.name.endswith(_SQLITE_SIDECAR_SUFFIXES):
                        sidecar["bytes"] += size
                        sidecar["file_count"] += 1
                        continue
                    state["bytes"] += size
                    state["file_count"] += 1
        except OSError:
            state["truncated"] = True
    return state


def _empty_storage_snapshot() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "categories": [],
        "total": {"bytes": 0, "file_count": 0, "truncated": False},
        "disk": None,
        # Absolute roots are only returned to the local panel so it can ask the
        # desktop shell to reveal a category folder. No file contents are read.
        "locations": {},
        "clearable": [],
        "limits": {
            "max_files": STORAGE_MAX_FILES,
            "max_depth": STORAGE_MAX_DEPTH,
            "deadline_seconds": STORAGE_DEADLINE_SECONDS,
        },
    }


def _disk_usage(root: Path) -> dict[str, Any] | None:
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return None
    total = int(usage.total)
    free = int(usage.free)
    used = int(usage.used)
    return {
        "total_bytes": total,
        "free_bytes": free,
        "used_bytes": used,
        # Free percent is what the panel's remaining-space bar shows; used is
        # provided too so a caller can render either convention.
        "free_percent": round(free / total * 100, 1) if total > 0 else None,
        "used_percent": round(used / total * 100, 1) if total > 0 else None,
    }


def build_storage_snapshot(
    root: Path | str | None = None,
    *,
    max_files: int = STORAGE_MAX_FILES,
    deadline_seconds: float = STORAGE_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """Size the known DATA_ROOT categories, bounded and without file reads.

    Categories are exclusive: a nested root claimed by another category (logs,
    backups, upstream, the browser profile, …) is skipped by the parent walk, so
    ``total`` is the sum of the rows rather than a double count. Only directories
    that really exist appear; an empty DATA_ROOT yields an empty list.
    """
    from atlas.config import DATA_ROOT

    base = Path(root if root is not None else DATA_ROOT)
    snapshot = _empty_storage_snapshot()
    snapshot["limits"] = {
        "max_files": max_files,
        "max_depth": STORAGE_MAX_DEPTH,
        "deadline_seconds": deadline_seconds,
    }
    try:
        if not base.is_dir():
            return snapshot
    except OSError:
        return snapshot

    roots: dict[str, list[Path]] = {}
    for category, relatives in _STORAGE_CATEGORIES:
        existing = [path for relative in relatives if (path := _category_root(base, relative))]
        if existing:
            roots[category] = existing
    if not roots:
        snapshot["disk"] = _disk_usage(base)
        return snapshot

    snapshot["locations"] = {
        category: str(paths[0]) for category, paths in roots.items()
    }
    # Only the regenerable cache category may be cleared; the panel calls the
    # existing maintenance clear endpoint, so no new destructive route exists.
    snapshot["clearable"] = ["cache"] if "cache" in roots else []

    claims: dict[str, str] = {}
    for category, paths in roots.items():
        for path in paths:
            claims[_normalized(path)] = category

    budget = _StorageBudget(max_files, deadline_seconds)
    sidecar = {"bytes": 0, "file_count": 0}
    rows: dict[str, dict[str, Any]] = {}
    data_truncated = False
    for category in _STORAGE_SCAN_ORDER:
        if category not in roots:
            continue
        stats = {"bytes": 0, "file_count": 0, "truncated": False}
        for path in roots[category]:
            part = _scan_tree(
                path,
                category=category,
                claims=claims,
                budget=budget,
                # Sidecars are separated only inside ``data``; elsewhere they
                # belong to the category that owns the directory.
                sidecar=sidecar if category == "data" else None,
            )
            stats["bytes"] += part["bytes"]
            stats["file_count"] += part["file_count"]
            stats["truncated"] = stats["truncated"] or part["truncated"]
        rows[category] = stats
        if category == "data":
            data_truncated = stats["truncated"]

    categories = [
        {"id": category, **rows[category]}
        for category, _relatives in _STORAGE_CATEGORIES
        if category in rows
    ]
    if sidecar["file_count"] or sidecar["bytes"]:
        # Bytes claimed by WAL/SHM still exist on disk; keeping them in the
        # total makes the sum match `du` while `data` stays the durable view.
        categories.append({
            "id": "sqlite",
            "bytes": sidecar["bytes"],
            "file_count": sidecar["file_count"],
            "truncated": data_truncated,
        })

    total_bytes = sum(int(row["bytes"]) for row in categories)
    total_files = sum(int(row["file_count"]) for row in categories)
    snapshot["categories"] = categories
    snapshot["total"] = {
        "bytes": total_bytes,
        "file_count": total_files,
        "truncated": any(bool(row["truncated"]) for row in categories),
    }
    snapshot["disk"] = _disk_usage(base)
    return snapshot


@router.get("/api/resources/storage")
def get_resources_storage() -> dict[str, Any]:
    """Known DATA_ROOT categories with byte/file counts and disk headroom.

    Declared ``def`` so the bounded directory walk runs in FastAPI's worker
    pool. Any unexpected failure degrades to the empty shape instead of a 500:
    a storage panel without numbers is preferable to a broken sheet.
    """
    try:
        return build_storage_snapshot()
    except Exception:  # noqa: BLE001 - the panel must render an empty state, not a 500
        log.warning("resources.storage_snapshot_failed", exc_info=True)
        return _empty_storage_snapshot()


# ---------------------------------------------------------------------------
# Network (interface counters and local connection aggregates)
# ---------------------------------------------------------------------------

#: One short interval between the two counter reads yields a real rate. 0.2 s is
#: below the panel's poll cadence yet long enough for a stable delta.
NETWORK_SAMPLE_SECONDS = 0.2

#: The process table is a "top" list; the panel never needs every socket owner.
NETWORK_TOP_PROCESSES = 10

#: Resolving a name/role costs a process lookup. Connections beyond this many
#: distinct PIDs are still counted, just attributed to ``other``.
NETWORK_PID_LOOKUP_LIMIT = 200

_ZERO_COUNTERS = {"bytes_sent": 0, "bytes_recv": 0, "packets_sent": 0, "packets_recv": 0}


def _io_counters(per_interface: bool = False) -> Any:
    try:
        return psutil.net_io_counters(pernic=per_interface)
    except _PSUTIL_ERRORS:
        return None


def _io_row(first: Any, second: Any, elapsed: float) -> dict[str, Any] | None:
    if second is None:
        return None
    row = {
        "bytes_sent": int(getattr(second, "bytes_sent", 0) or 0),
        "bytes_recv": int(getattr(second, "bytes_recv", 0) or 0),
        "packets_sent": int(getattr(second, "packets_sent", 0) or 0),
        "packets_recv": int(getattr(second, "packets_recv", 0) or 0),
        "send_bytes_per_sec": None,
        "recv_bytes_per_sec": None,
    }
    if first is not None and elapsed > 0:
        sent = int(getattr(second, "bytes_sent", 0) or 0) - int(getattr(first, "bytes_sent", 0) or 0)
        recv = int(getattr(second, "bytes_recv", 0) or 0) - int(getattr(first, "bytes_recv", 0) or 0)
        # Counters reset on adapter re-enable; a negative delta is not a rate.
        row["send_bytes_per_sec"] = round(max(0, sent) / elapsed, 1)
        row["recv_bytes_per_sec"] = round(max(0, recv) / elapsed, 1)
    return row


def _empty_network_snapshot(reason: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "sample_seconds": NETWORK_SAMPLE_SECONDS,
        "io": {"available": False, "total": None, "interfaces": []},
        "connections": {
            "available": False,
            "total": 0,
            "unattributed": 0,
            "statuses": [],
            "processes": [],
            "by_role": [],
        },
        "reason": reason,
    }


def _process_identity(pid: int, self_pid: int) -> tuple[str, str]:
    """Best-effort ``(name, role)`` for a socket owner; never raises."""
    try:
        process = psutil.Process(pid)
        with process.oneshot():
            name = str(process.name() or "")
            cmdline = _display_cmdline(list(process.cmdline() or []))
    except _PSUTIL_ERRORS:
        return "", "other"
    return name, classify_process_role(name, cmdline, pid=pid, self_pid=self_pid)


def _connection_rows() -> list[Any] | None:
    try:
        return list(psutil.net_connections(kind="inet"))
    except _PSUTIL_ERRORS:
        return None


def _connections_snapshot(rows: list[Any] | None) -> dict[str, Any]:
    """Aggregate ``inet`` sockets by status, role and owning process.

    Addresses are deliberately not returned: the panel only needs counts, and
    peer IPs are private data that belongs on the machine, not in a response.
    """
    empty = {
        "available": rows is not None,
        "total": 0,
        "unattributed": 0,
        "statuses": [],
        "processes": [],
        "by_role": [],
    }
    if rows is None:
        return empty

    # psutil may report the same socket twice (dup'ed fd); dedupe identity only.
    seen: set[tuple[Any, ...]] = set()
    unique: list[Any] = []
    for connection in rows:
        key = (
            getattr(connection, "family", None),
            getattr(connection, "type", None),
            getattr(connection, "laddr", None),
            getattr(connection, "raddr", None),
            getattr(connection, "status", None),
            getattr(connection, "pid", None),
        )
        try:
            if key in seen:
                continue
            seen.add(key)
        except TypeError:
            pass
        unique.append(connection)

    status_counts: dict[str, int] = {}
    per_pid: dict[int, dict[str, int]] = {}
    self_pid = os.getpid()
    for connection in unique:
        status = str(getattr(connection, "status", "") or "NONE")
        status_counts[status] = status_counts.get(status, 0) + 1
        pid = getattr(connection, "pid", None)
        if not isinstance(pid, int) or pid <= 0:
            continue
        bucket = per_pid.setdefault(pid, {"connections": 0, "established": 0, "listen": 0})
        bucket["connections"] += 1
        if status == "ESTABLISHED":
            bucket["established"] += 1
        elif status == "LISTEN":
            bucket["listen"] += 1

    identities: dict[int, tuple[str, str]] = {}
    role_counts: dict[str, int] = {}
    for index, pid in enumerate(per_pid):
        if index < NETWORK_PID_LOOKUP_LIMIT:
            identity = _process_identity(pid, self_pid)
        else:
            identity = ("", "other")
        identities[pid] = identity
        role_counts[identity[1]] = role_counts.get(identity[1], 0) + per_pid[pid]["connections"]

    processes = [
        {
            "pid": pid,
            "name": identities[pid][0],
            "role": identities[pid][1],
            **bucket,
        }
        for pid, bucket in per_pid.items()
    ]
    processes.sort(key=lambda row: (-row["connections"], (row["name"] or "").casefold(), row["pid"]))
    processes = processes[:NETWORK_TOP_PROCESSES]

    return {
        "available": True,
        "total": len(unique),
        "unattributed": len(unique) - sum(bucket["connections"] for bucket in per_pid.values()),
        "statuses": [
            {"status": status, "count": count}
            for status, count in sorted(status_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "processes": processes,
        "by_role": [
            {"role": role, "count": count}
            for role, count in sorted(
                role_counts.items(),
                key=lambda item: (_ROLE_INDEX.get(item[0], len(ROLE_ORDER)), -item[1], item[0]),
            )
        ],
    }


def build_network_snapshot(*, sample_seconds: float = NETWORK_SAMPLE_SECONDS) -> dict[str, Any]:
    """Two-pass interface counters plus deduped connection aggregates.

    Never raises for permission failures: an unreadable connection table yields
    ``connections.available = False`` with zeros, matching an OS where psutil
    may only see its own sockets.
    """
    started = time.perf_counter()
    first_total = _io_counters()
    first_nics = _io_counters(per_interface=True)
    if sample_seconds > 0:
        time.sleep(min(1.0, float(sample_seconds)))
    second_total = _io_counters()
    second_nics = _io_counters(per_interface=True)
    # perf_counter (not monotonic) because Windows' monotonic clock can be
    # coarse enough that two adjacent reads measure as exactly zero seconds.
    elapsed = time.perf_counter() - started

    io_available = second_total is not None
    interfaces: list[dict[str, Any]] = []
    if isinstance(second_nics, Mapping):
        first_map = first_nics if isinstance(first_nics, Mapping) else {}
        for name in sorted(second_nics):
            row = _io_row(first_map.get(name), second_nics.get(name), elapsed)
            if row is not None:
                interfaces.append({"name": str(name), **row})

    snapshot = _empty_network_snapshot()
    snapshot["generated_at"] = datetime.now(UTC).isoformat()
    snapshot["sample_seconds"] = sample_seconds
    snapshot["io"] = {
        "available": io_available,
        "total": _io_row(first_total, second_total, elapsed),
        "interfaces": interfaces,
    }
    snapshot["connections"] = _connections_snapshot(_connection_rows())
    snapshot.pop("reason", None)
    return snapshot


@router.get("/api/resources/network")
def get_resources_network() -> dict[str, Any]:
    """Local interface throughput and aggregated socket ownership counts.

    Declared ``def`` because the two counter samples sleep briefly; FastAPI
    keeps that off the event loop. No address is returned, and a permission
    failure is an empty structure rather than an error.
    """
    try:
        return build_network_snapshot()
    except Exception:  # noqa: BLE001 - the panel must render an empty state, not a 500
        log.warning("resources.network_snapshot_failed", exc_info=True)
        return _empty_network_snapshot(reason="unavailable")


# ---------------------------------------------------------------------------
# Requests (live + recently completed HTTP/WS requests)
# ---------------------------------------------------------------------------


@router.get("/api/resources/requests")
def get_resources_requests(limit: int = 100) -> dict[str, Any]:
    """Bounded live request list recorded by ``AccessLogMiddleware``.

    Query strings are already redacted at record time and headers are reduced
    to origin/content-type/user-agent; this endpoint only reads the in-memory
    ring, so it never touches the process table or the filesystem.
    """
    try:
        return snapshot_requests(limit=min(200, max(1, int(limit))))
    except (TypeError, ValueError):
        return snapshot_requests()
