import { t } from '../../services/i18n';
import { isImeComposing, isSubmitEnter } from '../../ui/inputModality';
/**
 * Adapted from anomalyco/opencode at 7b3d4ce3a7dbd2a6d3637722a0d5f22a7d086937 (MIT):
 * packages/app/src/session/timeline/search-controller.ts and search-bar.tsx.
 * Copyright (c) 2024-2026 OpenCode contributors.
 */
import { ChevronDown, ChevronUp, Search, X } from 'lucide-react';
import type { Ref } from 'react';
import { Button } from '../../ui/Button';

export interface ConversationSearchRow {
  id: string;
  text: string;
  /** Stable task/session id when rows are aggregated from global search. */
  taskId?: string;
  /** Human-readable task name for grouped global result previews. */
  taskLabel?: string;
}

export interface ConversationSearchSummary {
  taskId: string;
  taskLabel: string;
  rowId: string;
  text: string;
  start: number;
  end: number;
}

/** Build distinct context windows for global history results without repeating overlapping excerpts. */
export function findConversationSummaries(
  rows: ConversationSearchRow[], query: string, options: { context?: number; perTask?: number } = {},
): ConversationSearchSummary[] {
  const needle = query.trim();
  if (!needle) return [];
  const context = Math.max(0, options.context ?? 48);
  const perTask = Math.max(1, options.perTask ?? 3);
  const summaries: ConversationSearchSummary[] = [];
  const previousEnd = new Map<string, { rowId: string; end: number }>();
  const counts = new Map<string, number>();
  for (const row of rows) {
    const taskId = row.taskId ?? row.id;
    if ((counts.get(taskId) ?? 0) >= perTask) continue;
    const haystack = row.text.toLocaleLowerCase();
    let matchIndex = 0;
    while ((counts.get(taskId) ?? 0) < perTask && (matchIndex = haystack.indexOf(needle.toLocaleLowerCase(), matchIndex)) >= 0) {
      const start = Math.max(0, matchIndex - context);
      const end = Math.min(row.text.length, matchIndex + needle.length + context);
      const previous = previousEnd.get(taskId);
      if (previous?.rowId !== row.id || start >= previous.end) {
        summaries.push({ taskId, taskLabel: row.taskLabel ?? taskId, rowId: row.id, text: row.text.slice(start, end), start, end });
        previousEnd.set(taskId, { rowId: row.id, end });
        counts.set(taskId, (counts.get(taskId) ?? 0) + 1);
      }
      matchIndex += needle.length;
    }
  }
  return summaries;
}

export interface ConversationSearchMatch {
  key: string;
  rowId: string;
  occurrence: number;
}

export function findConversationMatches(rows: ConversationSearchRow[], query: string): ConversationSearchMatch[] {
  const needle = query.trim();
  if (!needle) return [];
  const escaped = needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = new RegExp(escaped, 'gi');
  const matches: ConversationSearchMatch[] = [];
  for (const row of rows) {
    pattern.lastIndex = 0;
    let occurrence = 0;
    while (pattern.exec(row.text)) {
      matches.push({ key: `${row.id}:${occurrence}`, rowId: row.id, occurrence });
      occurrence += 1;
    }
  }
  return matches;
}

function makeRanges(root: HTMLElement, query: string): Range[] {
  const needle = query.trim();
  if (!needle) return [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  const nodes: Array<{ node: Text; start: number; end: number }> = [];
  let text = '';
  let current: Node | null;
  while ((current = walker.nextNode())) {
    const node = current as Text;
    const value = node.nodeValue ?? '';
    nodes.push({ node, start: text.length, end: text.length + value.length });
    text += value;
  }

  const escaped = needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = new RegExp(escaped, 'gi');
  const ranges: Range[] = [];
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text))) {
    const start = match.index;
    const end = start + match[0].length;
    const first = nodes.find((entry) => entry.start <= start && entry.end > start);
    const last = [...nodes].reverse().find((entry) => entry.start < end && entry.end >= end);
    if (!first || !last) continue;
    const range = document.createRange();
    range.setStart(first.node, start - first.start);
    range.setEnd(last.node, end - last.start);
    ranges.push(range);
  }
  return ranges;
}

type HighlightRegistry = { set: (name: string, highlight: unknown) => void; delete: (name: string) => void };
type HighlightWindow = Window & {
  Highlight?: new (...ranges: Range[]) => unknown;
  CSS?: typeof CSS & { highlights?: HighlightRegistry };
};

export function clearConversationHighlights() {
  const registry = (window as HighlightWindow).CSS?.highlights;
  registry?.delete('atlas-conversation-search-hit');
  registry?.delete('atlas-conversation-search-active');
}

export function highlightConversationRow(root: HTMLElement, query: string, activeOccurrence: number): Range | null {
  clearConversationHighlights();
  const ranges = makeRanges(root, query);
  const active = ranges[activeOccurrence] ?? ranges[0] ?? null;
  const host = window as HighlightWindow;
  const HighlightCtor = host.Highlight;
  const registry = host.CSS?.highlights;
  if (HighlightCtor && registry && ranges.length) {
    registry.set('atlas-conversation-search-hit', new HighlightCtor(...ranges));
    if (active) registry.set('atlas-conversation-search-active', new HighlightCtor(active));
  }
  return active;
}

export function ConversationSearch({
  query, active, total, historyLoading, historyIncomplete, inputRef, onQueryChange, onPrevious, onNext, onClose, onRetry,
}: {
  query: string; active: number; total: number; historyLoading: boolean; historyIncomplete: boolean;
  inputRef: Ref<HTMLInputElement>; onQueryChange: (query: string) => void;
  onPrevious: () => void; onNext: () => void; onClose: () => void; onRetry: () => void;
}) {
  const hasQuery = Boolean(query.trim());
  return <div id="thread-search" className="grid min-w-0 gap-1.5" role="search" aria-label={t("在当前对话中查找")}
    onKeyDown={(event) => {
      if (event.defaultPrevented || isImeComposing(event)) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onClose();
      }
    }}>
    <style>{'::highlight(atlas-conversation-search-hit){background:rgba(250,204,21,.38);color:inherit}::highlight(atlas-conversation-search-active){background:rgba(249,115,22,.55);color:inherit;text-decoration:underline}'}</style>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-xl border border-line bg-surface px-2 py-1.5 shadow-[inset_0_1px_0_var(--surface-edge)]">
      <label className="flex min-w-0 flex-1 basis-28 items-center gap-1.5">
        <Search size={15} className="ml-1 shrink-0 text-fg-2" aria-hidden="true" />
        <input ref={inputRef} type="search" value={query} aria-label={t("查找对话内容")} placeholder={t("查找对话内容…")}
          onChange={(event) => onQueryChange(event.target.value)}
          onKeyDown={(event) => {
            if (!isSubmitEnter(event)) return;
            event.preventDefault();
            if (event.shiftKey) onPrevious(); else onNext();
          }}
          className="h-7 w-full min-w-0 rounded-md bg-transparent px-1.5 text-[13px] text-fg placeholder:text-fg-2" />
      </label>
      <div className="ml-auto flex min-w-0 flex-wrap items-center gap-0.5">
        <span className="px-1.5 text-[11.5px] tabular-nums text-fg-2" role="status">
          {historyLoading ? t("查找更早的消息…") : total ? `${active} / ${total}${historyIncomplete ? '+' : ''}` : hasQuery && !historyIncomplete ? t("无匹配") : ''}
        </span>
        <Button size="icon-sm" variant="ghost" onClick={onPrevious} disabled={!total} aria-label={t("上一个匹配项")} title={t("上一个匹配项（Shift + Enter）")}><ChevronUp aria-hidden="true" /></Button>
        <Button size="icon-sm" variant="ghost" onClick={onNext} disabled={!total} aria-label={t("下一个匹配项")} title={t("下一个匹配项（Enter）")}><ChevronDown aria-hidden="true" /></Button>
        <Button size="icon-sm" variant="ghost" onClick={onClose} aria-label={t("关闭查找")} title={t("关闭查找（Esc）")}><X aria-hidden="true" /></Button>
      </div>
    </div>
    {historyIncomplete && <div role="status" className="flex min-w-0 flex-wrap items-center gap-1.5 px-2 text-[12px] text-fg-2">
      {t("部分早期消息未载入")}
      <Button size="sm" variant="ghost" onClick={onRetry}>{t(`重试`)}</Button>
    </div>}
  </div>;
}
