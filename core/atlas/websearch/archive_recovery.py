"""受阻页面的存档恢复阶梯：Wayback → archive.today（4 域名轮换）→ Jina Reader。

只在调用方已经判定“原站受阻/失败”时使用：依次向第三方副本要一份可读正文，并把
“快照还是实时”作为 provenance 一起返回。这个领域里假 200 是常态，所以每一级都要先过
内容校验再算成功：

* **最小字节**：Wayback / archive.today 至少 3072 字节，Jina Reader 至少 512 字节；
* **interstitial 标题**：``Just a moment`` / ``Attention Required`` 之类不是你要的页面；
* **回跳桩**：小于 8192 字节且带 ``meta refresh`` / ``window.location`` 并指向原站的
  200 页面（AMP 缓存的经典失败态）。

Wayback discovery API 的限流比快照服务狠得多：discovery 失败或 429 时退化为
``/web/2/<url>`` 的跳转形式（存在快照时跳过去，否则 404 页被最小字节校验拦下）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "ARCHIVE_TODAY_HOSTS",
    "INTERSTITIAL_TITLES",
    "MIN_BODY_BYTES",
    "ArchiveEndpoints",
    "Attempt",
    "Recovery",
    "recover_page",
    "recover_page_async",
    "recover_pages",
    "validate_body",
]

USER_AGENT = "Atlas/1.0 (+archive-recovery)"
JINA_KEY_ENV = "JINA_API_KEY"

ARCHIVE_TODAY_HOSTS: tuple[str, ...] = (
    "https://archive.ph",
    "https://archive.md",
    "https://archive.li",
    "https://archive.is",
)

INTERSTITIAL_TITLES: tuple[str, ...] = (
    "just a moment",
    "redirecting",
    "google search",
    "attention required",
    "access denied",
    "are you a robot",
    "one more step",
)

MIN_BODY_BYTES: dict[str, int] = {"wayback": 3072, "archive_today": 3072, "jina": 512}

REDIRECT_STUB_RE = re.compile(
    r"http-equiv=[\"']?refresh|window\.location|location\.replace", re.IGNORECASE,
)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SNAPSHOT_STAMP_RE = re.compile(r"/web/(\d{14})")
_REDIRECT_STUB_MAX_BYTES = 8192


@dataclass(frozen=True)
class ArchiveEndpoints:
    """三级阶梯的 URL 模板；测试把宿主换成回环服务器。"""

    wayback_discovery: str = "https://archive.org/wayback/available?url={url}"
    wayback_snapshot: str = "https://web.archive.org/web/{stamp}/{url}"
    archive_today_hosts: tuple[str, ...] = ARCHIVE_TODAY_HOSTS
    jina: str = "https://r.jina.ai/{url}"


@dataclass(frozen=True)
class Attempt:
    """一次 provider 尝试的结果（含被拒原因）。"""

    provider: str
    url: str
    status: int
    bytes: int
    rejection: str | None = None


@dataclass
class Recovery:
    """恢复结果与 provenance；``recovered=False`` 时 ``body`` 为空。"""

    recovered: bool
    source_url: str
    served_by: str | None = None
    snapshot_url: str | None = None
    snapshot_at: str | None = None
    body: bytes = b""
    valid: bool = False
    attempts: list[Attempt] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return len(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace") if self.body else ""

    def provenance(self) -> dict[str, Any]:
        """统一的 provenance 形状（``served_by`` / 快照 URL / 快照时间 / 字节数 / 是否有效）。"""
        return {
            "served_by": self.served_by,
            "snapshot_url": self.snapshot_url,
            "snapshot_at": self.snapshot_at,
            "source_url": self.source_url,
            "bytes": self.bytes,
            "valid": self.valid,
        }

    def attempt_labels(self) -> list[str]:
        return [attempt.provider for attempt in self.attempts]

    def to_extract_page(self, *, char_limit: int = 20_000) -> dict[str, Any]:
        """转成 websearch provider 的 page 形状（调用方只在受阻页面上拼装）。"""
        text = self.text[: max(0, int(char_limit))]
        metadata = {
            **self.provenance(),
            "attempts": len(self.attempts),
            "failures": list(self.failures),
            "archive_recovery": True,
        }
        return {
            "url": self.source_url,
            "title": _page_title(self.body),
            "content": text,
            "metadata": metadata,
        }


def _page_title(body: bytes) -> str:
    match = TITLE_RE.search(body[:65536].decode("utf-8", "replace"))
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def validate_body(body: bytes, route: str, target_url: str) -> str | None:
    """校验候选正文；返回拒绝原因，``None`` 表示看起来是真内容。"""
    floor = MIN_BODY_BYTES.get(route, 3072)
    if len(body) < floor:
        return f"body_too_small:{len(body)}<{floor}"
    text = body.decode("utf-8", "replace")
    title = _page_title(body).casefold()
    for marker in INTERSTITIAL_TITLES:
        if marker in title:
            return f"interstitial_title:{marker!r}"
    if len(body) < _REDIRECT_STUB_MAX_BYTES and REDIRECT_STUB_RE.search(text):
        target_host = (urllib.parse.urlsplit(target_url).hostname or "").casefold()
        if target_host and target_host in text.casefold():
            return "redirect_stub_to_origin"
    return None


def _http_get(
    url: str,
    timeout: float,
    *,
    headers: dict[str, str] | None = None,
    opener: Any | None = None,
) -> tuple[int, bytes, str]:
    """GET ``url``（跟随跳转），返回 ``(status, body, final_url)``；网络错误状态记 0。"""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})},
    )
    open_url = opener.open if opener is not None else urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200) or 200), response.read(), response.geturl()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read() if exc.fp is not None else b""
        except OSError:
            body = b""
        return int(exc.code or 0), body, exc.geturl() or url
    except (urllib.error.URLError, OSError, ValueError):
        return 0, b"", url


def _wayback_discovery(
    url: str, endpoints: ArchiveEndpoints, timeout: float, opener: Any | None,
    attempts: list[Attempt], failures: list[str],
) -> tuple[str | None, str | None]:
    """discovery API → ``(snapshot_url, snapshot_at)``；失败/限流返回 ``(None, None)``。"""
    discovery_url = endpoints.wayback_discovery.format(
        url=urllib.parse.quote(url, safe=""),
    )
    status, raw, _final = _http_get(discovery_url, timeout, opener=opener)
    attempts.append(Attempt("wayback_discovery", discovery_url, status, len(raw)))
    if status != 200:
        failures.append(f"wayback: discovery status {status}")
        return None, None
    try:
        closest = json.loads(raw).get("archived_snapshots", {}).get("closest", {})
    except (json.JSONDecodeError, AttributeError, TypeError):
        failures.append("wayback: discovery body unparsable")
        return None, None
    if not isinstance(closest, dict) or not closest.get("available") or not closest.get("url"):
        failures.append("wayback: no snapshot in discovery")
        return None, None
    snapshot_url = str(closest["url"]).replace(
        "http://web.archive.org", "https://web.archive.org",
    )
    stamp = closest.get("timestamp")
    return snapshot_url, str(stamp) if stamp else None


def _try_wayback(
    url: str, endpoints: ArchiveEndpoints, timeout: float, opener: Any | None,
    attempts: list[Attempt], failures: list[str],
) -> Recovery | None:
    snapshot_url, snapshot_at = _wayback_discovery(
        url, endpoints, timeout, opener, attempts, failures,
    )
    if snapshot_url is None:
        # discovery 限流更狠：退化为跳转形式，存在快照时它会跳到最新一份。
        snapshot_url = endpoints.wayback_snapshot.format(stamp="2", url=url)
    status, body, final_url = _http_get(snapshot_url, timeout, opener=opener)
    rejection = validate_body(body, "wayback", url) if status == 200 else f"status_{status}"
    attempts.append(Attempt("wayback", snapshot_url, status, len(body), rejection))
    if rejection is not None:
        failures.append(f"wayback: {rejection}")
        return None
    if snapshot_at is None:
        match = _SNAPSHOT_STAMP_RE.search(final_url)
        snapshot_at = match.group(1) if match else None
    return Recovery(
        recovered=True, source_url=url, served_by="wayback", snapshot_url=final_url,
        snapshot_at=snapshot_at, body=body, valid=True, attempts=attempts, failures=failures,
    )


def _try_archive_today(
    url: str, endpoints: ArchiveEndpoints, timeout: float, opener: Any | None,
    attempts: list[Attempt], failures: list[str],
) -> Recovery | None:
    for host in endpoints.archive_today_hosts:
        fetch_url = f"{host}/newest/{url}"
        status, body, final_url = _http_get(fetch_url, timeout, opener=opener)
        rejection = (
            validate_body(body, "archive_today", url) if status == 200 else f"status_{status}"
        )
        attempts.append(Attempt(f"archive_today:{host}", fetch_url, status, len(body), rejection))
        if rejection is not None:
            failures.append(f"archive_today[{host}]: {rejection}")
            continue
        return Recovery(
            recovered=True, source_url=url, served_by=f"archive_today:{host}",
            snapshot_url=final_url, snapshot_at=None, body=body, valid=True,
            attempts=attempts, failures=failures,
        )
    return None


def _try_jina(
    url: str, endpoints: ArchiveEndpoints, timeout: float, opener: Any | None,
    jina_key: str | None, attempts: list[Attempt], failures: list[str],
) -> Recovery | None:
    key = (jina_key if jina_key is not None else os.environ.get(JINA_KEY_ENV, "")).strip()
    if not key:
        failures.append("jina: 缺少 JINA_API_KEY")
        return None
    fetch_url = endpoints.jina.format(url=url)
    status, body, final_url = _http_get(
        fetch_url, timeout, headers={"Authorization": f"Bearer {key}"}, opener=opener,
    )
    rejection = validate_body(body, "jina", url) if status == 200 else f"status_{status}"
    attempts.append(Attempt("jina_reader", fetch_url, status, len(body), rejection))
    if rejection is not None:
        failures.append(f"jina: {rejection}")
        return None
    return Recovery(
        recovered=True, source_url=url, served_by="jina_reader", snapshot_url=final_url,
        snapshot_at=None, body=body, valid=True, attempts=attempts, failures=failures,
    )


def recover_page(
    url: str,
    *,
    timeout: float = 25.0,
    endpoints: ArchiveEndpoints | None = None,
    jina_key: str | None = None,
    opener: Any | None = None,
) -> Recovery:
    """按阶梯恢复一页；从不抛异常，失败时返回 ``recovered=False`` 与全部尝试记录。"""
    target = (url or "").strip()
    if not target:
        return Recovery(recovered=False, source_url="", failures=["empty url"])
    archive_endpoints = endpoints or ArchiveEndpoints()
    attempts: list[Attempt] = []
    failures: list[str] = []
    for provider in (
        lambda: _try_wayback(target, archive_endpoints, timeout, opener, attempts, failures),
        lambda: _try_archive_today(target, archive_endpoints, timeout, opener, attempts, failures),
        lambda: _try_jina(
            target, archive_endpoints, timeout, opener, jina_key, attempts, failures,
        ),
    ):
        found = provider()
        if found is not None:
            return found
    return Recovery(
        recovered=False, source_url=target, attempts=attempts, failures=failures,
    )


async def recover_page_async(
    url: str,
    *,
    timeout: float = 25.0,
    endpoints: ArchiveEndpoints | None = None,
    jina_key: str | None = None,
    opener: Any | None = None,
) -> Recovery:
    """``recover_page`` 的异步外壳（阻塞的 stdlib HTTP 放到工作线程，等待有界）。"""
    return await asyncio.to_thread(
        recover_page, url, timeout=timeout, endpoints=endpoints,
        jina_key=jina_key, opener=opener,
    )


async def recover_pages(
    urls: Sequence[str], *, timeout: float = 25.0,
    endpoints: ArchiveEndpoints | None = None, jina_key: str | None = None,
    opener: Any | None = None,
) -> dict[str, Recovery]:
    """并发恢复多页（每页一个工作线程调用）；返回 ``url -> Recovery``。"""
    unique = list(dict.fromkeys(str(url).strip() for url in urls if str(url).strip()))
    results = await asyncio.gather(*(
        recover_page_async(
            url, timeout=timeout, endpoints=endpoints, jina_key=jina_key, opener=opener,
        )
        for url in unique
    ))
    return dict(zip(unique, results))
