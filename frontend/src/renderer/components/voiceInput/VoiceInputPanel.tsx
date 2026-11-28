import { t } from '../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import { Mic, Square } from 'lucide-react';
import { getSelectedInputStream } from '../../services/audioDevices';
import { DEFAULT_VOICE_LIMITS, fetchVoiceStatus, requestTranscription, senseVoiceLanguage, senseVoiceReadiness, voiceLimits, type VoiceLimits } from './contract.js';
import {
  isAbortError,
  MicrophoneCapture,
  normalizeCaptureFailure,
  VoiceCaptureError,
} from './recorder.js';

export type VoiceInputProvider = 'sensevoice-local' | 'browser';
export type VoiceInputPhase = 'idle' | 'requesting' | 'recording' | 'transcribing' | 'ready' | 'error';
type ConsentState = 'unknown' | 'asked' | 'denied';

type SpeechRecognitionEventLike = {
  resultIndex: number;
  results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal?: boolean }>;
};
type SpeechRecognitionLike = {
  continuous: boolean; interimResults: boolean; lang: string;
  onresult: ((event: SpeechRecognitionEventLike) => void) | null;
  onerror: ((event: { error?: string }) => void) | null;
  onend: (() => void) | null;
  start(): void; stop(): void; abort(): void;
};

interface ActiveSession {
  readonly generation: number;
  readonly capture: MicrophoneCapture;
  readonly abort: AbortController;
  readonly limits: VoiceLimits;
  phase: 'requesting' | 'recording' | 'transcribing';
  timer?: ReturnType<typeof setTimeout>;
}

export type VoiceInputPanelProps = {
  apiBaseUrl: string;
  /** Controlled insert callback. The panel never edits a store or composer itself. */
  onTranscript: (text: string) => void;
  onClose?: () => void;
  language?: string;
  provider?: VoiceInputProvider;
  onProviderChange?: (provider: VoiceInputProvider) => void;
  /** Host/test seam; production uses the selected device plus AudioContext. */
  createCapture?: () => MicrophoneCapture;
};

function defaultCaptureFactory(): MicrophoneCapture {
  return new MicrophoneCapture(
    () => getSelectedInputStream({ channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }),
    () => new AudioContext(),
  );
}

function browserRecognitionConstructor(): (new () => SpeechRecognitionLike) | undefined {
  const speechWindow = window as Window & { SpeechRecognition?: new () => SpeechRecognitionLike; webkitSpeechRecognition?: new () => SpeechRecognitionLike };
  return speechWindow.SpeechRecognition ?? speechWindow.webkitSpeechRecognition;
}

/**
 * Explicitly consented speech capture for the local SenseVoice endpoint.
 *
 * Readiness is checked before microphone access; permission is asked only after
 * the user accepts the consent panel. Every stop/cancel/unmount path increments
 * a generation, aborts the transcribe request and releases the capture, so a
 * late permission grant or transcript can never write into a newer session or
 * leave a microphone track running.
 */
export default function VoiceInputPanel({
  apiBaseUrl,
  onTranscript,
  onClose,
  language = 'zh-CN',
  provider: controlledProvider,
  onProviderChange,
  createCapture,
}: VoiceInputPanelProps) {
  const [internalProvider, setInternalProvider] = useState<VoiceInputProvider>('sensevoice-local');
  const provider = controlledProvider ?? internalProvider;
  const [phase, setPhase] = useState<VoiceInputPhase>('idle');
  const [consent, setConsent] = useState<ConsentState>('unknown');
  const [status, setStatus] = useState('尚未启用麦克风。');
  const [partial, setPartial] = useState('');
  const [error, setError] = useState('');
  const [limits, setLimits] = useState<VoiceLimits>(DEFAULT_VOICE_LIMITS);
  const generation = useRef(0);
  const session = useRef<ActiveSession>();
  const recognition = useRef<SpeechRecognitionLike>();
  const browserFinalTranscript = useRef('');
  const consentGranted = useRef(false);
  const transcript = useRef(onTranscript);
  const languageRef = useRef(language);
  const limitsRef = useRef(limits);
  const makeCapture = useRef(createCapture);
  transcript.current = onTranscript;
  languageRef.current = language;
  limitsRef.current = limits;
  makeCapture.current = createCapture;

  const busy = phase === 'requesting' || phase === 'recording' || phase === 'transcribing';
  const browserSupported = typeof window !== 'undefined' && Boolean(browserRecognitionConstructor());

  const releaseSession = (nextStatus?: string): void => {
    generation.current += 1;
    const active = session.current;
    session.current = undefined;
    if (active) {
      if (active.timer !== undefined) clearTimeout(active.timer);
      active.abort.abort();
      void active.capture.release();
    }
    const activeRecognition = recognition.current;
    recognition.current = undefined;
    if (activeRecognition) {
      try { activeRecognition.abort(); } catch { /* already ended */ }
    }
    setPartial('');
    browserFinalTranscript.current = '';
    setError('');
    setPhase('idle');
    setStatus(nextStatus ?? t("尚未启用麦克风。"));
  };

  useEffect(() => () => {
    generation.current += 1;
    const active = session.current;
    session.current = undefined;
    if (active) {
      if (active.timer !== undefined) clearTimeout(active.timer);
      active.abort.abort();
      void active.capture.release();
    }
    const activeRecognition = recognition.current;
    recognition.current = undefined;
    if (activeRecognition) {
      try { activeRecognition.abort(); } catch { /* already ended */ }
    }
  }, []);

  const setProvider = (value: VoiceInputProvider): void => {
    if (busy) return;
    if (controlledProvider === undefined) setInternalProvider(value);
    onProviderChange?.(value);
    setError('');
    setPhase('idle');
    setStatus(t("尚未启用麦克风。"));
  };

  const modelUnavailable = (detail: string, hint: string): void => {
    setConsent('unknown');
    setPhase('error');
    setStatus(t("尚未启用麦克风。"));
    setError(t(`本地 SenseVoice 模型尚未就绪。${detail ? ` ${detail}` : ''}${hint ? ` ${hint}` : ''} 请先在语音设置中准备模型。`).replace(/\s+/g, ' '));
  };

  const preflight = async (run: number): Promise<boolean> => {
    try {
      const payload = await fetchVoiceStatus(apiBaseUrl);
      if (run !== generation.current) return false;
      const readiness = senseVoiceReadiness(payload);
      const next = voiceLimits(payload);
      setLimits(next);
      limitsRef.current = next;
      if (!readiness.ready) {
        modelUnavailable(readiness.detail, readiness.hint);
        return false;
      }
      return true;
    } catch (cause) {
      if (run !== generation.current) return false;
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
      setError(cause instanceof Error ? t(`无法连接 Atlas 语音服务：${cause.message}`) : t("无法连接 Atlas 语音服务。"));
      return false;
    }
  };

  const startBrowser = (run: number): void => {
    const Constructor = browserRecognitionConstructor();
    if (!Constructor) {
      setPhase('error');
      setError(t("此浏览器不支持内置语音识别。"));
      return;
    }
    const active = new Constructor();
    browserFinalTranscript.current = '';
    active.continuous = true;
    active.interimResults = true;
    active.lang = languageRef.current;
    active.onresult = event => {
      if (run !== generation.current || recognition.current !== active) return;
      let finalText = '';
      let interim = '';
      for (let index = event.resultIndex; index < event.results.length; index++) {
        const result = event.results[index];
        const text = result[0]?.transcript ?? '';
        if (result.isFinal) finalText += text;
        else interim += text;
      }
      if (finalText.trim()) {
        browserFinalTranscript.current = [browserFinalTranscript.current, finalText.trim()].filter(Boolean).join(' ');
      }
      setPartial([browserFinalTranscript.current, interim.trim()].filter(Boolean).join(' '));
    };
    active.onerror = event => {
      if (run !== generation.current || recognition.current !== active) return;
      recognition.current = undefined;
      const code = event.error;
      if (code === 'not-allowed' || code === 'service-not-allowed') {
        consentGranted.current = false;
        setConsent('denied');
        setError(t("麦克风权限被拒绝。请在浏览器设置中允许麦克风后点击“重新授权”。"));
      } else {
        setError(t(`浏览器语音识别失败：${code || '未知错误'}`));
      }
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
    };
    active.onend = () => {
      if (recognition.current !== active) return;
      recognition.current = undefined;
      if (run === generation.current) {
        setPhase('ready');
        setStatus(browserFinalTranscript.current ? t("识别完成，请确认填入或丢弃。") : t("识别已结束。"));
      }
    };
    recognition.current = active;
    try {
      active.start();
      setPhase('recording');
      setStatus(t("浏览器语音识别已启动。"));
    } catch (cause) {
      recognition.current = undefined;
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
      setError(cause instanceof Error ? cause.message : t("浏览器语音识别启动失败。"));
    }
  };

  const beginCapture = async (alreadyChecked: boolean): Promise<void> => {
    setError('');
    setPartial('');
    setPhase('requesting');
    setStatus(alreadyChecked ? t("即将请求麦克风权限…") : t("正在检查本地 SenseVoice 模型…"));
    const run = ++generation.current;
    if (!alreadyChecked && !(await preflight(run))) return;
    if (run !== generation.current) return;
    if (provider === 'browser') {
      setStatus(t("正在启动浏览器语音识别…"));
      startBrowser(run);
      return;
    }
    const capture = (makeCapture.current ?? defaultCaptureFactory)();
    const active: ActiveSession = {
      generation: run,
      capture,
      abort: new AbortController(),
      limits: limitsRef.current,
      phase: 'requesting',
    };
    session.current = active;
    try {
      setStatus(t("正在请求麦克风权限…"));
      const acquired = await capture.start();
      if (run !== generation.current || session.current !== active) {
        void capture.release();
        return;
      }
      active.phase = 'recording';
      setPhase('recording');
      setStatus(acquired.usedFallback ? t("已回落到系统默认麦克风，正在聆听。") : t("正在聆听。"));
      active.timer = setTimeout(() => { void finish(active); }, active.limits.maxDurationSeconds * 1000);
    } catch (cause) {
      if (session.current !== active || run !== generation.current) {
        void capture.release();
        return;
      }
      session.current = undefined;
      void capture.release();
      const failure = cause instanceof VoiceCaptureError ? cause : normalizeCaptureFailure(cause);
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
      if (failure.kind === 'permission') {
        consentGranted.current = false;
        setConsent('denied');
        setError(t("麦克风权限被拒绝。请在系统/浏览器设置中允许麦克风后点击“重新授权”。"));
      } else if (failure.kind === 'unavailable') {
        setError(t("未找到可用的麦克风。请连接麦克风后重试。"));
      } else if (failure.kind === 'cancelled') {
        releaseSession('已取消语音输入。');
      } else {
        setError(failure.message);
      }
    }
  };

  const finish = async (active: ActiveSession): Promise<void> => {
    if (session.current !== active || active.phase !== 'recording') return;
    active.phase = 'transcribing';
    if (active.timer !== undefined) clearTimeout(active.timer);
    active.timer = undefined;
    setPhase('transcribing');
    setStatus(t("正在识别语音…"));
    let audio: ArrayBuffer;
    try {
      const recording = await active.capture.stop(active.limits.maxDurationSeconds);
      audio = recording.audio;
    } catch (cause) {
      void active.capture.release();
      if (session.current !== active || active.generation !== generation.current) return;
      session.current = undefined;
      const failure = cause instanceof VoiceCaptureError ? cause : normalizeCaptureFailure(cause);
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
      setError(failure.kind === 'empty' ? t("没有采集到音频，请重试。") : failure.message);
      return;
    }
    if (session.current !== active || active.generation !== generation.current) return;
    if (audio.byteLength > active.limits.maxAudioBytes) {
      session.current = undefined;
      setPhase('error');
      setStatus(t("尚未启用麦克风。"));
      setError(t(`录音文件过大（${audio.byteLength} 字节），请缩短录音后重试。`));
      return;
    }
    try {
      const result = await requestTranscription(apiBaseUrl, audio, senseVoiceLanguage(languageRef.current), active.abort.signal);
      if (session.current !== active || active.generation !== generation.current) return;
      session.current = undefined;
      const text = result.text.trim();
      if (!text) {
        setPartial('');
        setPhase('ready');
        setStatus(t("没有识别到语音。"));
        return;
      }
      transcript.current(text);
      setPartial('');
      setPhase('ready');
      setStatus(t("已填入转写结果。"));
    } catch (cause) {
      if (session.current !== active || active.generation !== generation.current) return;
      session.current = undefined;
      if (isAbortError(cause)) return;
      setPhase('error');
      setStatus(t("语音识别失败。"));
      setError(cause instanceof Error ? cause.message : t("语音识别失败。"));
    }
  };

  const requestConsent = async (): Promise<void> => {
    if (busy) return;
    setError('');
    if (provider === 'browser' || consentGranted.current) {
      if (provider === 'browser') setConsent('asked');
      else void beginCapture(false);
      return;
    }
    const run = ++generation.current;
    setPhase('requesting');
    setStatus(t("正在检查本地 SenseVoice 模型…"));
    if (!(await preflight(run))) return;
    if (run !== generation.current) return;
    setPhase('idle');
    setConsent('asked');
    setStatus(t("请确认麦克风使用后开始。"));
  };

  const acceptConsent = (): void => {
    consentGranted.current = true;
    setConsent('unknown');
    void beginCapture(true);
  };

  const declineConsent = (): void => {
    setConsent('unknown');
    setPhase('idle');
    setStatus(t("尚未启用麦克风。"));
  };

  const reauthorize = (): void => {
    consentGranted.current = false;
    setError('');
    setStatus(t("请确认麦克风使用后开始。"));
    if (provider === 'browser') setConsent('asked');
    else void requestConsent();
  };

  const cancel = (): void => releaseSession('已取消语音输入。');
  const confirmBrowserTranscript = (): void => {
    const text = browserFinalTranscript.current.trim();
    if (!text) return;
    browserFinalTranscript.current = '';
    setPartial('');
    transcript.current(text);
    setStatus(t("已填入浏览器识别结果。"));
  };
  const discardBrowserTranscript = (): void => {
    browserFinalTranscript.current = '';
    setPartial('');
    setStatus(t("已丢弃浏览器识别结果。"));
  };
  const stop = (): void => {
    const active = session.current;
    if (active && active.phase === 'recording') { void finish(active); return; }
    const activeRecognition = recognition.current;
    if (activeRecognition) {
      setPhase('transcribing');
      setStatus(t("正在结束浏览器识别…"));
      try { activeRecognition.stop(); } catch { /* recognition already ended */ }
      return;
    }
    cancel();
  };

  return <section className="grid gap-3 rounded-xl border border-line p-3" aria-label={t("语音输入")}>
    <div className="flex items-start justify-between gap-3">
      <div>
        <h3 className="m-0 text-[13px] font-semibold text-fg">{t(`语音输入`)}</h3>
        <p className="mb-0 mt-1 text-[11.5px] text-fg-3">{t(`开始前会先确认模型与麦克风权限；停止、取消或关闭都会释放麦克风。`)}</p>
      </div>
      {onClose && <button type="button" onClick={() => { releaseSession('已关闭语音输入。'); onClose(); }} aria-label={t("关闭语音输入")}
        className="rounded px-2 py-1 text-xs text-fg-3">{t("关闭")}</button>}
    </div>
    <label className="grid max-w-sm gap-1 text-[11.5px] text-fg-2">{t("识别提供方")}
      <select aria-label={t("识别提供方")} value={provider} disabled={busy}
        onChange={event => setProvider(event.target.value === 'browser' ? 'browser' : 'sensevoice-local')}
        className="h-8 rounded-lg bg-surface px-2 text-fg">
        <option value="sensevoice-local">{t(`本地 SenseVoice（Atlas）`)}</option>
        {browserSupported && <option value="browser">{t(`浏览器内置语音识别`)}</option>}
      </select>
    </label>
    <p role="status" aria-live="polite" className="m-0 text-[11.5px] text-fg-3">{status}</p>
    {consent === 'asked' && <div role="group" aria-label={t("麦克风使用确认")} className="grid gap-2 rounded-lg border border-warn bg-warn-soft p-3">
      <p className="m-0 text-[12px] text-fg">{provider === 'browser'
        ? t("浏览器内置识别会请求麦克风，识别由浏览器/系统服务提供，可能不同于本地 SenseVoice。只有点“同意并开始”后才会请求权限。")
        : t("本地 SenseVoice 会请求麦克风，录音只发送到本机 Atlas 后端进行识别，不会上传到第三方。只有点“同意并开始”后才会请求权限。")}</p>
      <div className="flex flex-wrap gap-2">
        <button type="button" onClick={acceptConsent}
          className="rounded-lg bg-brand px-3 py-1.5 text-[12px] font-medium text-on-primary hover:opacity-90">{t("同意并开始")}</button>
        <button type="button" onClick={declineConsent}
          className="rounded-lg border border-line px-3 py-1.5 text-[12px] text-fg hover:bg-hover">{t("暂不使用")}</button>
      </div>
    </div>}
    {consent === 'denied' && !busy && <button type="button" onClick={reauthorize}
      className="justify-self-start rounded-lg border border-line px-3 py-1.5 text-[12px] text-fg hover:bg-hover">{t("重新授权")}</button>}
    {partial && <p className="m-0 text-[12px] text-fg-2" aria-live="polite">{partial}</p>}
    {error && <p role="alert" className="m-0 text-[12px] text-danger">{error}</p>}
    {consent !== 'asked' && <div className="flex flex-wrap gap-2">
      {browserFinalTranscript.current && !busy && <>
        <button type="button" onClick={confirmBrowserTranscript}
          className="rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-on-primary">{t("确认并填入")}</button>
        <button type="button" onClick={discardBrowserTranscript}
          className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg hover:bg-hover">{t("丢弃转写")}</button>
      </>}
      {phase === 'recording' ? <button type="button" onClick={stop}
        className="inline-flex items-center gap-2 rounded-lg border border-line px-3 py-2 text-[12px] text-fg"><Square size={13} />{t("停止并识别")}</button>
        : busy ? <button type="button" onClick={cancel}
          className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg hover:bg-hover">{t("取消")}</button>
          : <button type="button" onClick={() => void requestConsent()}
            className="inline-flex items-center gap-2 rounded-lg bg-brand px-3 py-2 text-[12px] font-medium text-on-primary"><Mic size={14} />{t("开始聆听")}</button>}
      {phase === 'recording' && <button type="button" onClick={cancel}
        className="rounded-lg border border-line px-3 py-2 text-[12px] text-fg hover:bg-hover">{t("取消")}</button>}
    </div>}
    <p className="m-0 text-[10.5px] text-fg-3">{t(`上限约为 ${Math.round(limits.maxDurationSeconds)} 秒 / ${Math.round(limits.maxAudioBytes / (1024 * 1024))} MiB。`)}</p>
  </section>;
}
