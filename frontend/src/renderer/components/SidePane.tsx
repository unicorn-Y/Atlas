import { t } from '../services/i18n';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { ArrowLeftRight, X, MessageSquareQuote, Plus } from 'lucide-react';
import type { ConversationMessage as Message, ConversationSummary } from '@atlas/backend-adapter';
import { backend, useAtlasStore } from '../store/useAtlasStore';
import ConversationActivity from './ConversationActivity';
import ConversationMessage from './ConversationMessage';

const TERMINAL = ['completed', 'failed', 'cancelled'];

/**
 * A second conversation beside the current one, for reference or to keep an eye on a running
 * task. Read-only, except that its approvals and questions can be answered here.
 */
export default function SidePane({ conversation, username, onClose, onSwitch }: {
  conversation: ConversationSummary; username: string; onClose: () => void; onSwitch: () => void;
}) {
  // 窄订阅：只关心旁栏要读的字段；运行本身单独订阅，只有该会话的事件流会推它。
  const storeData = useAtlasStore(useShallow((state) => ({
    apiBaseUrl: state.apiBaseUrl, answers: state.answers, profiles: state.profiles,
    activeConversationId: state.activeConversationId, conversations: state.conversations,
    runPrompts: state.runPrompts, busy: state.busy, paused: state.paused,
  })));
  const store = useMemo(() => ({ ...useAtlasStore.getState(), ...storeData }), [storeData]);
  const [messages, setMessages] = useState<Message[] | null>(null);
  const [annotations, setAnnotations] = useState<Array<{ id: string; messageId: string; text: string; comment: string; start: number; end: number }>>([]);
  const [annotationComment, setAnnotationComment] = useState('');
  const [minimized, setMinimized] = useState(() => {
    try { return localStorage.getItem(`atlas.sidepane.minimized.${conversation.id}`) === 'true'; } catch { return false; }
  });
  const scrollRef = useRef<HTMLDivElement>(null);
  /** 跟随滚动的开关：换会话重置为跟随；用户往上翻离底部超过 160px 就停，翻回来再恢复。 */
  const followRef = useRef(true);
  const run = useAtlasStore((state) => {
    for (let index = state.runs.length - 1; index >= 0; index--) {
      if (state.runs[index].conversationId === conversation.id) return state.runs[index];
    }
    return undefined;
  });
  const live = run && !TERMINAL.includes(run.status) ? run : null;

  // Saved history; reloaded when this conversation's run finishes so its reply shows up.
  useEffect(() => {
    let stale = false;
    setMessages(null);
    followRef.current = true;
    backend.getMessages(conversation.id).then((result) => { if (!stale) setMessages(result.filter((item) => item.role === 'user' || item.role === 'assistant')); })
      .catch(() => { if (!stale) setMessages([]); });
    return () => { stale = true; };
  }, [conversation.id, run?.status]);
  // 与主线程同样尊重用户上翻：停在底部附近才跟到底，翻上去看历史时不强拉。
  useEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    if (!followRef.current && el.scrollHeight - el.scrollTop - el.clientHeight > 160) return;
    el.scrollTo({ top: el.scrollHeight });
  }, [messages, live?.events.length]);

  const runPrompt = live ? String(live.events.find((event) => event.type === 'run.started')?.data.content ?? '') : '';
  const shown = messages && runPrompt ? messages.slice(0, Math.max(0, messages.map((item) => item.role === 'user' ? item.content : null).lastIndexOf(runPrompt))) : messages;

  return <section aria-label={t(`旁边的对话：${conversation.title}`)} className="flex min-w-0 flex-1 flex-col shadow-[inset_1px_0_0_var(--line)]">
    <header className="flex h-10 shrink-0 items-center gap-2 pr-2 pl-5 shadow-[inset_0_-1px_0_var(--line)]">
      {live && <span aria-label={t("运行中")} className="size-1.5 shrink-0 animate-pulse rounded-full bg-brand" />}
      <span className="min-w-0 flex-1 truncate text-[13px] text-fg-2" title={conversation.title}>{conversation.title}</span>
      <button onClick={onSwitch} title={t("切到这个对话")} className="inline-flex h-7 shrink-0 items-center gap-1 rounded-lg px-2 text-[12.5px] text-fg-3 hover:bg-hover hover:text-fg"><ArrowLeftRight size={13} />{t("切过去")}</button>
      <button aria-label={t("关闭旁边的对话")} onClick={onClose} className="grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><X size={15} /></button>
    </header>
    {!minimized && <div data-no-i18n ref={scrollRef} onMouseUp={() => {
      const selected = window.getSelection()?.toString().trim();
      if (selected) setAnnotationComment((current) => current || '');
    }} onScroll={() => { const el = scrollRef.current; if (el) followRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 160; }} className="min-h-0 flex-1 overflow-auto px-6 pt-1 pb-8">
      {shown === null ? <p className="py-6 text-center text-[13px] text-fg-3">{t("正在载入…")}</p>
        : !shown.length && !live ? <p className="py-6 text-center text-[13px] text-fg-3">{t("这个对话还是空的。")}</p>
        : shown.map((message) => <div key={message.id} data-message-id={message.id} data-message-text={String(message.content ?? '')}><ConversationMessage role={message.role === 'user' ? 'user' : 'assistant'} content={message.content} username={username} /></div>)}
      {live && <ConversationActivity events={live.events} store={store} username={username} setTab={() => onSwitch()} />}
    </div>}
    <footer className="shrink-0 border-t border-line px-3 py-2">
      <div className="flex items-center justify-between text-[11px] text-fg-3">
        <button type="button" onClick={() => { const next = !minimized; setMinimized(next); try { localStorage.setItem(`atlas.sidepane.minimized.${conversation.id}`, String(next)); } catch { /* storage may be unavailable */ } }} className="rounded px-1.5 py-1">{minimized ? t("展开对话") : t("收起对话")}</button>
        <span>{t(`批注 ${annotations.length} 段`)}</span>
      </div>
      {!minimized && <div className="mt-1 flex gap-1.5">
        <button type="button" aria-label={t("将当前选区加入批注")} title={t("先在正文选中文本，再加入批注")} onClick={() => {
          const text = window.getSelection()?.toString().trim();
          if (!text) return;
          const anchor = window.getSelection()?.anchorNode;
          const message = anchor instanceof Element ? anchor.closest<HTMLElement>('[data-message-id]') : anchor?.parentElement?.closest<HTMLElement>('[data-message-id]');
          const messageText = message?.dataset.messageText ?? '';
          const start = messageText.indexOf(text);
          setAnnotations((current) => [...current, { id: crypto.randomUUID(), messageId: message?.dataset.messageId ?? conversation.id, text, comment: annotationComment.trim(), start: Math.max(0, start), end: Math.max(0, start) + text.length }]);
          setAnnotationComment('');
        }} className="grid size-8 shrink-0 place-items-center rounded-md text-brand hover:bg-hover"><Plus size={14} /></button>
        <input value={annotationComment} onChange={(event) => setAnnotationComment(event.target.value)} placeholder={t("为选区添加评论")} aria-label={t("旁栏选区评论")} className="h-8 min-w-0 flex-1 rounded-md bg-sunken px-2 text-[12px]" />
        <button type="button" disabled={!annotations.length} onClick={() => {
          const text = `[旁栏正文批注汇总]\n${annotations.map((item, index) => t(`${index + 1}. ${item.text}\n评论：${item.comment || '（未填写）'}`)).join('\n\n')}`;
          window.dispatchEvent(new CustomEvent('atlas:add-selection-to-draft', { detail: { text } })); setAnnotations([]);
        }} className="inline-flex items-center gap-1 rounded-md px-2 text-[11px] text-brand disabled:opacity-40"><MessageSquareQuote size={13} />{t("发回主会话")}</button>
      </div>}
      {annotations.length > 0 && <div className="mt-1 flex gap-1 overflow-x-auto">{annotations.map((item, index) => <button key={item.id} type="button" title={item.text} onClick={() => setAnnotations((current) => current.filter((entry) => entry.id !== item.id))} className="max-w-36 shrink-0 truncate rounded bg-hover px-2 py-1 text-[10px] text-fg-3">{index + 1}. {item.text} ×</button>)}</div>}
    </footer>
  </section>;
}
