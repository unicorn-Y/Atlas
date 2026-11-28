/**
 * Statistics view entry: scrolling table, totals, and footer controls.
 *
 * This component is props-in only: the snapshot comes from `stats-projection`
 * (a read-only projection of the Inspector's existing session props), and it
 * never fetches, subscribes to runtime events, or pages history.
 */

import { t } from '../../services/i18n';
import { useEffect, useMemo, useState, type ReactElement } from 'react';
import { Activity } from 'lucide-react';
import type { StatsSnapshot } from './stats-contract';
import { aggregateModelUsage, aggregateTotals, type StatsTotals } from './stats-aggregate';
import { DASH, formatTokens } from './stats-format';
import { isNumber } from './stats-usage';
import {
  EMPTY_STEP_VIEW, StatsTable, createViewState, defaultTurnOpen, isTimeRunning, type StepViewState, type ViewState,
} from './StatsTable';
import { cn } from '../../ui/cn';

/** Props of the Statistics view; every value comes from renderer props already in hand. */
export interface StatsViewProps {
  /** Aggregated turns and step count produced by `projectStats`. */
  readonly snapshot: StatsSnapshot;
  /** Whole-session totals when a wider projection exists; otherwise window totals are computed. */
  readonly totals?: StatsTotals | null;
  /** Fixed clock for tests or screenshots; the view ticks once a second while a row runs. */
  readonly now?: number;
  /** Extra classes for the Inspector host. */
  readonly className?: string;
  /** Empty-state copy override. */
  readonly emptyTitle?: string;
  readonly emptyBody?: string;
}

/** One footer toggle button. */
function Toggle({ label, pressed, onClick, title }: {
  readonly label: string;
  readonly pressed: boolean;
  readonly onClick: () => void;
  readonly title?: string;
}): ReactElement {
  return (
    <button
      type="button"
      aria-pressed={pressed}
      title={title}
      onClick={onClick}
      className={cn(
        'rounded-md px-2 py-1 text-[11px] transition-colors',
        pressed ? 'bg-brand-soft text-brand' : 'text-fg-3 hover:bg-hover hover:text-fg',
      )}
    >
      {label}
    </button>
  );
}

/**
 * Render the Statistics table of the current conversation.
 * @param props - projected snapshot, optional whole-session totals, and host classes.
 * @returns the scrolling table, its empty state, and the footer controls.
 */
export function StatsView(props: StatsViewProps): ReactElement {
  const { snapshot, totals: fullTotals = null, now, className, emptyTitle, emptyBody } = props;
  const turns = snapshot.turns;
  const latestTurn = turns.at(-1)?.turn ?? null;
  const [view, setView] = useState<ViewState>(createViewState);
  const [clock, setClock] = useState(() => now ?? Date.now());
  const hasRunning = turns.some(turn =>
    isTimeRunning(turn) || turn.steps.some(step => isTimeRunning(step)));
  useEffect(() => {
    setClock(now ?? Date.now());
  }, [now]);
  useEffect(() => {
    if (!hasRunning) return undefined;
    const timer = setInterval(() => { setClock(now ?? Date.now()); }, 1000);
    return () => { clearInterval(timer); };
  }, [hasRunning, now]);

  const isTurnOpen = (turnNumber: number): boolean =>
    view.openTurns[turnNumber] ?? defaultTurnOpen(view.mode, turnNumber, latestTurn);
  const allOpen = turns.length > 0 && turns.every(turn => isTurnOpen(turn.turn));
  const toggleTurn = (turnNumber: number): void => {
    setView((current) => {
      const open = current.openTurns[turnNumber]
        ?? defaultTurnOpen(current.mode, turnNumber, latestTurn);
      return { ...current, openTurns: { ...current.openTurns, [turnNumber]: !open } };
    });
  };
  const toggleAllTurns = (): void => {
    setView(current => ({ ...current, openTurns: {}, mode: allOpen ? 'none' : 'all' }));
  };
  const toggleStepDetail = (turnNumber: number, stepNumber: number): void => {
    setView((current) => {
      const state = current.stepViews[turnNumber] ?? EMPTY_STEP_VIEW;
      const open = { ...(state.open ?? {}) };
      open[stepNumber] = open[stepNumber] !== true;
      return {
        ...current,
        stepViews: { ...current.stepViews, [turnNumber]: { ...state, open } },
      };
    });
  };
  const patchStepView = (turnNumber: number, patch: Partial<StepViewState>): void => {
    setView((current) => {
      const state = current.stepViews[turnNumber] ?? EMPTY_STEP_VIEW;
      return {
        ...current,
        stepViews: { ...current.stepViews, [turnNumber]: { ...state, ...patch } },
      };
    });
  };

  const totals = view.showTotals && turns.length > 0
    ? fullTotals ?? aggregateTotals(turns)
    : null;
  const modelUsage = useMemo(() => aggregateModelUsage(turns), [turns]);

  return (
    <div className={cn('flex h-full min-h-0 flex-col gap-2', className)} data-conversation-composer-overlay="">
      <div className="min-h-0 flex-1 overflow-auto rounded-xl card-surface" role="region" aria-label={t("会话统计")} tabIndex={0}>
        {turns.length === 0 ? (
          <div className="grid place-items-center gap-2 px-6 py-14 text-center">
            <Activity size={22} className="text-fg-3" aria-hidden="true" />
            <p className="m-0 text-[13px] font-medium text-fg-2">{emptyTitle ?? t("还没有可统计的数据")}</p>
            <p className="m-0 max-w-sm text-[11.5px] leading-[1.6] text-fg-3">
              {emptyBody ?? t("发出一个任务后，每一轮的上下文、耗时和工具开销会出现在这里；没有记录的数值显示为 —。")}
            </p>
          </div>
        ) : (
          <StatsTable
            turns={turns}
            totals={totals}
            fullTotals={fullTotals !== null}
            view={view}
            now={clock}
            isTurnOpen={isTurnOpen}
            onToggleTurn={toggleTurn}
            onToggleStep={toggleStepDetail}
            onControlStep={patchStepView}
          />
        )}
      </div>
      {modelUsage.length === 0 ? null : (
        <section aria-label={t("按模型汇总")} className="rounded-xl card-surface px-2.5 py-2">
          <div className="mb-1 text-[10.5px] font-medium text-fg-3">{t(`按模型汇总`)}</div>
          <div className="flex flex-wrap gap-1.5">
            {modelUsage.map(item => (
              <span key={`${item.provider ?? ''}:${item.model}`} className="inline-flex flex-wrap items-center gap-1 rounded-md bg-sunken px-1.5 py-1 text-[10.5px] text-fg-2">
                <b className="font-medium text-fg">{item.model}</b>
                {item.provider === null ? null : <span className="text-fg-3">{item.provider}</span>}
                <span>{t(`· ${item.steps} 次 · 输入 ${item.inputTokens === null ? DASH : formatTokens(item.inputTokens)} · 输出 ${item.outputTokens === null ? DASH : formatTokens(item.outputTokens)} · 缓存 ${item.cacheReadTokens === null ? DASH : formatTokens(item.cacheReadTokens)}`)}</span>
              </span>
            ))}
          </div>
        </section>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-[10.5px] text-fg-3" aria-live="polite">
          {t(`${turns.length} 轮 · ${snapshot.stepCount} 步${isNumber(totals?.wall) ? ` · 墙钟 ${Math.round((totals?.wall ?? 0) / 1000)} 秒` : ''}`)}
        </span>
        <div className="flex flex-wrap items-center gap-0.5">
          <Toggle label={t("合计")} pressed={view.showTotals} onClick={() => { setView(previous => ({ ...previous, showTotals: !previous.showTotals })); }} title={t("在表格底部显示汇总行")} />
          <Toggle label={t("事件行")} pressed={view.showEvents} onClick={() => { setView(previous => ({ ...previous, showEvents: !previous.showEvents })); }} title={t("显示压缩、请求头等非步骤事件")} />
          <Toggle label={t("上下文变化")} pressed={view.showContextDelta} onClick={() => { setView(previous => ({ ...previous, showContextDelta: !previous.showContextDelta })); }} title={t("显示每一步相对上一步的上下文增减")} />
          <span className="mx-1 h-4 w-px bg-line" aria-hidden="true" />
          <Toggle label={t("最新")} pressed={view.contextMode === 'latest'} onClick={() => { setView(previous => ({ ...previous, contextMode: 'latest' })); }} title={t("上下文列显示本轮最后一次测得的提示词大小")} />
          <Toggle label={t("累计")} pressed={view.contextMode === 'cumulative'} onClick={() => { setView(previous => ({ ...previous, contextMode: 'cumulative' })); }} title={t("上下文列显示本轮各步骤提示词大小之和")} />
          <span className="mx-1 h-4 w-px bg-line" aria-hidden="true" />
          <button
            type="button"
            disabled={turns.length === 0}
            onClick={toggleAllTurns}
            className="rounded-md px-2 py-1 text-[11px] text-fg-2 hover:bg-hover hover:text-fg disabled:opacity-40"
          >
            {allOpen ? t("全部收起") : t("全部展开")}
          </button>
        </div>
      </div>
    </div>
  );
}