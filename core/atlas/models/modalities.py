"""Model modality normalization and request-side media gating (model-modalities).

ZCode declares ``inputFormat`` as text/image/video/audio/pdf and rejects or
projects unsupported media before a provider request. Atlas previously gated
only images (``supports_vision``) and let video/PDF/audio reach the provider.

This module keeps the policy pure so it can be shared by the run planner, the
router and the settings surface:

* :func:`normalize_input_modalities` accepts the models.dev ``input`` list,
  ZCode's ``supportsText/supportsImage/...`` object, or a simple list;
* :func:`declared_input_modalities` merges explicit flags and declarations
  (``None`` = unknown, never gate on missing metadata);
* :func:`project_content_for_modalities` replaces unsupported media blocks
  with a visible text placeholder and returns the omitted-media accounting;
* :func:`check_media_request` is a preflight check for a set of media kinds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

MEDIA_KINDS = ("image", "pdf", "video", "audio")
INPUT_MODALITIES = ("text", *MEDIA_KINDS)

_FLAG_TO_MODALITY = {
    "supports_vision": "image",
    "supports_image": "image",
    "supports_pdf": "pdf",
    "supports_video": "video",
    "supports_audio": "audio",
}
_BLOCK_TYPE_TO_MODALITY = {
    "image": "image",
    "image_url": "image",
    "input_image": "image",
    "document": "pdf",
    "file": "pdf",
    "input_file": "pdf",
    "video": "video",
    "video_url": "video",
    "input_video": "video",
    "audio": "audio",
    "input_audio": "audio",
    "audio_url": "audio",
}
_KIND_LABEL = {"image": "图片", "pdf": "PDF", "video": "视频", "audio": "音频"}


@dataclass
class OmittedMedia:
    kind: str
    index: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "index": self.index, "reason": self.reason}


@dataclass
class MediaProjection:
    blocks: list[Any]
    omitted: list[OmittedMedia] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.omitted)

    def summary(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.omitted:
            counts[item.kind] = counts.get(item.kind, 0) + 1
        return counts

    def note(self) -> str | None:
        if not self.omitted:
            return None
        counts = self.summary()
        parts = [f"{count} {'image' if kind == 'image' and count == 1 else kind}(s)"
                 for kind, count in counts.items()]
        return f"[{', '.join(parts)} omitted: this model does not accept that input type]"


def normalize_input_modalities(value: Any) -> frozenset[str] | None:
    """Normalize one modality declaration; ``None`` means "not declared"."""
    if value is None:
        return None
    if isinstance(value, str):
        value = [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, Mapping):
        formats: set[str] = set()
        for key, enabled in value.items():
            name = str(key)
            if name.startswith("supports") and enabled is True:
                formats.add(name[len("supports"):].lower())
            elif name in {"input", "input_modalities"}:
                nested = normalize_input_modalities(enabled)
                if nested is not None:
                    formats.update(nested)
        return frozenset(item for item in formats if item in INPUT_MODALITIES)
    if isinstance(value, (list, tuple, set, frozenset)):
        return frozenset(
            str(item).strip().lower()
            for item in value
            if str(item).strip().lower() in INPUT_MODALITIES
        )
    return None


def declared_input_modalities(capabilities: Mapping[str, Any] | None) -> frozenset[str] | None:
    """Effective input modalities from a capability dict.

    Explicit per-kind flags make the declaration authoritative even when the
    list is absent. If nothing is declared, returns ``None`` (fail-open: older
    metadata must keep working).
    """
    if not isinstance(capabilities, Mapping):
        return None
    explicit = normalize_input_modalities(capabilities.get("input_modalities"))
    flags: set[str] = set()
    has_flags = False
    for flag, modality in _FLAG_TO_MODALITY.items():
        value = capabilities.get(flag)
        if isinstance(value, bool):
            has_flags = True
            if value:
                flags.add(modality)
    if explicit is not None:
        return frozenset(set(explicit) | flags | {"text"})
    if has_flags:
        return frozenset(flags | {"text"})
    return None


def declared_output_modalities(capabilities: Mapping[str, Any] | None) -> frozenset[str] | None:
    if not isinstance(capabilities, Mapping):
        return None
    value = normalize_input_modalities(capabilities.get("output_modalities"))
    if value is not None:
        return frozenset(item for item in value if item == "text") or frozenset({"text"})
    return None


def block_modality(block: Any) -> str | None:
    """The media modality a content block requires, or ``None`` for text/unknown."""
    if not isinstance(block, Mapping):
        return None
    block_type = str(block.get("type") or "").strip().lower()
    return _BLOCK_TYPE_TO_MODALITY.get(block_type)


def omitted_placeholder(kind: str) -> dict[str, str]:
    return {
        "type": "text",
        "text": f"[{_KIND_LABEL.get(kind, kind)} omitted: this model does not accept {kind} input]",
    }


def project_content_for_modalities(
    blocks: Iterable[Any],
    capabilities: Mapping[str, Any] | None,
    *,
    supported: Iterable[str] | None = None,
) -> MediaProjection:
    """Replace unsupported media blocks with a visible text placeholder.

    ``supported`` overrides the capability declaration (useful for explicit
    per-request allow-lists). When neither is declared the content is returned
    unchanged — missing metadata must not silently drop user attachments.
    """
    declared = normalize_input_modalities(supported) if supported is not None else declared_input_modalities(capabilities)
    items = list(blocks)
    if declared is None:
        return MediaProjection(blocks=items)
    result: list[Any] = []
    omitted: list[OmittedMedia] = []
    for index, block in enumerate(items):
        kind = block_modality(block)
        if kind is None or kind in declared:
            result.append(block)
            continue
        omitted.append(OmittedMedia(kind=kind, index=index, reason="unsupported-modality"))
        result.append(omitted_placeholder(kind))
    return MediaProjection(blocks=result, omitted=omitted)


def check_media_request(
    capabilities: Mapping[str, Any] | None,
    media_kinds: Iterable[str],
) -> list[dict[str, Any]]:
    """Preflight check for requested media kinds; empty list = accepted."""
    declared = declared_input_modalities(capabilities)
    issues: list[dict[str, Any]] = []
    for raw_kind in media_kinds:
        kind = str(raw_kind).strip().lower()
        if kind not in MEDIA_KINDS:
            issues.append({"code": "unknown-media-kind", "kind": kind,
                           "message": f"未知媒体类型: {kind}"})
            continue
        if declared is None:
            continue
        if kind not in declared:
            issues.append({
                "code": "unsupported-modality",
                "kind": kind,
                "message": f"模型不支持 {_KIND_LABEL.get(kind, kind)} 输入。",
            })
    return issues


def modalities_for_model(capabilities: Mapping[str, Any] | None) -> dict[str, Any]:
    """UI/API view: declared input/output formats plus gating eligibility."""
    inputs = declared_input_modalities(capabilities)
    outputs = declared_output_modalities(capabilities)
    return {
        "input": sorted(inputs, key=lambda item: INPUT_MODALITIES.index(item) if item in INPUT_MODALITIES else 99)
        if inputs is not None else None,
        "output": sorted(outputs) if outputs is not None else None,
        "declared": inputs is not None,
    }


__all__ = [
    "INPUT_MODALITIES",
    "MEDIA_KINDS",
    "MediaProjection",
    "OmittedMedia",
    "block_modality",
    "check_media_request",
    "declared_input_modalities",
    "declared_output_modalities",
    "modalities_for_model",
    "normalize_input_modalities",
    "omitted_placeholder",
    "project_content_for_modalities",
]
