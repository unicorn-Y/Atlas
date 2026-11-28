import { t } from '../../services/i18n';
/**
 * Microphone capture with a single release path.
 *
 * Every way a session can end — stop, cancel, unmount, a rejected permission
 * prompt, a late permission grant after cancel — funnels through
 * {@link MicrophoneCapture.release}: stop every MediaStream track, disconnect
 * the Web Audio graph, close the AudioContext and drop buffered chunks. The
 * class is one-shot: a new recording needs a new instance, which keeps stale
 * callbacks from writing into a newer session.
 */

export const TARGET_SAMPLE_RATE = 16_000;

export type CaptureFailure = 'cancelled' | 'empty' | 'permission' | 'unavailable' | 'failed';

export class VoiceCaptureError extends Error {
  constructor(readonly kind: CaptureFailure, message: string) {
    super(message);
    this.name = 'VoiceCaptureError';
  }
}

export function isAbortError(cause: unknown): boolean {
  return typeof cause === 'object' && cause !== null && (cause as { name?: unknown }).name === 'AbortError';
}

/** Convert the browser's permission/device failures into actionable kinds. */
export function normalizeCaptureFailure(cause: unknown): VoiceCaptureError {
  if (cause instanceof VoiceCaptureError) return cause;
  if (typeof DOMException !== 'undefined' && cause instanceof DOMException) {
    if (cause.name === 'NotAllowedError' || cause.name === 'SecurityError') {
      return new VoiceCaptureError('permission', '麦克风权限被拒绝。');
    }
    if (cause.name === 'NotFoundError' || cause.name === 'OverconstrainedError') {
      return new VoiceCaptureError('unavailable', '未找到可用的麦克风。');
    }
    if (cause.name === 'AbortError') return new VoiceCaptureError('cancelled', '录音已取消。');
  }
  return new VoiceCaptureError('failed', cause instanceof Error ? cause.message : '麦克风启用失败。');
}

/** Linear resampling; microphone rates are typically 44.1/48 kHz and the backend wants 16 kHz. */
export function resampleLinear(samples: Float32Array, sourceRate: number, targetRate = TARGET_SAMPLE_RATE): Float32Array {
  if (!(sourceRate > 0) || !(targetRate > 0)) throw new RangeError('sample rates must be positive');
  if (samples.length === 0 || sourceRate === targetRate) return samples.slice();
  const targetLength = Math.max(1, Math.round(samples.length * targetRate / sourceRate));
  const output = new Float32Array(targetLength);
  const last = samples.length - 1;
  const step = sourceRate / targetRate;
  for (let index = 0; index < targetLength; index++) {
    const position = index * step;
    const lower = Math.min(last, Math.floor(position));
    const upper = Math.min(last, lower + 1);
    const fraction = position - lower;
    output[index] = samples[lower] * (1 - fraction) + samples[upper] * fraction;
  }
  return output;
}

/** Canonical 16 kHz mono PCM16 WAV matching the backend validator. */
export function encodeWavPcm16(samples: Float32Array, sampleRate = TARGET_SAMPLE_RATE): ArrayBuffer {
  if (!(sampleRate > 0)) throw new RangeError('sampleRate must be positive');
  const bytes = new Uint8Array(44 + samples.length * 2);
  const view = new DataView(bytes.buffer);
  const ascii = (offset: number, text: string): void => {
    for (let index = 0; index < text.length; index++) bytes[offset + index] = text.charCodeAt(index);
  };
  ascii(0, 'RIFF');
  view.setUint32(4, bytes.length - 8, true);
  ascii(8, 'WAVE');
  ascii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  ascii(36, 'data');
  view.setUint32(40, samples.length * 2, true);
  for (let index = 0; index < samples.length; index++) {
    const clamped = Math.max(-1, Math.min(1, samples[index]));
    view.setInt16(44 + index * 2, Math.round(clamped * (clamped < 0 ? 32768 : 32767)), true);
  }
  return bytes.buffer;
}

export type MicrophoneAcquisition = { stream: MediaStream; usedFallback: boolean };

/**
 * One microphone session. `release()` is idempotent and is the only cleanup path.
 */
export class MicrophoneCapture {
  private stream: MediaStream | undefined;
  private context: AudioContext | undefined;
  private source: MediaStreamAudioSourceNode | undefined;
  private processor: ScriptProcessorNode | undefined;
  private silent: GainNode | undefined;
  private chunks: Float32Array[] = [];
  private startedAt = 0;
  private disposed = false;
  private disposal: Promise<void> | undefined;

  constructor(
    private readonly acquire: () => Promise<MicrophoneAcquisition>,
    private readonly createContext: () => AudioContext = () => new AudioContext(),
  ) {}

  get active(): boolean {
    return !this.disposed && this.stream !== undefined && this.context !== undefined;
  }

  get elapsedMilliseconds(): number {
    return this.startedAt === 0 ? 0 : Date.now() - this.startedAt;
  }

  async start(): Promise<MicrophoneAcquisition> {
    if (this.disposed) throw new VoiceCaptureError('cancelled', t("录音已取消。"));
    let acquired: MicrophoneAcquisition;
    try {
      acquired = await this.acquire();
    } catch (cause) {
      throw normalizeCaptureFailure(cause);
    }
    if (this.disposed) {
      stopTracks(acquired.stream);
      throw new VoiceCaptureError('cancelled', t("录音已取消。"));
    }
    this.stream = acquired.stream;
    try {
      const context = this.createContext();
      this.context = context;
      const source = context.createMediaStreamSource(acquired.stream);
      const processor = context.createScriptProcessor(4096, 1, 1);
      const silent = context.createGain();
      silent.gain.value = 0;
      processor.onaudioprocess = event => {
        if (this.disposed || this.stream !== acquired.stream) return;
        this.chunks.push(new Float32Array(event.inputBuffer.getChannelData(0)));
      };
      source.connect(processor);
      processor.connect(silent);
      silent.connect(context.destination);
      this.source = source;
      this.processor = processor;
      this.silent = silent;
      this.startedAt = Date.now();
      this.usedFallback = acquired.usedFallback;
      return acquired;
    } catch (cause) {
      const failure = normalizeCaptureFailure(cause);
      await this.release();
      throw failure;
    }
  }

  /** Stop capture, then resample and encode the buffered audio. */
  async stop(maxDurationSeconds: number): Promise<{ audio: ArrayBuffer; durationSeconds: number; usedFallback: boolean }> {
    if (!this.stream || !this.context || !(maxDurationSeconds > 0)) {
      await this.release();
      throw new VoiceCaptureError('empty', t("没有正在进行的录音。"));
    }
    const sourceRate = this.context.sampleRate;
    const chunks = this.chunks.slice();
    this.chunks = [];
    await this.release();
    const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
    if (total === 0) throw new VoiceCaptureError('empty', t("没有采集到音频。"));
    const samples = new Float32Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      samples.set(chunk, offset);
      offset += chunk.length;
    }
    const maxFrames = Math.floor(maxDurationSeconds * sourceRate);
    const trimmed = samples.length > maxFrames ? samples.subarray(0, maxFrames) : samples;
    const resampled = resampleLinear(trimmed, sourceRate, TARGET_SAMPLE_RATE);
    if (resampled.length === 0) throw new VoiceCaptureError('empty', t("没有采集到音频。"));
    return {
      audio: encodeWavPcm16(resampled),
      durationSeconds: resampled.length / TARGET_SAMPLE_RATE,
      usedFallback: this.usedFallback,
    };
  }

  /** The single release path: idempotent, safe after a stale permission grant. */
  release(): Promise<void> {
    if (this.disposal) return this.disposal;
    this.disposed = true;
    const stream = this.stream;
    const context = this.context;
    const source = this.source;
    const processor = this.processor;
    const silent = this.silent;
    this.stream = undefined;
    this.context = undefined;
    this.source = undefined;
    this.processor = undefined;
    this.silent = undefined;
    this.chunks = [];
    this.startedAt = 0;
    if (processor) {
      processor.onaudioprocess = null;
      safeDisconnect(processor);
    }
    if (source) safeDisconnect(source);
    if (silent) safeDisconnect(silent);
    stopTracks(stream);
    this.disposal = (async () => {
      if (context && context.state !== 'closed') {
        try { await context.close(); } catch { /* A close failure must not resurrect the stream. */ }
      }
    })();
    return this.disposal;
  }

  private usedFallback = false;
}

function stopTracks(stream: MediaStream | undefined): void {
  if (!stream) return;
  try {
    for (const track of stream.getTracks()) {
      try { track.stop(); } catch { /* already stopped */ }
    }
  } catch { /* a malformed fake stream must not hide the real failure */ }
}

function safeDisconnect(node: { disconnect: () => void }): void {
  try { node.disconnect(); } catch { /* already disconnected */ }
}