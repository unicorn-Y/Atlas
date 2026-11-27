"""Memory library (docs/memory/PLAN-V1.md) for the memory page and for other devices.

- GET  /api/memlib/today              今日变动、现状、今天聊了几轮
- GET  /api/memlib/overview           所有页面（我 / 现状 / 它自己 / 人 / 事）
- GET  /api/memlib/page?path=人/老王.md  一页的当前与历史
- GET  /api/memlib/changes?limit=60   变动记录（每次 git 提交一条，附增删）
- GET  /api/memlib/search?q=...       搜索（和 memory_search 工具同一套）
- POST /api/memlib/entry              {"id", "text"} 改一条 → 标成「你改的」
- POST /api/memlib/add                {"path", "text"} 在某页加一条
- POST /api/memlib/forget             {"id"} 忘掉一条（留墓碑，日记原文一并抹掉）
- GET  /api/memlib/effective          现在的有效记忆 + 被取代但保留的那些
- GET  /api/memlib/supersede?limit=200 只追加的取代账本（含撤销，最新在前）
- POST /api/memlib/supersede           {"old_id", "new_id", "quote"} 记下谁取代了谁
- POST /api/memlib/unsupersede         {"id"} 撤销一条取代关系（追加一行，不删记录）
- POST /api/memlib/aliases            {"path", "aliases": [...]}
- POST /api/memlib/revert             {"sha"} 撤销某次变动
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from atlas.config import load_user_settings, save_user_settings
from atlas.memory.library import MemoryLibrary, get_library
from atlas.memory.library.store import Entry

router = APIRouter(prefix="/api/memlib", tags=["memory-library"])
log = structlog.get_logger(__name__)
_dream_task: asyncio.Task[Any] | None = None
#: True between start_memory_services() and stop_memory_services(). Kept as a
#: module flag so a second lifespan (tests build several apps in one process)
#: does not spawn a second dream loop or a second embedding worker.
_services_started = False
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _lib() -> MemoryLibrary:
    library = get_library()
    if library is None:
        raise HTTPException(503, "记忆库已在配置中关闭（[memory.library] enabled = false）。")
    return library


async def _run(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except KeyError as exc:
        raise HTTPException(404, "找不到这条记忆，可能已经被改过。") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(500, str(exc)) from exc


class EntryEdit(BaseModel):
    id: str
    text: str


class EntryAdd(BaseModel):
    path: str
    text: str
    session: str = ""
    ref: str = ""


class EntryRef(BaseModel):
    id: str


class Aliases(BaseModel):
    path: str
    aliases: list[str]


class Revert(BaseModel):
    sha: str


class DeviceMemorySettings(BaseModel):
    device_id: str
    enabled: bool


def _device_settings_map() -> dict[str, Any]:
    settings = load_user_settings()
    raw = settings.get("memory_library_devices", {})
    return raw if isinstance(raw, dict) else {}


def _validate_device_id(device_id: str) -> str:
    value = str(device_id or "").strip()
    if not _DEVICE_ID_RE.fullmatch(value):
        raise HTTPException(
            400,
            "device_id 必须为 1-64 位字母、数字、点、下划线或连字符，且以字母或数字开头",
        )
    return value


@router.get("/settings/device")
async def get_device_memory_settings(device_id: str) -> dict[str, Any]:
    """Read a device override without borrowing another device's value."""
    device_id = _validate_device_id(device_id)
    from atlas.config import get_config

    defaults = bool(get_config().get("memory.library.enabled", True))
    override = _device_settings_map().get(device_id, {})
    if not isinstance(override, dict):
        override = {}
    return {"device_id": device_id, "enabled": bool(override.get("enabled", defaults)),
            "default_enabled": defaults, "is_overridden": "enabled" in override}


@router.put("/settings/device")
async def put_device_memory_settings(body: DeviceMemorySettings) -> dict[str, Any]:
    """Persist only this device's explicit memory enabled override."""
    device_id = _validate_device_id(body.device_id)
    settings = load_user_settings()
    devices = settings.get("memory_library_devices")
    if not isinstance(devices, dict):
        devices = {}
    previous = devices.get(device_id)
    device_settings = dict(previous) if isinstance(previous, dict) else {}
    device_settings["enabled"] = bool(body.enabled)
    devices[device_id] = device_settings
    settings["memory_library_devices"] = devices
    save_user_settings(settings)
    return {"device_id": device_id, "enabled": bool(body.enabled), "is_overridden": True}


@router.get("/today")
async def today() -> dict[str, Any]:
    return await _run(_lib().today)


@router.get("/overview")
async def overview() -> dict[str, Any]:
    return await _run(_lib().overview)


@router.get("/page")
async def page(path: str) -> dict[str, Any]:
    return await _run(_lib().page_view, path)


@router.get("/changes")
async def changes(limit: int = 60, diary: bool = False) -> dict[str, Any]:
    rows = await _run(_lib().changes, max(1, min(300, limit)), diary)
    return {"changes": rows}


@router.get("/search")
async def search(
    q: str = "",
    src: str = "",
    from_: str = Query("", alias="from"),
    to: str = "",
    project: str = "",
    kinds: str = "memory",
    limit: int = 30,
    offset: int = 0,
    history: bool = False,
) -> dict[str, Any]:
    requested = tuple(x.strip() for x in kinds.split(",") if x.strip())
    normalized = ("fact", "dream", "episode", "diary") if "memory" in requested else ()
    if "raw" in requested:
        normalized += ("raw",)
    rows = await _run(_lib().search, q, 1000, history, normalized)
    _lib().index.schedule_embeddings()
    sources = {x.strip() for x in src.split(",") if x.strip()}
    filtered = []
    for row in rows:
        path, text = str(row.get("path") or ""), str(row.get("text") or "")
        if sources and row.get("src") not in sources:
            continue
        if from_ and str(row.get("at") or "")[:10] < from_:
            continue
        if to and str(row.get("at") or "")[:10] > to:
            continue
        if project and project.casefold() not in (path + text).casefold():
            continue
        filtered.append(row)
    items = []
    for row in filtered[max(0, offset) : max(0, offset) + max(1, min(100, limit))]:
        path = str(row.get("path") or "")
        items.append(
            {
                "id": row.get("id"),
                "kind": row.get("kind"),
                "path": path,
                "title": Path(path).stem,
                "text": row.get("text"),
                "snippet": row.get("text"),
                "src": row.get("src"),
                "at": row.get("at"),
                "ref": row.get("ref"),
                "score": row.get("score"),
                "project": Path(path).stem if path.startswith("事/") else "",
            }
        )
    return {"total": len(filtered), "items": items}


@router.get("/citation")
async def citation(ref: str = Query(..., min_length=1, max_length=200)) -> dict[str, Any]:
    """Resolve an explicitly cited source ref to its current memory record."""
    library = _lib()
    await _run(library.ready)
    for rel in library.store.pages():
        for entry in library.store.read(rel).current:
            if entry.ref == ref:
                return {
                    "ref": ref, "path": rel, "title": Path(rel).stem,
                    "text": entry.text, "src": entry.src, "at": entry.at,
                    "session": entry.session,
                }
    raise HTTPException(404, "这条记忆出处已不可用，可能已被修改或删除。")


@router.get("/timeline")
async def timeline(before: str = "", limit: int = 50, src: str = "") -> dict[str, Any]:
    library = _lib()
    await _run(library.ready)
    entries = []
    for rel in library.store.pages():
        if not rel.startswith("经历/"):
            continue
        for entry in library.store.read(rel).current:
            if before and entry.at >= before:
                continue
            if src and entry.src != src:
                continue
            entries.append(entry)
    entries.sort(key=lambda e: e.at, reverse=True)
    size = max(1, min(100, limit))
    page = entries[:size]
    return {
        "items": [
            {
                "id": e.id,
                "day": e.at[:10],
                "at": e.at,
                "session": e.session,
                "ref": e.ref,
                "text": e.text,
                "outcome": e.outcome,
                "verified": e.verified,
                "steps": e.steps,
                "decisions": e.decisions,
                "files": e.files,
                "commands": e.commands,
                "facts": e.facts,
                "open_items": e.open_items,
                "trigger": e.trigger,
            }
            for e in page
        ],
        "next": page[-1].at if len(entries) > size and page else None,
    }


@router.get("/journey")
async def journey(
    before: str = "", limit: int = 50, kind: str = "", q: str = "",
) -> dict[str, Any]:
    """Unified, source-linked timeline of learned skills and formed memories."""
    library = _lib()
    await _run(library.ready)
    kinds = {value.strip() for value in kind.split(",") if value.strip()}
    before_at, separator, before_id = before.partition("|")
    needle = q.strip().casefold()
    rows: list[dict[str, Any]] = []
    for rel in library.store.pages():
        if rel.startswith(("日记/", "代理/")) or rel.startswith("."):
            continue
        page = library.store.read(rel)
        for entry in page.current:
            if not entry.at or (before and (entry.at, entry.id) >= (before_at, before_id if separator else "\uffff")):
                continue
            row = {
                "id": entry.id, "kind": "episode" if rel.startswith("经历/") else "memory",
                "at": entry.at, "title": page.title, "text": entry.text,
                "path": rel, "ref": entry.ref, "source": entry.src,
            }
            if kinds and row["kind"] not in kinds:
                continue
            if needle and needle not in (row["title"] + " " + row["text"] + " " + rel).casefold():
                continue
            rows.append(row)

    skill_events = library.store.root / "journey.jsonl"
    if skill_events.is_file() and (not kinds or "skill" in kinds):
        try:
            for line in skill_events.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not row.get("at"):
                    continue
                if before and (str(row["at"]), str(row.get("id") or "")) >= (before_at, before_id if separator else "\uffff"):
                    continue
                if needle and needle not in (str(row.get("title") or "") + " " + str(row.get("text") or "") + " " + str(row.get("path") or "")).casefold():
                    continue
                rows.append(row)
        except OSError as exc:
            raise HTTPException(500, f"读取学习事件失败：{type(exc).__name__}") from exc
    rows.sort(key=lambda row: (str(row.get("at") or ""), str(row.get("id") or "")), reverse=True)
    size = max(1, min(100, limit))
    page = rows[:size]
    return {"items": page, "next": f"{page[-1]['at']}|{page[-1]['id']}" if len(rows) > size else None}


@router.get("/journey/source")
async def journey_source(id: str) -> dict[str, str]:
    """Open the learned skill file named by a recorded journey event."""
    from atlas.skills import SKILLS_DIR

    library = _lib()
    journal = library.store.root / "journey.jsonl"
    if not journal.is_file():
        raise HTTPException(404, "没有对应的学习出处")
    try:
        rows = [json.loads(line) for line in journal.read_text(encoding="utf-8", errors="replace").splitlines()]
    except (OSError, ValueError) as exc:
        raise HTTPException(500, "读取学习出处失败") from exc
    row = next((item for item in rows if isinstance(item, dict) and item.get("id") == id), None)
    if row is None:
        raise HTTPException(404, "没有对应的学习出处")
    root = (SKILLS_DIR / "learned").resolve()
    path = Path(str(row.get("path") or "")).resolve()
    if root not in path.parents or path.name != "SKILL.md" or not path.is_file():
        raise HTTPException(404, "技能文件已不存在")
    return {"path": str(path), "text": path.read_text(encoding="utf-8", errors="replace")[:12000]}


@router.get("/projects")
async def projects() -> dict[str, Any]:
    library = _lib()
    await _run(library.ready)
    rows = []
    for rel in library.store.pages():
        if not rel.startswith("事/"):
            continue
        page = library.store.read(rel)
        text = (library.store.root / rel).read_text(encoding="utf-8")
        pending_section = False
        open_items = 0
        for line in text.splitlines():
            if line.startswith("## "):
                pending_section = line[3:].strip() == "没做完"
            elif pending_section and line.strip().startswith(("-", "*")):
                open_items += 1
        rows.append(
            {
                "path": rel,
                "title": page.title,
                "count": len(page.current),
                "updated": max((e.at for e in page.current), default=""),
                "open_items": open_items,
            }
        )
    rows.sort(key=lambda row: row["updated"], reverse=True)
    return {"items": rows}


@router.get("/project")
async def project(path: str) -> dict[str, Any]:
    library = _lib()
    await _run(library.ready)
    rel = library._safe_rel(path)
    if not rel.startswith("事/"):
        raise HTTPException(400, "项目路径必须位于事/目录")
    page = library.store.read(rel)
    section_names = ("现在状态", "定下的决定", "没做完", "来龙去脉")
    sections: dict[str, list[dict[str, Any]]] = {key: [] for key in section_names}
    source = library.store.root / rel
    current = None
    if source.exists():
        for line in source.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                current = line[3:].strip()
            elif current in sections:
                entry = Entry.parse(line)
                if entry:
                    sections[current].append(
                        {
                            "id": entry.id,
                            "text": entry.text,
                            "src": entry.src,
                            "at": entry.at,
                            "ref": entry.ref,
                        }
                    )
    return {
        "path": rel,
        "title": page.title,
        "aliases": page.aliases,
        "sections": sections,
        "history": [
            *sections["来龙去脉"],
            *[
                {"id": e.id, "text": e.text, "src": e.src, "at": e.at, "ref": e.ref}
                for e in page.history
            ],
        ],
    }


@router.get("/open")
async def open_source(ref: str, window: int = 1) -> dict[str, Any]:
    from atlas.memory.library.sources import open_ref

    return await _run(open_ref, ref, max(1, min(2, window)))


@router.get("/stats")
async def stats() -> dict[str, Any]:
    library = _lib()
    await _run(library.ready)
    facts = episodes = projects_count = 0
    last_dream = None
    for rel in library.store.pages():
        page = library.store.read(rel)
        if rel.startswith("事/"):
            projects_count += 1
            facts += len(page.current)
        elif rel.startswith("经历/"):
            episodes += len(page.current)
        else:
            facts += len(page.current)
        for entry in page.current:
            if entry.src == "整理" and (last_dream is None or entry.at > last_dream):
                last_dream = entry.at
    today = datetime.now().astimezone().date().isoformat()
    today_added = sum(
        1
        for rel in library.store.pages()
        for entry in library.store.read(rel).current
        if entry.at[:10] == today
    )
    return {
        "facts": facts,
        "episodes": episodes,
        "projects": projects_count,
        "diary_days": len(library.store.diary_pages()),
        "today_added": today_added,
        "last_dream": last_dream,
        "pending_failed": library.queue.failed_count(),
        "embed": library.index.embedding_state,
    }


@router.post("/dream")
async def run_dream_now() -> dict[str, Any]:
    from atlas import server
    from atlas.memory.library.dream import run_dream

    return await run_dream(_lib(), getattr(server, "model_mgr", None))


async def _dream_scheduler() -> None:
    while True:
        now = datetime.now().astimezone()
        next_run = now.replace(hour=3, minute=30, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(max(1, (next_run - now).total_seconds()))
        try:
            from atlas import server
            from atlas.memory.library.dream import run_dream

            library = get_library()
            if library:
                await run_dream(library, getattr(server, "model_mgr", None))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError, AssertionError) as exc:  # daemon must survive a failed daily run.
            log.warning("memory.library.dream_scheduler_failed", error=str(exc))


# The old comment here said ``@router.on_event`` handlers were skipped when the
# app owns a lifespan, so the daily dream loop never ran. The fix is these
# explicit lifecycle functions: the application lifespan awaits
# ``start_memory_services`` / ``stop_memory_services`` instead of decorating
# handlers on the router. They own the dream scheduler *and* the library's
# embedding worker / index sqlite handle, so shutdown cannot leave a thread
# writing vectors into a forgotten index.
async def _start_dream_task() -> None:
    global _dream_task
    if _dream_task is None or _dream_task.done():
        _dream_task = asyncio.create_task(_dream_scheduler())


async def _stop_dream_task() -> None:
    global _dream_task
    task, _dream_task = _dream_task, None
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        pass  # a daemon that failed on its last tick must not block teardown


async def start_memory_services() -> None:
    """Start every memory background service; idempotent and best-effort.

    Safe when no library is configured (``enabled = false``) or the memory root
    cannot be opened yet: the failure is logged and the library retries on the
    next recall/search. A failed start still leaves ``stop_memory_services``
    with concrete state (a dream task and/or a half-open index) to clean up.
    """
    global _services_started
    if _services_started:
        return
    _services_started = True
    try:
        await _start_dream_task()
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
        # A loop that is closing under a test/subprocess teardown must not turn
        # this into a boot failure; teardown still sees `_services_started`.
        log.warning("memory.library.dream_scheduler_start_failed", error=str(exc),
                    error_type=type(exc).__name__)
    try:
        library = get_library()
        if library is None:
            return
        library.index.set_event_loop(asyncio.get_running_loop())
        await asyncio.to_thread(library.start_services)
        library.index.schedule_embeddings()
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError,
            KeyError, AttributeError, ImportError) as exc:
        log.warning("memory.library.services_start_failed", error=str(exc),
                    error_type=type(exc).__name__)


async def stop_memory_services() -> None:
    """Stop the dream scheduler, join the embedding worker, close the index.

    Idempotent: every step tolerates a missing task, a library that never
    started, and an already closed connection. The scheduler is cancelled and
    awaited *before* the index closes so an in-flight dream cannot sync a closed
    database.
    """
    global _services_started
    _services_started = False
    await _stop_dream_task()
    try:
        library = get_library()
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError,
            KeyError, AttributeError) as exc:
        log.warning("memory.library.services_stop_lookup_failed", error=str(exc),
                    error_type=type(exc).__name__)
        return
    if library is None:
        return
    try:
        await library.stop_services()
    except (OSError, sqlite3.Error, RuntimeError, ValueError, TypeError,
            AttributeError) as exc:
        log.warning("memory.library.services_stop_failed", error=str(exc),
                    error_type=type(exc).__name__)


async def start_dream_scheduler() -> None:
    """Compatibility alias for the pre-lifecycle entry point (thin)."""
    await start_memory_services()


async def stop_dream_scheduler() -> None:
    """Compatibility alias for the pre-lifecycle teardown (thin)."""
    await stop_memory_services()


@router.post("/entry")
async def edit_entry(body: EntryEdit) -> dict[str, Any]:
    return await _run(_lib().edit_entry, body.id, body.text)


@router.post("/add")
async def add_entry(body: EntryAdd) -> dict[str, Any]:
    library = _lib()
    session = body.session.strip()[:128]
    ref = body.ref.strip()[:256]
    if not session or not ref or not ref.startswith(f"{session}@") or not ref[len(session) + 1:]:
        raise HTTPException(400, "记忆出处必须是当前会话的消息引用。")
    message_id = ref[len(session) + 1:]
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import read_session_all_messages

    messages = await asyncio.to_thread(read_session_all_messages, DATA_ROOT / "engine", session)
    if not any(row.get("role") == "user" and str(row.get("id") or "") == message_id
               for row in messages):
        raise HTTPException(400, "记忆出处必须指向当前会话中真实存在的用户消息。")
    return await asyncio.to_thread(library.add_entry, body.path, body.text,
                                   session=session, ref=ref)


@router.post("/forget")
async def forget(body: EntryRef) -> dict[str, Any]:
    return await _run(_lib().forget_entry, body.id)


@router.post("/aliases")
async def aliases(body: Aliases) -> dict[str, Any]:
    await _run(_lib().set_aliases, body.path, body.aliases)
    return {"ok": True}


@router.post("/revert")
async def revert(body: Revert) -> dict[str, Any]:
    await _run(_lib().revert, body.sha)
    return {"ok": True}


class Supersede(BaseModel):
    old_id: str
    new_id: str = ""
    quote: str = ""
    new_text: str = ""
    why: str = ""
    ref: str = ""
    session: str = ""


@router.get("/effective")
async def effective(path: str | None = Query(None)) -> dict[str, Any]:
    """Current entries plus the ones a live entry replaced (kept, only deprecated)."""
    return await _run(_lib().effective_entries, path or None)


@router.get("/supersede")
async def supersede_audit(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    """The append-only ledger itself: every supersession and retraction, newest first."""
    return await _run(_lib().supersession_audit, limit=limit)


@router.post("/supersede")
async def record_supersede(body: Supersede) -> dict[str, Any]:
    library = _lib()
    session = body.session.strip()[:128]
    ref = body.ref.strip()[:256]
    if ref:
        if not session or not ref.startswith(f"{session}@"):
            raise HTTPException(400, "取代关系的出处必须是当前会话的消息引用。")
    return await _run(
        library.record_supersession, body.old_id, body.new_id,
        quote=body.quote, ref=ref, session=session, new_text=body.new_text, why=body.why)


@router.post("/unsupersede")
async def retract_supersede(body: EntryRef) -> dict[str, Any]:
    """Retract a pair by appending a line; the ledger is never rewritten."""
    return await _run(_lib().retract_supersession, body.id)


@router.get("/consolidate")
async def consolidate_candidates() -> dict[str, Any]:
    """Read the pending semantic candidates without touching the library.

    ``propose`` writes them, ``apply`` consumes them; both live in
    ``语义候选.md``. This only parses that file so a review UI can show what
    would happen before anything is written — applying is a separate, explicit
    step (``POST /consolidate`` with ``apply=true``).
    """
    from atlas.memory.library.consolidate import CANDIDATES_FILE, _load_report

    root = getattr(_lib().store, "root", None)
    if not root:
        raise HTTPException(500, "记忆库没有根目录")
    path = Path(root) / CANDIDATES_FILE
    groups = await asyncio.to_thread(_load_report, path)
    pending = groups.get("pending", [])
    return {
        "exists": path.exists(),
        "path": str(path),
        "pending": pending,
        "pending_count": len(pending),
        "applied_count": len(groups.get("applied", [])),
        "skipped_count": len(groups.get("skipped", [])),
    }


class ConsolidateBody(BaseModel):
    apply: bool = False
    window_days: int | None = None


@router.post("/consolidate")
async def run_consolidation_now(body: ConsolidateBody = ConsolidateBody()) -> dict[str, Any]:
    """Propose new semantic candidates, or apply the ones already waiting.

    ``apply=false`` needs a model and only rewrites ``语义候选.md``.
    ``apply=true`` needs no model: it appends entries, lowers the importance of
    what they replace, and records the supersession. Nothing is ever deleted.
    """
    from atlas import server
    from atlas.memory.library.consolidate import run_consolidation

    days = body.window_days
    if days is not None and not 1 <= days <= 365:
        raise HTTPException(400, "window_days 必须在 1 到 365 之间。")
    return await run_consolidation(
        _lib(), getattr(server, "model_mgr", None), apply=body.apply, window_days=days)

