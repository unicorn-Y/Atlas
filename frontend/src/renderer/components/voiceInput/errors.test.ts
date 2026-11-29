import { describe, expect, it } from 'vitest';
import { classifyVoiceError, describeVoiceError, voiceErrorFromUnknown } from './errors';

describe('voice error classification', () => {
  it('maps backend codes and HTTP statuses', () => {
    expect(classifyVoiceError('model_unavailable')).toBe('model');
    expect(classifyVoiceError('not-allowed')).toBe('permission');
    expect(classifyVoiceError('rate_limit')).toBe('rate_limit');
    expect(classifyVoiceError('', 429)).toBe('rate_limit');
    expect(classifyVoiceError('', 504)).toBe('upstream_timeout');
    expect(classifyVoiceError('', 502)).toBe('network');
    expect(classifyVoiceError('', 415)).toBe('invalid_audio');
  });

  it('marks network/timeout/rate-limit as retryable with actionable guidance', () => {
    expect(describeVoiceError('network').retryable).toBe(true);
    expect(describeVoiceError('upstream_timeout').retryable).toBe(true);
    expect(describeVoiceError('rate_limit').retryable).toBe(true);
    expect(describeVoiceError('permission').retryable).toBe(false);
    expect(describeVoiceError('permission').message).toContain('允许麦克风');
  });

  it('classifies fetch and abort failures', () => {
    expect(voiceErrorFromUnknown(new TypeError('Failed to fetch')).category).toBe('network');
    expect(voiceErrorFromUnknown(new Error('request timeout')).category).toBe('upstream_timeout');
    expect(voiceErrorFromUnknown(new Error('AbortError: aborted')).category).toBe('cancelled');
    expect(voiceErrorFromUnknown(new Error('odd failure')).category).toBe('unknown');
  });
});
