// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import VoiceInputPanel from './VoiceInputPanel';

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('VoiceInputPanel', () => {
  it('checks local model readiness before requesting microphone permission', async () => {
    const getUserMedia = vi.fn();
    Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia } });
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ ready: false, detail: 'model missing' }) }) as Response));
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()} />); });
    await act(async () => { view.root.findAllByType('button')[0].props.onClick(); });
    await settle();

    expect(fetch).toHaveBeenCalledWith('http://backend/api/asr/status', expect.any(Object));
    expect(getUserMedia).not.toHaveBeenCalled();
    const rendered = JSON.stringify(view.toJSON());
    expect(rendered).toContain('本地 SenseVoice 模型尚未就绪');
    act(() => view.unmount());
  });

  it('offers browser speech as a selectable provider when supported', async () => {
    class FakeRecognition {
      continuous = false; interimResults = false; lang = '';
      onresult = null; onerror = null; onend = null;
      start() {} stop() {} abort() {}
    }
    vi.stubGlobal('SpeechRecognition', FakeRecognition);
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<VoiceInputPanel apiBaseUrl="http://backend" onTranscript={vi.fn()} />); });

    const options = view.root.findAllByType('option').map((item) => item.props.value);
    expect(options).toEqual(['sensevoice-local', 'browser']);
    act(() => view.unmount());
  });
});
