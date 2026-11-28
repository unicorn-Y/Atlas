import { localizeTable, t } from '../../services/i18n';
/**
 * Wire contract shared with ``core/atlas/api/voice_router.py``.
 *
 * The panel posts raw WAV bytes to `/api/voice/transcribe?language=…`, reads
 * readiness from `/api/voice/status` (falling back to the pre-existing
 * `/api/asr/status` until the router is mounted), and turns a ``{code, message,
 * hint}`` detail into a readable Chinese message for 4xx/503 responses.
 */

export type VoiceProviderId = 'sensevoice-local' | 'browser';

export interface VoiceProviderStatus {
  id: string;
  ready: boolean;
  detail?: string;
  hint?: string;
  model?: string;
}

export interface VoiceStatusResponse {
  default_provider?: string;
  providers?: VoiceProviderStatus[];
  supported_languages?: string[];
  max_audio_bytes?: number;
  max_duration_seconds?: number;
  /** Legacy `/api/asr/status` shape (used only when the voice router is absent). */
  ready?: boolean;
  detail?: string;
}

export interface VoiceTranscriptionResponse {
  text: string;
  provider: string;
  language: string;
  audio_seconds: number;
  inference_ms: number;
  model?: string;
}

export interface VoiceLimits {
  maxAudioBytes: number;
  maxDurationSeconds: number;
}

export const DEFAULT_VOICE_LIMITS: VoiceLimits = { maxAudioBytes: 10 * 1024 * 1024, maxDurationSeconds: 60 };

const ERROR_PREFIX: Record<string, string> = localizeTable({
  invalid_audio: '录音格式无效',
  unsupported_audio: '录音格式不受支持',
  audio_too_large: '录音文件过大',
  audio_too_long: '录音时长超过上限',
  unsupported_language: '不支持所选语言',
  provider_unknown: '语音识别提供方不可用',
  model_unavailable: '本地 SenseVoice 模型不可用',
  transcription_failed: '语音识别失败',
  cancelled: '语音识别已取消',
});

/** SenseVoice accepts six language hints; map BCP-47-ish tags (zh-CN, en-US…). */
export function senseVoiceLanguage(tag: string): string {
  const lower = tag.trim().toLowerCase();
  if (lower === '' || lower === 'auto') return 'auto';
  if (lower === 'yue' || lower.startsWith('yue-') || lower.startsWith('zh-hk') || lower.startsWith('zh-tw') || lower.startsWith('zh-mo')) return 'yue';
  if (lower.startsWith('zh')) return 'zh';
  if (lower.startsWith('en')) return 'en';
  if (lower.startsWith('ja')) return 'ja';
  if (lower.startsWith('ko')) return 'ko';
  return 'auto';
}

/** Provider readiness normalizes both the new and legacy status payloads. */
export function senseVoiceReadiness(status: VoiceStatusResponse | null): { ready: boolean; detail: string; hint: string } {
  if (!status) return { ready: false, detail: t("语音服务没有返回状态。"), hint: '' };
  const providers = Array.isArray(status.providers) ? status.providers : [];
  const provider = providers.find(item => item.id === 'sensevoice-local') ?? providers[0];
  if (provider) {
    return { ready: provider.ready === true, detail: provider.detail ?? '', hint: provider.hint ?? '' };
  }
  return { ready: status.ready === true, detail: typeof status.detail === 'string' ? status.detail : '', hint: '' };
}

/** Mirror the backend limits, falling back to the documented defaults. */
export function voiceLimits(status: VoiceStatusResponse | null): VoiceLimits {
  const bytes = status?.max_audio_bytes;
  const seconds = status?.max_duration_seconds;
  return {
    maxAudioBytes: typeof bytes === 'number' && Number.isFinite(bytes) && bytes > 0 ? bytes : DEFAULT_VOICE_LIMITS.maxAudioBytes,
    maxDurationSeconds: typeof seconds === 'number' && Number.isFinite(seconds) && seconds > 0 ? seconds : DEFAULT_VOICE_LIMITS.maxDurationSeconds,
  };
}

/** Parse the 200 body; an empty string is a valid "no speech recognized" result. */
export function parseTranscription(value: unknown): VoiceTranscriptionResponse | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const record = value as Record<string, unknown>;
  if (typeof record.text !== 'string') return null;
  return {
    text: record.text,
    provider: typeof record.provider === 'string' ? record.provider : '',
    language: typeof record.language === 'string' ? record.language : '',
    audio_seconds: typeof record.audio_seconds === 'number' ? record.audio_seconds : 0,
    inference_ms: typeof record.inference_ms === 'number' ? record.inference_ms : 0,
    ...(typeof record.model === 'string' ? { model: record.model } : {}),
  };
}

/** Read ``{code, message, hint}`` and produce a user-facing, actionable message. */
export async function readVoiceError(response: Response): Promise<string> {
  let code = '';
  let message = '';
  let hint = '';
  try {
    const body: unknown = await response.json();
    if (body && typeof body === 'object' && !Array.isArray(body)) {
      const record = body as Record<string, unknown>;
      const detail = record.detail;
      if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
        const fields = detail as Record<string, unknown>;
        if (typeof fields.code === 'string') code = fields.code;
        if (typeof fields.message === 'string') message = fields.message;
        if (typeof fields.hint === 'string') hint = fields.hint;
      } else if (typeof detail === 'string') {
        message = detail;
      }
      if (!code && typeof record.code === 'string') code = record.code;
      if (!message && typeof record.message === 'string') message = record.message;
      if (!hint && typeof record.hint === 'string') hint = record.hint;
    }
  } catch { /* a non-JSON error body keeps the HTTP status message */ }
  const prefix = ERROR_PREFIX[code] ?? `语音识别失败（HTTP ${response.status}）`;
  return `${prefix}${message ? `：${message}` : ''}${hint ? ` ${hint}` : ''}`;
}

export async function fetchVoiceStatus(apiBaseUrl: string): Promise<VoiceStatusResponse> {
  const primary = await fetch(`${apiBaseUrl}/api/voice/status`, { headers: { Accept: 'application/json' } });
  if (primary.ok) return await primary.json() as VoiceStatusResponse;
  if (primary.status === 404) {
    // The router may not be mounted yet in an older deployment; the WebSocket ASR
    // status still reports the same SenseVoice assets.
    const legacy = await fetch(`${apiBaseUrl}/api/asr/status`, { headers: { Accept: 'application/json' } });
    if (!legacy.ok) throw new Error(t(`语音服务状态检查失败（HTTP ${legacy.status}）。`));
    return await legacy.json() as VoiceStatusResponse;
  }
  throw new Error(await readVoiceError(primary));
}

/** POST one canonical WAV recording and return the validated transcript. */
export async function requestTranscription(
  apiBaseUrl: string,
  audio: ArrayBuffer,
  language: string,
  signal: AbortSignal,
): Promise<VoiceTranscriptionResponse> {
  const response = await fetch(`${apiBaseUrl}/api/voice/transcribe?language=${encodeURIComponent(language)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'audio/wav' },
    body: audio,
    signal,
  });
  if (!response.ok) throw new Error(await readVoiceError(response));
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    throw new Error(t("语音服务返回了无法识别的结果。"));
  }
  const parsed = parseTranscription(payload);
  if (parsed === null) throw new Error(t("语音服务返回了无法识别的结果。"));
  return parsed;
}