import { useEffect, useRef, useState } from 'react';
import { Mic, Square } from 'lucide-react';
import { getSelectedInputStream } from '../../services/audioDevices';
import { api } from '../../services/api';

export type VoiceInputProvider = 'sensevoice-local' | 'browser';
type AsrStatus = { ready: boolean; downloading?: boolean; detail?: string };
type SpeechRecognitionEventLike = { resultIndex: number; results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal?: boolean }> };
type SpeechRecognitionLike = {
  continuous: boolean; interimResults: boolean; lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
  start(): void; stop(): void; abort(): void;
};
type AudioSession = { socket: WebSocket; stream: MediaStream; context: AudioContext; source: MediaStreamAudioSourceNode; processor: ScriptProcessorNode; silent: GainNode };

export type VoiceInputPanelProps = {
  apiBaseUrl: string;
  onTranscript: (text: string) => void;
  onClose?: () => void;
  language?: string;
  /** Provider choice is controlled by this standalone component and can be persisted by the caller. */
  provider?: VoiceInputProvider;
  onProviderChange?: (provider: VoiceInputProvider) => void;
};

function browserRecognitionConstructor(): (new () => SpeechRecognitionLike) | undefined {
  const speechWindow = window as Window & { SpeechRecognition?: new () => SpeechRecognitionLike; webkitSpeechRecognition?: new () => SpeechRecognitionLike };
  return speechWindow.SpeechRecognition ?? speechWindow.webkitSpeechRecognition;
}

function stopAudio(session: AudioSession, sendEnd: boolean): void {
  if (sendEnd && session.socket.readyState === WebSocket.OPEN) {
    try { session.socket.send(JSON.stringify({ type: 'end' })); } catch { /* socket may be closing */ }
  }
  try { session.processor.disconnect(); } catch { /* already disconnected */ }
  try { session.source.disconnect(); } catch { /* already disconnected */ }
  try { session.silent.disconnect(); } catch { /* already disconnected */ }
  session.stream.getTracks().forEach((track) => track.stop());
  void session.context.close().catch(() => undefined);
  if (session.socket.readyState < WebSocket.CLOSING) session.socket.close();
}

/** Explicitly started local speech capture. Model readiness is checked before requesting microphone access. */
export default function VoiceInputPanel({ apiBaseUrl, onTranscript, onClose, language = 'zh-CN', provider: controlledProvider, onProviderChange }: VoiceInputPanelProps) {
  const [internalProvider, setInternalProvider] = useState<VoiceInputProvider>('sensevoice-local');
  const provider = controlledProvider ?? internalProvider;
  const setProvider = (value: VoiceInputProvider) => { if (controlledProvider === undefined) setInternalProvider(value); onProviderChange?.(value); };
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState('尚未启用麦克风。');
  const [partial, setPartial] = useState('');
  const [error, setError] = useState('');
  const audioRef = useRef<AudioSession | null>(null);
  const browserRef = useRef<SpeechRecognitionLike | null>(null);
  const startGeneration = useRef(0);
  const transcriptRef = useRef(onTranscript);
  transcriptRef.current = onTranscript;
  const browserSupported = typeof window !== 'undefined' && Boolean(browserRecognitionConstructor());

  useEffect(() => () => {
    startGeneration.current += 1;
    if (audioRef.current) { stopAudio(audioRef.current, true); audioRef.current = null; }
    if (browserRef.current) { browserRef.current.abort(); browserRef.current = null; }
  }, []);

  const stop = () => {
    startGeneration.current += 1;
    if (audioRef.current) { stopAudio(audioRef.current, true); audioRef.current = null; }
    if (browserRef.current) { browserRef.current.stop(); browserRef.current = null; }
    setBusy(false); setStatus('已停止聆听。');
  };

  const startLocal = async (generation: number) => {
    setError(''); setPartial(''); setStatus('正在检查本地 SenseVoice 模型…');
    const model = await api<AsrStatus>(apiBaseUrl, '/api/asr/status');
    if (generation !== startGeneration.current) return;
    if (!model.ready) throw new Error(model.downloading ? '本地语音模型正在准备，请稍后再试。' : `本地 SenseVoice 模型尚未就绪。${model.detail ? ` ${model.detail}` : ''} 请先在语音设置中准备模型。`);
    setStatus('即将请求麦克风权限…');
    const { stream, usedFallback } = await getSelectedInputStream({ channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true });
    if (generation !== startGeneration.current) { stream.getTracks().forEach((track) => track.stop()); return; }
    const context = new AudioContext();
    const source = context.createMediaStreamSource(stream);
    const processor = context.createScriptProcessor(4096, 1, 1);
    const silent = context.createGain(); silent.gain.value = 0;
    const socketUrl = new URL('/ws/asr', apiBaseUrl); socketUrl.protocol = socketUrl.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(socketUrl);
    const session: AudioSession = { socket, stream, context, source, processor, silent };
    audioRef.current = session;
    socket.onmessage = (event) => {
      if (audioRef.current !== session) return;
      try {
        const message = JSON.parse(String(event.data)) as { type?: string; text?: string; detail?: string };
        if (message.type === 'ready') setStatus('本地识别已连接，正在聆听。');
        if (message.type === 'partial') setPartial(message.text ?? '');
        if (message.type === 'final' && message.text?.trim()) { setPartial(''); transcriptRef.current(message.text.trim()); }
        if (message.type === 'error') { setError(message.detail || '本地识别失败。'); stop(); }
        if (message.type === 'ended') setStatus('已停止聆听。');
      } catch { setError('收到无法识别的本地语音服务响应。'); }
    };
    socket.onerror = () => { if (audioRef.current === session) setError('无法连接 Atlas 本地语音服务。'); };
    socket.onclose = () => {
      if (audioRef.current !== session) return;
      audioRef.current = null; stopAudio(session, false); setBusy(false);
    };
    await new Promise<void>((resolve, reject) => {
      const timeout = window.setTimeout(() => reject(new Error('连接本地语音服务超时。')), 10_000);
      socket.addEventListener('open', () => { window.clearTimeout(timeout); resolve(); }, { once: true });
      socket.addEventListener('error', () => { window.clearTimeout(timeout); reject(new Error('连接 Atlas 本地语音服务失败。')); }, { once: true });
    });
    if (generation !== startGeneration.current) { stopAudio(session, false); return; }
    processor.onaudioprocess = (event) => {
      if (socket.readyState !== WebSocket.OPEN) return;
      const input = event.inputBuffer.getChannelData(0);
      const scale = context.sampleRate / 16000;
      const count = Math.floor(input.length / scale);
      const pcm = new Int16Array(count);
      for (let i = 0; i < count; i++) pcm[i] = Math.max(-1, Math.min(1, input[Math.floor(i * scale)])) * 0x7fff;
      socket.send(pcm.buffer);
    };
    source.connect(processor); processor.connect(silent); silent.connect(context.destination);
    setBusy(true); setStatus(usedFallback ? '已回落到系统默认麦克风，正在聆听。' : '正在聆听。');
  };

  const startBrowser = () => {
    const Constructor = browserRecognitionConstructor();
    if (!Constructor) throw new Error('此浏览器不支持内置语音识别。');
    const recognition = new Constructor();
    recognition.continuous = true; recognition.interimResults = true; recognition.lang = language;
    recognition.onresult = (event) => {
      let finalText = ''; let interim = '';
      for (let index = event.resultIndex; index < event.results.length; index++) {
        const result = event.results[index]; const text = result[0]?.transcript ?? '';
        if (result.isFinal) finalText += text; else interim += text;
      }
      setPartial(interim);
      if (finalText.trim()) transcriptRef.current(finalText.trim());
    };
    recognition.onerror = (event) => setError(`浏览器语音识别失败：${event.error || '未知错误'}`);
    recognition.onend = () => { if (browserRef.current === recognition) { browserRef.current = null; setBusy(false); setStatus('识别已结束。'); } };
    browserRef.current = recognition; recognition.start(); setBusy(true); setError(''); setStatus('浏览器语音识别已启动。');
  };

  const start = async () => {
    const generation = ++startGeneration.current;
    setBusy(true); setError('');
    try { if (provider === 'sensevoice-local') await startLocal(generation); else startBrowser(); }
    catch (cause) {
      if (audioRef.current) { stopAudio(audioRef.current, false); audioRef.current = null; }
      setBusy(false); setStatus('尚未启用麦克风。'); setError(cause instanceof Error ? cause.message : String(cause));
    }
  };

  return <section className="grid gap-3 rounded-xl border border-line p-3" aria-label="语音输入">
    <div className="flex items-start justify-between gap-3">
      <div><h3 className="m-0 text-[13px] font-semibold text-fg">语音输入</h3><p className="mb-0 mt-1 text-[11.5px] text-fg-3">开始时才请求麦克风权限；停止或关闭会终止录音。</p></div>
      {onClose && <button type="button" onClick={() => { stop(); onClose(); }} aria-label="关闭语音输入" className="rounded px-2 py-1 text-xs text-fg-3">关闭</button>}
    </div>
    <label className="grid max-w-sm gap-1 text-[11.5px] text-fg-2">识别提供方
      <select aria-label="识别提供方" value={provider} disabled={busy} onChange={(event) => setProvider(event.target.value as VoiceInputProvider)} className="h-8 rounded-lg bg-surface px-2 text-fg">
        <option value="sensevoice-local">本地 SenseVoice（Atlas）</option>
        {browserSupported && <option value="browser">浏览器内置语音识别</option>}
      </select>
    </label>
    <p role="status" className="m-0 text-[11.5px] text-fg-3">{status}</p>
    {partial && <p className="m-0 text-[12px] text-fg-2" aria-live="polite">{partial}</p>}
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    <div className="flex gap-2">
      {!busy ? <button type="button" onClick={() => void start()} className="inline-flex items-center gap-2 rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-white"><Mic size={14} />开始聆听</button>
        : <button type="button" onClick={stop} className="inline-flex items-center gap-2 rounded-lg border border-line px-3 py-2 text-[12px] text-fg"><Square size={13} />停止</button>}
    </div>
  </section>;
}

