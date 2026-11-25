"""Shared media-generation provider abstraction (image/video capability matrix)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

FAMILY_IMAGE = "image"
FAMILY_VIDEO = "video"

# Every capability bit the pruning matrix understands. Providers leave a flag
# unset (False) when the family's endpoint does not accept the corresponding key.
CAPABILITY_FLAGS: tuple[str, ...] = (
    "supports_edit",
    "supports_negative_prompt",
    "supports_seed",
    "supports_duration",
    "supports_aspect_ratio",
    "supports_i2v",
    "supports_audio",
    "supports_size",
    "supports_resolution",
    "supports_n",
    "supports_quality",
    "supports_style",
)

BILLING_TOKEN = "token"
BILLING_REQUEST = "request"


@dataclass(frozen=True)
class MediaGenProvider:
    """One media provider family and the request keys it accepts.

    ``capabilities`` is an explicit allow-list of capability flags; anything not
    listed is unsupported for the family, so :func:`prune_params` removes the
    matching parameter before it reaches the wire.
    """

    provider_id: str
    label: str
    family: str
    capabilities: frozenset[str] = field(default_factory=frozenset)
    default_model: str = ""
    api_base: str = ""
    billing: str = BILLING_REQUEST

    def __post_init__(self) -> None:
        if self.family not in (FAMILY_IMAGE, FAMILY_VIDEO):
            raise ValueError(f"unknown media family: {self.family!r}")
        unknown = set(self.capabilities) - set(CAPABILITY_FLAGS)
        if unknown:
            raise ValueError(f"unknown capability flags: {sorted(unknown)}")

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def capability_matrix(self) -> dict[str, bool]:
        """Every capability flag, explicitly True/False for this provider family."""
        return {flag: flag in self.capabilities for flag in CAPABILITY_FLAGS}

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "label": self.label,
            "family": self.family,
            "capabilities": self.capability_matrix(),
            "default_model": self.default_model,
            "api_base": self.api_base,
            "billing": self.billing,
        }


__all__ = [
    "BILLING_REQUEST",
    "BILLING_TOKEN",
    "CAPABILITY_FLAGS",
    "FAMILY_IMAGE",
    "FAMILY_VIDEO",
    "MediaGenProvider",
]