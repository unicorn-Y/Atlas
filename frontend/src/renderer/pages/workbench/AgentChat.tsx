import { localizeTable, t } from '../../services/i18n';
import { isSubmitEnter } from '../../ui/inputModality';
import { useEffect, useMemo, useRef, useState } from 'react';
import { ArrowUp, Brain, Check, ChevronRight, CircleStop, KeyRound, LoaderCircle, ShieldQuestion, Wrench, X } from 'lucide-react';
import MarkdownContent from '../../components/MarkdownContent';
import { Button } from '../../ui/Button';
import { cn } from '../../ui/cn';
import type { SessionInfo, SessionSnapshot, WorkbenchAgent, WorkbenchApi, WorkbenchEvent } from '../../services/workbenchApi';

type Json = Record<string, any>;
type Item =
  | { type: 'user'; text: string }
  | { type: 'agent'; text: string }
  | { type: 'thought'; text: string }
  | { type: 'tool'; id: string; call: Json }
  | { type: 'plan'; entries: Array<{ content: string; status: string }> }
  | { type: 'permission'; requestId: string; toolCall: Json; options: Array<{ optionId: string; name: string; kind: string }>; answer?: string | null }
  | { type: 'error'; text: string; auth?: SessionInfo['auth_methods'] }
  | { type: 'done'; reason: string };

/** 把挂件的事件流（ACP session/update 等）折叠成对话条目。 */
function fold(events: WorkbenchEvent[]): { items: Item[]; mode?: string; commands: Array<{ name: string; description?: string }> } {
  const items: Item[] = [];
  const tools = new Map<string, number>();
  let mode: string | undefined;
  let commands: Array<{ name: string; description?: string }> = [];
  const appendText = (type: 'agent' | 'thought' | 'user', text: string) => {
    const last = items[items.length - 1];
    if (last && last.type === type) last.text += text; else items.push({ type, text });
  };
  for (const event of events) {
    if (event.kind === 'user') items.push({ type: 'user', text: String(event.text ?? '') });
    else if (event.kind === 'error') items.push({ type: 'error', text: String(event.detail ?? t("出错了")), auth: event.auth_methods as SessionInfo['auth_methods'] });
    else if (event.kind === 'done') { const reason = String(event.stop_reason ?? ''); if (reason && reason !== 'end_turn') items.push({ type: 'done', reason }); }
    else if (event.kind === 'permission') items.push({ type: 'permission', requestId: String(event.request_id), toolCall: (event.tool_call ?? {}) as Json, options: (event.options ?? []) as any });
    else if (event.kind === 'permission_result') {
      const target = items.find((item) => item.type === 'permission' && item.requestId === event.request_id) as Extract<Item, { type: 'permission' }> | undefined;
      if (target) target.answer = (event.option_id as string | null) ?? null;
    } else if (event.kind === 'update') {
      const update = (event.update ?? {}) as Json;
      const kind = update.sessionUpdate as string;
      const text = update.content?.type === 'text' ? String(update.content.text ?? '') : '';
      if (kind === 'agent_message_chunk') appendText('agent', text);
      else if (kind === 'agent_thought_chunk') appendText('thought', text);
      else if (kind === 'user_message_chunk') appendText('user', text);
      else if (kind === 'tool_call') { tools.set(update.toolCallId, items.length); items.push({ type: 'tool', id: update.toolCallId, call: update }); }
      else if (kind === 'tool_call_update') {
        const index = tools.get(update.toolCallId);
        if (index === undefined) { tools.set(update.toolCallId, items.length); items.push({ type: 'tool', id: update.toolCallId, call: update }); }
        else { const item = items[index] as Extract<Item, { type: 'tool' }>; item.call = Object.assign({}, item.call, Object.fromEntries(Object.entries(update).filter(([, v]) => v !== undefined && v !== null))); }
      } else if (kind === 'plan') {
        const existing = items.findIndex((item) => item.type === 'plan');
        const plan: Item = { type: 'plan', entries: (update.entries ?? []) as any };
        if (existing >= 0) items.splice(existing, 1);
        items.push(plan);
      } else if (kind === 'current_mode_update') mode = update.currentModeId;
      else if (kind === 'available_commands_update') commands = update.availableCommands ?? [];
    }
  }
  return { items, mode, commands };
}

const TOOL_KIND: Record<string, string> = localizeTable({ read: '读取', edit: '修改', delete: '删除', move: '移动', search: '搜索', execute: '执行', think: '思考', fetch: '联网', switch_mode: '切换模式', other: '工具' });
const STATUS: Record<string, string> = localizeTable({ pending: '等待', in_progress: '进行中', completed: '完成', failed: '失败' });
const insetPanel = 'rounded-xl bg-sunken shadow-[inset_0_0_0_1px_var(--line)]';

function ToolCard({ call }: { call: Json }) {
  const [open, setOpen] = useState(false);
  const status = String(call.status ?? 'pending');
  const content: Json[] = Array.isArray(call.content) ? call.content : [];
  const paths: string[] = Array.isArray(call.locations) ? call.locations.map((loc: Json) => loc.path).filter(Boolean) : [];
  return <div className={cn(insetPanel, 'overflow-hidden text-[12.5px]')}>
    <button type="button" onClick={() => setOpen(!open)} className="flex w-full min-w-0 items-center gap-2 px-3 py-2 text-left">
      <ChevronRight size={12} className={cn('shrink-0 text-fg-3 transition-transform duration-150 ease-[var(--ease-out)]', open && 'rotate-90')} />
      <Wrench size={13} className="shrink-0 text-fg-3" />
      <span className="shrink-0 text-fg-3">{TOOL_KIND[call.kind] ?? t("工具")}</span>
      <span className="min-w-0 flex-1 truncate text-fg" title={call.title || paths[0] || call.toolCallId}>{call.title || paths[0] || call.toolCallId}</span>
      <span className={cn('shrink-0', status === 'failed' ? 'text-danger' : status === 'completed' ? 'text-ok' : 'text-brand')}>{STATUS[status] ?? status}</span>
    </button>
    {open && <div className="grid gap-2 px-3 pb-3">
      {paths.length > 0 && <p className="m-0 [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{paths.join('  ')}</p>}
      {call.rawInput && <pre className="m-0 max-h-48 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-code p-2 font-mono text-[11.5px] text-fg-2">{JSON.stringify(call.rawInput, null, 2)}</pre>}
      {content.map((block, index) => block.type === 'diff'
        ? <div key={index} className="overflow-hidden rounded-lg bg-code ring-1 ring-line">
            <p className="m-0 [overflow-wrap:anywhere] px-2 py-1 font-mono text-[11.5px] text-fg-2 shadow-[inset_0_-1px_0_var(--line)]">{block.path}</p>
            {block.oldText && <pre className="m-0 max-h-40 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] bg-danger-soft p-2 font-mono text-[11.5px] text-fg">{block.oldText}</pre>}
            <pre className="m-0 max-h-60 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] bg-ok-soft p-2 font-mono text-[11.5px] text-fg">{block.newText}</pre>
          </div>
        : block.type === 'content' && block.content?.type === 'text'
          ? <pre key={index} className="m-0 max-h-60 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-code p-2 font-mono text-[11.5px] text-fg-2">{block.content.text}</pre>
          : block.type === 'terminal' ? <p key={index} className="m-0 text-fg-3">{t(`终端输出（${block.terminalId}）`)}</p> : null)}
      {call.rawOutput && <pre className="m-0 max-h-60 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-code p-2 font-mono text-[11.5px] text-fg-2">{typeof call.rawOutput === 'string' ? call.rawOutput : JSON.stringify(call.rawOutput, null, 2)}</pre>}
    </div>}
  </div>;
}

function Thought({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  return <div className="text-[12.5px] text-fg-3">
    <button type="button" onClick={() => setOpen(!open)} className="inline-flex items-center gap-1 rounded-lg px-1 py-0.5 pressable hover:bg-hover hover:text-fg-2"><Brain size={13} />{t("思考过程")}<ChevronRight size={12} className={cn('transition-transform duration-150 ease-[var(--ease-out)]', open && 'rotate-90')} /></button>
    {open && <p className="m-0 mt-1 whitespace-pre-wrap rounded-lg bg-sunken px-3 py-2 leading-[1.6] text-fg-2 ring-1 ring-line [overflow-wrap:anywhere]">{text}</p>}
  </div>;
}

/** 一个挂件会话：实时事件走 WebSocket，历史从 jsonl 读。 */
export default function AgentChat({ api, agent, sessionId, onToast, onSessionsChanged }: {
  api: WorkbenchApi; agent: WorkbenchAgent; sessionId: string;
  onToast: (text: string) => void; onSessionsChanged: () => void;
}) {
  const [events, setEvents] = useState<WorkbenchEvent[]>([]);
  const [snapshot, setSnapshot] = useState<SessionSnapshot | null>(null);
  const [live, setLive] = useState(false);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [connectKey, setConnectKey] = useState(0);
  const scrollRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let disposed = false;
    let socket: WebSocket | null = null;
    setEvents([]); setSnapshot(null); setLive(false);
    void api.events(agent.id, sessionId).then(({ events: past }) => {
      if (disposed) return;
      setEvents(past);
      socket = new WebSocket(api.streamUrl(sessionId));
      socket.onmessage = (message) => {
        if (disposed) return;
        let event: WorkbenchEvent;
        try { event = JSON.parse(String(message.data)); } catch { return; }
        if (event.kind === 'snapshot') { setSnapshot(event as unknown as SessionSnapshot); setLive(true); return; }
        if (event.kind === 'status' && event.status === 'closed') { setLive(false); return; }
        if (event.kind === 'session') setSnapshot((current) => current ? Object.assign({}, current, { status: 'ready', info: event.info as SessionInfo }) : current);
        if (event.kind === 'done' || event.kind === 'error') { setSnapshot((current) => current ? Object.assign({}, current, { busy: false }) : current); onSessionsChanged(); }
        setEvents((current) => current.concat([event]));
      };
      socket.onclose = () => { if (!disposed) setLive(false); };
    }).catch((cause: Error) => onToast(cause.message));
    return () => { disposed = true; socket?.close(); };
  }, [api, agent.id, sessionId, connectKey]);

  const { items, mode, commands } = useMemo(() => fold(events), [events]);
  useEffect(() => { scrollRef.current?.scrollTo({ top: scrollRef.current.scrollHeight }); }, [items.length, events.length]);

  const busy = Boolean(snapshot?.busy) || sending;
  const info = snapshot?.info;
  const currentMode = mode ?? info?.modes?.currentModeId;

  const resume = async () => {
    try { await api.start(agent.id, sessionId); onSessionsChanged(); setConnectKey((key) => key + 1); }
    catch (cause) { onToast((cause as Error).message); }
  };

  const send = async () => {
    const text = input.trim();
    if (!text || busy) return;
    setSending(true);
    try { const snap = await api.prompt(sessionId, text); setSnapshot(snap); setInput(''); }
    catch (cause) { onToast((cause as Error).message); }
    finally { setSending(false); }
  };

  return <div className="flex h-full min-h-0 flex-col">
    <div className="flex flex-wrap items-center gap-2 px-1 pb-2 text-[12px] text-fg-3">
      <span className={cn('size-1.5 shrink-0 rounded-full', live ? (busy ? 'bg-brand' : 'bg-ok') : 'bg-fg-3')} />
      <span className="shrink-0">{live ? (busy ? t("正在干活") : t("就绪")) : t("未连接（只读历史）")}</span>
      {info?.modes && live && <select value={currentMode} onChange={(event) => void api.setMode(sessionId, event.target.value).then(setSnapshot).catch((cause: Error) => onToast(cause.message))}
        className="rounded-lg bg-sunken px-1.5 py-0.5 text-[12px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]" title={t("模式")}>
        {info.modes.availableModes.map((item) => <option key={item.id} value={item.id} title={item.description}>{item.name}</option>)}
      </select>}
      {live && info?.config_options?.filter((option) => option.options?.length).map((option) =>
        <select key={option.id} value={String(option.currentValue ?? '')} title={option.name}
          onChange={(event) => void api.setOption(sessionId, option.id, event.target.value).then(setSnapshot).catch((cause: Error) => onToast(cause.message))}
          className="rounded-lg bg-sunken px-1.5 py-0.5 text-[12px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)]">
          {option.options!.map((item) => <option key={item.value} value={item.value}>{item.name}</option>)}
        </select>)}
      {!live && <Button size="sm" variant="secondary" onClick={() => void resume()}>{info?.load_session === false ? t("用新进程继续") : t("重新连上")}</Button>}
    </div>
    <div ref={scrollRef} className="min-h-0 flex-1 overflow-auto scroll-contain rounded-xl bg-sunken p-3 shadow-[inset_0_0_0_1px_var(--line)]">
      {!items.length && <p className="m-0 p-6 text-center text-[13px] leading-[1.6] text-fg-3 [overflow-wrap:anywhere]">{t(`给「${agent.name}」派个活。它只在自己的工作目录里干，看不到 Atlas 的记忆和配置。`)}</p>}
      <div className="grid gap-3">{items.map((item, index) => {
        if (item.type === 'user') return <div key={index} className="ml-auto max-w-[85%] whitespace-pre-wrap rounded-2xl bg-selected px-3.5 py-2 text-[13.5px] leading-[1.6] text-fg [overflow-wrap:anywhere]">{item.text}</div>;
        if (item.type === 'agent') return <div key={index} className="max-w-full text-[13.5px] text-fg [overflow-wrap:anywhere]"><MarkdownContent content={item.text} /></div>;
        if (item.type === 'thought') return <Thought key={index} text={item.text} />;
        if (item.type === 'tool') return <ToolCard key={index} call={item.call} />;
        if (item.type === 'plan') return <div key={index} className={cn(insetPanel, 'px-3 py-2 text-[12.5px]')}>
          <p className="m-0 mb-1 font-semibold text-fg-2">{t(`计划`)}</p>
          {item.entries.map((entry, i) => <p key={i} className={cn('m-0 flex items-center gap-1.5 [overflow-wrap:anywhere]', entry.status === 'completed' ? 'text-fg-3 line-through' : 'text-fg')}>
            {entry.status === 'completed' ? <Check size={12} className="shrink-0 text-ok" /> : entry.status === 'in_progress' ? <LoaderCircle size={12} className="shrink-0 animate-spin text-brand" /> : <span className="size-3 shrink-0" />}{entry.content}</p>)}
        </div>;
        if (item.type === 'permission') return <div key={index} className="rounded-xl bg-brand-soft px-3 py-2.5 text-[13px] ring-1 ring-line">
          <p className="m-0 flex items-center gap-1.5 font-semibold text-fg"><ShieldQuestion size={14} className="shrink-0" />{t("它想：")}{item.toolCall.title ?? t("执行一个操作")}</p>
          {item.toolCall.rawInput && <pre className="m-0 mt-1.5 max-h-32 overflow-auto scroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] rounded-lg bg-code p-2 font-mono text-[11.5px] text-fg-2">{JSON.stringify(item.toolCall.rawInput, null, 2)}</pre>}
          {item.answer === undefined && live
            ? <div className="mt-2 flex flex-wrap gap-1.5">
                {item.options.map((option) => <Button key={option.optionId} size="sm" variant="secondary" className={option.kind.startsWith('allow') ? 'text-brand' : undefined}
                  onClick={() => void api.permission(sessionId, item.requestId, option.optionId).catch((cause: Error) => onToast(cause.message))}>{option.name}</Button>)}
                <Button size="sm" variant="ghost" onClick={() => void api.permission(sessionId, item.requestId, null).catch((cause: Error) => onToast(cause.message))}><X size={13} />{t("拒绝")}</Button>
              </div>
            : <p className="m-0 mt-1 text-[12px] text-fg-3">{item.answer ? t(`已选：${item.options.find((o) => o.optionId === item.answer)?.name ?? item.answer}`) : item.answer === null ? t("已拒绝") : t("已过期")}</p>}
        </div>;
        if (item.type === 'error') return <div key={index} className="rounded-xl bg-danger-soft px-3 py-2 text-[12.5px] text-danger ring-1 ring-line">
          <p className="m-0 whitespace-pre-wrap [overflow-wrap:anywhere]">{item.text}</p>
          {!!item.auth?.length && <div className="mt-2 flex flex-wrap gap-1.5">{item.auth.map((method) =>
            <Button key={method.id} size="sm" variant="secondary" title={method.description}
              onClick={() => void api.authenticate(sessionId, method.id).then((snap) => { setSnapshot(snap); onToast(t("已登录")); }).catch((cause: Error) => onToast(cause.message))}><KeyRound size={13} />{method.name}</Button>)}
            <span className="self-center text-fg-3">{t(`也可以点上面的「隔离终端」在里面手动登录`)}</span></div>}
        </div>;
        return <p key={index} className="m-0 text-center text-[12px] text-fg-3">— {item.reason === 'cancelled' ? t("已停止") : item.reason} —</p>;
      })}</div>
    </div>
    {commands.length > 0 && input.startsWith('/') && <div className="mt-1.5 flex flex-wrap gap-1">{commands.filter((c) => `/${c.name}`.startsWith(input.split(' ')[0])).slice(0, 12).map((command) =>
      <button key={command.name} type="button" title={command.description} onClick={() => setInput(`/${command.name} `)} className="pressable rounded-lg bg-sunken px-1.5 py-0.5 text-[12px] text-fg-2 shadow-[inset_0_0_0_1px_var(--line)] hover:bg-hover hover:text-fg">/{command.name}</button>)}</div>}
    <div className="mt-2 flex items-end gap-2 rounded-xl bg-raised p-2 shadow-[inset_0_1px_0_var(--surface-edge)] ring-1 ring-line">
      <textarea value={input} onChange={(event) => setInput(event.target.value)} rows={2} disabled={!live}
        onKeyDown={(event) => { if (isSubmitEnter(event) && !event.shiftKey) { event.preventDefault(); void send(); } }}
        placeholder={live ? `让 ${agent.name} 做点什么…（Enter 发送，Shift+Enter 换行）` : '会话没在运行，先点上面的「重新连上」'}
        className="min-h-[44px] flex-1 resize-none bg-transparent px-1.5 py-1 text-[13.5px] leading-[1.6] text-fg outline-none placeholder:text-fg-2" />
      {busy
        ? <Button size="icon" variant="secondary" aria-label={t("停止")} onClick={() => void api.cancel(sessionId).catch((cause: Error) => onToast(cause.message))}><CircleStop /></Button>
        : <Button size="icon" variant="primary" aria-label={t("发送")} disabled={!input.trim() || !live} onClick={() => void send()}><ArrowUp /></Button>}
    </div>
  </div>;
}