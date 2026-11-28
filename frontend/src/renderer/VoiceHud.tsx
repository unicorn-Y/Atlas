import { localizeTable, t } from './services/i18n';
import { useCallback, useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Mic, Square, X } from 'lucide-react';
import { getSelectedInputStream } from './services/audioDevices';
import { initialHudState, reduceHudMessage, type HudMessage, type HudState } from './services/voiceHudProtocol';
import { Button } from './ui/Button';
import './desktop-surface';
import './voice-hud.css';

type VoiceSession = {
  socket: WebSocket;
  stopAudio: () => void;
  flushTimer?: number;
  discard?: boolean;
};

const titles = localizeTable({
  idle: '语音输入', connecting: '正在连接', preparing: '准备语音模型',
  listening: '正在聆听', finishing: '正在完成转写', review: '确认语音输入', error: '语音输入遇到问题',
});

function VoiceHud() {
  const [hud, setHud] = useState(initialHudState);
  const [level, setLevel] = useState(0);
  const stateRef = useRef(hud);
  const sessionRef = useRef<VoiceSession | null>(null);
  const startRequestRef = useRef<AbortController | null>(null);
  const restartRef = useRef(false);
  const startRef = useRef<() => void>(() => undefined);
  const desktop = window.atlasDesktop;

  const update = useCallback((next: HudState) => {
    stateRef.current = next;
    setHud(next);
  }, []);

  const reset = useCallback(() => {
    startRequestRef.current?.abort();
    startRequestRef.current = null;
    const session = sessionRef.current;
    sessionRef.current = null;
    if (session) {
      clearTimeout(session.flushTimer);
      session.stopAudio();
      session.socket.close();
    }
    setLevel(0);
  }, []);

  const fail = useCallback((detail: string) => {
    restartRef.current = false;
    reset();
    update({ ...initialHudState(), status: 'error', detail });
  }, [reset, update]);

  const finish = useCallback((timedOut = false) => {
    const discard = sessionRef.current?.discard;
    const transcript = discard ? '' : stateRef.current.committedTranscript.trim();
    reset();
    if (discard) {
      update({ ...initialHudState(), detail: t("已丢弃这次语音输入") });
    } else if (transcript) {
      update({ ...stateRef.current, status: 'review', detail: timedOut ? t("连接中断。请确认是否追加已识别内容。") : t("确认后追加到当前输入框，或丢弃这次识别。") });
    } else {
      update({ ...initialHudState(), status: timedOut ? 'error' : 'idle', detail: timedOut ? t("连接中断，请重新录音") : t("这次没有识别到语音") });
    }
    if (restartRef.current && transcript) {
      // Keep the completed utterance available for review before opening a new
      // recording; starting immediately would clear the pending transcript.
      restartRef.current = false;
    } else if (restartRef.current) {
      restartRef.current = false;
      startRef.current();
    }
  }, [desktop, reset, update]);

  const stop = useCallback((deliver = true) => {
    const session = sessionRef.current;
    if (stateRef.current.status === 'finishing') {
      if (!deliver && session) session.discard = true;
      restartRef.current = false;
      return;
    }
    if (!session || session.socket.readyState !== WebSocket.OPEN || stateRef.current.status !== 'listening') {
      if (stateRef.current.status === 'connecting' || stateRef.current.status === 'preparing') {
        reset();
        update(initialHudState());
      }
      return;
    }
    session.discard = !deliver;
    session.stopAudio();
    setLevel(0);
    update({ ...stateRef.current, status: 'finishing', detail: t("正在识别最后一段语音…") });
    session.socket.send(JSON.stringify({ type: 'end' }));
    session.flushTimer = window.setTimeout(() => finish(true), 4000);
  }, [finish, reset, update]);

  const start = useCallback(async () => {
    if (stateRef.current.status === 'finishing') { restartRef.current = true; return; }
    if (sessionRef.current || startRequestRef.current) return;
    const request = new AbortController();
    startRequestRef.current = request;
    update({ ...initialHudState(), status: 'connecting', detail: t("正在连接本地语音识别…") });
    let stream: MediaStream | null = null;
    let audio: AudioContext | null = null;
    try {
      const input = await getSelectedInputStream({ channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true });
      stream = input.stream;
      if (request.signal.aborted) { stream.getTracks().forEach((track) => track.stop()); return; }
      if (input.usedFallback) update({ ...stateRef.current, detail: t("正在使用系统默认麦克风连接…") });
      audio = new AudioContext();
      const source = audio.createMediaStreamSource(stream);
      const processor = audio.createScriptProcessor(4096, 1, 1);
      const silent = audio.createGain();
      silent.gain.value = 0;
      const url = new URL('/ws/asr', desktop?.apiBaseUrl ?? 'http://127.0.0.1:8765');
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
      const socket = new WebSocket(url);
      const sampleRate = audio.sampleRate;
      let recording = true;
      const stopAudio = () => {
        if (!recording) return;
        recording = false;
        processor.onaudioprocess = null;
        source.disconnect();
        processor.disconnect();
        silent.disconnect();
        stream?.getTracks().forEach((track) => track.stop());
        void audio?.close();
      };
      const session: VoiceSession = { socket, stopAudio };
      sessionRef.current = session;
      socket.onmessage = (event) => {
        if (sessionRef.current !== session) return;
        let message: HudMessage;
        try { message = JSON.parse(String(event.data)) as HudMessage; } catch { return; }
        if (!message || typeof message !== 'object') return;
        if (message.type === 'ended') { finish(); return; }
        if (message.type === 'error') {
          if (stateRef.current.status === 'finishing') finish(true);
          else fail(message.detail || t("语音识别失败，请重试。"));
          return;
        }
        const next = reduceHudMessage(stateRef.current, message);
        if (message.type === 'ready') next.detail = input.usedFallback ? '使用系统默认麦克风' : '结束后将转写送到 Atlas';
        update(next);
      };
      socket.onerror = socket.onclose = () => {
        if (sessionRef.current !== session) return;
        if (stateRef.current.status === 'finishing') finish(true);
        else fail(t("本地语音识别连接已断开，请重试。"));
      };
      stream.getAudioTracks()[0]?.addEventListener('ended', () => {
        if (sessionRef.current === session && recording) fail(t("麦克风已断开，请连接设备后重试。"));
      }, { once: true });
      processor.onaudioprocess = (event) => {
        if (stateRef.current.status !== 'listening' || socket.readyState !== WebSocket.OPEN) return;
        const inputData = event.inputBuffer.getChannelData(0);
        let energy = 0;
        for (const value of inputData) energy += value * value;
        setLevel(Math.min(1, Math.sqrt(energy / inputData.length) * 7));
        const ratio = sampleRate / 16000;
        const samples = ratio <= 1 ? inputData : Float32Array.from({ length: Math.floor(inputData.length / ratio) }, (_, index) => inputData[Math.floor(index * ratio)]);
        const pcm = new Int16Array(samples.length);
        for (let index = 0; index < samples.length; index++) pcm[index] = Math.max(-1, Math.min(1, samples[index])) * 0x7fff;
        socket.send(pcm.buffer);
      };
      source.connect(processor);
      processor.connect(silent);
      silent.connect(audio.destination);
    } catch (cause) {
      if (request.signal.aborted) return;
      if (!sessionRef.current) {
        stream?.getTracks().forEach((track) => track.stop());
        void audio?.close();
      }
      if (cause instanceof DOMException && cause.name === 'NotAllowedError') fail(t("请在系统设置中允许 Atlas 使用麦克风。"));
      else if (cause instanceof DOMException && cause.name === 'NotFoundError') fail(t("找不到麦克风，请连接设备后重试。"));
      else fail(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (startRequestRef.current === request) startRequestRef.current = null;
    }
  }, [desktop, fail, finish, update]);

  startRef.current = () => { void start(); };
  useEffect(() => {
    const offStart = desktop?.onVoiceHudStart?.(() => startRef.current());
    const offStop = desktop?.onVoiceHudStop?.(() => stop());
    desktop?.readyVoiceHud?.();
    return () => { offStart?.(); offStop?.(); reset(); };
  }, [desktop, reset, stop]);

  const hide = () => {
    if (stateRef.current.status === 'review') discardTranscript();
    stop(false);
    desktop?.hideVoiceHud?.();
  };

  const confirmTranscript = () => {
    const transcript = stateRef.current.committedTranscript.trim();
    if (!transcript) { update(initialHudState()); return; }
    desktop?.submitVoiceHudResult?.(transcript);
    update({ ...initialHudState(), detail: t("语音转写已追加到草稿"), transcript });
  };

  const discardTranscript = () => update({ ...initialHudState(), detail: t("已丢弃这次语音输入") });

  const active = hud.status === 'connecting' || hud.status === 'preparing' || hud.status === 'listening';
  return <main className="desktop-hud voice-hud" aria-label={t("Atlas 语音输入")} data-status={hud.status} onKeyDown={(event) => { if (event.key === 'Escape') hide(); }}>
    <div className="desktop-float voice-hud-panel">
      <div className="voice-hud-meter" aria-hidden="true">
        {hud.status === 'listening' ? [12, 21, 17, 22, 12].map((height, index) => <i key={index} style={{ scale: '1 ' + (.23 + level * height / 28) }} />) : <Mic size={17} />}
      </div>
      <div className="desktop-hud-detail">
        <div role="status" className="voice-hud-status">
          <p className="desktop-hud-title">{titles[hud.status]}</p>
          <p className="desktop-hud-caption" title={hud.detail}>{hud.detail}</p>
        </div>
        {hud.transcript && <p className="voice-hud-transcript" aria-live="polite" title={hud.transcript}>{hud.transcript}</p>}
      </div>
      <div className="desktop-hud-actions">
        {active ? <Button variant="danger" size="icon" title={hud.status === 'listening' ? '结束并查看转写' : '停止连接'} aria-label={hud.status === 'listening' ? '结束并查看转写' : '停止连接'} onClick={() => stop()}><Square fill="currentColor" aria-hidden="true" /></Button> :
          <Button variant="secondary" size="icon" aria-label={hud.status === 'error' ? '重试语音输入' : '开始语音输入'} title={hud.status === 'error' ? '重试语音输入' : '开始语音输入'} disabled={hud.status === 'finishing'} onClick={() => void start()}><Mic aria-hidden="true" /></Button>}
        <Button size="icon" variant="ghost" title={t("隐藏语音浮窗（Esc）")} aria-label={t("隐藏语音浮窗")} onClick={hide}><X aria-hidden="true" /></Button>
      </div>
    </div>
    {hud.status === 'review' && <div className="desktop-hud-actions" role="group" aria-label={t("确认语音转写")}>
      <Button variant="primary" onClick={confirmTranscript}>{t(`追加到输入框`)}</Button>
      <Button variant="secondary" onClick={discardTranscript}>{t(`丢弃`)}</Button>
    </div>}
  </main>;
}

createRoot(document.getElementById('root')!).render(<VoiceHud />);
