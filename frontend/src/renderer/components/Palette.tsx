import { useEffect, useMemo, useRef, useState, useId, type ReactNode } from 'react';
import { MessageSquare, Search } from 'lucide-react';
import { Dialog } from '../ui/Dialog';
import { Kbd } from '../ui/Kbd';
import { fuzzyScore } from '../services/fuzzy';
import { cn } from '../ui/cn';
import { dispatchEscapeLayer, ESCAPE_PRIORITY, isTopEscapeLayer, pushEscapeLayer } from '../ui/escapeLayers';
import { isImeComposing, isSubmitEnter } from '../ui/inputModality';

export interface PaletteItem {
  id: string;
  group: string;
  label: string;
  hint?: string;
  icon?: ReactNode;
  run?: () => void;
  runAlt?: () => void;
  page?: { title: string; items(): PaletteItem[] };
  detail?: () => string;
  keepOpen?: boolean;
}

export default function Palette({ items, open, onClose, search }: {
  items: PaletteItem[]; open: boolean; onClose: () => void;
  /** Extra results fetched for the query, e.g. full-text hits inside conversations. */
  search?: (query: string) => Promise<PaletteItem[]>;
}) {
  const [query, setQuery] = useState('');
  const [cursor, setCursor] = useState(0);
  const [found, setFound] = useState<PaletteItem[]>([]);
  const [pageStack, setPageStack] = useState<Array<{ page: NonNullable<PaletteItem['page']> }>>([]);
  const pageStackRef = useRef(pageStack);
  pageStackRef.current = pageStack;
  const layerId = useId();
  const listRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const currentPage = pageStack.at(-1)?.page;
  const sourceItems = currentPage ? currentPage.items() : items;
  const results = useMemo(() => {
    const q = query.trim();
    // 与 `/` 菜单同一套模糊打分：前缀 > 子串 > 子序列，按分数排序。
    const matched = q ? sourceItems.map((item, index) => ({ item, index, rank: fuzzyScore(q, `${item.label} ${item.hint ?? ''}`) }))
        .filter((entry) => entry.rank >= 0)
        .sort((a, b) => b.rank - a.rank || a.index - b.index)
        .slice(0, 40).map((entry) => entry.item)
      : sourceItems;
    return [...matched, ...(pageStack.length ? [] : found)];
  }, [sourceItems, query, found, pageStack.length]);
  useEffect(() => {
    const q = query.trim();
    setFound([]);
    if (!search || pageStack.length || q.length < 2) return;
    let stale = false;
    const timer = window.setTimeout(() => { void search(q).then((hits) => { if (!stale) setFound(hits); }).catch(() => undefined); }, 250);
    return () => { stale = true; window.clearTimeout(timer); };
  }, [query, search, pageStack.length]);
  useEffect(() => setCursor(0), [query, pageStack]);
  useEffect(() => { if (!open) { setQuery(''); setPageStack([]); } }, [open]);
  useEffect(() => { inputRef.current?.focus(); }, [pageStack]);
  useEffect(() => {
    if (!open) return;
    return pushEscapeLayer(layerId, ESCAPE_PRIORITY.overlay);
  }, [open, layerId]);
  useEffect(() => {
    listRef.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [cursor]);

  const choose = (item?: PaletteItem, alt = false) => {
    if (!item) return;
    const page = item.page;
    if (page) { setQuery(''); setFound([]); setPageStack((stack) => [...stack, { page }]); return; }
    if (!item.run) return;
    if (!item.keepOpen) onClose();
    (alt && item.runAlt ? item.runAlt : item.run)();
  };
  const dismissPage = () => {
    if (pageStackRef.current.length) setPageStack((stack) => stack.slice(0, -1));
  };
  const handleEscape = (event: KeyboardEvent) => {
    if (isImeComposing(event)) { event.preventDefault(); return; }
    if (!isTopEscapeLayer(ESCAPE_PRIORITY.overlay, layerId)) {
      dispatchEscapeLayer(event);
      event.preventDefault();
      return;
    }
    event.preventDefault();
    if (pageStackRef.current.length) dismissPage();
    else onClose();
  };
  let lastGroup = '';

  return <Dialog open={open} onOpenChange={(next) => { if (!next) onClose(); }} onEscapeKeyDown={handleEscape} label="搜索与命令" align="top" className="w-[min(620px,calc(100vw-32px))]">
    <label className="flex h-14 items-center gap-3 px-5 text-fg-3 shadow-[inset_0_-1px_0_var(--line)]">
      <Search size={18} />
      <input ref={inputRef} autoFocus value={query} placeholder="搜索对话、页面或命令" aria-label="搜索对话、页面或命令"
        className="min-w-0 flex-1 border-0 bg-transparent text-[15px] text-fg outline-none placeholder:text-fg-3"
        onChange={(event) => setQuery(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'ArrowDown') { event.preventDefault(); setCursor((value) => Math.min(results.length - 1, value + 1)); }
          else if (event.key === 'ArrowUp') { event.preventDefault(); setCursor((value) => Math.max(0, value - 1)); }
          else if (isSubmitEnter(event)) { event.preventDefault(); choose(results[cursor], event.altKey); }
        }} />
    </label>
    {currentPage && <div className="px-3 py-2 text-[12px] text-fg-3">{currentPage.title}</div>}
    <div className="max-h-[52vh] overflow-auto p-1.5" role="listbox" ref={listRef}>
      {results.map((item, index) => {
        const header = item.group !== lastGroup ? <div className="px-3 pt-2.5 pb-1 text-[12px] text-fg-3">{item.group}</div> : null;
        const detail = item.detail?.();
        lastGroup = item.group;
        return <div key={item.id}>{header}
          <button role="option" aria-selected={index === cursor} onMouseMove={() => setCursor(index)} onClick={(event) => choose(item, event.altKey)}
            className={cn('flex w-full items-center gap-3 rounded-[10px] px-3 py-2 text-left text-[13.5px] text-fg [&_svg]:size-4 [&_svg]:shrink-0 [&_svg]:text-fg-3',
              index === cursor && 'bg-selected')}>
            {item.icon ?? <MessageSquare />}<span className="min-w-0 truncate">{item.label}</span>{(detail || item.hint) && <span className="ml-auto shrink-0 text-[12px] text-fg-3">{detail || item.hint}</span>}
          </button>
        </div>;
      })}
      {!results.length && <div className="px-5 py-8 text-center text-[13.5px] text-fg-3"><b className="mb-1 block font-medium text-fg">没有匹配的结果</b>换个关键词试试。</div>}
    </div>
    <div className="flex gap-4 px-5 py-2.5 text-[12px] text-fg-3 shadow-[inset_0_1px_0_var(--line)]">
      <span className="flex items-center gap-1"><Kbd>↑</Kbd><Kbd>↓</Kbd>选择</span>
      <span className="flex items-center gap-1"><Kbd>Enter</Kbd>打开</span>
      <span className="flex items-center gap-1"><Kbd>Esc</Kbd>关闭</span>
    </div>
  </Dialog>;
}
