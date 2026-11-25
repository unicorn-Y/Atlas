"""Vision tools for the Atlas-owned engine: ``vision_analyze``.

An image resolves from a local path (absolute or relative to the active agent
cwd) or a public HTTP(S) URL, is validated and (when needed) downscaled, then
attached natively to the model as a multimodal tool result. When a native image
cannot be used the handler can hand the image to the configured auxiliary
vision route; without credentials that route reports an explicit, offline
"unavailable" instead of pretending to see the image.

The resize seam (``_resize_image_for_vision``) is also consumed by Atlas'
``read_file`` image adapter and browser screenshot tools.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from atlas.engine.tools.registry import tool_error
from atlas.engine.tools.vision_tools_history_budget import (
    native_turn_duplicate,
    record_embed,
    release_embed,
    repeat_refusal,
    resolve_embed_target_bytes,
    resolve_repeat_cap,
)

logger = logging.getLogger(__name__)
_RESIZE_TARGET_BYTES = 5 * 1024 * 1024
_EMBED_MAX_DIMENSION = 1456
# One embedded image is re-sent on every later request; refuse a payload no
# provider will accept rather than letting it wedge the session.
_MAX_BASE64_BYTES = 20 * 1024 * 1024
_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
_DOWNLOAD_TIMEOUT = 30.0
_MAX_REDIRECTS = 5
_MAX_VALIDATED_FRAME_COUNT = 100
_MAX_VALIDATED_AGGREGATE_PIXELS = 100_000_000

_MIME_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".gif": "image/gif", ".bmp": "image/bmp", ".webp": "image/webp"}
_SUFFIX_BY_MIME = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                   "image/bmp": ".bmp", "image/webp": ".webp"}

VISION_TOOL_NAME = "vision_analyze"
VISION_TOOLSET = "atlas"


def _determine_mime_type(path: Path) -> str:
    return _MIME_TYPES.get(path.suffix.lower(), "image/jpeg")


def _image_to_base64_data_url(path: Path, mime_type: Optional[str] = None) -> str:
    mime = mime_type or _determine_mime_type(path)
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def _image_exceeds_dimension(path: Path, max_dimension: int) -> bool:
    try:
        from PIL import Image
        with Image.open(path) as image:
            return max(image.size) > max_dimension
    except (ImportError, OSError, ValueError, TypeError):
        return False


def _resize_image_for_vision(image_path: Path, mime_type: Optional[str] = None,
                             max_base64_bytes: int = _RESIZE_TARGET_BYTES,
                             max_dimension: Optional[int] = None,
                             scale_out: Optional[dict] = None,
                             force_jpeg: bool = False) -> str:
    """Return a data URL, progressively shrinking it to the byte and dimension limits."""
    size = image_path.stat().st_size
    data_url = None
    if size * 4 // 3 + 100 <= max_base64_bytes and not (
        max_dimension is not None and _image_exceeds_dimension(image_path, max_dimension)
    ):
        data_url = _image_to_base64_data_url(image_path, mime_type)
        if len(data_url) <= max_base64_bytes:
            return data_url

    def raw() -> str:
        return data_url or _image_to_base64_data_url(image_path, mime_type)

    try:
        from PIL import Image
    except ImportError:
        return raw()
    try:
        image = Image.open(image_path)
    except (OSError, ValueError):
        return raw()
    is_png = (mime_type or _determine_mime_type(image_path)) == "image/png" and not force_jpeg
    fmt, out_mime = ("PNG", "image/png") if is_png else ("JPEG", "image/jpeg")
    if not is_png and image.mode not in {"RGB", "L"}:
        image = image.convert("RGB")
    original = previous = (image.width, image.height)
    qualities = (None,) if is_png else (85, 70, 50)
    candidate = None
    for attempt in range(5):
        if attempt:
            width, height = max(int(image.width * .5), 64), max(int(image.height * .5), 64)
            if width == 64 and image.width > 0:
                height = max(int(image.height * (64 / image.width)), 64)
            elif height == 64 and image.height > 0:
                width = max(int(image.width * (64 / image.height)), 64)
            if (width, height) == previous:
                break
            image = image.resize((width, height), Image.LANCZOS)
            previous = width, height
        dims_ok = max_dimension is None or max(image.size) <= max_dimension
        for quality in qualities:
            buf = BytesIO()
            image.save(buf, format=fmt, **({} if quality is None else {"quality": quality}))
            candidate = f"data:{out_mime};base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
            if len(candidate) <= max_base64_bytes and dims_ok:
                if scale_out is not None and image.size != original:
                    scale_out.update(orig_width=original[0], orig_height=original[1],
                                     new_width=image.width, new_height=image.height)
                return candidate
    if scale_out is not None and image.size != original:
        scale_out.update(orig_width=original[0], orig_height=original[1],
                         new_width=image.width, new_height=image.height)
    return candidate or raw()


def _should_use_native_vision_fast_path() -> bool:
    """Atlas routes image bytes through its own adapter; do not advertise this path."""
    return False


def _build_native_vision_tool_result(
    image_url: str, question: str, image_data_url: str, image_size_bytes: int,
    scale_note: Optional[str] = None,
) -> dict:
    """Return the multimodal result envelope consumed by the Atlas adapter."""
    text_part = "Image loaded into your context — you can see it natively now. Use your built-in vision to answer the user."
    if isinstance(question, str) and question.strip():
        text_part += f"\n\nQuestion: {question.strip()}"
    if scale_note:
        text_part += f"\n\nNote: {scale_note}"
    return {
        "_multimodal": True,
        "content": [
            {"type": "text", "text": text_part},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ],
        "text_summary": (
            f"Image attached natively for the main model ({image_size_bytes / 1024:.1f} KB). "
            "Answer using built-in vision."
        ),
        "meta": {"image_url": image_url[:200], "size_bytes": image_size_bytes, "native_vision": True},
    }


def check_vision_requirements() -> bool:
    """Whether a dedicated auxiliary vision route is configured (Atlas has none here)."""
    return False


def vision_analyze_check() -> bool:
    """The tool is usable without a model or credentials: local images become native
    multimodal results. Pillow is optional (resize then degrades to raw bytes)."""
    return True


def _too_large_message(image_data_url: str) -> str:
    return (
        f"Image too large for vision API: base64 payload is {len(image_data_url) / (1024 * 1024):.1f} MB "
        f"(limit {_MAX_BASE64_BYTES / (1024 * 1024):.0f} MB) even after resizing. "
        "Compress the image manually, or reinstall Pillow for automatic downscaling."
    )


def _build_scale_note(scale_info: Optional[dict], crop_offset: Optional[dict]) -> Optional[str]:
    notes = []
    if scale_info:
        notes.append(
            f"Image was downscaled from {scale_info.get('orig_width')}x{scale_info.get('orig_height')} "
            f"to {scale_info.get('new_width')}x{scale_info.get('new_height')} to fit the context budget."
        )
    if crop_offset:
        notes.append(f"Image was cropped to region {crop_offset}.")
    return " ".join(notes) or None


def _sniff_mime(payload: bytes) -> Optional[str]:
    header = payload[:64]
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if header.startswith(b"BM"):
        return "image/bmp"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    return None


def _decode_error(image_path: Path) -> Optional[str]:
    """Human-facing decode/size error, or None when the image is usable.

    Pillow absent is not an error: the byte path still attaches the file and the
    provider reports any unsupported format.
    """
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(image_path) as probe:
            frames = int(getattr(probe, "n_frames", 1) or 1)
            width, height = probe.size
        with Image.open(image_path) as probe:
            probe.verify()
    except Exception as exc:  # noqa: BLE001 - Pillow raises many unrelated types
        return f"Image could not be decoded ({type(exc).__name__}): {image_path.name}"
    if width <= 0 or height <= 0:
        return f"Image has invalid dimensions ({width}x{height}): {image_path.name}"
    if frames > _MAX_VALIDATED_FRAME_COUNT:
        return (f"Image has too many frames for inline vision ({frames} > "
                f"{_MAX_VALIDATED_FRAME_COUNT}): {image_path.name}")
    if width * height * frames > _MAX_VALIDATED_AGGREGATE_PIXELS:
        return (f"Image is too large to decode safely ({width}x{height}, {frames} frame(s)): "
                f"{image_path.name}")
    return None


def _image_dimensions(image_path: Path) -> tuple[Optional[int], Optional[int]]:
    try:
        from PIL import Image
        with Image.open(image_path) as image:
            return int(image.width), int(image.height)
    except (ImportError, OSError, ValueError, TypeError):
        return None, None


def _session_context(session_id: str) -> tuple[Any, Any]:
    """(agent, runtime) bound to *session_id*, when the engine registry has one."""
    if not session_id:
        return None, None
    try:
        from atlas.engine.tool_registry import _active_contexts

        active = _active_contexts.get(str(session_id))
        if active:
            return active[0], active[1]
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError, KeyError):
        logger.debug("vision_analyze: session context lookup failed", exc_info=True)
    return None, None


def _agent_cwd(session_id: str) -> Optional[Path]:
    agent, runtime = _session_context(session_id)
    for owner in (agent, runtime):
        if owner is None:
            continue
        raw = owner.get("cwd") if isinstance(owner, dict) else getattr(owner, "cwd", None)
        if raw:
            try:
                path = Path(os.path.expanduser(str(raw)))
                if path.is_dir():
                    return path
            except OSError:
                continue
    return None


def _resolve_local_path(image_url: str, session_id: str) -> Path:
    """Resolve a local image argument: absolute as-is, relative against the active
    agent cwd (then the process cwd)."""
    raw = image_url.removeprefix("file://")
    candidate = Path(os.path.expanduser(raw))
    if candidate.is_absolute():
        return candidate
    bases = []
    agent_cwd = _agent_cwd(session_id)
    if agent_cwd is not None:
        bases.append(agent_cwd)
    bases.append(Path.cwd())
    for base in bases:
        path = base / candidate
        if path.is_file():
            return path
    return (bases[0] / candidate) if bases else candidate


def _is_http_url(image_url: str) -> bool:
    try:
        parsed = urlparse(image_url)
        return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)
    except ValueError:
        return False


def _validate_download_url(url: str) -> Optional[str]:
    from atlas.engine.tools.url_safety import is_safe_url

    if not is_safe_url(url):
        return "Image URL rejected by the network safety policy (private/internal address)."
    return None


def _download_image(image_url: str) -> tuple[bytes, str]:
    """Fetch one image with a hard byte cap and redirect re-validation."""
    import httpx
    from atlas.engine.agent.proxy_bypass import loopback_request_kwargs

    current = image_url
    for _hop in range(_MAX_REDIRECTS + 1):
        problem = _validate_download_url(current)
        if problem:
            raise ValueError(problem)
        kwargs = loopback_request_kwargs(current)
        try:
            with httpx.Client(timeout=_DOWNLOAD_TIMEOUT, follow_redirects=False, **kwargs) as client:
                with client.stream("GET", current) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        location = response.headers.get("location")
                        if not location:
                            raise ValueError("Image URL redirected without a Location header.")
                        current = urljoin(current, location)
                        continue
                    if response.status_code >= 400:
                        raise ValueError(f"Image download failed with HTTP {response.status_code}.")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > _MAX_DOWNLOAD_BYTES:
                            raise ValueError(
                                f"Image download exceeds the {_MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit.")
                        chunks.append(chunk)
        except httpx.HTTPError as exc:
            raise ValueError(f"Image download failed ({type(exc).__name__}).") from exc
        payload = b"".join(chunks)
        if not payload:
            raise ValueError("Image download returned an empty body.")
        mime = _sniff_mime(payload)
        if mime is None:
            raise ValueError("Downloaded bytes are not a recognized PNG, JPEG, GIF, BMP or WebP image.")
        return payload, mime
    raise ValueError("Image URL redirected too many times.")


def _materialize_download(payload: bytes, mime: str) -> Path:
    _fd, name = tempfile.mkstemp(prefix="atlas-vision-", suffix=_SUFFIX_BY_MIME.get(mime, ".img"))
    os.close(_fd)
    path = Path(name)
    path.write_bytes(payload)
    return path


def _unlink_quietly(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _vision_analyze_native(image_url: str, question: str, session_id: str) -> dict | str:
    """Native path: prepare the image and return the multimodal tool-result envelope."""
    already_native = native_turn_duplicate(image_url, None)
    if already_native is not None:
        return already_native
    refusal = repeat_refusal(image_url)
    if refusal is not None:
        return refusal
    reserved = resolve_repeat_cap() > 0
    prepared: Optional[Path] = None
    downloaded = False
    embedded = False
    try:
        if _is_http_url(image_url):
            payload, mime = _download_image(image_url)
            prepared = _materialize_download(payload, mime)
            downloaded = True
        else:
            prepared = _resolve_local_path(image_url, session_id)
            if not prepared.is_file():
                return tool_error(f"Image file not found: {image_url}", success=False)
            mime = _determine_mime_type(prepared)
        decode_error = _decode_error(prepared)
        if decode_error:
            return tool_error(decode_error, success=False)
        size_bytes = prepared.stat().st_size
        # History embeds are capped at the reuse budget: the payload is re-sent on
        # every later turn, so a byte/dimension overshoot is downscaled here.
        scale_info: dict = {}
        image_data_url = _resize_image_for_vision(
            prepared, mime_type=mime, max_base64_bytes=resolve_embed_target_bytes(),
            max_dimension=_EMBED_MAX_DIMENSION, scale_out=scale_info, force_jpeg=True,
        )
        if len(image_data_url) > _MAX_BASE64_BYTES:
            return tool_error(_too_large_message(image_data_url), success=False)
        embedded = True
        if not reserved:
            record_embed(image_url)
        width, height = _image_dimensions(prepared)
        result = _build_native_vision_tool_result(
            image_url=image_url, question=question, image_data_url=image_data_url,
            image_size_bytes=size_bytes,
        )
        meta = result.setdefault("meta", {})
        meta.update({"width": width, "height": height, "size_bytes": size_bytes, "mime_type": mime})
        if scale_info:
            meta["scale"] = dict(scale_info)
            result["content"][0]["text"] += (
                f"\n\nNote: {_build_scale_note(scale_info, None)}"
            )
        return result
    except ValueError as exc:
        return tool_error(str(exc), success=False)
    except (OSError, RuntimeError, TypeError) as exc:
        logger.warning("vision_analyze native path failed: %s", exc)
        return tool_error(f"Native vision failed: {type(exc).__name__}: {exc}", success=False)
    finally:
        if reserved and not embedded:
            release_embed(image_url)
        if downloaded:
            _unlink_quietly(prepared)


def _vision_analyze_aux(image_url: str, question: str, session_id: str) -> dict | str:
    """Auxiliary vision route: offline, explicit "unavailable" when no route is configured."""
    agent, runtime = _session_context(session_id)
    model_mgr = None
    for owner in (runtime, agent):
        if owner is None:
            continue
        model_mgr = owner.get("model_mgr") if isinstance(owner, dict) else getattr(owner, "model_mgr", None)
        if model_mgr is not None:
            break
    router = getattr(model_mgr, "model_router", None)
    if router is None:
        return tool_error(
            "Auxiliary vision unavailable: no vision-capable model route is configured in this run. "
            "Call vision_analyze with mode=\"native\" to attach the image to the main model instead.",
            success=False,
        )
    model_id = str(getattr(model_mgr, "current_model", "") or "")
    if not model_id:
        return tool_error(
            "Auxiliary vision unavailable: no model is selected for the auxiliary vision route.",
            success=False,
        )
    try:
        prepared = _resolve_local_path(image_url, session_id) if not _is_http_url(image_url) else None
        if prepared is None or not prepared.is_file():
            return tool_error("Auxiliary vision requires a local image file in this Atlas build.",
                              success=False)
        image_data_url = _resize_image_for_vision(
            prepared, max_base64_bytes=resolve_embed_target_bytes(),
            max_dimension=_EMBED_MAX_DIMENSION, force_jpeg=True,
        )
        from atlas.engine.utils import run_async

        route = run_async(router.resolve(model_id, "vision"))
        if route is None or not getattr(route, "key", ""):
            return tool_error(
                "Auxiliary vision unavailable: the selected model route has no configured credential.",
                success=False,
            )
        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": question or "Describe this image in detail, including visible text."},
                {"type": "image_url", "image_url": {"url": image_data_url}},
            ],
        }]
        completion = run_async(router.complete(route, messages, temperature=0.1, timeout=90))
    except Exception as exc:  # noqa: BLE001 - provider failure must stay a tool result
        return tool_error(f"Auxiliary vision failed ({type(exc).__name__}).", success=False)
    text = str(getattr(completion, "text", "") or "").strip()
    if not text:
        return tool_error("Auxiliary vision returned no text.", success=False)
    return json.dumps({"success": True, "mode": "auxiliary_vision", "model": model_id, "answer": text},
                      ensure_ascii=False)


def vision_analyze(args: dict, session_id: str = "") -> dict | str:
    """Attach an image to the model (native multimodal result) or describe it with
    the auxiliary vision route.

    ``args``:
    * ``image_url`` — local path (absolute or relative to the agent cwd) or http(s) URL.
    * ``question`` — optional prompt for the model.
    * ``mode`` — ``"native"`` (default) or ``"aux"``.
    """
    image_url = str(args.get("image_url") or "").strip()
    if not image_url:
        return tool_error("image_url is required", success=False)
    question = str(args.get("question") or "").strip()
    mode = str(args.get("mode") or "native").strip().lower()
    if mode in {"aux", "auxiliary", "llm", "text"}:
        return _vision_analyze_aux(image_url, question, session_id)
    return _vision_analyze_native(image_url, question, session_id)


async def vision_analyze_async(args: dict, session_id: str = "") -> dict | str:
    """Async adapter used by the tool registry (file IO and downloads run off-loop)."""
    return await asyncio.to_thread(vision_analyze, args, session_id)


def vision_analyze_tool_schema() -> dict:
    """Flattened ToolRegistry schema for ``vision_analyze``."""
    return {
        "name": VISION_TOOL_NAME,
        "description": (
            "View an image with the model. Accepts a local path (absolute or relative to the "
            "agent cwd) or an http(s) URL. The image is validated, downscaled when needed, and "
            "attached natively as a multimodal tool result; pass mode=\"aux\" to use the "
            "configured auxiliary vision route instead."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "image_url": {
                    "type": "string",
                    "description": "Local image path or http(s) image URL.",
                },
                "question": {
                    "type": "string",
                    "description": "What to look for in the image. Optional.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["native", "aux"],
                    "default": "native",
                    "description": "native attaches the image to the main model; aux uses the configured vision route.",
                },
            },
            "required": ["image_url"],
            "additionalProperties": False,
        },
    }


def register_vision_tools(reg: Any) -> None:
    """Register ``vision_analyze`` once (idempotent).

    The registered name is exactly ``vision_analyze`` so the existing probe in
    ``atlas.engine.tool_registry._read_file_result`` stops taking its dead branch.
    """
    existing = reg.get_entry(VISION_TOOL_NAME)
    if existing is not None and getattr(existing, "toolset", None) == VISION_TOOLSET:
        return
    reg.register(
        name=VISION_TOOL_NAME,
        toolset=VISION_TOOLSET,
        schema=vision_analyze_tool_schema(),
        handler=vision_analyze_async,
        check_fn=vision_analyze_check,
        is_async=True,
        description="View a local or remote image with the model.",
        emoji="🖼️",
        override=True,
    )