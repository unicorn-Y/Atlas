// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import VoiceInputPanel from './VoiceInputPanel.js';
import { MicrophoneCapture } from './recorder.js';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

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

function jsonResponse(body: unknown, status = 200): Response {
  return { ok: status >= 200 && status < 300, status, json: async () => body } as unknown as Response;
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

const statusPayload = {
  default_provider: 'sensevoice-local',
  providers: [{ id: 'sensevoice-local', ready: true, detail: '模型已就绪' }],
  max_audio_bytes: 1024 * 1024,
  max_duration_seconds: 60,
};

const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactNode) {
  const container = document.createElement('div'); document.body.append(container);
  const root = createRoot(container); mounted.push({ container, root }); act(() => root.render(element)); return container;
}
function unmountLast(): void {
  const entry = mounted.pop();
  if (!entry) return;
  act(() => entry.root.unmount());
  entry.container.remove();
}
function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find(item => item.textContent === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
}
async function flush(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('VoiceInputPanel', () => {
  it('checks local model readiness before asking for consent or microphone permission', async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ ready: false, detail: 'model missing' }));
    vi.stubGlobal('fetch', fetchMock);
    const createCapture = vi.fn(() => { throw new Error('microphone must not be touched'); });
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()} createCapture={createCapture} />);
    await act(async () => { button(container, '开始聆听').click(); await flush(); });

    expect(fetchMock).toHaveBeenCalledWith('http://backend/api/voice/status', expect.any(Object));
    expect(createCapture).not.toHaveBeenCalled();
    expect(container.textContent).toContain('本地 SenseVoice 模型尚未就绪');
    expect(container.textContent).toContain('model missing');
    expect(container.textContent).not.toContain('同意并开始');
  });

  it('offers browser speech as a selectable provider when supported', () => {
    class FakeRecognition {
      continuous = false; interimResults = false; lang = '';
      onresult = null; onerror = null; onend = null;
      start() {} stop() {} abort() {}
    }
    vi.stubGlobal('SpeechRecognition', FakeRecognition);
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()} />);
    const options = Array.from(container.querySelectorAll('option')).map(item => (item as HTMLOptionElement).value);
    expect(options).toEqual(['sensevoice-local', 'browser']);
  });

  it('requires explicit consent before the microphone and inserts the transcribed text once', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => String(input).includes('/api/voice/transcribe')
      ? jsonResponse({ text: '你好，Atlas。', provider: 'sensevoice-local', language: 'zh-CN', audio_seconds: 0.1, inference_ms: 4 })
      : jsonResponse(statusPayload));
    vi.stubGlobal('fetch', fetchMock);
    const { stream, stop } = fakeStream();
    const audio = fakeAudioContext();
    const captures: MicrophoneCapture[] = [];
    const createCapture = vi.fn(() => {
      const capture = new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => audio.context);
      captures.push(capture);
      return capture;
    });
    const onTranscript = vi.fn();
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={onTranscript} createCapture={createCapture} />);

    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    expect(createCapture).not.toHaveBeenCalled();
    expect(container.textContent).toContain('同意并开始');

    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    expect(captures).toHaveLength(1);
    expect(container.textContent).toContain('正在聆听');

    chunk(audio.processor, [0.1, -0.1, 0.2, -0.2]);
    await act(async () => { button(container, '停止并识别').click(); await flush(); });

    expect(onTranscript).toHaveBeenCalledTimes(1);
    expect(onTranscript).toHaveBeenCalledWith('你好，Atlas。');
    expect(stop).toHaveBeenCalledTimes(1);
    expect(audio.close).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('已填入转写结果');

    const transcribeCall = fetchMock.mock.calls.find(([input]) => String(input).includes('/api/voice/transcribe'));
    expect(transcribeCall).toBeTruthy();
    expect(String(transcribeCall![0])).toBe('http://backend/api/voice/transcribe?language=zh');
    const init = transcribeCall![1] as RequestInit;
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>)['Content-Type']).toBe('audio/wav');
    const body = new Uint8Array(init.body as ArrayBuffer);
    let header = '';
    for (let index = 0; index < 4; index++) header += String.fromCharCode(body[index]);
    expect(header).toBe('RIFF');
  });

  it('explains a denied permission and lets the user reauthorize without leaking a microphone', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(statusPayload));
    vi.stubGlobal('fetch', fetchMock);
    const { stream, stop } = fakeStream();
    const audio = fakeAudioContext();
    let attempt = 0;
    const createCapture = () => {
      attempt += 1;
      const current = attempt;
      return new MicrophoneCapture(async () => {
        if (current === 1) throw new DOMException('blocked', 'NotAllowedError');
        return { stream, usedFallback: false };
      }, () => audio.context);
    };
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()} createCapture={createCapture} />);

    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    expect(container.textContent).toContain('麦克风权限被拒绝');
    expect(button(container, '重新授权')).toBeTruthy();
    expect(stop).not.toHaveBeenCalled();
    expect(audio.close).not.toHaveBeenCalled();

    await act(async () => { button(container, '重新授权').click(); await flush(); });
    expect(container.textContent).toContain('同意并开始');
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    expect(container.textContent).toContain('正在聆听');
    await act(async () => { button(container, '取消').click(); await flush(); });
    expect(stop).toHaveBeenCalledTimes(1);
    expect(audio.close).toHaveBeenCalledTimes(1);
  });

  it('releases a late permission grant after cancel without creating audio nodes', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(statusPayload));
    vi.stubGlobal('fetch', fetchMock);
    const acquired = deferred<{ stream: MediaStream; usedFallback: boolean }>();
    const { stream, stop } = fakeStream();
    const createContext = vi.fn(() => fakeAudioContext().context);
    const onTranscript = vi.fn();
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={onTranscript}
      createCapture={() => new MicrophoneCapture(() => acquired.promise, createContext)} />);

    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    expect(container.textContent).toContain('正在请求麦克风权限');
    await act(async () => { button(container, '取消').click(); await flush(); });

    acquired.resolve({ stream, usedFallback: true });
    await act(async () => { await flush(); });
    expect(stop).toHaveBeenCalledTimes(1);
    expect(createContext).not.toHaveBeenCalled();
    expect(onTranscript).not.toHaveBeenCalled();
    expect(container.textContent).toContain('已取消语音输入');
  });

  it('aborts an in-flight transcription on cancel without inserting text', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes('/api/voice/transcribe')) {
        return await new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => {
            reject(new DOMException('aborted', 'AbortError'));
          }, { once: true });
        });
      }
      return jsonResponse(statusPayload);
    });
    vi.stubGlobal('fetch', fetchMock);
    const { stream, stop } = fakeStream();
    const audio = fakeAudioContext();
    const onTranscript = vi.fn();
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={onTranscript}
      createCapture={() => new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => audio.context)} />);

    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    chunk(audio.processor, [0.1, 0.2]);
    await act(async () => { button(container, '停止并识别').click(); await flush(); });
    expect(container.textContent).toContain('正在识别语音');
    await act(async () => { button(container, '取消').click(); await flush(); });
    expect(onTranscript).not.toHaveBeenCalled();
    expect(stop).toHaveBeenCalledTimes(1);
    expect(audio.close).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('已取消语音输入');
  });

  it('shows a readable 503 model_unavailable message instead of an empty transcript', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => String(input).includes('/api/voice/transcribe')
      ? jsonResponse({ detail: { code: 'model_unavailable', message: '模型文件缺失', hint: '请先准备模型。' } }, 503)
      : jsonResponse(statusPayload));
    vi.stubGlobal('fetch', fetchMock);
    const { stream, stop } = fakeStream();
    const audio = fakeAudioContext();
    const onTranscript = vi.fn();
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={onTranscript}
      createCapture={() => new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => audio.context)} />);

    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    chunk(audio.processor, [0.1, 0.2]);
    await act(async () => { button(container, '停止并识别').click(); await flush(); });

    expect(onTranscript).not.toHaveBeenCalled();
    expect(container.textContent).toContain('本地 SenseVoice 模型不可用');
    expect(container.textContent).toContain('模型文件缺失');
    expect(container.textContent).toContain('请先准备模型');
    expect(stop).toHaveBeenCalledTimes(1);
    expect(audio.close).toHaveBeenCalledTimes(1);
  });

  it('stops tracks and closes the context when the panel unmounts during recording', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(statusPayload));
    vi.stubGlobal('fetch', fetchMock);
    const { stream, stop } = fakeStream();
    const audio = fakeAudioContext();
    const container = mount(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()}
      createCapture={() => new MicrophoneCapture(async () => ({ stream, usedFallback: false }), () => audio.context)} />);
    await act(async () => { button(container, '开始聆听').click(); await flush(); });
    await act(async () => { button(container, '同意并开始').click(); await flush(); });
    expect(container.textContent).toContain('正在聆听');
    unmountLast();
    await act(async () => { await flush(); });
    expect(stop).toHaveBeenCalledTimes(1);
    expect(audio.close).toHaveBeenCalledTimes(1);
  });
});