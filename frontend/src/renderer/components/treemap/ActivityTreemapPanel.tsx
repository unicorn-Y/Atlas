import { t } from '../../services/i18n';
import { useMemo, useState } from 'react';
import { Activity, FolderOpen, MousePointerSquareDashed } from 'lucide-react';
import { useAtlasStore } from '../../store/useAtlasStore';
import { cn } from '../../ui/cn';
import {
  OPERATION_COLORS, OPERATION_LABELS, buildActivityTree, dominantOperation,
  extractLiveToolActivity, extractToolActivity, layoutActivityTiles, summarizeActivity,
  type ActivityOperation, type ActivityScope, type ActivityTreeNode, type ToolActivityEvent,
} from '../../services/treemapActivity';

const NO_EVENTS: readonly unknown[] = [];

type ActivityView = 'files' | 'diff' | 'views';

const VIEW_OPERATIONS: Record<ActivityView, ActivityOperation[]> = {
  files: ['read', 'search', 'write', 'create', 'delete'],
  diff: ['write', 'create', 'delete'],
  views: ['read', 'search'],
};

function basename(value?: string | null): string {
  const parts = String(value ?? '').replace(/\\/g, '/').replace(/\/+$/, '').split('/').filter(Boolean);
  return parts.at(-1) ?? '活动根目录';
}

function formatWeight(value: number): string {
  return value >= 1000 ? `${(value / 1000).toFixed(1)}k` : String(value);
}

export default function ActivityTreemapPanel({ workspace, onOpenFile }: {
  workspace?: string | null;
  onOpenFile?: (path: string) => void;
}) {
  const activeConversationId = useAtlasStore((state) => state.activeConversationId);
  const activeRunId = useAtlasStore((state) => state.activeRunId);
  const runEvents = useAtlasStore((state) => state.runs.find((run) => run.id === state.activeRunId)?.events ?? NO_EVENTS);
  const messages = useAtlasStore((state) => state.conversationMessages[state.activeConversationId] ?? []);
  const [scope, setScope] = useState<ActivityScope>('current-turn');
  const [view, setView] = useState<ActivityView>('files');
  const [zoomPath, setZoomPath] = useState('');
  const [selected, setSelected] = useState<string>('');

  const persistedEvents = useMemo(
    () => extractToolActivity(messages, { workspace, scope: 'all' }),
    [messages, workspace],
  );
  const persistedTurn = persistedEvents.length
    ? Math.max(...persistedEvents.map((event) => event.turnIndex))
    : Math.max(0, messages.filter((message) => message.role === 'user').length - 1);
  const liveEvents = useMemo(
    () => extractLiveToolActivity(runEvents, { workspace, turnIndex: persistedTurn }),
    [persistedTurn, runEvents, workspace],
  );
  const allEvents = useMemo(() => {
    const seen = new Set(persistedEvents.map((event) => event.id));
    return [...persistedEvents, ...liveEvents.filter((event) => !seen.has(event.id))];
  }, [liveEvents, persistedEvents]);
  const currentTurn = allEvents.length ? Math.max(...allEvents.map((event) => event.turnIndex)) : persistedTurn;
  const scopedEvents = useMemo(
    () => scope === 'all' ? allEvents : allEvents.filter((event) => event.turnIndex === currentTurn),
    [allEvents, scope, currentTurn],
  );
  const events = useMemo(
    () => scopedEvents.filter((event) => VIEW_OPERATIONS[view].includes(event.operation)),
    [scopedEvents, view],
  );
  const summary = useMemo(() => summarizeActivity(scopedEvents), [scopedEvents]);
  const tree = useMemo(() => buildActivityTree(events, basename(workspace)), [events, workspace]);
  const current = useMemo(() => {
    if (!zoomPath) return tree;
    return zoomPath.split('/').reduce<ActivityTreeNode | undefined>(
      (node, part) => node?.children.find((child) => child.name === part && child.kind === 'directory'),
      tree,
    );
  }, [tree, zoomPath]);
  const tiles = useMemo(
    () => layoutActivityTiles(current?.children ?? [], { x: 0, y: 0, width: 1000, height: 520 }),
    [current],
  );
  const turnNumber = currentTurn + 1;
  const selectedEvents = useMemo(
    () => selected ? events.filter((event) => event.path === selected || event.path.startsWith(selected + '/')) : [],
    [events, selected],
  );
  const operationCounts: Record<ActivityOperation, number> = {
    read: summary.reads,
    search: summary.searches,
    write: summary.writes,
    create: summary.creates,
    delete: summary.deletes,
  };
  const crumbs = zoomPath ? zoomPath.split('/') : [];

  return <section className="grid gap-2" aria-label={t("活动树图")} data-activity-treemap="true">
    <header className="flex flex-wrap items-center gap-2">
      <div className="min-w-0 flex-1">
        <h3 className="m-0 flex items-center gap-1.5 text-[12.5px] font-semibold text-fg"><Activity size={13} />{t("本轮工具活动")}</h3>
        <p className="m-0 mt-0.5 truncate text-[10.5px] text-fg-3">
          {activeConversationId ? t(`Turn ${turnNumber} · ${summary.files} 个文件 · ${summary.views} 次查看 · ${summary.diff} 次改动`) : t("打开一个会话后显示每轮工具对文件的活动。")}
        </p>
      </div>
      <span className={cn('rounded-full px-2 py-0.5 text-[10px] font-medium', activeRunId ? 'bg-brand-soft text-brand' : 'bg-sunken text-fg-3')}>
        {activeRunId ? t("Live") : t("Snapshot")}
      </span>
      <div className="flex rounded-lg bg-sunken p-[2px] shadow-[inset_0_0_0_1px_var(--line)]" role="group" aria-label={t("活动作用域")}>
        <button type="button" aria-pressed={scope === 'current-turn'} onClick={() => { setScope('current-turn'); setZoomPath(''); }}
          className={cn('rounded-md px-2 py-0.5 text-[10.5px]', scope === 'current-turn' ? 'bg-surface text-fg shadow-sm' : 'text-fg-3 hover:text-fg')}>{t("当前轮")}</button>
        <button type="button" aria-pressed={scope === 'all'} onClick={() => { setScope('all'); setZoomPath(''); }}
          className={cn('rounded-md px-2 py-0.5 text-[10.5px]', scope === 'all' ? 'bg-surface text-fg shadow-sm' : 'text-fg-3 hover:text-fg')}>{t("全部轮次")}</button>
      </div>
    </header>

    <div className="flex flex-wrap items-center gap-1.5">
      <div className="flex rounded-lg bg-sunken p-[2px] shadow-[inset_0_0_0_1px_var(--line)]" role="tablist" aria-label={t("活动汇总视图")}>
        {(['files', 'diff', 'views'] as ActivityView[]).map((item) => <button key={item} type="button" role="tab" aria-selected={view === item}
          onClick={() => { setView(item); setZoomPath(''); }}
          className={cn('rounded-md px-2 py-0.5 text-[10.5px]', view === item ? 'bg-surface text-fg shadow-sm' : 'text-fg-3 hover:text-fg')}>
          {item === 'files' ? t(`Files ${summary.files}`) : item === 'diff' ? t(`Diff ${summary.diff}`) : t(`Views ${summary.views}`)}
        </button>)}
      </div>
      <span className="flex flex-wrap items-center gap-1 text-[10px] text-fg-3">
        {(['read', 'search', 'write', 'create', 'delete'] as ActivityOperation[]).map((operation) => (
          <span key={operation} className="inline-flex items-center gap-1">
            <i className="inline-block size-2 rounded-sm" style={{ backgroundColor: OPERATION_COLORS[operation] }} />{t(OPERATION_LABELS[operation])}
          </span>
        ))}
      </span>
    </div>

    {crumbs.length > 0 && <nav className="flex min-w-0 items-center gap-1 overflow-x-auto text-[10.5px] text-fg-3" aria-label={t("活动树图缩放层级")}>
      <button type="button" onClick={() => setZoomPath('')} className="shrink-0 hover:text-fg">{t("活动")}</button>
      {crumbs.map((part, index) => <span key={`${part}-${index}`} className="flex shrink-0 items-center gap-1"><span aria-hidden="true">/</span>
        <button type="button" onClick={() => setZoomPath(crumbs.slice(0, index + 1).join('/'))} className="max-w-36 truncate hover:text-fg">{part}</button></span>)}
    </nav>}

    <div className="grid gap-2 md:grid-cols-[minmax(0,1fr)_210px]">
      <div className="relative h-[min(46vh,340px)] min-h-40 overflow-hidden rounded-xl border border-line bg-sunken" role="group" aria-label={t("活动矩形树图")}>
        {tiles.map(({ node, rect }) => {
          const directory = node.kind === 'directory';
          const operation = dominantOperation(events, node.path);
          const color = operation ? OPERATION_COLORS[operation] : 'hsl(213 25% 45%)';
          const canLabel = rect.width >= 56 && rect.height >= 24;
          return <button key={node.path || node.name} type="button"
            title={t(`${directory ? '目录' : '文件'}：${node.path} · 活动权重 ${node.weight} · ${node.events} 次`)}
            aria-label={`${directory ? t('打开目录') : t('打开文件')} ${node.path}，${t(`权重 ${node.weight}`)}`}
            onClick={() => directory ? setZoomPath(node.path) : (setSelected(node.path), onOpenFile?.(node.path))}
            onMouseEnter={() => setSelected(node.path)}
            style={{ left: `${rect.x / 10}%`, top: `${rect.y / 5.2}%`, width: `${rect.width / 10}%`, height: `${rect.height / 5.2}%`, backgroundColor: color }}
            className="absolute overflow-hidden border border-white/50 p-1 text-left text-white transition-[filter] hover:z-10 hover:brightness-125 focus-visible:z-10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-white">
            {canLabel && <span className="flex h-full flex-col overflow-hidden"><span className="truncate text-[9.5px] font-semibold leading-tight">{node.name}{directory ? ' /' : ''}</span>
              <span className="mt-0.5 truncate text-[9px] text-white/75">{formatWeight(node.weight)} · {node.events}</span></span>}
          </button>;
        })}
        {!tiles.length && <p role="status" className="absolute inset-0 m-0 grid place-items-center gap-1 text-center text-[11.5px] text-fg-3">
          <MousePointerSquareDashed size={20} />
          {t("这一轮还没有可展示的文件活动。")}
        </p>}
      </div>
      <aside className="grid content-start gap-1.5 rounded-xl bg-sunken p-2.5 text-[10.5px]" aria-label={t("活动详情")}>
        <h4 className="m-0 flex items-center gap-1 text-[11px] font-semibold text-fg"><FolderOpen size={12} />{t("详情")}</h4>
        {selected ? <>
          <span className="break-all font-medium text-fg">{selected}</span>
          {selectedEvents.length ? selectedEvents.map((event: ToolActivityEvent) => <span key={event.id} className="flex items-center justify-between gap-2 text-fg-3">
            <span className="min-w-0 truncate"><i className="mr-1 inline-block size-2 rounded-sm" style={{ backgroundColor: OPERATION_COLORS[event.operation] }} />{t(OPERATION_LABELS[event.operation])} · {event.tool}</span>
            <span className="shrink-0 tabular-nums">{event.weight}</span>
          </span>) : <span className="text-fg-3">{t("这里只有目录汇总，展开后可以查看具体文件。")}</span>}
        </> : <>
          <span className="text-fg-3">{t("查看/搜索计入 Views，改/建/删计入 Diff。")}</span>
          <span className="text-fg-3">{t("面积按活动权重计算，点击目录下钻，点击文件打开。")}</span>
          {Object.entries(OPERATION_LABELS).map(([operation, label]) => <span key={operation} className="flex items-center justify-between text-fg-3">
            <span>{t(label)}</span><span className="tabular-nums">{operationCounts[operation as ActivityOperation]}</span>
          </span>)}
        </>}
      </aside>
    </div>
  </section>;
}