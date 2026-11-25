"""Diagnosable speech-to-text failures shared by providers and the HTTP router.

Every rejection carries a stable machine code plus a human message and, when
the operator can act on it, a hint. The router maps :attr:`VoiceError.status_code`
directly, so a missing model is a 503 ``model_unavailable`` — never a 500 with a
stack trace and never a silent empty transcript.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class VoiceErrorCode(StrEnum):
    """Stable wire codes; the renderer localizes by code, not by message text."""

    INVALID_AUDIO = "invalid_audio"
    UNSUPPORTED_AUDIO = "unsupported_audio"
    AUDIO_TOO_LARGE = "audio_too_large"
    AUDIO_TOO_LONG = "audio_too_long"
    UNSUPPORTED_LANGUAGE = "unsupported_language"
    PROVIDER_UNKNOWN = "provider_unknown"
    MODEL_UNAVAILABLE = "model_unavailable"
    TRANSCRIPTION_FAILED = "transcription_failed"
    CANCELLED = "cancelled"


class VoiceError(Exception):
    """One rejected transcription attempt with a code the client can explain."""

    def __init__(
        self,
        code: VoiceErrorCode,
        message: str,
        *,
        status_code: int = 400,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.hint = hint

    def to_detail(self) -> dict[str, Any]:
        """JSON-safe FastAPI ``detail`` payload; ``hint`` is omitted when absent."""
        detail: dict[str, Any] = {"code": self.code.value, "message": self.message}
        if self.hint:
            detail["hint"] = self.hint
        return detail


def cancelled_error(message: str = "语音识别已取消。") -> VoiceError:
    """The one 499 shape used by the router when the client goes away."""
    return VoiceError(VoiceErrorCode.CANCELLED, message, status_code=499)


__all__ = ["VoiceError", "VoiceErrorCode", "cancelled_error"]