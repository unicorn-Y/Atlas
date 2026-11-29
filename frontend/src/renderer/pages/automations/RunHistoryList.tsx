import { localizeTable, t } from '../../services/i18n';
/** 自动化运行历史：完整列表 + 客户端分页。 */
import { useEffect, useState, type ReactNode } from 'react';
import { ChevronDown, ChevronLeft, ChevronRight, ChevronUp } from 'lucide-react';
import { relativeTime } from '../../services/api';
import { AUTOMATION_RUN_HISTORY_LIMIT, type AutomationRun } from '../../services/persistentApi';
import { cn } from '../../ui/cn';

export const RUN_STATUS: Record<string, string> = localizeTable({
  ok: '完成', completed: '完成', failed: '失败', error: '失败', skipped: '跳过', running: '运行中', cancelled: '已停止', queued: '排队中',
});

/** 每页展示的运行条数。保持紧凑，不因历史变长而撑高详情面板。 */
export const RUN_HISTORY_PAGE_SIZE = 10;

export interface RunHistoryPage {
  /** 从 0 开始的页码，已按总页数夹紧。 */
  readonly page: number;
  readonly pageCount: number;
  readonly total: number;
  /** 当前页第一条的 0-based 下标。 */
  readonly start: number;
  /** 当前页最后一条的 0-based 下标（不含）。 */
  readonly end: number;
  readonly items: AutomationRun[];
}

/**
 * 对已加载的完整运行历史做客户端分页。
 *
 * `/api/automations/{id}/runs` 目前一次最多返回 200 条且没有 offset 参数，
 * 所以这里不假装有服务端分页：先把可加载的完整历史一次装进 store，再在
 * 前端分页。页码越界时自动落到最后一页。
 */
export function paginateRuns(runs: readonly AutomationRun[], page: number, pageSize = RUN_HISTORY_PAGE_SIZE): RunHistoryPage {
  const total = runs.length;
  const size = Math.max(1, pageSize);
  const pageCount = Math.max(1, Math.ceil(total / size));
  const clamped = Math.min(Math.max(0, Math.trunc(page)), pageCount - 1);
  const start = clamped * size;
  const end = Math.min(start + size, total);
  return { page: clamped, pageCount, total, start, end, items: runs.slice(start, end) };
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

/** 运行关联会话优先取运行顶层字段，其次取 result 里的 conversation_id。 */
export function runConversationId(run: AutomationRun): string {
  const top = typeof run.conversation_id === 'string' ? run.conversation_id.trim() : '';
  if (top !== '') return top;
  const result = record(run.result);
  return typeof result.conversation_id === 'string' ? result.conversation_id.trim() : '';
}

/** 运行结果链接：兼容服务端顶层 result_url 与 result.url。 */
export function runResultUrl(run: AutomationRun): string {
  const top = typeof run.result_url === 'string' ? run.result_url.trim() : '';
  if (top !== '') return top;
  const result = record(run.result);
  return typeof result.url === 'string' ? result.url.trim() : '';
}

function runKey(run: AutomationRun, index: number): string {
  const id = run.workflow_run_id ?? run.workflow_id ?? run.run_id;
  return typeof id === 'string' && id !== '' ? id : `run-${index}`;
}

export interface RunHistoryListProps {
  readonly runs: readonly AutomationRun[];
  readonly engineStarted: boolean;
  readonly onOpenConversation: (id: string) => void;
}

/**
 * 详情面板里的运行历史。所有已加载运行都可翻阅；单条可展开详情，
 * 有会话或结果链接时可直接跳转。
 */
export function RunHistoryList({ runs, engineStarted, onOpenConversation }: RunHistoryListProps): ReactNode {
  const [page, setPage] = useState(0);
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const view = paginateRuns(runs, page);

  useEffect(() => {
    setPage((current) => Math.min(current, view.pageCount - 1));
  }, [view.pageCount]);

  const toggle = (key: string): void => {
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key); else next.add(key);
      return next;
    });
  };

  return <section className="mt-3.5 grid gap-1.5" aria-label={t("运行历史")}>
    <h3 className="m-0 text-[12.5px] font-semibold text-fg-2">{t(`运行历史`)}</h3>
    {view.total === 0 ? (
      <p className="m-0 text-[12px] text-fg-3">{engineStarted ? t("还没有运行记录") : t("引擎未接线，暂无运行记录")}</p>
    ) : <ul className="m-0 grid list-none gap-1 p-0 text-[12px]">
      {view.items.map((run, index) => {
        const key = runKey(run, view.start + index);
        const open = expanded.has(key);
        const failed = run.status === 'failed' || run.status === 'error';
        const result = record(run.result);
        const conversationId = runConversationId(run);
        const resultUrl = runResultUrl(run);
        const worktreePath = typeof result.worktree_path === 'string' ? result.worktree_path : '';
        const runId = typeof run.workflow_run_id === 'string' ? run.workflow_run_id : '';
        const text = typeof result.text === 'string' ? result.text : '';
        const stdout = typeof result.stdout === 'string' ? result.stdout : '';
        const error = typeof run.error === 'string' ? run.error : '';
        const hasDetail = runId !== '' || worktreePath !== '' || text !== '' || stdout !== '' || error !== '';
        return <li key={key} className="rounded-lg bg-sunken px-2 py-1.5 ring-1 ring-line">
          <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
            <button
              type="button"
              className="flex min-w-0 flex-1 flex-wrap items-center gap-x-2 gap-y-1 text-left"
              aria-expanded={open}
              onClick={() => { toggle(key); }}
            >
              <span className={cn('rounded-full px-1.5 py-0.5 text-[10.5px]', failed ? 'bg-danger-soft text-danger' : 'bg-raised text-fg-2')}>
                {RUN_STATUS[run.status ?? ''] ?? run.status ?? '—'}
              </span>
              <span className="tabular-nums text-fg-3">{relativeTime(run.started_at ?? (typeof run.created_at === 'string' ? run.created_at : undefined))}</span>
              {typeof run.trigger === 'string' && run.trigger !== '' && <span className="text-[10.5px] text-fg-3">{t(`触发：${run.trigger}`)}</span>}
              <span className="ml-auto inline-flex items-center gap-0.5 text-[10.5px] text-fg-3">
                {open ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                {t("详情")}
              </span>
            </button>
            {conversationId !== '' && <button type="button" className="shrink-0 text-[11px] text-brand hover:underline" onClick={() => { onOpenConversation(conversationId); }}>{t("打开关联会话")}</button>}
            {resultUrl !== '' && <a className="shrink-0 text-[11px] text-brand hover:underline" href={resultUrl} target="_blank" rel="noreferrer">{t(`打开结果链接`)}</a>}
          </div>
          {open && <div className="mt-1.5 grid gap-1 border-t border-line pt-1.5 text-[11.5px] text-fg-3">
            {runId !== '' && <p className="m-0 [overflow-wrap:anywhere]">{t(`运行 ID：${runId}`)}</p>}
            {worktreePath !== '' && <p className="m-0 [overflow-wrap:anywhere]">{t(`路径：${worktreePath}`)}{typeof result.worktree_branch === 'string' && result.worktree_branch !== '' ? ` · ${result.worktree_branch}` : ''}</p>}
            {text !== '' && <pre className="m-0 max-h-32 overflow-auto scroll-contain whitespace-pre-wrap rounded-md bg-code p-1.5 font-mono text-[11px]">{text}</pre>}
            {stdout !== '' && <pre className="m-0 max-h-32 overflow-auto scroll-contain whitespace-pre-wrap rounded-md bg-code p-1.5 font-mono text-[11px]">{stdout}</pre>}
            {error !== '' && <p className="m-0 whitespace-pre-wrap text-danger [overflow-wrap:anywhere]">{error}</p>}
            {!hasDetail && <p className="m-0">{t("这次运行没有更多详情。")}</p>}
          </div>}
        </li>;
      })}
    </ul>}
    {view.total >= AUTOMATION_RUN_HISTORY_LIMIT && <p className="m-0 text-[10.5px] text-fg-3">{t(`已加载最近 ${AUTOMATION_RUN_HISTORY_LIMIT} 条；后端单次查询上限为 ${AUTOMATION_RUN_HISTORY_LIMIT} 条。`)}</p>}
    {view.total > 0 && <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] tabular-nums text-fg-3">
      <span>{t(`${view.start + 1}–${view.end} / ${view.total} 条`)}</span>
      <div className="flex items-center gap-1.5">
        {view.pageCount > 1 && <span>{t(`第 ${view.page + 1} / ${view.pageCount} 页`)}</span>}
        <button type="button" className="btn ghost h-7 px-2 text-[11px]" aria-label={t("上一页运行记录")} disabled={view.page <= 0} onClick={() => { setPage(view.page - 1); }}>
          <ChevronLeft size={13} />{t("上一页")}
        </button>
        <button type="button" className="btn ghost h-7 px-2 text-[11px]" aria-label={t("下一页运行记录")} disabled={view.page >= view.pageCount - 1} onClick={() => { setPage(view.page + 1); }}>
          {t("下一页")}<ChevronRight size={13} />
        </button>
      </div>
    </div>}
  </section>;
}
