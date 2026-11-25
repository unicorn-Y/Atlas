"""Strict, bounded PCM WAV intake for local speech-to-text.

The validator is deliberately narrower than "anything ffmpeg can decode": the
voice endpoint accepts one canonical family (uncompressed PCM16, mono or
stereo, common sample rates) so a malformed header is rejected before model
memory is touched. Byte and duration limits are parameters, defaulting to the
values the renderer mirrors (10 MiB / 60 s).
"""

from __future__ import annotations

import array
import sys
from dataclasses import dataclass

from atlas.voice.errors import VoiceError, VoiceErrorCode

DEFAULT_MAX_AUDIO_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_DURATION_SECONDS = 60.0

PCM_FORMAT = 1
PCM_SAMPLE_WIDTH = 2
SUPPORTED_CHANNELS = frozenset({1, 2})
SUPPORTED_SAMPLE_RATES = frozenset({8000, 16000, 22050, 32000, 44100, 48000})
SUPPORTED_CONTENT_TYPES = frozenset({"audio/wav", "audio/x-wav", "audio/wave", "application/octet-stream"})

_RIFF = b"RIFF"
_WAVE = b"WAVE"
_FMT = b"fmt "
_DATA = b"data"


@dataclass(frozen=True)
class WavAudio:
    """Validated PCM16 frames plus the metadata providers need."""

    data: bytes
    sample_rate: int
    channels: int

    @property
    def sample_width(self) -> int:
        return PCM_SAMPLE_WIDTH

    @property
    def frames(self) -> int:
        return len(self.data) // (self.channels * PCM_SAMPLE_WIDTH)

    @property
    def duration_seconds(self) -> float:
        return self.frames / self.sample_rate


def validate_wav(
    payload: bytes,
    *,
    max_audio_bytes: int = DEFAULT_MAX_AUDIO_BYTES,
    max_duration_seconds: float = DEFAULT_MAX_DURATION_SECONDS,
) -> WavAudio:
    """Validate one request body and return its PCM16 data.

    Raises :class:`VoiceError` with ``invalid_audio``/``unsupported_audio``/``413``
    codes for anything the provider must not attempt to decode.
    """
    if max_audio_bytes <= 0 or max_duration_seconds <= 0:
        raise ValueError("WAV limits must be positive")
    if not payload:
        raise _invalid("音频内容为空。")
    if len(payload) > max_audio_bytes:
        raise VoiceError(
            VoiceErrorCode.AUDIO_TOO_LARGE,
            f"录音大小 {len(payload)} 字节超过上限 {max_audio_bytes} 字节。",
            status_code=413,
            hint="请缩短录音后重试。",
        )
    if len(payload) < 44 or payload[0:4] != _RIFF or payload[8:12] != _WAVE:
        raise _invalid("音频不是有效的 RIFF/WAVE 文件。")

    declared_riff = _u32(payload, 4)
    if declared_riff + 8 != len(payload):
        raise _invalid(
            f"RIFF 声明的长度 {declared_riff + 8} 字节与实际 {len(payload)} 字节不一致。"
        )

    fmt: tuple[int, int, int, int, int, int] | None = None
    data_at: int | None = None
    data_size: int | None = None
    offset = 12
    while offset + 8 <= len(payload):
        chunk_id = payload[offset : offset + 4]
        size = _u32(payload, offset + 4)
        start = offset + 8
        end = start + size
        if end > len(payload):
            raise _invalid(f"{chunk_id.decode('ascii', 'replace')} 块声明长度超出音频内容。")
        if size % 2 and end >= len(payload):
            raise _invalid("PCM 数据块缺少偶数字节填充。")
        if chunk_id == _FMT:
            if fmt is not None:
                raise _invalid("音频包含重复的 fmt 块。")
            if size < 16:
                raise _invalid("fmt 块过短，无法描述 PCM 编码。")
            fmt = (
                _u16(payload, start),
                _u16(payload, start + 2),
                _u32(payload, start + 4),
                _u32(payload, start + 8),
                _u16(payload, start + 12),
                _u16(payload, start + 14),
            )
        elif chunk_id == _DATA:
            if data_at is not None:
                raise _invalid("音频包含重复的 data 块。")
            data_at, data_size = start, size
        offset = end + (size % 2)

    if fmt is None:
        raise _invalid("音频缺少 fmt 块。")
    if data_at is None or data_size is None:
        raise _invalid("音频缺少 data 块。")

    audio_format, channels, sample_rate, byte_rate, block_align, bits = fmt
    if audio_format != PCM_FORMAT:
        raise _unsupported(f"不支持的音频编码格式 {audio_format}，仅接受未压缩 PCM。")
    if bits != PCM_SAMPLE_WIDTH * 8:
        raise _unsupported(f"不支持的 PCM 位宽 {bits}，仅接受 16 bit。")
    if channels not in SUPPORTED_CHANNELS:
        raise _unsupported(f"不支持的声道数 {channels}，仅接受单声道或立体声。")
    if sample_rate not in SUPPORTED_SAMPLE_RATES:
        raise _unsupported(
            f"不支持的采样率 {sample_rate} Hz，支持：{sorted(SUPPORTED_SAMPLE_RATES)}。"
        )
    if block_align != channels * PCM_SAMPLE_WIDTH:
        raise _invalid("fmt 块的 block alignment 与声道/位宽不一致。")
    if byte_rate != sample_rate * block_align:
        raise _invalid("fmt 块的 byte rate 与采样率/声道数不一致。")
    if data_size % (channels * PCM_SAMPLE_WIDTH):
        raise _invalid("data 块长度不是完整 PCM16 帧的整数倍。")

    audio = WavAudio(payload[data_at : data_at + data_size], sample_rate, channels)
    if audio.frames == 0:
        raise _invalid("音频不包含任何采样。")
    if audio.duration_seconds > max_duration_seconds:
        raise VoiceError(
            VoiceErrorCode.AUDIO_TOO_LONG,
            f"录音时长 {audio.duration_seconds:.2f} 秒超过上限 {max_duration_seconds:g} 秒。",
            status_code=413,
            hint="请缩短录音后重试。",
        )
    return audio


def decode_pcm16_mono(audio: WavAudio) -> list[float]:
    """Decode validated PCM16 to mono floats in [-1, 1] (stereo is averaged)."""
    samples = array.array("h")
    samples.frombytes(audio.data)
    if sys.byteorder == "big":
        samples.byteswap()
    if audio.channels == 1:
        return [sample / 32768.0 for sample in samples]
    mono: list[float] = []
    for index in range(0, len(samples) - 1, 2):
        mono.append((samples[index] + samples[index + 1]) / 65536.0)
    return mono


def resample_linear(samples: list[float], source_rate: int, target_rate: int) -> list[float]:
    """Resample mono floats with linear interpolation (providers need 16 kHz)."""
    if source_rate <= 0 or target_rate <= 0:
        raise ValueError("sample rates must be positive")
    if source_rate == target_rate or not samples:
        return list(samples)
    target_count = max(1, round(len(samples) * target_rate / source_rate))
    converted: list[float] = []
    last = len(samples) - 1
    step = source_rate / target_rate
    for index in range(target_count):
        position = index * step
        lower = min(last, int(position))
        upper = min(last, lower + 1)
        fraction = position - lower
        converted.append(samples[lower] * (1.0 - fraction) + samples[upper] * fraction)
    return converted


def encode_wav_pcm16(samples: "array.array[float] | list[float] | tuple[float, ...]", sample_rate: int) -> bytes:
    """Encode mono floats as canonical PCM16 WAV (mirrors the renderer encoder).

    Exposed for tests and tools; the HTTP endpoint never needs to encode audio.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    payload = bytearray(44)
    payload[0:4] = _RIFF
    payload[8:12] = _WAVE
    payload[12:16] = _FMT
    _write_u32(payload, 16, 16)
    _write_u16(payload, 20, PCM_FORMAT)
    _write_u16(payload, 22, 1)
    _write_u32(payload, 24, sample_rate)
    _write_u32(payload, 28, sample_rate * PCM_SAMPLE_WIDTH)
    _write_u16(payload, 32, PCM_SAMPLE_WIDTH)
    _write_u16(payload, 34, PCM_SAMPLE_WIDTH * 8)
    payload[36:40] = _DATA
    frames = list(samples)
    _write_u32(payload, 40, len(frames) * PCM_SAMPLE_WIDTH)
    pcm = array.array("h")
    for sample in frames:
        clamped = max(-1.0, min(1.0, float(sample)))
        pcm.append(int(round(clamped * (32768.0 if clamped < 0 else 32767.0))))
    if sys.byteorder == "big":
        pcm.byteswap()
    payload.extend(pcm.tobytes())
    _write_u32(payload, 4, len(payload) - 8)
    return bytes(payload)


def _invalid(message: str) -> VoiceError:
    return VoiceError(VoiceErrorCode.INVALID_AUDIO, message, status_code=400)


def _unsupported(message: str) -> VoiceError:
    return VoiceError(
        VoiceErrorCode.UNSUPPORTED_AUDIO,
        message,
        status_code=415,
        hint="请在浏览器中重新录制；客户端应发送 16 kHz 单声道 PCM16 WAV。",
    )


def _u16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 2], "little")


def _u32(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset : offset + 4], "little")


def _write_u16(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 2] = int(value).to_bytes(2, "little")


def _write_u32(data: bytearray, offset: int, value: int) -> None:
    data[offset : offset + 4] = int(value).to_bytes(4, "little")


__all__ = [
    "DEFAULT_MAX_AUDIO_BYTES",
    "DEFAULT_MAX_DURATION_SECONDS",
    "SUPPORTED_CHANNELS",
    "SUPPORTED_SAMPLE_RATES",
    "SUPPORTED_CONTENT_TYPES",
    "WavAudio",
    "decode_pcm16_mono",
    "encode_wav_pcm16",
    "resample_linear",
    "validate_wav",
]