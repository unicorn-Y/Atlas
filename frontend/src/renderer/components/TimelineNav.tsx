import { t } from '../services/i18n';
import { useEffect, useMemo, useState, type RefObject } from 'react';
import type { ConversationMessage } from '@atlas/backend-adapter';
import { cn } from '../ui/cn';
import type { TimelineItem } from './timeline';

interface TimelineNavMark { rowId: string; messageId: string; label: string }

export default function TimelineNav({ threadRef, resetKey, history, items }: {
  threadRef: RefObject<HTMLDivElement | null>;
  resetKey: string;
  history: ConversationMessage[];
  items: TimelineItem[];
}) {
  const marks = useMemo<TimelineNavMark[]>(() => [
    ...history.flatMap((message) => message.role === 'user' ? [{ rowId: 'h-' + message.id, messageId: message.id, label: message.content.replace(/\s+/g, ' ').slice(0, 80) }] : []),
    ...items.flatMap((item) => item.kind === 'user' ? [{ rowId: 't-' + item.id, messageId: item.id, label: item.content.replace(/\s+/g, ' ').slice(0, 80) }] : []),
  ], [history, items]);
  const [current, setCurrent] = useState(-1);

  useEffect(() => {
    const thread = threadRef.current;
    if (!thread || !marks.length) { setCurrent(-1); return; }
    const byId = new Map(marks.map((mark, index) => [mark.messageId, index]));
    let frame = 0;
    const locate = () => {
      frame = 0;
      if (thread.dataset.threadView === 'trajectory') { setCurrent(-1); return; }
      const viewport = thread.getBoundingClientRect();
      const center = viewport.top + viewport.height / 2;
      let found = -1;
      for (const message of thread.querySelectorAll<HTMLElement>('[data-message-role=user][data-message-id]')) {
        const index = byId.get(message.dataset.messageId ?? '');
        const box = message.getBoundingClientRect();
        if (index !== undefined && box.height > 0 && box.top <= center) found = index;
      }
      setCurrent(found);
    };
    const measure = () => { if (!frame) frame = requestAnimationFrame(locate); };
    measure();
    thread.addEventListener('scroll', measure, { passive: true });
    const observer = new MutationObserver(measure);
    observer.observe(thread, { childList: true, subtree: true, attributes: true, attributeFilter: ['open', 'data-thread-view'] });
    return () => { thread.removeEventListener('scroll', measure); observer.disconnect(); cancelAnimationFrame(frame); };
  }, [threadRef, resetKey, marks]);

  if (marks.length < 3) return null;
  const jump = (rowId: string) => window.dispatchEvent(new CustomEvent('atlas:jump-thread-row', { detail: { conversationId: resetKey, rowId } }));
  return <nav aria-label={t("对话时间线")} className="absolute top-1/2 right-0.5 z-10 flex max-h-[54%] -translate-y-1/2 flex-col gap-1 overflow-y-auto py-1"
    onKeyDown={(event) => {
      const buttons = [...event.currentTarget.querySelectorAll('button')];
      const index = buttons.indexOf(event.target as HTMLButtonElement);
      if (index < 0) return;
      const next = event.key === 'ArrowDown' ? index + 1 : event.key === 'ArrowUp' ? index - 1
        : event.key === 'Home' ? 0 : event.key === 'End' ? buttons.length - 1 : -2;
      if (next === -2) return;
      event.preventDefault();
      buttons[Math.max(0, Math.min(next, buttons.length - 1))]?.focus();
    }}>
    {marks.map((mark, index) => <button key={mark.rowId} type="button" onClick={() => jump(mark.rowId)} title={mark.label}
      aria-label={'跳到第 ' + (index + 1) + ' 条：' + mark.label} aria-current={index === current ? 'step' : undefined} tabIndex={index === Math.max(0, current) ? 0 : -1}
      className="group grid h-3 w-5 shrink-0 place-items-center focus-visible:outline-offset-[-2px]">
      <span className={cn('block h-[3px] rounded-full transition-[width,background-color] duration-150 ease-[var(--ease-out)] motion-reduce:transition-none', index === current ? 'w-4 bg-brand' : 'w-2.5 bg-line-strong group-hover:w-4 group-hover:bg-fg-2')} />
    </button>)}
  </nav>;
}
