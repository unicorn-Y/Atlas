"""PACK-35 local speech-to-text composition (SenseVoice + bounded WAV intake).

Public surface: the provider protocol used by ``atlas.api.voice_router``, the
strict WAV validator, and the default provider registry. Importing this package
does not import ``sherpa_onnx``, ``atlas.config`` or load a model.
"""

from atlas.voice.errors import VoiceError, VoiceErrorCode, cancelled_error
from atlas.voice.protocol import (
    Cancellation,
    ProviderStatus,
    SpeechToTextProvider,
    TranscriptionResult,
)
from atlas.voice.registry import (
    DEFAULT_PROVIDER_ID,
    ProviderRegistry,
    get_default_registry,
    reset_default_registry,
)
from atlas.voice.wav import (
    DEFAULT_MAX_AUDIO_BYTES,
    DEFAULT_MAX_DURATION_SECONDS,
    SUPPORTED_CONTENT_TYPES,
    SUPPORTED_SAMPLE_RATES,
    WavAudio,
    decode_pcm16_mono,
    encode_wav_pcm16,
    resample_linear,
    validate_wav,
)

__all__ = [
    "Cancellation",
    "DEFAULT_MAX_AUDIO_BYTES",
    "DEFAULT_MAX_DURATION_SECONDS",
    "DEFAULT_PROVIDER_ID",
    "ProviderRegistry",
    "ProviderStatus",
    "SUPPORTED_CONTENT_TYPES",
    "SUPPORTED_SAMPLE_RATES",
    "SpeechToTextProvider",
    "TranscriptionResult",
    "VoiceError",
    "VoiceErrorCode",
    "WavAudio",
    "cancelled_error",
    "decode_pcm16_mono",
    "encode_wav_pcm16",
    "get_default_registry",
    "resample_linear",
    "reset_default_registry",
    "validate_wav",
]