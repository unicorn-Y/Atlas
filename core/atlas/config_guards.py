"""配置写入护栏：键级 intent diff、逐段锁覆盖、R7 祖先规则与 secret-literal 拒绝。

单机配置写入只有一条路径，本模块把三件事收敛成一个可测的纯函数层加一个原子写入口：

* :func:`intent_diff` 把“调用方读到的文档 → 目标文档”固化成键级编辑（set/unset 叶子路径）。
  CAS 冲突后只把这个 intent 重新应用到新读到的文档上，**绝不重放调用方的整份旧文档**，
  这样别的写入方在此期间改过的键不会被我方覆盖。
* :func:`write_check` 用**逐段**前缀（不是字符串前缀）判断锁覆盖：锁 ``a.b`` 不覆盖 ``ab``；
  并执行 R7——在锁子树的严格祖先前写非对象值会通过深层合并替换掉整个锁子树，必须拒绝。
* :func:`secret_violations` 拒绝 secret 形状键名的明文值：只接受 ``${VAR}`` 形式的环境变量引用。

:func:`guarded_write` 是唯一的写入入口：校验路径/大小限制、secret 策略、锁规则，然后以
``atlas.atomic_io`` 原子落盘；带版本的 CAS 冲突会有限次重试并**只重放 intent**。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "MAX_DOCUMENT_BYTES",
    "MAX_ENCODED_BYTES",
    "MAX_LEAVES",
    "MAX_SEGMENTS",
    "MAX_SEGMENT_BYTES",
    "CasConflictError",
    "ConfigLockError",
    "ConfigPathError",
    "ConfigSecretError",
    "ConfigWriteBusyError",
    "Intent",
    "WriteReport",
    "apply_intent",
    "check_write",
    "covers",
    "decode_path",
    "encode_path",
    "enforce_intent_secret_policy",
    "enforce_secret_literal_policy",
    "file_cas",
    "flatten_leaves",
    "guarded_write",
    "intent_diff",
    "normalize_path",
    "secret_violations",
    "validate_document",
    "validate_segments",
    "write_check",
]

PathSegments = tuple[str, ...]
Locks = Sequence[tuple[PathSegments, str]]

MAX_SEGMENTS = 32
MAX_SEGMENT_BYTES = 256
MAX_ENCODED_BYTES = 2048
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_LEAVES = 4096
CAS_ATTEMPTS = 3

_RESERVED_SEGMENT = "__proto__"
_ENV_TEMPLATE_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_SECRET_EXACT = frozenset({
    "api_key", "apikey", "api-key", "token", "password", "passwd", "secret",
    "client_secret", "clientsecret", "private_key", "privatekey", "authorization",
    "auth_token", "access_token", "refresh_token", "credentials", "credential",
    "cookie", "cookies", "bearer",
})
_SECRET_SUFFIXES = (
    "_api_key", "_apikey", "_token", "_password", "_passwd", "_secret",
    "_private_key", "_credentials", "_credential", "-api-key", "-token",
    "-password", "-secret", "-private-key",
)
_SECRET_PREFIX_EXEMPT = ("max_", "min_", "num_", "count_", "total_")


class ConfigPathError(ValueError):
    """配置路径违反 wire 语法（段数/字节/控制字符/保留段）。"""


class ConfigLockError(PermissionError):
    """写入触及受锁路径（含 R7 祖先非对象规则）。"""

    def __init__(self, lock: PathSegments, level: str) -> None:
        self.lock = lock
        self.level = level
        super().__init__(f"配置路径 {encode_path(lock)!r} 受 {level} 锁保护，拒绝写入")


class ConfigSecretError(ValueError):
    """secret 形状的键名持有明文值（只允许 ``${VAR}``）。"""


class ConfigWriteBusyError(RuntimeError):
    """同一份配置正被另一个写入方持有（单机文件锁不可用，fail-closed）。"""


class CasConflictError(RuntimeError):
    """写入版本与存储中的当前版本不一致（CAS 冲突，可重新应用 intent 重试）。"""


# ---------------------------------------------------------------------------
# Path grammar (segment-wise, never string prefix)
# ---------------------------------------------------------------------------

def encode_path(segments: Sequence[str]) -> str:
    """把段元组编码成 wire 形式：``\\`` 与 ``.`` 转义后以 ``.`` 连接。"""
    return ".".join(str(segment).replace("\\", "\\\\").replace(".", "\\.") for segment in segments)


def decode_path(encoded: str) -> PathSegments:
    """解码 wire 形式路径；语法错误抛 :class:`ConfigPathError`。"""
    segments: list[str] = []
    current: list[str] = []
    index = 0
    text = str(encoded)
    while index < len(text):
        char = text[index]
        if char == "\\":
            if index + 1 >= len(text) or text[index + 1] not in "\\.":
                raise ConfigPathError(f"配置路径 {text!r} 含非法转义")
            current.append(text[index + 1])
            index += 2
            continue
        if char == ".":
            if not current:
                raise ConfigPathError(f"配置路径 {text!r} 含空段")
            segments.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    if not current:
        raise ConfigPathError(f"配置路径 {text!r} 含空段")
    segments.append("".join(current))
    validate_segments(segments, encoded=text)
    return tuple(segments)


def normalize_path(path: str | Sequence[str]) -> PathSegments:
    """把点分字符串或段序列统一成段元组（字符串允许 ``\\.`` 转义）。"""
    if isinstance(path, str):
        return decode_path(path)
    if isinstance(path, (bytes, bytearray)):
        raise ConfigPathError("配置路径不能是 bytes")
    segments = tuple(str(segment) for segment in path)
    validate_segments(segments)
    return segments


def validate_segments(segments: Sequence[str], *, encoded: str | None = None) -> None:
    """段数/编码字节/段字节/控制字符/保留段限制。"""
    shown = encoded if encoded is not None else encode_path(segments)
    if not 1 <= len(segments) <= MAX_SEGMENTS:
        raise ConfigPathError(f"配置路径 {shown!r} 必须为 1-{MAX_SEGMENTS} 段")
    if len(shown.encode("utf-8")) > MAX_ENCODED_BYTES:
        raise ConfigPathError(f"配置路径超过 {MAX_ENCODED_BYTES} 字节")
    for segment in segments:
        size = len(str(segment).encode("utf-8"))
        if not 1 <= size <= MAX_SEGMENT_BYTES:
            raise ConfigPathError(f"配置路径 {shown!r} 的段必须为 1-{MAX_SEGMENT_BYTES} 字节")
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in str(segment)):
            raise ConfigPathError(f"配置路径 {shown!r} 的段含控制字符")
        if segment == _RESERVED_SEGMENT:
            raise ConfigPathError(f"配置路径 {shown!r} 含保留段 {_RESERVED_SEGMENT!r}")


def covers(lock: Sequence[str], path: Sequence[str]) -> bool:
    """``lock`` 逐段覆盖 ``path``（段数相等的前缀）；``a.b`` 不覆盖 ``ab``。"""
    lock_segments = tuple(str(segment) for segment in lock)
    path_segments = tuple(str(segment) for segment in path)
    if len(lock_segments) > len(path_segments):
        return False
    return path_segments[: len(lock_segments)] == lock_segments


# ---------------------------------------------------------------------------
# Key-level intent diff
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Intent:
    """一次写入的键级意图：``sets`` 叶子赋值 + ``unsets`` 顶层删除。"""

    sets: dict[PathSegments, Any]
    unsets: tuple[PathSegments, ...]

    def is_empty(self) -> bool:
        return not self.sets and not self.unsets


_ABSENT = object()


def json_equal(left: Any, right: Any) -> bool:
    """结构相等：数字按值，但 ``True`` 不等于 ``1``。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            json_equal(x, y) for x, y in zip(left, right)
        )
    return type(left) is type(right) and left == right


def flatten_leaves(
    document: Mapping[str, Any], prefix: PathSegments = (),
) -> dict[PathSegments, Any]:
    """展开成叶子路径表；空映射本身算一个叶子（用于“建空段”）。"""
    leaves: dict[PathSegments, Any] = {}
    for key, value in document.items():
        path = prefix + (str(key),)
        if isinstance(value, Mapping) and value:
            leaves.update(flatten_leaves(value, path))
        else:
            leaves[path] = copy.deepcopy(value)
    return leaves


def intent_diff(
    base: Mapping[str, Any], new: Mapping[str, Any], prefix: PathSegments = (),
) -> Intent:
    """``base → new`` 的键级意图。

    base 中不是映射（缺失或标量）而 new 是映射时，展开成叶子 set——写
    ``terminal.timeout`` 不该把重试期间别的写入方放进 ``terminal`` 的键一起替换掉。
    只有空映射保留为整体值（没有叶子可命名），:func:`apply_intent` 对已存在的映射不覆盖。
    """
    sets: dict[PathSegments, Any] = {}
    unsets: list[PathSegments] = []
    for raw_key, value in new.items():
        key = str(raw_key)
        path = prefix + (key,)
        old = base.get(key, _ABSENT)
        if isinstance(value, Mapping) and value and not isinstance(old, Mapping):
            sets.update(flatten_leaves(value, path))
        elif raw_key not in base:
            sets[path] = copy.deepcopy(value)
        elif isinstance(old, Mapping) and isinstance(value, Mapping):
            nested = intent_diff(old, value, path)
            sets.update(nested.sets)
            unsets.extend(nested.unsets)
        elif not json_equal(old, value):
            sets[path] = copy.deepcopy(value)
    unsets.extend(prefix + (str(key),) for key in base if key not in new)
    return Intent(sets, tuple(unsets))


def apply_intent(document: Mapping[str, Any], intent: Intent) -> dict[str, Any]:
    """把 intent 应用到（新读到的）文档上，返回新文档；不修改入参。"""
    out = copy.deepcopy(dict(document))
    for path, value in intent.sets.items():
        if isinstance(value, Mapping) and not value:
            found, current = _get_path(out, path)
            if found and isinstance(current, dict):
                continue  # “这里是映射”：已经是映射，保留其中已有的键
        _set_path(out, path, copy.deepcopy(value))
    for path in intent.unsets:
        _pop_path(out, path)
    return out


def _set_path(document: dict[str, Any], path: PathSegments, value: Any) -> None:
    node = document
    for segment in path[:-1]:
        child = node.get(segment)
        if not isinstance(child, dict):
            child = {}
            node[segment] = child
        node = child
    node[path[-1]] = value


def _pop_path(document: dict[str, Any], path: PathSegments) -> bool:
    node: Any = document
    for segment in path[:-1]:
        if not isinstance(node, dict):
            return False
        node = node.get(segment)
        if not isinstance(node, dict):
            return False
    if isinstance(node, dict) and path[-1] in node:
        del node[path[-1]]
        return True
    return False


def _get_path(document: Mapping[str, Any], path: PathSegments) -> tuple[bool, Any]:
    node: Any = document
    for segment in path:
        if not isinstance(node, Mapping) or segment not in node:
            return False, None
        node = node[segment]
    return True, node


# ---------------------------------------------------------------------------
# Lock rules (segment prefix + R7)
# ---------------------------------------------------------------------------

def _touched(path: PathSegments, value: Any) -> Iterator[tuple[PathSegments, Any]]:
    """``set path = value`` 触及的 (路径, 写入值)：路径本身与 value 内所有路径，只下钻映射。"""
    yield path, value
    if isinstance(value, Mapping):
        for key, child in value.items():
            yield from _touched(path + (str(key),), child)


def write_check(
    intent: Intent, locks: Locks,
) -> tuple[PathSegments, str] | None:
    """拒绝这次写入的 ``(锁路径, 级别)``，或 None。规则：

    1. unset 一个被锁覆盖的路径；
    2. set 的写入路径（含 value 内部）被锁覆盖；
    3. R7：在锁的严格祖先前写非对象值，会通过深层合并替换整个锁子树。
    """
    for path in intent.unsets:
        for lock, level in locks:
            # 删除一个被锁覆盖的路径，或删除锁的严格祖先（等于删掉整棵锁子树）。
            if covers(lock, path) or covers(path, lock):
                return lock, level
    for path, value in intent.sets.items():
        for touched, touched_value in _touched(path, value):
            for lock, level in locks:
                if covers(lock, touched):
                    return lock, level
                if (
                    len(touched) < len(lock)
                    and covers(touched, lock)
                    and not isinstance(touched_value, Mapping)
                ):
                    return lock, level
    return None


def check_write(intent: Intent, locks: Locks) -> None:
    """``write_check`` 的抛异常版本。"""
    verdict = write_check(intent, locks)
    if verdict is not None:
        lock, level = verdict
        raise ConfigLockError(lock, level)


# ---------------------------------------------------------------------------
# Document limits and secret-literal policy
# ---------------------------------------------------------------------------

def _walk_leaves(
    document: Mapping[str, Any], prefix: PathSegments = (),
) -> Iterator[tuple[PathSegments, Any]]:
    for key, value in document.items():
        path = prefix + (str(key),)
        if isinstance(value, Mapping) and value:
            yield from _walk_leaves(value, path)
        else:
            yield path, value


def validate_document(document: Mapping[str, Any]) -> None:
    """整份文档的路径/大小限制（写入前一次性拒绝）。"""
    if not isinstance(document, Mapping):
        raise ConfigPathError("配置文档必须是映射")
    leaves = 0
    for path, _value in _walk_leaves(document):
        leaves += 1
        validate_segments(path)
    if leaves > MAX_LEAVES:
        raise ConfigPathError(f"配置文档叶子数超过 {MAX_LEAVES}")
    payload = json.dumps(document, ensure_ascii=False, default=str).encode("utf-8")
    if len(payload) > MAX_DOCUMENT_BYTES:
        raise ConfigPathError(f"配置文档超过 {MAX_DOCUMENT_BYTES} 字节")


def _secret_shaped(segment: str) -> bool:
    folded = str(segment).casefold()
    if folded in _SECRET_EXACT:
        return True
    if folded.startswith(_SECRET_PREFIX_EXEMPT):
        return False
    return folded.endswith(_SECRET_SUFFIXES)


def secret_violations(document: Mapping[str, Any]) -> list[tuple[PathSegments, str]]:
    """secret 形状键名（任一段命中）的违规叶子：明文 / 非字符串 / 非 ``${VAR}``。"""
    problems: list[tuple[PathSegments, str]] = []
    for path, value in _walk_leaves(document):
        if not any(_secret_shaped(segment) for segment in path):
            continue
        if not isinstance(value, str):
            problems.append((path, "non_string"))
        elif not _ENV_TEMPLATE_RE.match(value.strip()):
            problems.append((path, "plaintext"))
    return problems


def enforce_secret_literal_policy(document: Mapping[str, Any]) -> None:
    """secret 形状键名只允许 ``${VAR}`` 值；违规抛 :class:`ConfigSecretError`。"""
    _raise_secret_problems(secret_violations(document))


def enforce_intent_secret_policy(intent: Intent) -> None:
    """只检查本次 intent 写入的值（重放时别把别的写入方留下的明文算到我方头上）。"""
    problems: list[tuple[PathSegments, str]] = []
    for path, value in intent.sets.items():
        probe: dict[str, Any] = {}
        _set_path(probe, path, value)
        problems.extend(secret_violations(probe))
    _raise_secret_problems(problems)


def _raise_secret_problems(problems: Sequence[tuple[PathSegments, str]]) -> None:
    if not problems:
        return
    details = ", ".join(f"{encode_path(path)}({reason})" for path, reason in list(problems)[:5])
    raise ConfigSecretError(
        f"密钥类配置只允许 ${{VAR}} 形式的环境变量引用，拒绝明文写入：{details}"
    )


# ---------------------------------------------------------------------------
# File-level CAS
# ---------------------------------------------------------------------------

def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class _FileState:
    document: dict[str, Any]
    version: str


def _read_json_file(path: Path) -> _FileState:
    try:
        payload = path.read_bytes()
    except FileNotFoundError:
        return _FileState({}, "")
    except OSError as exc:
        raise CasConflictError(f"无法读取配置文件 {path}: {exc}") from exc
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CasConflictError(f"配置文件 {path} 不是有效 JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise CasConflictError(f"配置文件 {path} 的顶层必须是对象")
    return _FileState(document, _digest(payload))


def _lock_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.guard.lock")


@contextmanager
def _exclusive_file_lock(path: Path) -> Iterator[None]:
    """单机互斥：``O_CREAT | O_EXCL`` 创建锁文件（跨进程有效）；不可用即 fail-closed。"""
    lock = _lock_path(path)
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = _acquire_lock(lock)
    try:
        yield
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            lock.unlink()
        except OSError:
            pass


def _acquire_lock(lock: Path) -> int:
    """取锁文件描述符；撞上活跃锁立即 :class:`ConfigWriteBusyError`，过期锁清理一次后重试。"""
    try:
        return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError as exc:
        try:
            stale = lock.stat().st_mtime
        except OSError:
            stale = None
        if stale is None or (time.time() - stale) <= 30.0:
            raise ConfigWriteBusyError(f"配置正被另一个写入方修改：{lock}") from exc
        try:
            lock.unlink()
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError as retry_exc:
            raise ConfigWriteBusyError(f"配置正被另一个写入方修改：{lock}") from retry_exc
        except OSError as retry_exc:
            raise ConfigWriteBusyError(f"配置写入锁不可用：{lock}") from retry_exc
    except OSError as exc:
        raise ConfigWriteBusyError(f"配置写入锁不可用：{lock}") from exc


def _write_json_file(path: Path, document: Mapping[str, Any], expected_version: str) -> str:
    """在单机文件锁内核对版本后原子写入；版本漂移抛 :class:`CasConflictError`。"""
    from atlas import atomic_io

    with _exclusive_file_lock(path):
        current = _read_json_file(path)
        if current.version != expected_version:
            raise CasConflictError("配置在读取后被其他写入方修改")
        payload = json.dumps(dict(document), ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        atomic_io.atomic_write_text(path, payload, create_parents=True)
        return _digest(payload.encode("utf-8"))


def file_cas(
    path: str | Path,
) -> tuple[
    Callable[[], tuple[dict[str, Any], str]],
    Callable[[Mapping[str, Any], str], None],
]:
    """默认单机文件 CAS 的 ``(read, write)`` 对；``write`` 的版本不符时抛 CasConflictError。"""
    target = Path(path)

    def read() -> tuple[dict[str, Any], str]:
        state = _read_json_file(target)
        return state.document, state.version

    def write(document: Mapping[str, Any], expected_version: str) -> None:
        _write_json_file(target, document, expected_version)

    return read, write


# ---------------------------------------------------------------------------
# The guarded write entry point
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class WriteReport:
    """一次成功写入的结果：最终文档、实际意图与尝试次数。"""

    document: dict[str, Any]
    intent: Intent
    attempts: int
    version: str


def guarded_write(
    path: str | Path | None,
    document: Mapping[str, Any],
    locks: Locks = (),
    *,
    base_document: Mapping[str, Any] | None = None,
    read: Callable[[], tuple[dict[str, Any], str]] | None = None,
    write: Callable[[Mapping[str, Any], str], None] | None = None,
    max_attempts: int = CAS_ATTEMPTS,
    secret_policy: bool = True,
) -> WriteReport:
    """单机配置写入的唯一护栏入口。

    ``document`` 是调用方想写入的目标文档；``base_document`` 是它读到的那份（缺省则用 ``read``
    或文件当前内容）。CAS 冲突后只把 :func:`intent_diff` 的结果重新应用到新读到的文档，
    有限次重试（默认 3 次），绝不整份重放 ``document``。默认路径写入走 ``atlas.atomic_io``。
    """
    target = Path(path) if path is not None else None
    if read is None and write is None and target is not None:
        read, write = file_cas(target)
    if read is None and base_document is None:
        base: dict[str, Any] = {}
        store: dict[str, Any] = {}
        version = ""
    elif read is not None:
        fresh, version = read()
        store = dict(fresh)
        base = dict(base_document) if base_document is not None else dict(fresh)
    else:
        raise ConfigPathError("guarded_write 需要 path、read 或 base_document 之一")

    goal = copy.deepcopy(dict(document))
    validate_document(goal)

    intent = intent_diff(base, goal)
    check_write(intent, locks)
    if secret_policy:
        # 只检查本次真正改写的值：历史文档里别人留下的明文密钥不该阻塞一次无关写入。
        enforce_intent_secret_policy(intent)

    attempts = 0
    for attempts in range(1, max(1, int(max_attempts)) + 1):
        # 落盘的永远是“intent 应用到当前存储文档”，不是调用方的整份旧文档：
        # 别的写入方在调用方读取之后改过的键必须保留。
        goal = apply_intent(store, intent)
        validate_document(goal)
        if secret_policy:
            enforce_intent_secret_policy(intent)
        try:
            if write is None:
                if target is None:
                    raise ConfigPathError("guarded_write 缺少 write 或 path")
                written_version = _write_json_file(target, goal, version)
            else:
                write(goal, version)
                written_version = ""
            return WriteReport(goal, intent, attempts, written_version)
        except CasConflictError:
            if attempts >= max(1, int(max_attempts)) or read is None:
                raise
            store, version = read()
    raise CasConflictError("配置写入重试耗尽")  # pragma: no cover - 循环内必然 return/raise
