// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  fetchVoiceStatus,
  parseTranscription,
  readVoiceError,
  senseVoiceLanguage,
  senseVoiceReadiness,
  voiceLimits,
  DEFAULT_VOICE_LIMITS,
} from './contract.js';

function jsonResponse(body: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => body } as unknown as Response;
}

afterEach(() => vi.unstubAllGlobals());

describe('voice wire contract', () => {
  it('maps every documented error code plus the HTTP fallback into a readable message', async () => {
    const invalid = await readVoiceError(jsonResponse({ detail: { code: 'invalid_audio', message: 'RIFF 不一致', hint: '请重新录制。' } }, 400));
    expect(invalid).toContain('录音格式无效');
    expect(invalid).toContain('RIFF 不一致');
    expect(invalid).toContain('请重新录制');

    const unavailable = await readVoiceError(jsonResponse({ detail: { code: 'model_unavailable', message: '未找到模型', hint: '准备模型' } }, 503));
    expect(unavailable).toContain('本地 SenseVoice 模型不可用');

    const tooLong = await readVoiceError(jsonResponse({ detail: { code: 'audio_too_long', message: '超过 60 秒' } }, 413));
    expect(tooLong).toContain('录音时长超过上限');

    const unknown = await readVoiceError(jsonResponse({ detail: '请求被拒绝' }, 422));
    expect(unknown).toContain('HTTP 422');
    expect(unknown).toContain('请求被拒绝');
  });

  it('prefers the voice router status and falls back to the legacy ASR status on 404', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith('/api/voice/status')
      ? jsonResponse({ detail: 'Not Found' }, 404)
      : jsonResponse({ ready: false, detail: 'legacy model missing' }));
    vi.stubGlobal('fetch', fetchMock);
    const status = await fetchVoiceStatus('http://backend');
    expect(status).toMatchObject({ ready: false, detail: 'legacy model missing' });
    expect(senseVoiceReadiness(status)).toMatchObject({ ready: false, detail: 'legacy model missing' });
    expect(fetchMock.mock.calls.map(([input]) => String(input))).toEqual([
      'http://backend/api/voice/status',
      'http://backend/api/asr/status',
    ]);
  });

  it('normalizes browser language tags to the six SenseVoice hints', () => {
    expect(senseVoiceLanguage('zh-CN')).toBe('zh');
    expect(senseVoiceLanguage('zh-Hant')).toBe('zh');
    expect(senseVoiceLanguage('zh-HK')).toBe('yue');
    expect(senseVoiceLanguage('zh-TW')).toBe('yue');
    expect(senseVoiceLanguage('en-US')).toBe('en');
    expect(senseVoiceLanguage('ja-JP')).toBe('ja');
    expect(senseVoiceLanguage('ko-KR')).toBe('ko');
    expect(senseVoiceLanguage('auto')).toBe('auto');
    expect(senseVoiceLanguage('fr-FR')).toBe('auto');
  });

  it('normalizes provider readiness and limits from the new status payload', () => {
    const readiness = senseVoiceReadiness({
      providers: [{ id: 'other', ready: true }, { id: 'sensevoice-local', ready: false, detail: 'no model', hint: 'download' }],
      max_audio_bytes: 2048,
      max_duration_seconds: 4,
    });
    expect(readiness).toEqual({ ready: false, detail: 'no model', hint: 'download' });
    expect(voiceLimits({ max_audio_bytes: 2048, max_duration_seconds: 4 })).toEqual({ maxAudioBytes: 2048, maxDurationSeconds: 4 });
    expect(voiceLimits({})).toEqual(DEFAULT_VOICE_LIMITS);
    expect(senseVoiceReadiness(null).ready).toBe(false);
  });

  it('parses a 200 transcription and rejects malformed payloads', () => {
    expect(parseTranscription({ text: '', provider: 'sensevoice-local', language: 'auto', audio_seconds: 0.2, inference_ms: 9 }))
      .toEqual({ text: '', provider: 'sensevoice-local', language: 'auto', audio_seconds: 0.2, inference_ms: 9 });
    expect(parseTranscription({ text: 42 })).toBeNull();
    expect(parseTranscription(null)).toBeNull();
    expect(parseTranscription('text')).toBeNull();
  });
});