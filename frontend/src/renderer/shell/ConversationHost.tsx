import { t } from '../services/i18n';
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react';
import { ChevronDown, ChevronUp, Maximize2, MessageSquare, Minus, PanelTop } from 'lucide-react';
import { cn } from '../ui/cn';
import { moveInspectorFloat } from './inspectorLayout';
import {
  conversationSurfaceState,
  floatingConversationState,
  setConversationHostFloating,
  type ConversationHostState,
} from './conversationHostState';

const HOST_CSS = `
[data-conversation-host="floating"][data-floating="collapsed"] [data-conversation-main] > :not([data-conversation-dock]) { display: none !important; }
[data-conversation-host="floating"][data-floating="collapsed"] [data-conversation-main] { height: 100%; }
[data-conversation-host="floating"][data-floating="collapsed"] [data-conversation-main] > [data-conversation-dock] { margin-top: auto; }
`;

const headerButton = 'pressable grid size-7 shrink-0 place-items-center rounded-md text-fg-2 hover:bg-hover hover:text-fg';

/**
 * Hosts the one main conversation and only changes how it is positioned:
 * docked (normal), conversation (fills the workspace), or floating above it.
 * The conversation tree stays mounted, so switching views keeps the same
 * conversation — or the same blank draft — and its composer state.
 */
export default function ConversationHost({ state, owner, title, running = false, onStateChange, children }: {
  state: ConversationHostState | null;
  /** Conversation id or the draft sentinel; resets the dragged position when it changes. */
  owner: string;
  title: string;
  running?: boolean;
  onStateChange: (next: ConversationHostState | null) => void;
  children: ReactNode;
}) {
  const [position, setPosition] = useState<{ left: number; top: number } | null>(null);
  const [dockHeight, setDockHeight] = useState(0);
  const hostRef = useRef<HTMLDivElement>(null);
  const surface = state?.surface ?? 'docked';
  const floating = state?.surface === 'floating' ? state.floating : null;

  useEffect(() => { setPosition(null); }, [owner]);

  // Collapsed shows only the composer footer; measure it so the bar hugs the
  // real input height instead of guessing at padding and status rows.
  useEffect(() => {
    if (floating !== 'collapsed') return;
    const node = hostRef.current?.querySelector<HTMLElement>('[data-conversation-dock]');
    if (!node) return;
    const measure = () => setDockHeight(Math.round(node.getBoundingClientRect().height));
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(node);
    window.addEventListener('resize', measure);
    return () => { observer?.disconnect(); window.removeEventListener('resize', measure); };
  }, [floating, owner]);

  const drag = (event: ReactPointerEvent<HTMLElement>) => {
    if (surface !== 'floating' || floating !== 'expanded' || (event.target as HTMLElement).closest('button')) return;
    const host = hostRef.current;
    if (!host) return;
    event.preventDefault();
    const rect = host.getBoundingClientRect();
    const start = { x: event.clientX, y: event.clientY };
    const origin = position ?? { left: rect.left, top: rect.top };
    const move = (pointer: PointerEvent) => setPosition(moveInspectorFloat(origin, { x: pointer.clientX - start.x, y: pointer.clientY - start.y }, { width: window.innerWidth, height: window.innerHeight }));
    const stop = () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', stop); };
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', stop, { once: true });
  };

  if (surface === 'docked') {
    return <div data-conversation-host="docked" className="flex min-h-0 min-w-0 flex-1 flex-col">{children}</div>;
  }

  if (surface === 'floating' && floating === 'minimized') {
    return <div data-conversation-host="floating" data-floating="minimized" className="contents">
      <button type="button" aria-label={t("恢复对话浮窗")} title={running ? t("任务运行中 · 恢复对话浮窗") : t("恢复对话浮窗")}
        onClick={() => onStateChange(setConversationHostFloating(state, 'collapsed'))}
        className="fixed bottom-4 right-4 z-40 grid size-12 place-items-center rounded-full border border-line bg-surface text-fg-2 shadow-xl transition-transform hover:scale-105 hover:text-fg">
        <MessageSquare size={18} aria-hidden="true" />
        {running && <span aria-hidden="true" className="absolute right-0.5 top-0.5 size-2.5 animate-pulse rounded-full bg-brand ring-2 ring-surface" />}
      </button>
    </div>;
  }

  const positionStyle = position ? { left: position.left, top: position.top, right: 'auto', bottom: 'auto' } : undefined;
  const frame = <div ref={hostRef} data-conversation-host={surface} data-floating={floating ?? undefined}
    style={floating === 'collapsed'
      ? { ...positionStyle, height: Math.max(96, Math.min(240, dockHeight || 132)) }
      : positionStyle}
    className={cn('z-40 flex min-h-0 min-w-0 flex-col border border-line bg-surface shadow-2xl',
      surface === 'conversation' && 'fixed inset-2 rounded-2xl',
      surface === 'floating' && (floating === 'expanded'
        ? 'fixed bottom-4 right-4 top-14 w-[min(560px,82vw)] rounded-2xl'
        : 'group fixed bottom-4 right-4 w-[min(560px,82vw)] rounded-2xl transition-[height] duration-150'))}>
    <style>{HOST_CSS}</style>
    {surface === 'conversation' ? <div className="flex h-10 shrink-0 items-center gap-1 border-b border-line px-2">
      <Maximize2 size={14} aria-hidden="true" className="shrink-0 text-brand" />
      <strong className="shrink-0 text-[12.5px] font-semibold text-heading">{t("全宽对话")}</strong>
      <span className="min-w-0 flex-1 truncate px-1 text-[11.5px] text-fg-3" title={title}>{title}</span>
      <button type="button" aria-label={t("缩为浮动输入条")} title={t("缩为浮动输入条")} onClick={() => onStateChange(floatingConversationState('collapsed'))} className={headerButton}><ChevronDown size={15} aria-hidden="true" /></button>
      <button type="button" aria-label={t("浮动对话")} title={t("浮动对话")} onClick={() => onStateChange(floatingConversationState('expanded'))} className={headerButton}><MessageSquare size={15} aria-hidden="true" /></button>
      <button type="button" aria-label={t("缩为对话按钮")} title={t("缩为对话按钮")} onClick={() => onStateChange(floatingConversationState('minimized'))} className={headerButton}><Minus size={15} aria-hidden="true" /></button>
      <button type="button" aria-label={t("停靠对话")} title={t("停靠对话")} onClick={() => onStateChange(null)} className={headerButton}><PanelTop size={15} aria-hidden="true" /></button>
    </div> : floating === 'expanded' ? <div onPointerDown={drag} className="flex h-10 shrink-0 cursor-move items-center gap-1 border-b border-line px-2">
      <button type="button" aria-label={t("最小化对话浮窗")} title={t("最小化对话浮窗")} onClick={() => onStateChange(setConversationHostFloating(state, 'minimized'))} className={headerButton}><Minus size={15} aria-hidden="true" /></button>
      <button type="button" aria-label={t("收起为输入条")} title={t("收起为输入条")} onClick={() => onStateChange(setConversationHostFloating(state, 'collapsed'))} className={headerButton}><ChevronDown size={15} aria-hidden="true" /></button>
      <span className="min-w-0 flex-1 truncate px-1 text-[12px] text-fg-2" title={title}>{title}</span>
      {running && <span aria-label={t("运行中")} className="size-1.5 shrink-0 animate-pulse rounded-full bg-brand" />}
      <button type="button" aria-label={t("全宽对话")} title={t("全宽对话")} onClick={() => onStateChange(conversationSurfaceState())} className={headerButton}><Maximize2 size={15} aria-hidden="true" /></button>
      <button type="button" aria-label={t("停靠对话")} title={t("停靠对话")} onClick={() => onStateChange(null)} className={headerButton}><PanelTop size={15} aria-hidden="true" /></button>
    </div> : <div className="pointer-events-none absolute -top-3 right-2 z-20 flex items-center gap-0.5 rounded-full border border-line bg-surface px-1 py-0.5 opacity-0 shadow-md transition-opacity group-hover:pointer-events-auto group-hover:opacity-100 focus-within:pointer-events-auto focus-within:opacity-100">
      <button type="button" aria-label={t("展开对话浮窗")} title={t("展开对话浮窗")} onClick={() => onStateChange(setConversationHostFloating(state, 'expanded'))} className={headerButton}><ChevronUp size={14} aria-hidden="true" /></button>
      <button type="button" aria-label={t("最小化对话浮窗")} title={t("最小化对话浮窗")} onClick={() => onStateChange(setConversationHostFloating(state, 'minimized'))} className={headerButton}><Minus size={14} aria-hidden="true" /></button>
      <button type="button" aria-label={t("停靠对话")} title={t("停靠对话")} onClick={() => onStateChange(null)} className={headerButton}><PanelTop size={14} aria-hidden="true" /></button>
    </div>}
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-[inherit]">{children}</div>
  </div>;
  return frame;
}
