import { t } from '../services/i18n';
import { useEffect, useMemo, useState, type PointerEvent as ReactPointerEvent } from 'react';
import { ArrowDown, X } from 'lucide-react';
import type { ConversationSummary } from '@atlas/backend-adapter';
import type { DragEvent as ReactDragEvent, ReactNode } from 'react';
import SidePane from './SidePane';

type Leaf = { kind: 'pane'; id: string };
type Split = { kind: 'split'; splitId: string; axis: 'row' | 'column'; ratio: number; first: PaneNode; second: PaneNode };
type PaneNode = Leaf | Split;
const STORAGE = 'atlas.preference.pane-layout';
export const MAX_WORKBENCH_PANES = 4;
const isLeaf = (node: PaneNode): node is Leaf => node.kind === 'pane';
function ids(node: PaneNode | null): string[] { return !node ? [] : isLeaf(node) ? [node.id] : [...ids(node.first), ...ids(node.second)]; }
function limitLayout(node: PaneNode | null, allowed: ReadonlySet<string>): PaneNode | null {
  if (!node) return null;
  if (isLeaf(node)) return allowed.has(node.id) ? node : null;
  const first = limitLayout(node.first, allowed), second = limitLayout(node.second, allowed);
  if (!first) return second;
  if (!second) return first;
  return { ...node, first, second };
}
function remove(node: PaneNode | null, id: string): PaneNode | null {
  if (!node) return null;
  if (isLeaf(node)) return node.id === id ? null : node;
  const first = remove(node.first, id), second = remove(node.second, id);
  if (!first) return second; if (!second) return first;
  return { ...node, first, second };
}
function splitAt(node: PaneNode, target: string, id: string, axis: Split['axis'], before: boolean): PaneNode {
  if (isLeaf(node)) return node.id === target
    ? { kind: 'split', splitId: crypto.randomUUID(), axis, ratio: 0.5, first: before ? { kind: 'pane', id } : node, second: before ? node : { kind: 'pane', id } }
    : node;
  return { ...node, first: splitAt(node.first, target, id, axis, before), second: splitAt(node.second, target, id, axis, before) };
}

/** Recursive session pane tree. Ratios and pane membership persist in the local UI preference. */
export default function PaneWorkspace({ besideId, activeId, conversations, username, onSwitch, onRemove, children, remoteReadOnly = false }: {
  besideId: string; activeId: string; conversations: ConversationSummary[]; username: string; onSwitch: (conversation: ConversationSummary) => void; onRemove: (id: string) => void;
  /** Remote replay windows must not restore or write this machine's split layout. */
  remoteReadOnly?: boolean;
  children: ReactNode;
}) {
  const [layout, setLayout] = useState<PaneNode | null>(() => {
    if (!activeId || remoteReadOnly) return activeId ? { kind: 'pane', id: activeId } : null;
    try { const raw = localStorage.getItem(STORAGE); return raw ? JSON.parse(raw) as PaneNode : { kind: 'pane', id: activeId }; }
    catch { return activeId ? { kind: 'pane', id: activeId } : null; }
  });
  const [focused, setFocused] = useState(besideId || activeId);
  const [dragged, setDragged] = useState('');
  const byId = useMemo(() => new Map(conversations.map((item) => [item.id, item])), [conversations]);
  const validIds = useMemo(() => new Set([activeId, ...conversations.map((item) => item.id)].filter(Boolean)), [activeId, conversations]);
  const boundedLayout = useMemo(() => {
    if (remoteReadOnly) return activeId ? { kind: 'pane', id: activeId } as PaneNode : null;
    const allowed = new Set<string>();
    if (activeId) allowed.add(activeId);
    for (const id of ids(layout)) {
      if (allowed.size >= MAX_WORKBENCH_PANES) break;
      if (validIds.has(id)) allowed.add(id);
    }
    return limitLayout(layout, allowed);
  }, [layout, activeId, validIds, remoteReadOnly]);
  const panes = ids(boundedLayout).filter((id) => id !== activeId && byId.has(id));
  const canAddPane = !remoteReadOnly && panes.length < MAX_WORKBENCH_PANES - 1;
  useEffect(() => { window.dispatchEvent(new CustomEvent('atlas:panes-change', { detail: { count: panes.length } })); }, [panes.join('|')]);
  useEffect(() => {
    if (activeId && !ids(boundedLayout).includes(activeId)) {
      setLayout((current) => current ? { kind: 'split', splitId: crypto.randomUUID(), axis: 'row', ratio: 0.5, first: { kind: 'pane', id: activeId }, second: current } : { kind: 'pane', id: activeId });
      setFocused(activeId);
    }
  }, [activeId]);
  useEffect(() => {
    if (besideId && besideId !== activeId && !ids(boundedLayout).includes(besideId) && panes.length < MAX_WORKBENCH_PANES - 1) {
      setLayout((current) => current ? splitAt(current, activeId, besideId, 'row', false) : { kind: 'pane', id: activeId });
      setFocused(besideId);
    }
  }, [besideId, activeId]);
  useEffect(() => {
    if (remoteReadOnly || !activeId) return;
    try { if (boundedLayout) localStorage.setItem(STORAGE, JSON.stringify(boundedLayout)); else localStorage.removeItem(STORAGE); } catch { /* preference storage is optional */ }
  }, [boundedLayout, activeId, remoteReadOnly]);
  useEffect(() => {
    const focus = (event: Event) => {
      const step = Number((event as CustomEvent<{ step?: number }>).detail?.step ?? 1);
      const current = [activeId, ...ids(boundedLayout).filter((id) => id !== activeId && byId.has(id))].filter(Boolean);
      if (current.length) {
        const next = current[(Math.max(0, current.indexOf(focused)) + step + current.length) % current.length];
        if (next === activeId) { setFocused(activeId); document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus(); window.dispatchEvent(new Event('atlas:focus-main-pane')); }
        else { setFocused(next); document.querySelector<HTMLElement>(`[data-pane-id="${CSS.escape(next)}"]`)?.focus(); window.dispatchEvent(new Event('atlas:focus-side-pane')); }
      }
    };
    window.addEventListener('atlas:focus-pane', focus);
    return () => window.removeEventListener('atlas:focus-pane', focus);
  }, [boundedLayout, focused, activeId, byId]);

  const resize = (event: ReactPointerEvent<HTMLDivElement>, node: Split) => {
    event.preventDefault(); event.currentTarget.setPointerCapture(event.pointerId);
    const host = event.currentTarget.parentElement;
    if (!host) return;
    const rect = host.getBoundingClientRect();
    const update = (pointer: PointerEvent) => {
      const ratio = node.axis === 'row' ? (pointer.clientX - rect.left) / rect.width : (pointer.clientY - rect.top) / rect.height;
      const value = Math.max(0.18, Math.min(0.82, ratio));
      setLayout((current) => current ? updateRatio(current, node, value) : current);
    };
    const stop = () => { window.removeEventListener('pointermove', update); window.removeEventListener('pointerup', stop); };
    window.addEventListener('pointermove', update); window.addEventListener('pointerup', stop, { once: true });
  };
  // Keyboard equivalent for the separator: arrow keys nudge the ratio the same way a drag does.
  const nudge = (node: Split, next: number) => setLayout((current) => current ? updateRatio(current, node, Math.max(0.18, Math.min(0.82, next))) : current);
  const addAt = (target: string, id: string, axis: Split['axis'], before = false) => {
    if (!layout || remoteReadOnly || id === activeId || id === target || panes.length >= MAX_WORKBENCH_PANES - 1) return;
    const without = remove(layout, id);
    if (!without) {
      setLayout({ kind: 'split', splitId: crypto.randomUUID(), axis, ratio: 0.5,
        first: before ? { kind: 'pane', id } : { kind: 'pane', id: target },
        second: before ? { kind: 'pane', id: target } : { kind: 'pane', id } });
      setFocused(id); return;
    }
    setLayout(splitAt(without, target, id, axis, before)); setFocused(id);
  };
  const acceptDrop = (event: ReactDragEvent, target: string) => {
    event.preventDefault();
    const sessionId = event.dataTransfer.getData('text/plain') || dragged;
    if (remoteReadOnly || !byId.has(sessionId)) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const x = (event.clientX - rect.left) / rect.width, y = (event.clientY - rect.top) / rect.height;
    const axis: Split['axis'] = Math.min(x, 1 - x) < Math.min(y, 1 - y) ? 'row' : 'column';
    const before = axis === 'row' ? x < 0.5 : y < 0.5;
    addAt(target, sessionId, axis, before); setDragged('');
  };
  const render = (node: PaneNode): ReactNode => {
    if (isLeaf(node)) {
      const conversation = byId.get(node.id);
      if (node.id === activeId) return <section key={node.id} onClick={() => { setFocused(node.id); window.dispatchEvent(new Event('atlas:focus-main-pane')); }}
        onDragOver={(event) => event.preventDefault()} onDrop={(event) => acceptDrop(event, node.id)}
        className={`relative flex min-h-0 min-w-0 flex-1 flex-col ${focused === node.id && panes.length > 0 ? 'ring-1 ring-inset ring-brand/60' : ''}`}>{children}</section>;
      if (!conversation) return null;
      return <section key={node.id} tabIndex={0} data-pane-id={node.id} onClick={() => { setFocused(node.id); window.dispatchEvent(new Event('atlas:focus-side-pane')); }}
        onKeyDown={(event) => { if ((event.target as HTMLElement).closest('button,select,a,input,textarea,[role="tab"]')) return; if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); setFocused(node.id); window.dispatchEvent(new Event('atlas:focus-side-pane')); } }}
        onDragOver={(event) => event.preventDefault()} onDrop={(event) => acceptDrop(event, node.id)}
        className={`relative flex min-h-0 min-w-0 flex-1 flex-col ${focused === node.id ? 'ring-1 ring-inset ring-brand/60' : ''}`}
        onDragStart={(event) => { setDragged(node.id); event.dataTransfer.setData('text/plain', node.id); event.dataTransfer.effectAllowed = 'move'; }} draggable>
        <div className="no-drag flex h-7 shrink-0 items-center justify-end gap-1 border-b border-line px-1.5">
          <select aria-label={t("添加分屏会话")} value="" disabled={!canAddPane} onChange={(event) => { if (event.target.value) addAt(node.id, event.target.value, 'row'); }} className="min-w-0 max-w-32 shrink truncate rounded bg-sunken px-1 py-0.5 text-[11.5px] text-fg-2">
            <option value="">{t(`＋右侧会话`)}</option>{canAddPane && conversations.filter((item) => item.id !== activeId && !panes.includes(item.id)).map((item) => <option key={item.id} value={item.id}>{item.title || t("未命名")}</option>)}
          </select>
          <button type="button" aria-label={t("新增下方分屏")} title={t("新增下方分屏")} disabled={!canAddPane} onClick={() => { const id = conversations.find((item) => item.id !== activeId && !panes.includes(item.id))?.id; if (id) addAt(node.id, id, 'column'); }} className="pressable grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg disabled:opacity-40"><ArrowDown size={12} aria-hidden="true" /></button>
          <button type="button" aria-label={t("关闭分屏")} title={t("关闭分屏")} onClick={() => { setLayout((current) => remove(current, node.id)); onRemove(node.id); if (focused === node.id) setFocused(activeId); }} className="pressable grid size-7 shrink-0 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><X size={12} aria-hidden="true" /></button>
        </div>
        <div className="min-h-0 flex-1"><SidePane conversation={conversation} username={username} onClose={() => { setLayout((current) => remove(current, node.id)); onRemove(node.id); }} onSwitch={() => onSwitch(conversation)} /></div>
      </section>;
    }
    return <div key={node.splitId} className={`flex min-h-0 min-w-0 flex-1 ${node.axis === 'row' ? 'flex-row' : 'flex-col'}`}>
      <div className="flex min-h-0 min-w-0" style={{ flex: `${node.ratio} 1 0%` }}>{render(node.first)}</div>
      <div role="separator" aria-orientation={node.axis === 'row' ? 'vertical' : 'horizontal'} aria-label={t("调整分屏比例")}
        aria-valuemin={18} aria-valuemax={82} aria-valuenow={Math.round(node.ratio * 100)} tabIndex={0}
        onPointerDown={(event) => resize(event, node)}
        onKeyDown={(event) => {
          const delta = node.axis === 'row'
            ? (event.key === 'ArrowLeft' ? -0.02 : event.key === 'ArrowRight' ? 0.02 : 0)
            : (event.key === 'ArrowUp' ? -0.02 : event.key === 'ArrowDown' ? 0.02 : 0);
          if (!delta) return;
          event.preventDefault(); nudge(node, node.ratio + delta);
        }}
        className={`${node.axis === 'row' ? 'w-1 cursor-col-resize' : 'h-1 cursor-row-resize'} shrink-0 bg-line hover:bg-brand`} />
      <div className="flex min-h-0 min-w-0" style={{ flex: `${1 - node.ratio} 1 0%` }}>{render(node.second)}</div>
    </div>;
  };
  // The main conversation (with the composer) renders in the pane whose id is activeId. A new-task draft has
  // no activeId yet, so a saved split layout would hide the composer entirely: show the main view alone.
  if (!boundedLayout || !activeId || !ids(boundedLayout).includes(activeId)) return <div className="flex min-h-0 min-w-0 flex-1">{children}</div>;
  return <div className="flex min-h-0 min-w-0 flex-1" aria-label={t("多会话分屏")}><div className="sr-only">{t(`焦点分屏：${byId.get(focused)?.title || '当前对话'}。最多显示 ${MAX_WORKBENCH_PANES} 个会话窗格。拖动会话标题可重新排列，分隔条可调整大小。`)}</div>{render(boundedLayout)}</div>;
}

function updateRatio(root: PaneNode, target: Split, ratio: number): PaneNode {
  if (!isLeaf(root) && root.splitId === target.splitId) return { ...root, ratio };
  if (isLeaf(root)) return root;
  return { ...root, first: updateRatio(root.first, target, ratio), second: updateRatio(root.second, target, ratio) };
}
