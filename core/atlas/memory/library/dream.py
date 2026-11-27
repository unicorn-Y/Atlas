"""Daily project-memory consolidation in three small, retryable phases."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog

from .consolidate import run_consolidation
from .store import (
    NOW,
    SRC_DREAM,
    SRC_EDITED,
    SRC_SAID,
    THINGS,
    Entry,
    MemoryWriteConflict,
    Page,
    new_id,
    safe_name,
)

log = structlog.get_logger(__name__)
_SECTIONS = ("现在状态", "定下的决定", "没做完", "来龙去脉")
_DEADLINE = re.compile(r"(?<!\d)(20\d\d-\d\d-\d\d)(?!\d)")


def _checkpoint(path: Path) -> str:
    try:
        return str(json.loads(path.read_text(encoding="utf-8")).get("checkpoint") or "")
    except (OSError, ValueError, TypeError):
        return ""


def _episode_groups(library: Any, checkpoint: str) -> dict[str, list[Entry]]:
    groups: dict[str, list[Entry]] = {}
    for rel in library.store.pages():
        if not rel.startswith("经历/"):
            continue
        for entry in library.store.read(rel).current:
            if not entry.at or entry.at <= checkpoint:
                continue
            candidates = [*entry.trigger]
            if not candidates:
                for file in entry.files:
                    parts = Path(file.replace("\\", "/")).parts
                    if parts:
                        candidates.append(parts[1] if len(parts) > 1 else parts[0])
            seen = set()
            for candidate in candidates:
                name = safe_name(str(candidate).strip())
                if len(name) < 2 or name.casefold() in seen:
                    continue
                seen.add(name.casefold())
                groups.setdefault(name, []).append(entry)
    output = {}
    for name, entries in groups.items():
        distinct_days = {e.at[:10] for e in entries}
        explicitly_named = any(name.casefold() in e.text.casefold() for e in entries)
        if len(distinct_days) >= 3 or explicitly_named:
            output[name] = entries
    return output


def _project_rules(entries: list[Entry]) -> list[dict[str, str]]:
    """Read nearby project instruction files as authoritative dream context."""
    found: dict[str, dict[str, str]] = {}
    roots: set[Path] = set()
    for entry in entries:
        for raw in entry.files:
            candidate = Path(str(raw).replace("\\", "/"))
            try:
                candidate = candidate.expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            roots.add(candidate if candidate.is_dir() else candidate.parent)
    for root in roots:
        for directory in (root, *root.parents):
            for filename in ("ATLAS.md", "CLAUDE.md"):
                path = directory / filename
                key = str(path).casefold()
                if key in found or not path.is_file():
                    continue
                try:
                    text = path.read_text(encoding="utf-8")[:12000]
                except (OSError, UnicodeError):
                    continue
                found[key] = {"path": str(path), "content": text}
    return list(found.values())[:8]


async def _write_project(
    library: Any, model_mgr: Any, name: str, entries: list[Entry]
) -> tuple[dict[str, list[str]], str]:
    if model_mgr is None or getattr(model_mgr, "model_router", None) is None:
        raise RuntimeError("没有可用的记忆整理模型")
    model_id = library._model_id(model_mgr)
    path = f"{THINGS}/{safe_name(name)}.md"

    def _read_existing() -> str:
        try:
            return (library.store.root / path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            log.warning("memory.library.dream_read_failed", path=path, error=str(exc))
            return ""

    existing = await asyncio.to_thread(_read_existing)
    project_rules = _project_rules(entries)
    records = []
    for e in entries:
        records.append(
            {
                "id": e.id,
                "at": e.at,
                "text": e.text,
                "outcome": e.outcome,
                "decisions": e.decisions,
                "files": e.files,
                "commands": e.commands,
                "facts": e.facts,
                "open_items": e.open_items,
                "steps": e.steps,
                "verified": e.verified,
            }
        )
    prompt = [
        {
            "role": "system",
            "content": (
                "你负责整理项目记忆。只根据输入内容写四个 Markdown 标题："
                + "、".join(_SECTIONS)
                + "。每条用 - 开头；不要编造。保留已有页面中 src 为「你说的」或「你改的」的行原样，"
                "不要删除或改写它们。只返回这四段，不要其他文字。"
                "项目规则优先于经历记录和已有的整理结论。若经历或现有整理内容与 "
                "ATLAS.md / CLAUDE.md 冲突，"
                "必须以项目规则为准，并在相关条目前明确标注「与项目规则冲突；以 <文件名> 为准」。"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {"project": name, "existing_page": existing, "new_episodes": records,
                 "project_rules_priority": project_rules},
                ensure_ascii=False,
            ),
        },
    ]
    result = await asyncio.wait_for(
        model_mgr.model_router.complete_for(
            model_id, "memory_library", prompt, max_tokens=2000, temperature=0.1
        ),
        timeout=float(library._cfg("writer_timeout_seconds", 90)),
    )
    text = str(getattr(result, "text", "") or "")
    sections = {section: [] for section in _SECTIONS}
    current = None
    for line in text.splitlines():
        heading = re.match(r"^#{1,3}\s*(.+?)\s*$", line)
        if heading:
            current = heading.group(1).strip()
            if current == "现在":
                current = "现在状态"
            elif current == "历史":
                current = "来龙去脉"
            if current not in sections:
                current = None
            continue
        if current and line.strip().startswith("-"):
            value = re.sub(r"^\s*[-*]\s+", "", line).strip()
            if value:
                sections[current].append(value[:400])
    if not any(sections.values()):
        raise RuntimeError(f"整理模型未返回项目段落：{name}")
    return sections, existing


def _old_owner_entries(text: str) -> dict[str, list[Entry]]:
    """Parse the user-owned lines of an existing project page, keeping their section."""
    result: dict[str, list[Entry]] = {section: [] for section in _SECTIONS}
    current = None
    for line in text.splitlines():
        heading = re.match(r"^#{1,3}\s*(.+?)\s*$", line)
        if heading:
            current = heading.group(1).strip()
            if current in ("现在", "现状"):
                current = "现在状态"
            elif current == "历史":
                current = "来龙去脉"
        elif (
            current in result
            and line.strip().startswith(("-", "*"))
            and (SRC_SAID in line or SRC_EDITED in line)
        ):
            entry = Entry.parse(line)
            if entry is not None:
                entry.section = current
                result[current].append(entry)
    return result


async def run_dream(library: Any, model_mgr: Any = None) -> dict[str, Any]:
    """Consolidate new episodes into project pages.

    A project page the user edited while the model was generating fails its
    compare-and-swap write and is reported under ``skipped``; every other
    project still commits. The checkpoint is only advanced when nothing was
    skipped, so the next run retries the same window.
    """
    library.ready()
    state_path = library.store.root / ".dream-state.json"
    checkpoint = _checkpoint(state_path)
    now = datetime.now().astimezone()
    groups = _episode_groups(library, checkpoint)
    prepared: dict[str, tuple[dict[str, list[str]], str, list[Entry], str | None]] = {}
    content_sha = getattr(library.store, "content_sha", None)
    try:
        for name, entries in groups.items():
            # Capture the version the model reads BEFORE the 90s inference: a
            # user edit during that window must win, never be overwritten.
            rel = f"{THINGS}/{safe_name(name)}.md"
            version = content_sha(rel) if callable(content_sha) else None
            sections, existing = await _write_project(library, model_mgr, name, entries)
            prepared[name] = (sections, existing, entries, version)
        written: list[str] = []
        conflicts: list[dict[str, str]] = []
        added = changed = 0
        with library.store.lock:
            for name, (sections, existing, entries, version) in prepared.items():
                source_entries = _old_owner_entries(existing)
                refs = ",".join(dict.fromkeys(e.id for e in entries))
                page = Page(path=f"{THINGS}/{safe_name(name)}.md", title=name)
                project_added = project_changed = 0
                for heading in _SECTIONS:
                    page.current.extend(source_entries[heading])
                    for text in sections[heading]:
                        entry = Entry(
                            text=text,
                            id=new_id(),
                            src=SRC_DREAM,
                            at=now.isoformat(timespec="seconds"),
                            ref=refs,
                            section=heading,
                        )
                        page.current.append(entry)
                        project_added += 1
                    project_changed += len(sections[heading]) > 0
                try:
                    if version is not None:
                        library.store.write(page, expected_sha256=version)
                    else:
                        library.store.write(page)
                except MemoryWriteConflict as exc:
                    # One project's page changed while its model output was being
                    # generated. Skip that project only: its page keeps the user's
                    # edit, and every other project still gets written. The
                    # checkpoint below is held so the next run retries this same
                    # episode window (a skipped project must never be dreamt past).
                    conflicts.append({"project": name, "reason": "user_edit", "error": str(exc)})
                    log.info("memory.library.dream_conflict", project=name, error=str(exc))
                    continue
                added += project_added
                changed += project_changed
                written.append(name)
                for item in sections["没做完"]:
                    deadline = _DEADLINE.search(item)
                    if deadline:
                        page_now = library.store.read(NOW)
                        if not any(e.text == item for e in page_now.current):
                            page_now.current.append(
                                Entry(
                                    text=item,
                                    id=new_id(),
                                    src=SRC_DREAM,
                                    at=now.isoformat(timespec="seconds"),
                                    until=deadline.group(1),
                                    ref=refs,
                                )
                            )
                            library.store.write(page_now)
        # git commit + index rebuild are blocking subprocess/file work; keep
        # them off the event loop that is also serving streaming runs.
        if written:
            await asyncio.to_thread(library.store.commit, "整理：" + "、".join(written))
        # Checkpoint policy: advance only when every project in the window was
        # written. A conflict leaves it untouched so the retry includes the
        # skipped project; re-dreaming the already written ones is safe because
        # their user-owned lines are preserved and dream lines are regenerated.
        checkpoint_advanced = not conflicts
        if checkpoint_advanced:
            state_path.write_text(
                json.dumps({"checkpoint": now.isoformat(timespec="seconds")}, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            log.warning("memory.library.dream_checkpoint_held", checkpoint=checkpoint,
                        skipped=[item["project"] for item in conflicts])
        await asyncio.to_thread(library.index.sync)
        # 项目整理完之后，再把它顺手消化成语义候选：先提，再应用。
        #
        # 这两步以前只做了「提」。提议写进 语义候选.md 就没人再动它了——应用
        # 走的是另一条显式的 POST /consolidate?apply=true，没有任何定时路径去
        # 调，于是这个文件一路涨到三百多行、八条待定候选堆在里面，而它们本该
        # 进 我.md 变成长期记忆。提案不落地就等于没整理，所以两个阶段接在同一次
        # dream 里：propose 负责从最近的 episode 里提，apply 负责把文件里所有待
        # 定的候选真正写进去（apply 不需要模型，纯文件操作）。
        #
        # 顺序不能反：先 apply 会把这一轮刚提的候选漏掉，拖到下一轮。propose 失败
        # 时仍然继续 apply，把上一轮遗留的候选清掉——它自己有兜底，不会抛。
        consolidated = await run_consolidation(library, model_mgr)
        applied = await run_consolidation(library, model_mgr, apply=True)
        return {
            "ok": True,
            "projects": written,
            "skipped": conflicts,
            "checkpoint_advanced": checkpoint_advanced,
            "added": added,
            "changed": changed,
            "error": None,
            "consolidate": consolidated,
            "consolidate_applied": applied,
        }
    except Exception as exc:  # noqa: BLE001 - any failed phase must leave the checkpoint unchanged.
        # A failed consolidation must stay visible: keep the checkpoint where it
        # is (so the next run retries the same window) and log the full traceback
        # instead of returning a quiet {"ok": False} that looks like a no-op.
        log.exception("memory.library.dream_failed", error=str(exc), error_type=type(exc).__name__,
                      checkpoint=checkpoint, projects=sorted(groups))
        return {"ok": False, "projects": [], "added": 0, "changed": 0, "error": str(exc),
                "error_type": type(exc).__name__, "checkpoint": checkpoint}


__all__ = ["run_dream"]
