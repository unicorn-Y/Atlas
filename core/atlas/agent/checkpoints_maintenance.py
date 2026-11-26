"""Checkpoint 维护面：带锁修剪、profile 改名 rekey、/undo 提示、ref 歧义解析。

存储仍是 :class:`atlas.agent.checkpoints.ShadowGitCheckpointStore` 的字节快照布局
（``<storage_dir>/<id>/files/...`` + ``manifest.json``）；本模块只补“维护”语义：

* **修剪带锁且 fail-closed**：整个修剪在一个跨进程文件锁里完成；锁不可用立即
  :class:`PruneBusy`，一个快照都不删。删除条件必须**可证明安全**：manifest 有效、超过保留
  期、不是该 workspace 的最新一份、没有被引用；任何一项证明不了就保留。
* **部分失败留 GC_PENDING**：有删除失败时原子写 ``.gc-pending`` 标记，下一次维护据此重试。
* **profile rekey**：profile 目录改名后，manifest 里的绝对路径按“旧根 → 新根”重写；
  只要有绝对路径落在旧根之外就整份拒绝，绝不猜。
* **/undo 提示**：只列“快照里真的有字节、可被 restore 还原”的文件路径。
* **ref 解析**：完整 hash 精确命中优先；短 hash 前缀唯一才接受；列表序号只在没有歧义时用。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "GC_PENDING_NAME",
    "MAX_NAMED_FILES",
    "AmbiguousRefError",
    "PruneBusy",
    "PruneError",
    "PruneReport",
    "RekeyReport",
    "SnapshotInfo",
    "clear_gc_pending",
    "gc_pending",
    "prune_checkpoints",
    "prune_store",
    "rekey_profile_manifests",
    "rekey_store",
    "resolve_checkpoint_ref",
    "rollback_restorable_files",
    "scan_snapshots",
    "store_lock",
    "store_lock_path",
    "undo_hint",
]

logger = logging.getLogger("atlas.agent.checkpoints_maintenance")

GC_PENDING_NAME = ".gc-pending"
MAX_NAMED_FILES = 8
_MIN_HASH_PREFIX = 4
_LOCK_HELD: set[str] = set()
_LOCK_GUARD = threading.Lock()


class PruneBusy(RuntimeError):  # noqa: N818 - 契约名（调用方按此类型 fail-closed）
    """另一个维护者持有快照 store 锁：拒绝修剪，一个都不删。"""


class PruneError(RuntimeError):
    """修剪在证明安全之前停下。"""


class AmbiguousRefError(ValueError):
    """引用同时像列表序号和短 hash（或命中多个短 hash），拒绝猜测。"""


def store_lock_path(base: str | Path) -> Path:
    """锁文件放在 store 目录之外，避免被 clear/迁移替换 inode。"""
    resolved = Path(base).resolve()
    return resolved.with_name(f".{resolved.name}.lock")


def _try_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        try:
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            logger.debug("checkpoint lock unlock failed", exc_info=True)
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        logger.debug("checkpoint lock unlock failed", exc_info=True)


@contextmanager
def store_lock(base: str | Path) -> Iterator[None]:
    """跨进程 + 同进程互斥的 store 锁；拿不到就 :class:`PruneBusy`（fail-closed）。"""
    lock = store_lock_path(base)
    lock.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock)
    with _LOCK_GUARD:
        if key in _LOCK_HELD:
            raise PruneBusy(f"checkpoint store 正被同进程的另一个维护者使用：{lock}")
        _LOCK_HELD.add(key)
    descriptor = -1
    try:
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise PruneBusy(f"checkpoint store 锁不可用：{lock}") from exc
        if not _try_lock(descriptor):
            raise PruneBusy(f"checkpoint store 正被另一个进程使用：{lock}")
        try:
            yield
        finally:
            _unlock(descriptor)
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                logger.debug("checkpoint lock close failed", exc_info=True)
        with _LOCK_GUARD:
            _LOCK_HELD.discard(key)


# ---------------------------------------------------------------------------
# Manifest scan / validation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SnapshotInfo:
    """一个快照目录的可证明信息；``reason`` 非空表示 manifest 无效。"""

    id: str
    path: Path
    created_at: float | None = None
    workspace: str | None = None
    size: int = 0
    reason: str | None = None

    @property
    def valid(self) -> bool:
        return self.reason is None


def _manifest_of(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    manifest_path = path / "manifest.json"
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, "manifest_missing"
    except (OSError, ValueError) as exc:
        return None, f"manifest_unreadable:{exc}"
    if not isinstance(data, dict):
        return None, "manifest_not_object"
    if str(data.get("id") or "") != path.name:
        return None, "id_mismatch"
    if not isinstance(data.get("workspace"), str) or not data["workspace"]:
        return None, "workspace_missing"
    files = data.get("files")
    if not isinstance(files, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("path"), str) for item in files
    ):
        return None, "files_invalid"
    try:
        datetime.fromisoformat(str(data["created_at"]).replace("Z", "+00:00"))
    except (KeyError, ValueError):
        return None, "created_at_invalid"
    return data, None


def _epoch(value: str) -> float:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _dir_size(path: Path) -> int:
    try:
        return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    except OSError:
        return 0


def scan_snapshots(storage_dir: str | Path) -> list[SnapshotInfo]:
    """扫描 store 目录；manifest 无效的项也被列出（``valid`` 为假），供“不删”判定。"""
    base = Path(storage_dir)
    if not base.is_dir():
        return []
    snapshots: list[SnapshotInfo] = []
    for manifest_path in sorted(base.glob("*/manifest.json")):
        folder = manifest_path.parent
        manifest, reason = _manifest_of(folder)
        if manifest is None:
            snapshots.append(SnapshotInfo(folder.name, folder, reason=reason))
            continue
        snapshots.append(SnapshotInfo(
            id=folder.name,
            path=folder,
            created_at=_epoch(manifest["created_at"]),
            workspace=str(manifest["workspace"]),
            size=_dir_size(folder),
        ))
    return snapshots


# ---------------------------------------------------------------------------
# Prune (fail-closed, provably safe only)
# ---------------------------------------------------------------------------

@dataclass
class PruneReport:
    """一次修剪的结果；``gc_pending`` 为真表示有删除失败、需要下一次重试。"""

    scanned: int = 0
    deleted: int = 0
    kept_newest: int = 0
    kept_referenced: int = 0
    kept_young: int = 0
    kept_invalid: int = 0
    errors: int = 0
    gc_pending: bool = False
    deleted_ids: list[str] = field(default_factory=list)
    error_details: list[str] = field(default_factory=list)


def gc_pending(storage_dir: str | Path) -> bool:
    return (Path(storage_dir) / GC_PENDING_NAME).is_file()


def _mark_gc_pending(storage_dir: Path, now: datetime, errors: Sequence[str]) -> None:
    """部分失败的标记用原子写落盘（临时文件 + replace），不留半行。"""
    from atlas import atomic_io

    payload = json.dumps({
        "at": now.isoformat(), "errors": list(errors)[:20],
    }, ensure_ascii=False, indent=2) + "\n"
    try:
        atomic_io.atomic_write_text(
            storage_dir / GC_PENDING_NAME, payload, create_parents=True,
        )
    except OSError:
        logger.warning("无法写入 checkpoint GC_PENDING 标记", exc_info=True)


def clear_gc_pending(storage_dir: str | Path) -> None:
    """回收完成（或人工确认）后清掉 pending 标记。"""
    try:
        (Path(storage_dir) / GC_PENDING_NAME).unlink()
    except FileNotFoundError:
        return
    except OSError:
        logger.debug("清除 checkpoint GC_PENDING 失败", exc_info=True)


def _referenced_ids(referenced: Iterable[str | Path]) -> set[str]:
    ids: set[str] = set()
    for entry in referenced:
        text = str(entry)
        ids.add(text)
        ids.add(Path(text).name)
    return ids


def prune_checkpoints(
    storage_dir: str | Path,
    *,
    retention_days: float = 7.0,
    now: datetime | None = None,
    referenced: Iterable[str | Path] = (),
    remove: Callable[[Path], None] = shutil.rmtree,
) -> PruneReport:
    """保守修剪：只删“旧 + 非最新 + 未引用 + manifest 有效”的快照。

    锁不可用时抛 :class:`PruneBusy`，调用方必须当作拒绝（不吞异常、不删任何东西）。
    """
    base = Path(storage_dir).resolve()
    report = PruneReport()
    if not base.is_dir():
        return report
    current = now or datetime.now(UTC)
    cutoff = current.timestamp() - max(0.0, float(retention_days)) * 86400.0
    protected = _referenced_ids(referenced)
    with store_lock(base):
        snapshots = scan_snapshots(base)
        report.scanned = len(snapshots)
        newest_info: dict[str, SnapshotInfo] = {}
        for snapshot in snapshots:
            if snapshot.valid and snapshot.workspace is not None:
                leader = newest_info.get(snapshot.workspace)
                if leader is None or (snapshot.created_at or 0) > (leader.created_at or 0):
                    newest_info[snapshot.workspace] = snapshot
        newest = {workspace: info.id for workspace, info in newest_info.items()}
        failures: list[str] = []
        for snapshot in snapshots:
            if not snapshot.valid:
                report.kept_invalid += 1
                continue
            if snapshot.id in protected or str(snapshot.path) in protected:
                report.kept_referenced += 1
                continue
            if snapshot.workspace is not None and newest.get(snapshot.workspace) == snapshot.id:
                report.kept_newest += 1
                continue
            if snapshot.created_at is None or snapshot.created_at >= cutoff:
                report.kept_young += 1
                continue
            try:
                remove(snapshot.path)
            except OSError as exc:
                report.errors += 1
                report.error_details.append(f"{snapshot.id}: {exc}")
                failures.append(f"{snapshot.id}: {exc}")
                continue
            if snapshot.path.exists():
                # 删除没有真正完成（Windows 上常见：句柄未释放）：同样算部分失败。
                report.errors += 1
                report.error_details.append(f"{snapshot.id}: 目录仍存在")
                failures.append(f"{snapshot.id}: 目录仍存在")
                continue
            report.deleted += 1
            report.deleted_ids.append(snapshot.id)
        if failures:
            _mark_gc_pending(base, current, failures)
        report.gc_pending = gc_pending(base)
    return report


def prune_store(
    store: Any,
    *,
    retention_days: float = 7.0,
    now: datetime | None = None,
    referenced: Iterable[str | Path] = (),
) -> PruneReport:
    """``ShadowGitCheckpointStore`` 形状的入口（``store.storage_dir``）。"""
    storage_dir = getattr(store, "storage_dir", None)
    if storage_dir is None:
        raise PruneError("checkpoint store 没有 storage_dir")
    return prune_checkpoints(
        storage_dir, retention_days=retention_days, now=now, referenced=referenced,
    )


# ---------------------------------------------------------------------------
# Profile rename rekey
# ---------------------------------------------------------------------------

@dataclass
class RekeyReport:
    """rekey 统计；``refused`` 是“路径越出旧根”等不能安全重写的快照。"""

    scanned: int = 0
    rekeyed: int = 0
    skipped: int = 0
    refused: int = 0
    errors: int = 0
    details: list[str] = field(default_factory=list)


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _rebase(value: str, old_root: Path, new_root: Path) -> str | None:
    """绝对路径从旧根换到新根；不在旧根下返回 None。"""
    candidate = Path(value)
    if not candidate.is_absolute():
        return value
    if not _under(candidate.resolve(), old_root):
        return None
    return str(new_root / candidate.resolve().relative_to(old_root))


def rekey_profile_manifests(
    storage_dir: str | Path,
    old_root: str | Path,
    new_root: str | Path,
    *,
    dry_run: bool = False,
) -> RekeyReport:
    """profile 目录改名后重写 manifest 绝对路径；任一绝对路径越出旧根则整份拒绝。"""
    from atlas import atomic_io

    base = Path(storage_dir)
    old = Path(old_root).resolve()
    new = Path(new_root).resolve()
    report = RekeyReport()
    if not base.is_dir():
        return report
    for manifest_path in sorted(base.glob("*/manifest.json")):
        folder = manifest_path.parent
        manifest, reason = _manifest_of(folder)
        report.scanned += 1
        if manifest is None:
            report.refused += 1
            report.details.append(f"{folder.name}: {reason}")
            continue
        workspace = str(manifest["workspace"])
        workspace_path = Path(workspace)
        if not workspace_path.is_absolute() or not _under(workspace_path.resolve(), old):
            report.skipped += 1
            continue
        updated = dict(manifest)
        rebased_workspace = _rebase(workspace, old, new)
        if rebased_workspace is None:  # pragma: no cover - 上面的 _under 已经保证
            report.refused += 1
            continue
        updated["workspace"] = rebased_workspace
        refused = False
        files: list[dict[str, Any]] = []
        for item in manifest.get("files") or []:
            entry = dict(item)
            rebased = _rebase(str(entry.get("path")), old, new)
            if rebased is None:
                refused = True
                report.details.append(f"{folder.name}: 路径越出旧根 {entry.get('path')!r}")
                break
            entry["path"] = rebased
            files.append(entry)
        if refused:
            report.refused += 1
            continue
        updated["files"] = files
        scopes: list[dict[str, Any]] = []
        for scope in manifest.get("scopes") or []:
            entry = dict(scope)
            rebased = _rebase(str(entry.get("path")), old, new)
            if rebased is None:
                refused = True
                report.details.append(f"{folder.name}: scope 越出旧根 {entry.get('path')!r}")
                break
            entry["path"] = rebased
            scopes.append(entry)
        if refused:
            report.refused += 1
            continue
        if "scopes" in manifest:
            updated["scopes"] = scopes
        if dry_run:
            report.rekeyed += 1
            continue
        try:
            payload = json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
            atomic_io.atomic_write_text(manifest_path, payload)
        except OSError as exc:
            report.errors += 1
            report.details.append(f"{folder.name}: 写入失败 {exc}")
            continue
        report.rekeyed += 1
    return report


def rekey_store(
    store: Any, old_root: str | Path, new_root: str | Path, *, dry_run: bool = False,
) -> RekeyReport:
    storage_dir = getattr(store, "storage_dir", None)
    if storage_dir is None:
        raise PruneError("checkpoint store 没有 storage_dir")
    return rekey_profile_manifests(storage_dir, old_root, new_root, dry_run=dry_run)


# ---------------------------------------------------------------------------
# /undo rollback hint
# ---------------------------------------------------------------------------

def rollback_restorable_files(snapshot_dir: str | Path) -> list[str]:
    """快照里真的有字节、restore 能写回工作区的文件相对路径（不含目录/删除项）。"""
    folder = Path(snapshot_dir)
    manifest, _reason = _manifest_of(folder)
    if manifest is None:
        return []
    restorable: list[str] = []
    for item in manifest.get("files") or []:
        if item.get("directory") or item.get("exists") is not True:
            continue
        relative = str(item.get("path") or "")
        if not relative:
            continue
        source = folder / "files" / relative
        if source.is_file():
            restorable.append(relative)
    return sorted(dict.fromkeys(restorable))


def format_undo_hint(files: Sequence[str], *, max_files: int = MAX_NAMED_FILES) -> str:
    """中文 /undo 提示：只承诺“改动过、可还原”，不承诺一定要回滚。"""
    if not files:
        return ""
    named = list(files[: max(1, int(max_files))])
    tail = f" 等 {len(files)} 个文件" if len(files) > len(named) else ""
    return f"撤销的这几轮改动过以下文件，可用 /rollback 选择检查点还原：{', '.join(named)}{tail}"


def undo_hint(
    storage_dir: str | Path, checkpoint_id: str, *, max_files: int = MAX_NAMED_FILES,
) -> dict[str, Any] | None:
    """``/undo`` 之后的提示载荷；没有可还原文件时返回 None。"""
    if Path(checkpoint_id).name != checkpoint_id:
        return None
    snapshot = Path(storage_dir) / checkpoint_id
    files = rollback_restorable_files(snapshot)
    if not files:
        return None
    return {
        "id": checkpoint_id,
        "files": files,
        "text": format_undo_hint(files, max_files=max_files),
    }


# ---------------------------------------------------------------------------
# Reference resolution (list ordinal vs short hash)
# ---------------------------------------------------------------------------

def resolve_checkpoint_ref(checkpoints: Sequence[dict[str, Any]], ref: str) -> str:
    """把 ``/rollback`` 参数解析成 checkpoint id。

    规则：完整 hash 精确命中优先；4+ 字符的短 hash 前缀唯一才接受（多个即歧义报错）；
    数字序号（无前导零、1..N）只在它同时命中另一个短 hash 时报歧义；其余短数字保持
    “无效编号”错误，其他字符串原样透传（由 restore 校验）。
    """
    text = (ref or "").strip()
    if not text:
        raise ValueError("检查点编号不能为空")
    ids = [str(item.get("id") or item.get("hash") or "") for item in checkpoints]
    if text in ids:
        return text  # 完整 hash 精确命中压过一切
    ordinal: int | None = None
    if text.isdigit() and not text.startswith("0") and int(text) <= len(ids):
        ordinal = int(text) - 1
    prefix_matches = [
        index for index, checkpoint_id in enumerate(ids)
        if len(text) >= _MIN_HASH_PREFIX and checkpoint_id.startswith(text)
    ] if len(text) >= _MIN_HASH_PREFIX else []
    if len(prefix_matches) > 1:
        raise AmbiguousRefError(f"检查点引用 {text!r} 同时命中多个 hash，请写完整 hash")
    if len(prefix_matches) == 1:
        if ordinal is not None and prefix_matches[0] != ordinal:
            raise AmbiguousRefError(
                f"检查点引用 {text!r} 既是序号也是另一个检查点的短 hash，请写完整 hash",
            )
        return ids[prefix_matches[0]]
    if ordinal is not None:
        return ids[ordinal]
    if text.isdigit() and len(text) < _MIN_HASH_PREFIX:
        raise ValueError(f"无效的检查点编号，请使用 1-{len(ids)}")
    return text
