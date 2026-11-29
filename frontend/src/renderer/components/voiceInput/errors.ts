/** Error taxonomy shared by voice status, transcription and microphone failures. */

export type VoiceErrorCategory =
  | 'permission'
  | 'device'
  | 'model'
  | 'network'
  | 'rate_limit'
  | 'upstream_timeout'
  | 'invalid_audio'
  | 'cancelled'
  | 'unknown';

export interface VoiceErrorInfo {
  readonly category: VoiceErrorCategory;
  readonly retryable: boolean;
  readonly message: string;
}

const CATEGORY_BY_CODE: Record<string, VoiceErrorCategory> = {
  permission_denied: 'permission',
  not_allowed: 'permission',
  notallowed: 'permission',
  service_not_allowed: 'permission',
  device_unavailable: 'device',
  no_device: 'device',
  model_unavailable: 'model',
  provider_unknown: 'model',
  network_error: 'network',
  network: 'network',
  rate_limit: 'rate_limit',
  rate_limited: 'rate_limit',
  upstream_timeout: 'upstream_timeout',
  timeout: 'upstream_timeout',
  invalid_audio: 'invalid_audio',
  unsupported_audio: 'invalid_audio',
  cancelled: 'cancelled',
  aborted: 'cancelled',
};

/** Map a backend `{code}` or a browser SpeechRecognition error to a user-facing category. */
export function classifyVoiceError(code: string | null | undefined, httpStatus?: number): VoiceErrorCategory {
  const normalized = String(code ?? '').trim().toLowerCase().replace(/-/g, '_');
  if (normalized && CATEGORY_BY_CODE[normalized]) return CATEGORY_BY_CODE[normalized];
  if (/rate.?limit|429/.test(normalized)) return 'rate_limit';
  if (/timeout|timed.?out|504/.test(normalized)) return 'upstream_timeout';
  if (/network|fetch|connection|502|503/.test(normalized)) return 'network';
  if (httpStatus === 401 || httpStatus === 403 || httpStatus === 429) {
    return httpStatus === 429 ? 'rate_limit' : 'permission';
  }
  if (httpStatus === 408 || httpStatus === 504) return 'upstream_timeout';
  if (httpStatus === 502 || httpStatus === 503) return 'network';
  if (httpStatus === 400 || httpStatus === 415 || httpStatus === 422) return 'invalid_audio';
  return 'unknown';
}

const RETRYABLE: ReadonlySet<VoiceErrorCategory> = new Set<VoiceErrorCategory>([
  'network', 'rate_limit', 'upstream_timeout',
]);

const GUIDANCE: Record<VoiceErrorCategory, string> = {
  permission: '请在系统或浏览器设置中允许麦克风，然后重新授权。',
  device: '未找到可用麦克风，请连接设备后重试。',
  model: '本地语音模型尚未就绪，请先在语音设置中准备模型。',
  network: '无法连接 Atlas 语音服务，请检查后端是否运行后重试。',
  rate_limit: '请求过于频繁，请稍等片刻再试。',
  upstream_timeout: '语音识别超时，请缩短录音后重试。',
  invalid_audio: '录音格式无效，请重新录音。',
  cancelled: '语音输入已取消。',
  unknown: '语音识别失败，请重试。',
};

/** Actionable, localized copy for a classified failure. */
export function describeVoiceError(category: VoiceErrorCategory, detail = ''): VoiceErrorInfo {
  const message = detail.trim() ? `${GUIDANCE[category]}（${detail.trim()}）` : GUIDANCE[category];
  return { category, retryable: RETRYABLE.has(category), message };
}

/** Classify a raw fetch failure, including AbortError (a user cancellation). */
export function voiceErrorFromUnknown(error: unknown): VoiceErrorInfo {
  if (error instanceof DOMException && error.name === 'AbortError') return describeVoiceError('cancelled');
  const message = error instanceof Error ? error.message : String(error ?? '');
  if (/abort/i.test(message)) return describeVoiceError('cancelled');
  if (/failed to fetch|networkerror|network error|econnrefused/i.test(message)) return describeVoiceError('network', message);
  if (/timeout|timed out/i.test(message)) return describeVoiceError('upstream_timeout', message);
  return describeVoiceError('unknown', message);
}
