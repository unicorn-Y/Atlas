"""Introspection provider: the mounted HTTP surface.

Atlas has 77 ``*_router.py`` modules and hundreds of route decorators. Two things
go wrong at that size and neither is visible from any single file:

**Shadowing.** Starlette matches routes in registration order. Two routers
declaring the same path and method means the second is unreachable, and the
symptom is an endpoint that "exists" in source and 404s (or answers with the
wrong handler) at runtime.

**Orphaning.** A router that defines routes but is never passed to
``include_router`` is dead code that looks alive. This happens silently because
importing a module has no effect on the app.

Both questions are answered by the *mounted* app, not by source. That is why this
provider reads ``app.routes`` and never re-parses decorators: the app object is
already the authority on what was actually included, in the order it was
included.
"""

from __future__ import annotations

import sys
from collections import Counter
from typing import Any

from atlas.introspect.registry import Context, Method, Provider, object_schema

_HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
_WEBSOCKET_KINDS = ("WebSocketRoute", "APIWebSocketRoute")


def _object_kind(value: Any) -> str:
    original = getattr(value, "original_route", None)
    return type(original if original is not None else value).__name__


def _route_row(value: Any) -> dict[str, Any]:
    """Normalise one mounted route, plain or FastAPI's effective wrapper."""
    original = getattr(value, "original_route", None)
    source = original if original is not None else value
    starlette_route = getattr(value, "starlette_route", None)
    path = (
        getattr(value, "path", None)
        or getattr(source, "path", None)
        or getattr(starlette_route, "path", None)
    )
    methods = (
        getattr(value, "methods", None)
        or getattr(source, "methods", None)
        or getattr(starlette_route, "methods", None)
        or ()
    )
    endpoint = (
        getattr(value, "endpoint", None)
        or getattr(source, "endpoint", None)
        or getattr(starlette_route, "endpoint", None)
    )
    return {
        "path": path,
        "methods": set(methods),
        "endpoint": endpoint,
        "kind": _object_kind(value),
    }


def _walk_routes(routes: Any):
    """Yield every effective route, flattening FastAPI's lazy include wrappers.

    FastAPI 0.143 no longer copies a router's routes into ``app.routes`` at
    ``include_router`` time: each include becomes one ``_IncludedRouter`` whose
    ``effective_candidates()`` is the authority on paths after prefixing. The
    previous provider read ``app.routes`` directly, so on the shipped FastAPI it
    saw 83 opaque wrappers and reported ``routes: 0, websockets: 0`` — a green
    answer for an endpoint surface that was never measured. Walk the effective
    candidates instead, falling back to a plain route for Starlette apps and
    older FastAPI releases.
    """
    for route in routes or ():
        candidates = getattr(route, "effective_candidates", None)
        if not callable(candidates):
            yield _route_row(route)
            continue
        for candidate in candidates() or ():
            if callable(getattr(candidate, "effective_candidates", None)):
                yield from _walk_routes((candidate,))
            else:
                yield _route_row(candidate)


def _route_rows(ctx: Context) -> list[dict[str, Any]]:
    """One row per (path, method) actually mounted on the app."""
    rows: list[dict[str, Any]] = []
    for route in _walk_routes(getattr(ctx.app, "routes", ())):
        path, methods, endpoint = route["path"], route["methods"], route["endpoint"]
        if path is None or not methods or endpoint is None:
            # Mounts and websocket routes carry no HTTP method set; skip them
            # here and report them separately by count.
            continue
        for method in sorted(methods & set(_HTTP_METHODS)):
            rows.append(
                {
                    "method": method,
                    "path": path,
                    "handler": getattr(endpoint, "__name__", type(endpoint).__name__),
                    "module": getattr(endpoint, "__module__", ""),
                }
            )
    return rows


def _summary(ctx: Context, args: dict[str, Any]) -> dict[str, Any]:
    rows = _route_rows(ctx)
    modules = Counter(row["module"] for row in rows)
    walked = list(_walk_routes(getattr(ctx.app, "routes", ())))
    return {
        "routes": len(rows),
        "paths": len({row["path"] for row in rows}),
        "modules": len(modules),
        "mounts": sum(1 for r in walked if r["kind"] == "Mount"),
        "websockets": sum(1 for r in walked if r["kind"] in _WEBSOCKET_KINDS),
        "top_modules": [
            {"module": module, "routes": count}
            for module, count in modules.most_common(int(args.get("top") or 15))
        ],
    }


def _list_routes(ctx: Context, args: dict[str, Any]) -> dict[str, Any]:
    rows = _route_rows(ctx)
    prefix = str(args.get("path_prefix") or "")
    method = str(args.get("method") or "").upper()
    module = str(args.get("module") or "")
    if prefix:
        rows = [row for row in rows if row["path"].startswith(prefix)]
    if method:
        rows = [row for row in rows if row["method"] == method]
    if module:
        rows = [row for row in rows if module in row["module"]]

    limit = int(args.get("limit") or 200)
    return {"matched": len(rows), "returned": min(limit, len(rows)), "routes": rows[:limit]}


def _shadowed(ctx: Context, args: dict[str, Any]) -> dict[str, Any]:
    """Paths+methods claimed more than once — only the first is reachable."""
    rows = _route_rows(ctx)
    counts = Counter((row["method"], row["path"]) for row in rows)
    dupes = []
    for (method, path), count in counts.items():
        if count < 2:
            continue
        claimants = [
            {"handler": r["handler"], "module": r["module"]}
            for r in rows
            if r["method"] == method and r["path"] == path
        ]
        dupes.append(
            {
                "method": method,
                "path": path,
                "count": count,
                "reachable": claimants[0],
                "unreachable": claimants[1:],
            }
        )
    dupes.sort(key=lambda item: (item["path"], item["method"]))
    return {
        "count": len(dupes),
        "note": "同一路径+方法被注册多次时，只有第一个能命中；其余是永远走不到的处理函数。",
        "duplicates": dupes,
    }


def _mounted_router_ids(app: Any) -> set[int]:
    """Identity set of every router object reachable from the mounted app."""
    mounted: set[int] = set()

    def walk(routes: Any) -> None:
        for route in routes or ():
            original = getattr(route, "original_router", None)
            if original is None:
                continue
            mounted.add(id(original))
            walk(getattr(original, "routes", ()))

    walk(getattr(app, "routes", ()))
    return mounted


def _looks_like_router(value: Any) -> bool:
    return (
        value is not None
        and callable(getattr(value, "include_router", None))
        and hasattr(value, "routes")
        and hasattr(value, "prefix")
    )


def _orphaned(ctx: Context, _args: dict[str, Any]) -> dict[str, Any]:
    """Routers that define routes but were never passed to ``include_router``.

    Detection is deliberately runtime, not filesystem-wide: only modules already
    imported by this process are inspected, because importing a router module
    solely to decide whether it is dead would execute it (and could register
    side effects). On the shipped app every router is imported at startup, so
    the answer covers the whole surface.
    """
    app = ctx.app
    if app is None:
        return {
            "status": "unavailable",
            "count": 0,
            "routers": [],
            "error": "没有应用对象，无法判断 router 是否挂载。",
        }
    mounted = _mounted_router_ids(app)
    if not mounted:
        # Older Starlette/FastAPI flattened includes into routes and discarded
        # the router identity. Without that identity every imported router
        # would look unmounted, so the honest answer is "cannot tell".
        return {
            "status": "unavailable",
            "count": 0,
            "routers": [],
            "error": "这个应用对象不保留 router 挂载身份，无法区分孤儿 router。",
        }
    orphans: dict[int, dict[str, Any]] = {}
    for module_name in sorted(sys.modules):
        tail = module_name.rsplit(".", 1)[-1]
        if not module_name.startswith("atlas.api.") or not tail.endswith("_router"):
            continue
        module = sys.modules.get(module_name)
        if module is None:
            continue
        for attribute, candidate in sorted(vars(module).items()):
            if not _looks_like_router(candidate):
                continue
            identity = id(candidate)
            if identity in mounted or identity in orphans:
                continue
            routes = list(getattr(candidate, "routes", ()) or ())
            if not routes:
                continue
            orphans[identity] = {
                "module": module_name,
                "attribute": attribute,
                "prefix": getattr(candidate, "prefix", ""),
                "routes": len(routes),
            }
    rows = sorted(orphans.values(), key=lambda item: (item["module"], item["attribute"]))
    return {
        "status": "ok",
        "count": len(rows),
        "routers": rows,
        "note": "只检查本进程已导入的 atlas.api.*_router 模块；未导入的模块不在结论范围内。",
    }


PROVIDER = Provider(
    id="routes",
    title="接口面",
    summary="应用实际挂载了哪些路由、按模块如何分布、有没有被遮蔽（注册了但永远走不到）。",
    methods=(
        Method(
            name="summary",
            summary="路由总数、模块分布、mount 与 websocket 数量。",
            input_schema=object_schema(
                {"top": {"type": "integer", "description": "返回前 N 个模块，默认 15。"}}
            ),
            run=_summary,
        ),
        Method(
            name="list",
            summary="按前缀/方法/模块筛选具体路由。",
            input_schema=object_schema(
                {
                    "path_prefix": {"type": "string", "description": "只保留该前缀开头的路径。"},
                    "method": {"type": "string", "description": "只保留该 HTTP 方法。"},
                    "module": {"type": "string", "description": "只保留模块名含该子串的路由。"},
                    "limit": {"type": "integer", "description": "最多返回多少条，默认 200。"},
                }
            ),
            run=_list_routes,
        ),
        Method(
            name="shadowed",
            summary="找出被重复注册、因而永远走不到的路由。",
            input_schema=object_schema(),
            run=_shadowed,
        ),
        Method(
            name="orphaned",
            summary="找出定义了路由却从未被 include_router 挂载的 router 模块。",
            input_schema=object_schema(),
            run=_orphaned,
        ),
    ),
)
