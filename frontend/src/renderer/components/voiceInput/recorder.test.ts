// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import {
  encodeWavPcm16,
  MicrophoneCapture,
  normalizeCaptureFailure,
  resampleLinear,
  VoiceCaptureError,
} from './recorder.js';

type AudioProcessHandler = ((event: { inputBuffer: { getChannelData: (channel: number) => Float32Array } }) => void) | null;

interface FakeProcessor {
  connect: () => void;
  disconnect: () => void;
  onaudioprocess: AudioProcessHandler;
}

interface FakeContext {
  context: AudioContext;
  processor: FakeProcessor;
  close: ReturnType<typeof vi.fn>;
}

function fakeStream(): { stream: MediaStream; stop: ReturnType<typeof vi.fn> } {
  const stop = vi.fn();
  return { stream: { getTracks: () => [{ stop }] } as unknown as MediaStream, stop };
}

function fakeAudioContext(sampleRate = 48000): FakeContext {
  const processor: FakeProcessor = { connect: vi.fn(), disconnect: vi.fn(), onaudioprocess: null };
  const source = { connect: vi.fn(), disconnect: vi.fn() };
  const silent = { connect: vi.fn(), disconnect: vi.fn(), gain: { value: 1 } };
  const state = { value: 'running' };
  const close = vi.fn(async () => { state.value = 'closed'; });
  const context = {
    sampleRate,
    get state() { return state.value; },
    destination: {},
    createMediaStreamSource: vi.fn(() => source),
    createScriptProcessor: vi.fn(() => processor),
    createGain: vi.fn(() => silent),
    close,
  } as unknown as AudioContext;
  return { context, processor, close };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (cause: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

function chunk(processor: FakeProcessor, values: number[]): void {
  if (!processor.onaudioprocess) throw new Error('capture did not install a processor handler');
  processor.onaudioprocess({ inputBuffer: { getChannelData: () => Float32Array.from(values) } });
}

function ascii(bytes: Uint8Array, offset: number, length: number): string {
  let text = '';
  for (let index = 0; index < length; index++) text += String.fromCharCode(bytes[offset + index]);
  return text;
}

describe('recorder encoding', () => {
  it('writes canonical 16 kHz mono PCM16 WAV', () => {
    const buffer = encodeWavPcm16(Float32Array.from([0, 0.5, -0.5, 1]), 16000);
    const bytes = new Uint8Array(buffer);
    const view = new DataView(buffer);
    expect(bytes.byteLength).toBe(52);
    expect(ascii(bytes, 0, 4)).toBe('RIFF');
    expect(ascii(bytes, 8, 4)).toBe('WAVE');
    expect(ascii(bytes, 12, 4)).toBe('fmt ');
    expect(view.getUint16(20, true)).toBe(1);
    expect(view.getUint16(22, true)).toBe(1);
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint32(28, true)).toBe(32000);
    expect(view.getUint16(34, true)).toBe(16);
    expect(ascii(bytes, 36, 4)).toBe('data');
    expect(view.getUint32(40, true)).toBe(8);
    expect(view.getInt16(44, true)).toBe(0);
    expect(view.getInt16(46, true)).toBe(16384);
    expect(view.getInt16(48, true)).toBe(-16384);
  });

  it('resamples microphone rates to 16 kHz with a bounded length', () => {
    const samples = Float32Array.from({ length: 4800 }, (_, index) => Math.sin(index / 10));
    const converted = resampleLinear(samples, 48000, 16000);
    expect(converted).toHaveLength(1600);
    expect(converted[0]).toBeCloseTo(samples[0], 5);
    expect(resampleLinear(samples, 16000, 16000)).toHaveLength(4800);
    expect(() => resampleLinear(samples, 0, 16000)).toThrow(RangeError);
  });
});

describe('MicrophoneCapture lifecycle', () => {
  it('stops tracks, closes the audio context and encodes recorded chunks exactly once', async () => {
    const { stream, stop } = fakeStream();
    const fake = fakeAudioContext();
    const capture = new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => fake.context);
    await capture.start();
    expect(capture.active).toBe(true);
    chunk(fake.processor, [0.1, 0.2, 0.3, 0.4]);
    const recording = await capture.stop(60);
    expect(stop).toHaveBeenCalledTimes(1);
    expect(fake.close).toHaveBeenCalledTimes(1);
    expect(capture.active).toBe(false);
    const bytes = new Uint8Array(recording.audio);
    const view = new DataView(recording.audio);
    expect(ascii(bytes, 0, 4)).toBe('RIFF');
    expect(view.getUint32(24, true)).toBe(16000);
    expect(view.getUint32(40, true)).toBe(2);
    expect(recording.durationSeconds).toBeCloseTo(1 / 16000, 6);
    await capture.release();
    expect(stop).toHaveBeenCalledTimes(1);
    expect(fake.close).toHaveBeenCalledTimes(1);
  });

  it('releases a late permission grant after cancellation without creating audio nodes', async () => {
    const acquired = deferred<{ stream: MediaStream; usedFallback: boolean }>();
    const { stream, stop } = fakeStream();
    const createContext = vi.fn(() => fakeAudioContext().context);
    const capture = new MicrophoneCapture(() => acquired.promise, createContext);
    const starting = capture.start();
    await capture.release();
    acquired.resolve({ stream, usedFallback: true });
    await expect(starting).rejects.toMatchObject({ kind: 'cancelled' });
    expect(stop).toHaveBeenCalledTimes(1);
    expect(createContext).not.toHaveBeenCalled();
    await expect(capture.stop(60)).rejects.toMatchObject({ kind: 'empty' });
  });

  it('normalizes permission and device failures into actionable kinds', async () => {
    const denied = new MicrophoneCapture(async () => { throw new DOMException('blocked', 'NotAllowedError'); });
    await expect(denied.start()).rejects.toMatchObject({ kind: 'permission' });
    const missing = new MicrophoneCapture(async () => { throw new DOMException('absent', 'NotFoundError'); });
    await expect(missing.start()).rejects.toMatchObject({ kind: 'unavailable' });
    expect(normalizeCaptureFailure(new VoiceCaptureError('failed', 'boom')).kind).toBe('failed');
    expect(normalizeCaptureFailure(new Error('boom')).message).toBe('boom');
  });

  it('truncates overshoot to the configured maximum duration', async () => {
    const { stream } = fakeStream();
    const fake = fakeAudioContext(16000);
    const capture = new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => fake.context);
    await capture.start();
    chunk(fake.processor, new Array(32000).fill(0.25));
    const recording = await capture.stop(1);
    expect(recording.durationSeconds).toBeCloseTo(1, 6);
    expect(new DataView(recording.audio).getUint32(40, true)).toBe(32000);
  });
});