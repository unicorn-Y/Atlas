import { useEffect, useRef, useState } from 'react';
import { Terminal } from '@xterm/xterm';
import { FitAddon } from '@xterm/addon-fit';
import '@xterm/xterm/css/xterm.css';
import { ChevronDown, ChevronUp, Eraser, MessageSquarePlus, RotateCcw, Search, X } from 'lucide-react';
import { backend } from '../../../store/useAtlasStore';
import { cn } from '../../../ui/cn';
import { stripAnsi } from './ansi';
import { findMatches } from './search';
import { TerminalPtyClient, TerminalPtyUnavailable } from './terminalClient';

type Status = 'connecting' | 'open' | 'closed';

const cssVar = (name: string) => {
  try { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); } catch { return ''; }
};

export interface PtyTerminalViewProps {
  cwd: string;
  active: boolean;
  /** A `!command` typed in the composer, run once the shell is ready. */
  command?: { id: string; text: string } | null;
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
export default function PtyTerminalView({ cwd, active, command, onSendToAtlas }: PtyTerminalViewProps) {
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
  const seenCommand = useRef('');
  const searchInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const term = new Terminal({
      fontFamily: '"Cascadia Mono", Consolas, "Microsoft YaHei Mono", monospace',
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
    termRef.current = term;
    let disposed = false;
    let polling = true;
    let offset = 0;
    mirrorRef.current = '';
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
      term.write(data);
      mirrorRef.current = (mirrorRef.current + stripAnsi(data)).slice(-200_000);
    };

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
          setNotice(`终端已退出（代码 ${payload.code ?? '?'}）`);
        } else if (payload.type === 'error') {
          setNotice(payload.error === 'pywinpty is not installed'
            ? '后端缺少 pywinpty，终端不可用。在 core 环境里安装 pywinpty 后重启 Atlas。'
            : payload.error ?? '终端出错了');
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
              if (!disposed) setNotice(error instanceof Error ? error.message : '写入终端失败');
            });
          },
          resize: (cols, rows) => { void client.resize(session.id, cols, rows).catch(() => undefined); },
          dispose: () => { void client.terminate(session.id).catch(() => undefined); },
        };
        void client.resize(session.id, term.cols, term.rows).catch(() => undefined);
        term.focus();
        const poll = async () => {
          let failures = 0;
          while (!disposed && polling) {
            try {
              const chunk = await client.output(session.id, offset, 250);
              if (disposed || !polling) break;
              failures = 0;
              if (chunk.reset) {
                term.write('\r\n\x1b[2m[Atlas] 断线期间的输出已滚出缓冲，从最早可恢复的位置继续。\x1b[0m\r\n');
              }
              offset = chunk.next;
              writeChunk(chunk.data);
              if (chunk.state !== 'running') {
                setStatus('closed');
                setNotice(`终端已退出（代码 ${chunk.exit_code ?? '?'}）`);
                break;
              }
            } catch (error) {
              if (disposed || !polling) break;
              failures += 1;
              if (failures <= 2) {
                // A transient poll failure is not a dead session: retry before
                // declaring the terminal closed (the server ring replays the gap).
                setNotice('连接暂时中断，正在重连…');
                await new Promise((resolve) => window.setTimeout(resolve, 400));
                continue;
              }
              setStatus('closed');
              setNotice(error instanceof Error ? `与终端后端断开：${error.message}` : '与终端后端断开');
              break;
            }
          }
        };
        void poll();
      } catch (error) {
        if (disposed) return;
        if (error instanceof TerminalPtyUnavailable) {
          connectLegacySocket();
          return;
        }
        setStatus('closed');
        setNotice(error instanceof Error ? error.message : '终端创建失败');
      }
    };

    void connectPtyHttp();

    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(safeFit);
    observer?.observe(host);
    safeFit();

    const terminateOnUnload = () => {
      polling = false;
      transportRef.current?.dispose();
    };
    window.addEventListener('beforeunload', terminateOnUnload);

    return () => {
      disposed = true;
      polling = false;
      window.removeEventListener('beforeunload', terminateOnUnload);
      observer?.disconnect();
      selected.dispose();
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
    if (!command || command.id === seenCommand.current || status !== 'open') return;
    seenCommand.current = command.id;
    transportRef.current?.send(`${command.text}\r`);
    termRef.current?.focus();
  }, [command, status]);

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
      <span className="min-w-0 flex-1 truncate" title={cwd}>{transportLabel || '正在连接'} · {cwd}</span>
      {selection.trim() && <button type="button" onClick={() => { onSendToAtlas(selection); termRef.current?.clearSelection(); }}
        className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 hover:bg-hover hover:text-fg"><MessageSquarePlus size={12} />发给 Atlas</button>}
      <button type="button" aria-label="搜索终端输出" title="搜索终端输出（Ctrl+F）" aria-pressed={searchOpen}
        onClick={() => setSearchOpen((value) => !value)} className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><Search size={13} /></button>
      <button type="button" aria-label="清屏" title="清屏" onClick={clear}
        className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><Eraser size={13} /></button>
      <button type="button" aria-label="重开终端" title="结束当前会话并重开" onClick={() => setGeneration((value) => value + 1)}
        className="grid size-6 place-items-center rounded-md hover:bg-hover hover:text-fg"><RotateCcw size={13} /></button>
    </div>
    {notice && <p role="status" className="m-0 rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-2">{notice}</p>}
    {searchOpen && <div className="flex items-center gap-1 rounded-lg bg-sunken px-2 py-1" data-terminal-search>
      <Search size={13} className="shrink-0 text-fg-3" />
      <input ref={searchInputRef} value={query} aria-label="搜索终端输出" placeholder="搜索终端输出"
        onChange={(event) => { setQuery(event.target.value); setMatchCursor(0); }}
        onKeyDown={(event) => {
          if (event.key === 'Enter') { event.preventDefault(); navigate(event.shiftKey ? -1 : 1); }
          if (event.key === 'Escape') { event.preventDefault(); setSearchOpen(false); termRef.current?.focus(); }
        }}
        className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none" />
      <span className="shrink-0 text-[11px] text-fg-3" data-match-count>{matches.length ? `${Math.min(matchCursor + 1, matches.length)}/${matches.length}` : query.trim() ? '无匹配' : ''}</span>
      <button type="button" aria-label="上一个匹配" title="上一个匹配" disabled={!matches.length} onClick={() => navigate(-1)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronUp size={12} /></button>
      <button type="button" aria-label="下一个匹配" title="下一个匹配" disabled={!matches.length} onClick={() => navigate(1)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ChevronDown size={12} /></button>
      <button type="button" aria-label="关闭搜索" onClick={() => setSearchOpen(false)}
        className="grid size-5 place-items-center rounded text-fg-3 hover:bg-hover hover:text-fg"><X size={12} /></button>
      {currentMatch && <span className="hidden max-w-[40%] truncate text-[11px] text-fg-3 lg:inline" title={currentMatch.text}>{currentMatch.text}</span>}
    </div>}
    <div ref={hostRef} className="min-h-[220px] flex-1 overflow-hidden rounded-xl bg-[#1c1c1e] p-2" aria-label="终端" data-terminal-host data-generation={generation} data-mirror-version={matchVersion} />
  </div>;
}