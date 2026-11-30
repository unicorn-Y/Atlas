"""Introspection provider: the Atlas catalog.

Atlas's surfaces are declared in a handful of registries — routers in
``application.py``, services on :class:`AppServices`, tools in the engine
registry, events in ``event_names.py``, channels in ``channels.catalog``,
commands in ``runtime.command_registry``, capabilities in
``evolution.capability_diff`` and so on. The problem this provider solves is the
one every feature change used to start with: grepping the whole repository to
find out what exists and which file owns it.

The answer here is deliberately *not* a second list maintained by hand. Each
section is collected from the subsystem that already owns the truth, using the
same helpers the narrower introspection providers expose. The provider is
read-only: it never returns configuration values, never calls a tool/handler,
and never mutates a service.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from atlas.introspect.registry import Context, Method, Provider, object_schema

log = structlog.get_logger(__name__)

_SCHEMA_VERSION = 1
_DESCRIPTION_LIMIT = 200

#: ``catalog.py`` lives at ``<repo>/core/atlas/introspect/providers/catalog.py``.
_REPO_ROOT = Path(__file__).resolve().parents[4]


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _relative(path: str | Path) -> str:
    """Return a repository-relative path when possible, otherwise the original."""
    try:
        return Path(path).resolve().relative_to(_REPO_ROOT).as_posix()
    except (OSError, ValueError, TypeError):
        return str(path)


def _module_file(module: str) -> str:
    """Best-effort source file for an imported module name."""
    loaded = sys.modules.get(module)
    filename = getattr(loaded, "__file__", None)
    return _relative(filename) if filename else ""


def _text(value: Any, *, limit: int = _DESCRIPTION_LIMIT) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _entry(
    kind: str,
    name: Any,
    *,
    group: str = "",
    description: Any = "",
    location: str = "",
    status: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One normalized index row shared by every section."""
    return {
        "kind": kind,
        "name": _text(name),
        "group": _text(group),
        "description": _text(description),
        "location": str(location or ""),
        "status": _text(status, limit=64),
        "meta": dict(meta or {}),
    }


# ---------------------------------------------------------------------------
# Collectors — each one delegates to the subsystem that owns the truth
# ---------------------------------------------------------------------------


def _collect_views(_ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Views are rendered from the frontend navigation registry.

    The backend cannot enumerate React components without parsing the bundle,
    so this section intentionally carries metadata only; the settings panel
    fills the entries from ``NAV`` / ``MORE_NAV`` at render time.
    """
    return [], {
        "status": "frontend",
        "note": "条目由前端按 Sidebar.tsx 的 NAV / MORE_NAV 注册表生成。",
    }


def _collect_settings(_ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return [], {
        "status": "frontend",
        "note": "条目由前端按 App.tsx 的 SETTINGS_NAV / SETTINGS_GROUPS 注册表生成。",
    }


def _collect_shortcuts(_ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    return [], {
        "status": "frontend",
        "note": "条目由前端按 services/shortcuts.ts 的 SHORTCUTS 注册表生成。",
    }


def _collect_capabilities(_ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.evolution.capability_diff import CAPABILITY_MAP

    entries = [
        _entry(
            "capability",
            f"{row.get('id', '')} {row.get('name', '')}".strip(),
            group="能力矩阵",
            description=row.get("impl", ""),
            location=", ".join(str(item) for item in (row.get("paths") or [])),
            status=str(row.get("state") or ""),
            meta={"id": row.get("id"), "keywords": list(row.get("keywords") or [])},
        )
        for row in CAPABILITY_MAP
    ]
    return entries, {"status": "ok", "note": ""}


def _collect_routes(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Group mounted routes by endpoint module — the router file to edit."""
    from atlas.introspect.providers import handlers

    if ctx.app is None:
        return [], {"status": "unavailable", "note": "当前进程没有 FastAPI app，路由表不可用。"}

    grouped: dict[str, dict[str, Any]] = {}
    for row in handlers._route_rows(ctx):
        module = str(row.get("module") or "(unknown)")
        bucket = grouped.setdefault(module, {"routes": 0, "methods": set(), "paths": set()})
        bucket["routes"] += 1
        if row.get("method"):
            bucket["methods"].add(str(row["method"]))
        if row.get("path"):
            bucket["paths"].add(str(row["path"]))

    entries: list[dict[str, Any]] = []
    for module, bucket in sorted(grouped.items()):
        methods = sorted(bucket["methods"])
        examples = sorted(bucket["paths"])
        description = f"{bucket['routes']} 条路由"
        if methods:
            description += f" · {', '.join(methods)}"
        if examples:
            description += f" · 例：{examples[0]}"
        entries.append(
            _entry(
                "route",
                module,
                group="API 路由模块",
                description=description,
                location=_module_file(module) or "core/atlas/api/",
                status="mounted",
                meta={"routes": bucket["routes"], "methods": methods},
            )
        )
    return entries, {"status": "ok", "note": ""}


def _collect_services(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import services as provider

    if ctx.services is None:
        return [], {
            "status": "unavailable",
            "note": "当前应用没有 AppServices 容器，服务图谱不可用。",
        }

    payload = provider._list_services(ctx, {})
    if payload.get("status") == "unavailable":
        return [], {"status": "unavailable", "note": payload.get("error", "服务图谱不可用。")}

    entries: list[dict[str, Any]] = []
    for row in payload.get("services", []):
        name = str(row.get("name") or "")
        bound = bool(row.get("bound"))
        detail = provider._describe_value(getattr(ctx.services, name, None)) if bound else {}
        entries.append(
            _entry(
                "service",
                name,
                group="已绑定" if bound else "未绑定",
                description=detail.get("type") or row.get("type") or "None",
                location="core/atlas/api/app_services.py",
                status="bound" if bound else "unbound",
                meta={
                    "type": detail.get("type") or row.get("type"),
                    "module": detail.get("module", ""),
                    "method_count": detail.get("method_count", 0),
                },
            )
        )
    return entries, {"status": "ok", "note": ""}


def _collect_tools(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import tools as provider

    payload = provider._list_tools(ctx, {"limit": 10_000})
    entries = [
        _entry(
            "tool",
            row.get("name", ""),
            group=str(row.get("toolset") or ""),
            description=row.get("description", ""),
            location="core/atlas/engine/tools/",
            status="exposed" if row.get("exposed") else "hidden",
            meta={
                "gated": bool(row.get("gated")),
                "is_async": bool(row.get("is_async")),
                "requires_env": list(row.get("requires_env") or []),
            },
        )
        for row in payload.get("tools", [])
    ]
    return entries, {"status": "ok", "note": ""}


def _collect_events(_ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import events as provider

    payload = provider._list_events(_ctx, {})
    entries = [
        _entry(
            "event",
            row.get("event", ""),
            group=str(row.get("channel") or ""),
            description=f"{row.get('channel', '')} 事件",
            location="core/atlas/api/event_names.py",
            status=str(row.get("channel") or ""),
        )
        for row in payload.get("events", [])
    ]
    return entries, {"status": "ok", "note": ""}


def _collect_skills(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import skills as provider

    payload = provider._list(ctx, {})
    entries = [
        _entry(
            "skill",
            row.get("name", ""),
            group=str(row.get("category") or ""),
            description=row.get("description", ""),
            location=str(row.get("source") or "skills/"),
            status="installed",
        )
        for row in payload.get("skills", [])
    ]
    note = str(payload.get("note") or payload.get("error") or "")
    status = "unavailable" if payload.get("note") else ("error" if payload.get("error") else "ok")
    return entries, {"status": status, "note": note}


def _collect_config(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import config as provider

    # Values are deliberately excluded: key names are enough to navigate the
    # config surface, and this guarantees no secret can leak through the index.
    payload = provider._list_keys(ctx, {"include_values": False})
    entries = [
        _entry(
            "config",
            row.get("key", ""),
            group=str(row.get("key") or "").split(".", 1)[0],
            description="生效配置键",
            location="config/atlas.toml",
            status="effective",
        )
        for row in payload.get("keys", [])
    ]
    return entries, {"status": "ok", "note": ""}


def _collect_models(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import models as provider

    payload = provider._models(ctx, {})
    entries: list[dict[str, Any]] = []
    for row in payload.get("models", []):
        if not isinstance(row, dict):
            continue
        model_id = str(row.get("id") or row.get("name") or "")
        entries.append(
            _entry(
                "model",
                model_id,
                group=str(row.get("provider") or ""),
                description=str(row.get("name") or model_id),
                location="config/atlas.toml",
                status="ready" if row.get("api_key_configured") else "missing_key",
                meta={"id": model_id},
            )
        )
    note = str(payload.get("note") or payload.get("error") or "")
    status = "unavailable" if payload.get("note") else ("error" if payload.get("error") else "ok")
    return entries, {"status": status, "note": note}


def _collect_channels(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.channels.catalog import list_channels

    manager = getattr(ctx.services, "channel_manager", None) if ctx.services else None
    registered = {
        str(key) for key in (getattr(manager, "registry", {}) or {})
    } if manager is not None else set()

    entries: list[dict[str, Any]] = []
    for row in list_channels():
        channel_id = str(row.get("id") or "")
        status = "registered" if channel_id in registered else str(row.get("status") or "")
        entries.append(
            _entry(
                "channel",
                row.get("label") or channel_id,
                group=str(row.get("status") or ""),
                description=row.get("setup", ""),
                location="core/atlas/channels/catalog.py",
                status=status,
                meta={
                    "id": channel_id,
                    "inbound": bool(row.get("inbound")),
                    "outbound": bool(row.get("outbound")),
                    "credentials": list(row.get("credentials") or []),
                },
            )
        )
    return entries, {"status": "ok", "note": ""}


def _collect_commands(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.runtime.command_registry import COMMAND_REGISTRY

    entries: list[dict[str, Any]] = [
        _entry(
            "command",
            spec.name,
            group="/".join(sorted(spec.surfaces)) or spec.category,
            description=spec.summary,
            location="core/atlas/runtime/command_registry.py",
            status="builtin",
            meta={"aliases": list(spec.aliases), "usage": spec.usage, "category": spec.category},
        )
        for spec in COMMAND_REGISTRY
    ]

    registry = getattr(ctx.services, "slash_command_registry", None) if ctx.services else None
    lister = getattr(registry, "list", None)
    if callable(lister):
        try:
            plugin_commands = list(lister())
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RuntimeError,
            ImportError,
        ):
            plugin_commands = []
        for row in plugin_commands:
            entries.append(
                _entry(
                    "command",
                    f"/{row.get('name', '')}",
                    group="插件命令",
                    description=row.get("description", ""),
                    location="core/atlas/runtime/commands.py",
                    status="registered",
                )
            )
    return entries, {"status": "ok", "note": ""}


def _collect_startup(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.api.startup_components import COMPONENT_NAMES

    startup = getattr(ctx.services, "startup", None) if ctx.services else None
    state_reader = getattr(startup, "state", None)
    entries: list[dict[str, Any]] = []
    for name in COMPONENT_NAMES:
        status = "declared"
        if callable(state_reader):
            try:
                status = str(state_reader(name) or "declared")
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
                status = "unknown"
        entries.append(
            _entry(
                "startup",
                name,
                group="延迟启动组件",
                description="启动后异步就绪的组件",
                location="core/atlas/api/startup_components.py",
                status=status,
            )
        )
    return entries, {"status": "ok", "note": ""}


def _collect_paths(ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from atlas.introspect.providers import config as provider

    payload = provider._paths(ctx, {})
    entries: list[dict[str, Any]] = []
    for key, value in payload.items():
        if isinstance(value, dict):
            for sub_key, sub_value in value.items():
                entries.append(
                    _entry(
                        "path",
                        f"{key}.{sub_key}",
                        group="数据与配置路径",
                        description=sub_value,
                        location="",
                        status="",
                    )
                )
        elif isinstance(value, (str, int, float, bool)):
            entries.append(
                _entry(
                    "path",
                    key,
                    group="数据与配置路径",
                    description=value,
                    location="",
                    status="",
                )
            )
    return entries, {"status": "ok", "note": ""}


# ---------------------------------------------------------------------------
# Section definitions — order is the presentation order in the settings panel
# ---------------------------------------------------------------------------

_SECTION_SPECS: tuple[dict[str, Any], ...] = (
    {
        "kind": "view",
        "title": "主界面页面",
        "group": "产品界面",
        "source": "frontend/src/renderer/shell/Sidebar.tsx",
        "how_to_add": [
            "在 frontend/src/renderer/shell/Sidebar.tsx 的 NAV 或 MORE_NAV 里加 view",
            "在 frontend/src/renderer/pages/ 下实现页面组件",
            "在 frontend/src/renderer/App.tsx 的 view 分支里渲染该组件",
        ],
    },
    {
        "kind": "settings",
        "title": "设置面板",
        "group": "产品界面",
        "source": "frontend/src/renderer/App.tsx",
        "how_to_add": [
            "在 App.tsx 的 SheetPane 与 SETTINGS_NAV 里加 id 和搜索关键词",
            "把 id 加进 SETTINGS_GROUPS 的某个分组",
            "在设置内容区加 {sheet === 'id'} 分支，并新建 components/settings 面板",
            "如需 atlas://settings/<id> 深链，同步 shared/ipc.ts 与 "
            "main/lifecycle/deepLinkQueue.ts",
        ],
    },
    {
        "kind": "shortcut",
        "title": "键盘快捷键",
        "group": "产品界面",
        "source": "frontend/src/renderer/services/shortcuts.ts",
        "how_to_add": [
            "在 frontend/src/renderer/services/shortcuts.ts 的 SHORTCUTS 里加 action、label、combo",
            "在键盘处理处消费对应 action；设置页会自动列出默认组合键",
        ],
    },
    {
        "kind": "capability",
        "title": "能力矩阵",
        "group": "产品能力",
        "source": "core/atlas/evolution/capability_diff.py",
        "how_to_add": [
            "在 CAPABILITY_MAP 里新增或更新能力行（id/name/state/impl/keywords/paths）",
            "同步 docs/plan/CORE-PARITY.md 的能力台账",
        ],
    },
    {
        "kind": "route",
        "title": "后端 API 路由",
        "group": "工程能力",
        "source": "core/atlas/api/application.py",
        "how_to_add": [
            "新建 core/atlas/api/<name>_router.py 并导出 router",
            "在 core/atlas/api/application.py 顶部 import，并加入 include_router 元组",
            "跑自省 handlers.shadowed / handlers.orphaned 检查重复或漏挂载",
        ],
    },
    {
        "kind": "service",
        "title": "应用服务",
        "group": "工程能力",
        "source": "core/atlas/api/app_services.py",
        "how_to_add": [
            "在 AppServices 里加字段（默认 None）",
            "在 core/atlas/server.py 的 lifespan 里绑定真实实例",
            "跑自省 services.unbound 确认没有留下未接线字段",
        ],
    },
    {
        "kind": "tool",
        "title": "已注册工具",
        "group": "工程能力",
        "source": "core/atlas/engine/tools/registry.py",
        "how_to_add": [
            "在对应 tool 模块里用 ToolRegistry.register 注册工具",
            "补 toolset 定义与依赖门（check_fn / requires_env）",
            "跑自省 tools.hidden 检查注册了但模型看不到的工具",
        ],
    },
    {
        "kind": "event",
        "title": "桌面事件",
        "group": "工程能力",
        "source": "core/atlas/api/event_names.py",
        "how_to_add": [
            "在 core/atlas/api/event_names.py 的 DESKTOP_EVENTS 里加事件名",
            "同步 frontend/src/renderer/services/runtimeEvents.ts 的 known 集合",
            "同步 frontend/src/types/runtime.ts 的 AgentEventType",
        ],
    },
    {
        "kind": "skill",
        "title": "已安装技能",
        "group": "工程能力",
        "source": "skills/",
        "how_to_add": [
            "在 skills/<name>/SKILL.md 编写技能说明与流程",
            "外部技能会先进入安全复核；运行时会自动发现",
        ],
    },
    {
        "kind": "config",
        "title": "配置键",
        "group": "工程能力",
        "source": "config/atlas.toml",
        "how_to_add": [
            "在 core/atlas/config.py 或对应配置模型里声明默认值",
            "同步 config/atlas.example.toml 的示例（永远不要提交真实密钥）",
        ],
    },
    {
        "kind": "model",
        "title": "模型",
        "group": "工程能力",
        "source": "config/atlas.toml",
        "how_to_add": [
            "在 设置 → 模型与服务 里添加模型和服务商凭据",
            "或编辑 config/atlas.toml 的 models.custom 条目",
        ],
    },
    {
        "kind": "channel",
        "title": "渠道",
        "group": "工程能力",
        "source": "core/atlas/channels/catalog.py",
        "how_to_add": [
            "在 core/atlas/channels/catalog.py 的 CHANNEL_CATALOG 里登记能力与凭据",
            "实现适配器并在 ChannelManager.register_channel 注册",
            "在 设置 → Gateway 与渠道账号 配置账号",
        ],
    },
    {
        "kind": "command",
        "title": "命令",
        "group": "工程能力",
        "source": "core/atlas/runtime/command_registry.py",
        "how_to_add": [
            "CLI/ACP/渠道命令：在 COMMAND_REGISTRY 里加 CommandSpec，"
            "并跑 scripts/check_command_parity.py",
            "插件命令：用 services.slash_command_registry.register() 注册",
        ],
    },
    {
        "kind": "startup",
        "title": "延迟启动组件",
        "group": "工程能力",
        "source": "core/atlas/api/startup_components.py",
        "how_to_add": [
            "在 COMPONENT_NAMES 里加组件名",
            "在 core/atlas/api/deferred_startup.py 里标记 starting / ready / failed",
        ],
    },
    {
        "kind": "path",
        "title": "数据与配置路径",
        "group": "工程能力",
        "source": "atlas.config",
        "how_to_add": [
            "路径由 core/atlas/config.py 的 PROJECT_ROOT / DATA_ROOT / CONFIG_PATH 派生",
            "新增数据目录时同步配置模块与 .gitignore",
        ],
    },
)

_COLLECTORS: dict[str, Callable[[Context], tuple[list[dict[str, Any]], dict[str, Any]]]] = {
    "view": _collect_views,
    "settings": _collect_settings,
    "shortcut": _collect_shortcuts,
    "capability": _collect_capabilities,
    "route": _collect_routes,
    "service": _collect_services,
    "tool": _collect_tools,
    "event": _collect_events,
    "skill": _collect_skills,
    "config": _collect_config,
    "model": _collect_models,
    "channel": _collect_channels,
    "command": _collect_commands,
    "startup": _collect_startup,
    "path": _collect_paths,
}


def _run_collector(kind: str, ctx: Context) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    collector = _COLLECTORS.get(kind)
    if collector is None:
        return [], {"status": "error", "note": f"没有为 {kind!r} 注册采集器。"}
    try:
        return collector(ctx)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RuntimeError,
        ImportError,
        AssertionError,
    ) as exc:
        log.debug("introspect.catalog.collector_failed", kind=kind, exc_info=True)
        return [], {"status": "error", "note": f"{type(exc).__name__}: {exc}"}


def _matches(entry: dict[str, Any], needle: str) -> bool:
    if not needle:
        return True
    haystack = " ".join(
        [
            str(entry.get("name") or ""),
            str(entry.get("group") or ""),
            str(entry.get("description") or ""),
            str(entry.get("location") or ""),
            str(entry.get("status") or ""),
        ]
    ).lower()
    return needle in haystack


def _inventory(ctx: Context, args: dict[str, Any]) -> dict[str, Any]:
    wanted = {
        str(item).strip()
        for item in (args.get("kinds") or [])
        if str(item).strip()
    }
    search = str(args.get("search") or "").strip().lower()

    sections: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    for spec in _SECTION_SPECS:
        kind = str(spec["kind"])
        if wanted and kind not in wanted:
            continue
        rows, outcome = _run_collector(kind, ctx)
        if search:
            rows = [entry for entry in rows if _matches(entry, search)]
        status = str(outcome.get("status") or "ok")
        sections.append(
            {
                "kind": kind,
                "title": spec["title"],
                "group": spec["group"],
                "source": spec["source"],
                "count": None if status == "frontend" else len(rows),
                "status": status,
                "note": str(outcome.get("note") or ""),
                "how_to_add": list(spec.get("how_to_add") or []),
            }
        )
        entries.extend(rows)

    return {
        "schema_version": _SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "sections": sections,
        "entries": entries,
        "totals": {
            "entries": len(entries),
            "sections": len(sections),
            "frontend_sections": sum(1 for section in sections if section["status"] == "frontend"),
        },
    }


PROVIDER = Provider(
    id="catalog",
    title="Atlas 索引",
    summary=(
        "Atlas 全部可索引表面：主界面页面、设置面板、快捷键、能力矩阵、路由、服务、"
        "工具、事件、技能、配置键、模型、渠道、命令、启动组件与数据路径。"
    ),
    methods=(
        Method(
            name="inventory",
            summary="一次性列出全部索引项；可按类别与关键字过滤。前端类别的条目由设置页按真实注册表补全。",
            input_schema=object_schema(
                {
                    "kinds": {
                        "type": "array",
                        "description": "只保留这些类别，如 ['route', 'service']。",
                    },
                    "search": {
                        "type": "string",
                        "description": "在名称、分组、说明、位置中做子串过滤。",
                    },
                }
            ),
            run=_inventory,
        ),
    ),
)
