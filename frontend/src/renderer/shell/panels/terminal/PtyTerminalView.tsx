import { t } from '../../../services/i18n';
import { useEffect, useRef, useState } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import { ChevronDown, ChevronUp, Eraser, MessageSquarePlus, RotateCcw, Search, X } from 'lucide-react';
import { backend, useAtlasStore } from '../../../store/useAtlasStore';
import { cn } from '../../../ui/cn';
import { isSubmitEnter } from '../../../ui/inputModality';
import { stripAnsi } from './ansi';
import { findMatches } from './search';
import { TerminalPtyClient, TerminalPtyUnavailable } from './terminalClient';
import { registerGuidedTerminal } from './guidedTerminalDelivery';

const REVIVE_LINES = 200;
const REVIVE_THROTTLE_MS = 750;
const reconnectDelays = [250, 500, 1000, 2000, 3000] as const;
const reviveKey = (cwd: string) => `atlas.terminal.revive.${cwd}`;

function cellSgr(cell: {
  getWidth(): number;
  isBold(): number; isItalic(): number; isDim(): number; isUnderline(): number; isStrikethrough(): number;
  isFgRGB(): boolean; isFgPalette(): boolean; isBgRGB(): boolean; isBgPalette(): boolean;
  getFgColor(): number; getBgColor(): number;
}): string {
  const codes: number[] = [];
  if (cell.isBold()) codes.push(1);
  if (cell.isDim()) codes.push(2);
  if (cell.isItalic()) codes.push(3);
  if (cell.isUnderline()) codes.push(4);
  if (cell.isStrikethrough()) codes.push(9);
  const colorCodes = (color: number, foreground: boolean, rgb: boolean): number[] => {
    const base = foreground ? 38 : 48;
    if (rgb) return [base, 2, (color >> 16) & 255, (color >> 8) & 255, color & 255];
    if (color < 8) return [(foreground ? 30 : 40) + color];
    if (color < 16) return [(foreground ? 90 : 100) + color - 8];
    return [base, 5, color];
  };
  if (cell.isFgRGB() || cell.isFgPalette()) codes.push(...colorCodes(cell.getFgColor(), true, cell.isFgRGB()));
  if (cell.isBgRGB() || cell.isBgPalette()) codes.push(...colorCodes(cell.getBgColor(), false, cell.isBgRGB()));
  return codes.length ? `\x1b[0;${codes.join(';')}m` : '\x1b[0m';
}

export function serializeBufferLine(line: NonNullable<ReturnType<NonNullable<Terminal['buffer']['active']['getLine']>>>, cols: number): string {
  let lastColumn = -1;
  for (let column = 0; column < Math.min(cols, line.length); column += 1) {
    if (line.getCell(column)?.getChars()) lastColumn = column;
  }
  let output = '';
  let currentSgr = '';
  for (let column = 0; column <= lastColumn; column += 1) {
    const cell = line.getCell(column);
    if (!cell) continue;
    const sgr = cellSgr(cell);
    if (sgr !== currentSgr) { output += sgr; currentSgr = sgr; }
    if (cell.getWidth() !== 0) output += cell.getChars() || ' ';
  }
  if (currentSgr && currentSgr !== '\x1b[0m') output += '\x1b[0m';
  return output;
}

export function restoreSnapshot(snapshot: { lines?: unknown; wrapped?: unknown }): string {
  if (!Array.isArray(snapshot.lines)) return '';
  const lines = snapshot.lines.filter((line): line is string => typeof line === 'string').slice(-REVIVE_LINES).map(sanitizeReviveLine);
  const wrapped = Array.isArray(snapshot.wrapped) ? snapshot.wrapped.slice(-lines.length) : [];
  return lines.map((line, index) => `${index > 0 && wrapped[index] !== true ? '\r\n' : ''}${line}`).join('') + (lines.length ? '\r\n' : '');
}

function safeSgr(parameters: string): boolean {
  const codes = parameters ? parameters.split(';').map(Number) : [0];
  for (let index = 0; index < codes.length; index += 1) {
    const code = codes[index];
    if ([0, 1, 2, 3, 4, 9].includes(code) || (code >= 30 && code <= 37) || (code >= 40 && code <= 47)
      || (code >= 90 && code <= 97) || (code >= 100 && code <= 107)) continue;
    if (code !== 38 && code !== 48) return false;
    const mode = codes[index + 1];
    if (mode === 5 && Number.isInteger(codes[index + 2]) && codes[index + 2] >= 0 && codes[index + 2] <= 255) { index += 2; continue; }
    const rgb = codes.slice(index + 2, index + 5);
    if (mode === 2 && rgb.length === 3 && rgb.every((part) => Number.isInteger(part) && part >= 0 && part <= 255)) { index += 4; continue; }
    return false;
  }
  return true;
}

/** Accept cell SGR only; strip terminal control commands from persisted input. */
function sanitizeReviveLine(value: string): string {
  let output = '';
  for (let index = 0; index < value.length;) {
    const code = value.charCodeAt(index);
    if (code === 0x1b) {
      const sgr = /^\x1b\[([\d;]*)m/.exec(value.slice(index));
      if (sgr) {
        if (safeSgr(sgr[1])) output += sgr[0];
        index += sgr[0].length;
        continue;
      }
      if (value[index + 1] === '[') {
        index += 2;
        while (index < value.length && !(value.charCodeAt(index) >= 0x40 && value.charCodeAt(index) <= 0x7e)) index += 1;
        if (index < value.length) index += 1;
      } else if (value[index + 1] === ']') {
        index += 2;
        while (index < value.length && value.charCodeAt(index) !== 0x07 && !(value[index] === '\x1b' && value[index + 1] === '\\')) index += 1;
        if (value.charCodeAt(index) === 0x07) index += 1;
        else if (value[index] === '\x1b' && value[index + 1] === '\\') index += 2;
      } else index += Math.min(2, value.length - index);
      continue;
    }
    if (code < 0x20 || code === 0x7f) { index += 1; continue; }
    output += value[index];
    index += 1;
  }
  return output;
}

type Status = 'connecting' | 'open' | 'closed';

const cssVar = (name: string) => {
  try { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); } catch { return ''; }
};

export interface PtyTerminalViewProps {
  cwd: string;
  active: boolean;
  /** Stable workspace/tab identity used by guided command delivery. */
  deliveryKey: string;
  onSendToAtlas: (text: string) => void;
}

interface Transport {
  send: (data: string) => void;
  resize: (cols: number, rows: number) => void;
  dispose: () => void;
}

/**
 * One interactive shell.
 *
 * Prefers `/api/terminal-pty` (HTTP long-poll with a server-side reconnect
 * ring). A backend without that router gets the legacy `/ws/terminal` socket
 * instead, so the panel keeps working across the mount transition. xterm does
 * the escape-sequence rendering; the parallel plain-text mirror powers search.
 */
export default function PtyTerminalView({ cwd, active, deliveryKey, onSendToAtlas }: PtyTerminalViewProps) {
  const [generation, setGeneration] = useState(0);
  const [status, setStatus] = useState<Status>('connecting');
  const [notice, setNotice] = useState('');
  const [transportLabel, setTransportLabel] = useState('');
  const [selection, setSelection] = useState('');
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [matchCursor, setMatchCursor] = useState(0);
  const [matchVersion, setMatchVersion] = useState(0);

  const hostRef = useRef<HTMLDivElement>(null);
  const termRef = useRef<Terminal | null>(null);
  const fitRef = useRef<(() => void) | null>(null);
  const transportRef = useRef<Transport | null>(null);
  const mirrorRef = useRef('');
  const searchInputRef = useRef<HTMLInputElement>(null);
  const reconnectPollRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    let monoFont = '';
    try {
      monoFont = getComputedStyle(document.documentElement).getPropertyValue('--atlas-mono-font').trim();
      const appearance = JSON.parse(localStorage.getItem('atlas.preference.u4-appearance') ?? '{}') as { monoFont?: unknown };
      if (typeof appearance.monoFont === 'string' && appearance.monoFont.trim()) {
        monoFont = `${appearance.monoFont.trim()}, Consolas, monospace`;
      }
    } catch { /* system fallback below */ }
    const term = new Terminal({
      fontFamily: monoFont || 'ui-monospace, "Cascadia Mono", Consolas, "Microsoft YaHei Mono", monospace',
      fontSize: 12.5,
      cursorBlink: true,
      scrollback: 8000,
      // PowerShell colours assume a dark background; keep it stable across themes.
      theme: {
        background: '#1c1c1e', foreground: '#e4e4e7',
        cursor: cssVar('--brand') || '#c8a060', selectionBackground: '#ffffff33',
      },
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);
    const reviveStorageKey = reviveKey(cwd);
    let revivedText = '';
    try {
      const snapshot = JSON.parse(localStorage.getItem(reviveStorageKey) ?? 'null') as { lines?: unknown; wrapped?: unknown } | null;
      if (snapshot) { revivedText = restoreSnapshot(snapshot); if (revivedText) term.write(revivedText); }
    } catch { /* ignore unavailable or malformed local snapshots */ }
    termRef.current = term;
    let disposed = false;
    let polling = true;
    let offset = 0;
    let lastPersistAt = 0;
    let persistTimer = 0;
    mirrorRef.current = stripAnsi(revivedText).slice(-200_000);
    setStatus('connecting');
    setNotice('');
    setSelection('');
    setTransportLabel('');

    const safeFit = () => {
      if (disposed || !host.offsetWidth) return;
      try { fit.fit(); } catch { /* container not laid out yet */ }
    };
    fitRef.current = safeFit;

    const writeChunk = (data: string) => {
      if (!data) return;
      term.write(data, schedulePersist);
      mirrorRef.current = (mirrorRef.current + stripAnsi(data)).slice(-200_000);
    };

    const persistSnapshot = () => {
      persistTimer = 0;
      lastPersistAt = Date.now();
      try {
        const buffer = term.buffer.active;
        const total = buffer.length;
        const start = Math.max(0, total - REVIVE_LINES);
        const lines: string[] = [];
        const wrapped: boolean[] = [];
        for (let index = start; index < total; index += 1) {
          const line = buffer.getLine(index);
          lines.push(line ? serializeBufferLine(line, term.cols) : '');
          wrapped.push(line?.isWrapped ?? false);
        }
        localStorage.setItem(reviveStorageKey, JSON.stringify({ lines, wrapped }));
      } catch { /* storage can be disabled or full */ }
    };
    function schedulePersist() {
      if (persistTimer) return;
      const wait = Math.max(0, REVIVE_THROTTLE_MS - (Date.now() - lastPersistAt));
      if (wait === 0) persistSnapshot();
      else persistTimer = window.setTimeout(persistSnapshot, wait);
    }

    const linkProvider = typeof term.registerLinkProvider === 'function' ? term.registerLinkProvider({
      provideLinks: (lineNumber, callback) => {
        const line = term.buffer.active.getLine(lineNumber - 1)?.translateToString(true) ?? '';
        const links: Array<{ range: { start: { x: number; y: number }; end: { x: number; y: number } }; text: string; activate: () => void }> = [];
        const pattern = /(?:[A-Za-z]:[\\/]|\\\\[^\\s]+[\\/]|\/|\.\.?\/)[^\r\n<>|]*?\.[\w.-]+(?::\d+(?:-\d+(?:,\d+-\d+)*)?)?/g;
        for (const match of line.matchAll(pattern)) {
          const raw = match[0].trim().replace(/[),.;]+$/, '');
          const pathMatch = /^(.*?)(?::(\d+(?:-\d+(?:,\d+-\d+)*)?))?$/.exec(raw);
          if (!pathMatch?.[1]) continue;
          const path = pathMatch[1];
          const start = match.index ?? 0;
          const end = start + raw.length;
          links.push({
            range: { start: { x: start + 1, y: lineNumber }, end: { x: end, y: lineNumber } },
            text: raw,
            activate: () => useAtlasStore.getState().requestFileOpen(path, pathMatch[2] ? Number(pathMatch[2].split(/[-,]/)[0]) : undefined),
          });
        }
        callback(links);
      },
    }) : { dispose: () => undefined };
    const selected = term.onSelectionChange(() => setSelection(term.getSelection()));
    const input = term.onData((data) => transportRef.current?.send(data));
    const resize = term.onResize(({ cols, rows }) => transportRef.current?.resize(cols, rows));

    const client = new TerminalPtyClient(backend.apiBaseUrl);

    const connectLegacySocket = () => {
      if (disposed) return;
      setTransportLabel('WebSocket 兼容模式');
      const socket = new WebSocket(backend.terminalUrl(cwd));
      const transport: Transport = {
        send: (data) => {
          if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'input', data }));
        },
        resize: (cols, rows) => {
          if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'resize', cols, rows }));
        },
        dispose: () => socket.close(),
      };
      transportRef.current = transport;
      socket.onopen = () => {
        if (disposed) return;
        term.write('\r\n\x1b[2m────── ↓ 新会话 ──────\x1b[0m\r\n');
        setStatus('open');
        safeFit();
        transport.resize(term.cols, term.rows);
        term.focus();
      };
      socket.onmessage = (message) => {
        if (disposed) return;
        let payload: { type?: string; data?: string; code?: number; error?: string };
        try { payload = JSON.parse(String(message.data)); } catch { return; }
        if (payload.type === 'output' && payload.data) writeChunk(payload.data);
        else if (payload.type === 'exit') {
          setStatus('closed');
          setNotice(t(`终端已退出（代码 ${payload.code ?? '?'}）`));
        } else if (payload.type === 'error') {
          setNotice(payload.error === 'pywinpty is not installed'
            ? t("后端缺少 pywinpty，终端不可用。在 core 环境里安装 pywinpty 后重启 Atlas。")
            : payload.error ?? t("终端出错了"));
        }
      };
      socket.onclose = () => { if (!disposed) setStatus('closed'); };
    };

    const connectPtyHttp = async () => {
      try {
        const session = await client.createSession({ cwd, cols: term.cols || 80, rows: term.rows || 24 });
        if (disposed) {
          void client.terminate(session.id).catch(() => undefined);
          return;
        }
        setTransportLabel(session.is_pty ? `PTY · ${session.pty_backend}` : '管道模式（无 PTY）');
        setNotice(session.limitation ?? '');
        setStatus('open');
        transportRef.current = {
          send: (data) => {
            void client.input(session.id, data).catch((error: unknown) => {
              if (!disposed) setNotice(error instanceof Error ? error.message : t("写入终端失败"));
            });
          },
          resize: (cols, rows) => { void client.resize(session.id, cols, rows).catch(() => undefined); },
          dispose: () => { void client.terminate(session.id).catch(() => undefined); },
        };
        void client.resize(session.id, term.cols, term.rows).catch(() => undefined);
        term.focus();
        let pollRunning = false;
        let reconnecting = false;
        let terminalExited = false;
        const poll = async () => {
          if (pollRunning || terminalExited) return;
          pollRunning = true;
          let failures = 0;
          try {
            while (!disposed && polling) {
              try {
                const chunk = await client.output(session.id, offset, 250);
                if (disposed || !polling) break;
                failures = 0;
                if (reconnecting) { reconnecting = false; setStatus('open'); setNotice(''); }
                if (chunk.reset) {
                  term.write('\r\n\x1b[2m[Atlas] 断线期间的输出已滚出缓冲，从最早可恢复的位置继续。\x1b[0m\r\n');
                }
                offset = chunk.next;
                writeChunk(chunk.data);
                if (chunk.state !== 'running') {
                  terminalExited = true;
                  reconnectPollRef.current = null;
                  setStatus('closed');
                  setNotice(t(`终端已退出（代码 ${chunk.exit_code ?? '?'}）`));
                  break;
                }
              } catch (error) {
                if (disposed || !polling) break;
                failures += 1;
                reconnecting = true;
                if (failures <= reconnectDelays.length) {
                  // A transient poll failure is not a dead session: retry before
                  // declaring the terminal closed (the server ring replays the gap).
                  setNotice(t("连接暂时中断，正在重连…"));
                  await new Promise((resolve) => window.setTimeout(resolve, reconnectDelays[failures - 1]));
                  continue;
                }
                setStatus('closed');
                setNotice(error instanceof Error ? t(`与终端后端断开：${error.message}`) : t("与终端后端断开"));
                break;
              }
            }
          } finally { pollRunning = false; }
        };
        reconnectPollRef.current = () => {
          if (disposed || terminalExited || pollRunning || !reconnecting) return;
          polling = true;
          setStatus('connecting');
          setNotice(t("正在重新连接…"));
          void poll();
        };
        term.write('\r\n\x1b[2m────── ↓ 新会话 ──────\x1b[0m\r\n');
        void poll();
      } catch (error) {
        if (disposed) return;
        if (error instanceof TerminalPtyUnavailable) {
          connectLegacySocket();
          return;
        }
        setStatus('closed');
        setNotice(error instanceof Error ? error.message : t("终端创建失败"));
      }
    };

    void connectPtyHttp();

    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(safeFit);
    observer?.observe(host);
    safeFit();

    const terminateOnUnload = () => {
      polling = false;
      if (persistTimer) window.clearTimeout(persistTimer);
      persistSnapshot();
      transportRef.current?.dispose();
    };
    window.addEventListener('beforeunload', terminateOnUnload);

    return () => {
      disposed = true;
      polling = false;
      if (persistTimer) window.clearTimeout(persistTimer);
      persistSnapshot();
      reconnectPollRef.current = null;
      window.removeEventListener('beforeunload', terminateOnUnload);
      observer?.disconnect();
      selected.dispose();
      linkProvider.dispose();
      input.dispose();
      resize.dispose();
      transportRef.current?.dispose();
      transportRef.current = null;
      fitRef.current = null;
      termRef.current = null;
      term.dispose();
    };
  }, [cwd, generation]);

  useEffect(() => {
    if (status !== 'open' || !deliveryKey) return;
    const unregister = registerGuidedTerminal(deliveryKey, (text) => {
      transportRef.current?.send(text);
      termRef.current?.focus();
    });
    return unregister;
  }, [deliveryKey, status]);

  useEffect(() => {
    if (!active) return;
    fitRef.current?.();
    termRef.current?.focus();
  }, [active]);

  useEffect(() => {
    if (searchOpen) searchInputRef.current?.focus();
  }, [searchOpen]);

  // While the search panel is open, re-scan the mirror periodically so results
  // follow a still-running command without re-rendering on every output chunk.
  useEffect(() => {
    if (!searchOpen) return;
    const timer = window.setInterval(() => setMatchVersion((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [searchOpen]);

  const matches = searchOpen && query.trim()
    ? findMatches(mirrorRef.current, query)
    : [];
  const currentMatch = matches[Math.min(matchCursor, Math.max(0, matches.length - 1))];

  const navigate = (direction: 1 | -1) => {
    if (!matches.length) return;
    const next = (matchCursor + direction + matches.length) % matches.length;
    setMatchCursor(next);
    const line = matches[next].line;
    const term = termRef.current;
    if (term) {
      const visibleRows = Math.max(1, Math.floor(term.rows * 0.8));
      term.scrollToLine(Math.max(0, line - Math.floor(visibleRows / 2)));
    }
  };

  const clear = () => {
    const term = termRef.current;
    if (!term) return;
    term.clear();
    term.write('\x1b[2J\x1b[H');
    mirrorRef.current = '';
    setMatchVersion((value) => value + 1);
  };

  return <div className="flex h-full min-h-0 flex-col gap-2">
    <div className="flex min-h-8 items-center gap-2 text-[11.5px] text-fg-3">
      <span className={cn('size-1.5 shrink-0 rounded-full', status === 'open' ? 'bg-ok' : status === 'connecting' ? 'bg-brand' : 'bg-fg-3')} />
      <span className="min-w-0 flex-1 truncate" title={cwd}>{transportLabel || t("正在连接")} · {cwd}</span>
      {selection.trim() && <button type="button" onClick={() => { onSendToAtlas(selection); termRef.current?.clearSelection(); }}
        className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-hover hover:text-fg"><MessageSquarePlus size={12} />{t("发给 Atlas")}</button>}
      <button type="button" aria-label={t("搜索终端输出")} title={t("搜索终端输出（Ctrl+F）")} aria-pressed={searchOpen}
        onClick={() => setSearchOpen((value) => !value)} className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><Search size={13} /></button>
      <button type="button" aria-label={t("清屏")} title={t("清屏")} onClick={clear}
        className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><Eraser size={13} /></button>
      <button type="button" aria-label={t("重开终端")} title={t("结束当前会话并重开")} onClick={() => setGeneration((value) => value + 1)}
        className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><RotateCcw size={13} /></button>
      {status === 'closed' && reconnectPollRef.current && <button type="button" onClick={() => reconnectPollRef.current?.()}
        className="rounded-md border border-line px-2 py-1 text-[11px] hover:bg-hover">{t("重新连接")}</button>}
    </div>
    {notice && <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-2">{notice}</p>}
    {searchOpen && <div className="flex items-center gap-1 rounded-lg bg-sunken px-2 py-1" data-terminal-search>
      <Search size={13} className="shrink-0 text-fg-3" />
      <input ref={searchInputRef} value={query} aria-label={t("搜索终端输出")} placeholder={t("搜索终端输出")}
        onChange={(event) => { setQuery(event.target.value); setMatchCursor(0); }}
        onKeyDown={(event) => {
          if (isSubmitEnter(event)) { event.preventDefault(); navigate(event.shiftKey ? -1 : 1); }
          if (event.key === 'Escape') { event.preventDefault(); setSearchOpen(false); termRef.current?.focus(); }
        }}
        className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none" />
      <span className="shrink-0 text-[11px] text-fg-3" data-match-count>{matches.length ? `${Math.min(matchCursor + 1, matches.length)}/${matches.length}` : query.trim() ? t("无匹配") : ''}</span>
      <button type="button" aria-label={t("上一个匹配")} title={t("上一个匹配")} disabled={!matches.length} onClick={() => navigate(-1)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronUp size={12} /></button>
      <button type="button" aria-label={t("下一个匹配")} title={t("下一个匹配")} disabled={!matches.length} onClick={() => navigate(1)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronDown size={12} /></button>
      <button type="button" aria-label={t("关闭搜索")} onClick={() => setSearchOpen(false)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
      {currentMatch && <span className="hidden max-w-[40%] truncate text-[11px] text-fg-3 lg:inline" title={currentMatch.text}>{currentMatch.text}</span>}
    </div>}
    <div ref={hostRef} className="min-h-[220px] flex-1 overflow-hidden rounded-xl bg-[#1c1c1e] p-2" aria-label={t("终端")} data-terminal-host data-generation={generation} data-mirror-version={matchVersion} />
  </div>;
}
