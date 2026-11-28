import { localizeTable, t } from '../../services/i18n';
/**
 * Statistics table for one conversation: per-turn aggregates, expandable step
 * rows, the time-composition bars, and the per-step tool-call detail.
 *
 * Ported from the DeepSeek harness StatsTable with Tailwind utilities and
 * Chinese copy; the row builders stay pure functions of their props.
 */

import { Fragment, type ReactNode } from 'react';
import { ChevronDown, ChevronRight } from 'lucide-react';
import type {
  StatsCall, StatsCompactionMetrics, StatsEventKind, StatsEventMetrics, StatsStepMetrics,
  StatsToolCount, StatsTurnMetrics,
} from './stats-contract';
import {
  DASH, barShare, formatChars, formatClock, formatDateTime, formatDateTimeShort, formatDateTimeMs,
  formatMs, formatPercent, formatStepClock, formatTokens, formatTokensDelta, formatTokensShort, formatTps,
} from './stats-format';
import { turnContext, type ContextMode, type StatsTotals } from './stats-aggregate';
import { isNumber } from './stats-usage';
import { CALL_LIMIT } from './stats-fold';
import { cn } from '../../ui/cn';

/** Steps one turn renders before the "show all" control appears. */
const STEP_LIMIT = 24;
/** Ignore sub-second idles when showing the gap since the previous step. */
const STEP_GAP_MIN_MS = 1_000;
/** Lines one code block renders before the line-cap notice. */
const CODE_LINE_LIMIT = 400;
/** Numeric columns in table order. */
export const COLUMNS = ['context', 'output', 'cache', 'ttft', 'model', 'tps', 'tool'] as const;

/** One numeric column name. */
type NumericColumn = typeof COLUMNS[number];

/** Column count of the scope, prompt, did, numeric, and time columns. */
const TOTAL_COLUMNS = COLUMNS.length + 4;

/** Chinese headers for the numeric columns. */
const COLUMN_LABELS: Readonly<Record<NumericColumn, string>> = localizeTable({
  context: '上下文',
  output: '输出',
  cache: '缓存命中',
  ttft: '首字',
  model: '模型耗时',
  tps: '速度',
  tool: '工具',
});

/** Header tooltips explaining each column's source. */
const COLUMN_TITLES: Readonly<Record<NumericColumn, string>> = localizeTable({
  context: '本轮最后一次测得的提示词 token 数',
  output: '模型报告的生成 token 数',
  cache: '缓存读取 token 数 / 提示词 token 数',
  ttft: '从发出请求到第一个 token 的时间',
  model: '一次模型请求从开始到完成的墙钟时间',
  tps: '输出 token 数 / 生成耗时',
  tool: '工具调用从发起到拿到结果的耗时之和',
});

/** Fixed palette indexes for tools that keep one tone across sessions. */
const TOOL_TONES: Readonly<Record<string, number>> = {
  read: 0,
  read_file: 0,
  glob: 1,
  grep: 1,
  search_files: 1,
  edit: 2,
  edit_file: 2,
  write: 2,
  write_file: 2,
  apply_patch: 2,
  patch: 2,
  pwsh: 4,
  shell: 4,
  bash: 4,
  terminal: 4,
  web_fetch: 5,
  web_search: 5,
  ask_user_question: 3,
  todo_write: 7,
  subagent: 5,
  subagent_fork: 5,
};

/** Tone classes, one per palette index; text colour also colours the tone dot. */
const TONE_CLASSES: readonly string[] = [
  'text-brand',
  'text-ok',
  'text-warn',
  'text-[#7c8ca3]',
  'text-danger',
  'text-[#a77bd6]',
  'text-[#4fb3bf]',
  'text-fg-2',
];

/** Index of the tool tone for one call name; unknown names hash to a stable tone. */
function toneIndex(name: string | null): number {
  if (name === null) return 7;
  const fixed = TOOL_TONES[name];
  if (fixed !== undefined) return fixed;
  let hash = 0;
  for (let index = 0; index < name.length; index += 1) {
    hash = (hash * 31 + name.charCodeAt(index)) % 9973;
  }
  return hash % TONE_CLASSES.length;
}

/** Colour class carrying the tool tone for one call name. */
function toneClass(name: string | null): string {
  return TONE_CLASSES[toneIndex(name)] ?? 'text-fg-2';
}

/** Open/closed default for turns the user never toggled explicitly. */
type ViewMode = 'newest' | 'all' | 'none';

/** Step-list presentation of one turn: newest slice or all steps, plus filters. */
export interface StepViewState {
  readonly mode?: 'tail' | 'all';
  readonly filter?: string | null;
  readonly open?: Readonly<Record<number, boolean>>;
}

/** Component-local table state: turn folds and per-turn step state. */
export interface ViewState {
  readonly mode: ViewMode;
  readonly openTurns: Readonly<Record<number, boolean>>;
  readonly stepViews: Readonly<Record<number, StepViewState>>;
  readonly showTotals: boolean;
  readonly showEvents: boolean;
  readonly showContextDelta: boolean;
  readonly contextMode: ContextMode;
}

/** Fields both row kinds expose to the numeric column helpers. */
interface MetricsValues {
  readonly context: number | null;
  readonly output: number | null;
  readonly cacheHit: number | null;
  readonly ttft: number | null;
  readonly model: number | null;
  readonly tps: number | null;
  readonly tool: number | null;
  readonly cacheRead: number | null;
  readonly cacheWrite: number | null;
  /** Weighted prompt denominator of a turn's cache rate; step rows use `context`. */
  readonly cacheContext?: number | null;
  readonly ttftPending?: number;
  readonly modelPending?: number;
  readonly toolPending?: number;
}

/** Fields the scope markers read from a turn or step row. */
interface ScopeState {
  readonly running: boolean;
  readonly interrupted: boolean;
  readonly aborted: boolean;
  readonly retries: number;
  readonly cacheHit: number | null;
}

/** Fields the time-composition bar reads from a turn or step row. */
interface TimeState {
  readonly running: boolean;
  readonly startTime: number | null;
  readonly wall: number | null;
  readonly ttft: number | null;
  readonly model: number | null;
  readonly tool: number | null;
  /** Non-overlapping union of the paired tool calls; the bar prefers it over `tool`. */
  readonly toolWall: number | null;
}

/** Text and tooltip of one numeric cell. */
interface CellText {
  readonly text: string;
  readonly title: string;
}

/** One numeric cell with its column name. */
interface MetricCell extends CellText {
  readonly name: NumericColumn;
}

/** A tool-name plus target group shown in the step's did column. */
interface CallGroup {
  readonly key: string;
  readonly name: string | null;
  readonly hint: string | null;
  readonly calls: readonly StatsCall[];
}

/** Table state shared by one turn's rendered rows. */
interface TurnRowsOptions {
  readonly turn: StatsTurnMetrics;
  readonly now: number;
  readonly open: boolean;
  readonly state: StepViewState;
  readonly turnScale: number;
  readonly contextMode: ContextMode;
  readonly showEvents: boolean;
  readonly showContextDelta: boolean;
  readonly contextDelta: number | null;
  readonly onToggle: () => void;
  readonly onToggleDetail: (stepNumber: number) => void;
  readonly onControl: (patch: Partial<StepViewState>) => void;
}

/** Row state of one turn's step rows (no turn header fields). */
interface StepRowsOptions {
  readonly turn: StatsTurnMetrics;
  readonly now: number;
  readonly state: StepViewState;
  readonly showEvents: boolean;
  readonly showContextDelta: boolean;
  readonly onToggleDetail: (stepNumber: number) => void;
  readonly onControl: (patch: Partial<StepViewState>) => void;
}

/** Empty per-turn step state, shared so unexpanded turns allocate nothing. */
export const EMPTY_STEP_VIEW: StepViewState = {};

/** Whether a row is running with no measured wall time yet. */
export function isTimeRunning(value: TimeState): boolean {
  return value.running && !isNumber(value.wall) && isNumber(value.startTime);
}

/** Measured span; a running row falls back to the elapsed time at `now`. */
export function totalSpan(value: TimeState, now: number): number | null {
  if (isNumber(value.wall)) return value.wall;
  if (isNumber(value.startTime) && value.running) return Math.max(0, now - value.startTime);
  return null;
}

/** Default fold state of a turn the user never toggled. */
export function defaultTurnOpen(mode: ViewMode, turnNumber: number, latestTurn: number | null): boolean {
  if (mode === 'all') return true;
  if (mode === 'none') return false;
  return turnNumber === latestTurn;
}

/** Fresh table state: follow the newest turn's open default. */
export function createViewState(): ViewState {
  return { mode: 'newest', openTurns: {}, stepViews: {}, showTotals: false, showEvents: false, showContextDelta: false, contextMode: 'latest' };
}

/** Split a text block into lines; an empty string has no lines. */
function splitLines(text: string): readonly string[] {
  return text === '' ? [] : text.split('\n');
}

/** Readable argument body: parse and indent JSON by two spaces, or keep the text verbatim. */
function prettyArguments(args: string): string {
  try {
    const parsed: unknown = JSON.parse(args);
    return JSON.stringify(parsed, null, 2);
  } catch {
    // Model-produced arguments are not always JSON; show them verbatim.
    return args;
  }
}

/** Code block: monospaced lines, capped at CODE_LINE_LIMIT rows. */
function CodeBlock({ text, wrap = true }: { readonly text: string; readonly wrap?: boolean }): ReactNode {
  const lines = splitLines(text);
  const shown = lines.length > CODE_LINE_LIMIT ? lines.slice(0, CODE_LINE_LIMIT) : lines;
  return (
    <pre className={cn('m-0 max-h-64 overflow-auto rounded-lg bg-sunken p-2 font-mono text-[10.5px] leading-[1.5] text-fg-2', wrap && 'whitespace-pre-wrap break-words')}>
      {shown.join('\n')}
      {shown.length < lines.length ? t(`\n… 只显示前 ${formatTokens(shown.length)} / ${formatTokens(lines.length)} 行`) : ''}
    </pre>
  );
}

/** Body of one tool call: raw arguments, a before/after pair, or result text. */
function callBody(call: StatsCall): ReactNode {
  if (call.name === 'edit' || call.name === 'write' || call.name === 'apply_patch' || call.name === 'patch' || call.name === 'write_file' || call.name === 'edit_file') {
    if (call.before !== null || call.after !== null) {
      return (
        <div className="mt-1 grid gap-1">
          <span className="text-[10.5px] text-fg-3">{t(`改动`)}</span>
          {call.before === null ? null : <CodeBlock text={call.before} />}
          {call.after === null ? null : <CodeBlock text={call.after} />}
        </div>
      );
    }
  }
  if (call.text === null) {
    return <div className="mt-1 text-[11px] text-fg-3">{t(`没有记录结果正文`)}</div>;
  }
  return (
    <div className="mt-1 grid gap-1">
      {call.truncated ? <span className="text-[10.5px] text-fg-3">{t(`结果过长，只保留 ${formatTokens(call.text.length)} 字符`)}</span> : null}
      <CodeBlock text={call.text} />
    </div>
  );
}

/** One tool call's block: head metadata plus the body. */
function CallBlock({ call }: { readonly call: StatsCall }): ReactNode {
  const meta: string[] = [];
  if (isNumber(call.chars)) meta.push(`${formatTokens(call.chars)} 字符`);
  if (isNumber(call.lines)) meta.push(`${formatTokens(call.lines)} 行`);
  if (isNumber(call.ms)) meta.push(formatMs(call.ms));
  return (
    <div className="rounded-lg border border-line p-2">
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-[11px]">
        <span className={cn('font-mono font-medium', toneClass(call.name))}>{call.name ?? '?'}</span>
        {call.hint === null ? null : <span className="min-w-0 truncate text-fg-3">{call.hint}</span>}
        {meta.length === 0 ? null : <span className="text-fg-3">{` · ${meta.join(' · ')}`}</span>}
        {call.error ? <span className="rounded bg-danger-soft px-1.5 py-0.5 text-[10px] text-danger">{t(`失败`)}</span> : null}
      </div>
      {call.args === null ? null : <details className="mt-1 text-[10.5px] text-fg-3">
        <summary className="cursor-pointer select-none">{t(`原始参数`)}</summary>
        <CodeBlock text={prettyArguments(call.args)} />
      </details>}
      {callBody(call)}
    </div>
  );
}

/** Scope markers: running/interrupted/unsettled, retries, and cache misses. */
function scopeMarkers(value: ScopeState): ReactNode {
  return (
    <Fragment>
      {value.running ? <span className="ml-1 rounded bg-brand-soft px-1 py-0.5 text-[10px] text-brand">{t(`进行中`)}</span> : null}
      {!value.running && value.interrupted
        ? <span className="ml-1 rounded bg-warn-soft px-1 py-0.5 text-[10px] text-warn">{t(`被中断`)}</span>
        : null}
      {!value.running && !value.interrupted && value.aborted
        ? <span className="ml-1 rounded bg-sunken px-1 py-0.5 text-[10px] text-fg-3" title={t("这轮结束了，但没有收到最终回答")}>{t(`未结算`)}</span>
        : null}
      {value.retries > 0
        ? <span className="ml-1 rounded bg-warn-soft px-1 py-0.5 text-[10px] text-warn">{t(`重试 ${value.retries} 次`)}</span>
        : null}
      {isNumber(value.cacheHit) && value.cacheHit < 0.5
        ? <span className="ml-1 rounded bg-warn-soft px-1 py-0.5 text-[10px] text-warn" title={t("缓存命中低于 50%，提示词大部分重新计费")}>{t(`缓存偏低`)}</span>
        : null}
    </Fragment>
  );
}

/** Tool pill with its tone dot and call count. */
function ToolPill({ item }: { readonly item: StatsToolCount }): ReactNode {
  return (
    <span className="inline-flex items-center gap-1 rounded-md bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-2" title={t(`${item.name} 调用 ${item.count} 次`)}>
      <span className={cn('size-1.5 shrink-0 rounded-full bg-current', toneClass(item.name))} />
      {`${item.name} ×${item.count}`}
    </span>
  );
}

/** Turn tool composition bar: one growing segment per tool, ordered by count. */
function MixBar({ tools }: { readonly tools: readonly StatsToolCount[] }): ReactNode {
  return (
    <div className="mt-1 flex h-1 overflow-hidden rounded-full bg-sunken">
      {tools.map(item => (
        <span
          key={item.name}
          className={cn('bg-current', toneClass(item.name))}
          style={{ flexGrow: item.count }}
        />
      ))}
    </div>
  );
}

/** Tool output summary shown after a call group in the did column. */
function toolStat(name: string, calls: readonly StatsCall[]): ReactNode {
  if (name === 'read' || name === 'read_file') {
    const lines = calls.reduce((sum, call) => sum + (isNumber(call.lines) ? call.lines : 0), 0);
    if (lines <= 0) return null;
    return <span className="text-fg-3">{t(` · ${formatTokens(lines)} 行`)}</span>;
  }
  if (name === 'edit' || name === 'write' || name === 'apply_patch' || name === 'patch' || name === 'write_file' || name === 'edit_file') {
    const added = calls.reduce((sum, call) => sum + (isNumber(call.added) ? call.added : 0), 0);
    const removed = calls.reduce((sum, call) => sum + (isNumber(call.removed) ? call.removed : 0), 0);
    if (added === 0 && removed === 0) return null;
    return (
      <span>
        {added > 0 ? <span className="text-ok">{` +${formatTokens(added)}`}</span> : null}
        {removed > 0 ? <span className="text-danger">{` −${formatTokens(removed)}`}</span> : null}
      </span>
    );
  }
  const chars = calls.reduce((sum, call) => sum + (isNumber(call.chars) ? call.chars : 0), 0);
  return chars > 0 ? <span className="text-fg-3">{` · ${formatChars(chars)}`}</span> : null;
}

/** Group calls by tool name and target so `×2` means one target twice. */
function callGroups(calls: readonly StatsCall[]): readonly CallGroup[] {
  const groups = new Map<string, { key: string; name: string | null; hint: string | null; calls: StatsCall[] }>();
  for (const call of calls) {
    const key = `${call.name ?? ''}\u0000${call.hint ?? ''}`;
    const group = groups.get(key);
    if (group === undefined) {
      groups.set(key, { key, name: call.name, hint: call.hint, calls: [call] });
    } else {
      group.calls.push(call);
    }
  }
  return [...groups.values()];
}

/** Gap between one step's start and the previous step's end. */
function stepGaps(turn: StatsTurnMetrics): ReadonlyMap<number, number> {
  const gaps = new Map<number, number>();
  let previousEnd: number | null = null;
  for (const step of turn.steps) {
    const startTime = step.startTime;
    if (isNumber(previousEnd) && isNumber(startTime) && startTime > previousEnd) {
      gaps.set(step.step, startTime - previousEnd);
    }
    if (isNumber(step.endTime)) previousEnd = step.endTime;
  }
  return gaps;
}

/** Context change of each step against the previous measured step in its turn. */
function contextDeltas(turn: StatsTurnMetrics): ReadonlyMap<number, number> {
  const deltas = new Map<number, number>();
  let previous: number | null = null;
  for (const step of turn.steps) {
    if (!isNumber(step.context)) continue;
    if (isNumber(previous) && step.context !== previous) deltas.set(step.step, step.context - previous);
    previous = step.context;
  }
  return deltas;
}

/** Step slice shown for one turn: filtered pool, then the newest STEP_LIMIT. */
function stepsOf(
  turn: StatsTurnMetrics,
  state: StepViewState,
): { readonly pool: readonly StatsStepMetrics[]; readonly shown: readonly StatsStepMetrics[] } {
  const filter = state.filter ?? null;
  const pool = filter === null
    ? turn.steps
    : turn.steps.filter(step => step.tools.some(item => item.name === filter));
  const shown = state.mode === 'all' ? pool : pool.slice(-STEP_LIMIT);
  return { pool, shown };
}

/** One table cell holding a formatted number plus the tooltip for its source. */
function metricCell(
  value: number | null,
  format: (input: number | null) => string,
  pending: number | undefined,
): CellText {
  if (!isNumber(value)) return { text: DASH, title: t("事件流没有记录这个值") };
  const text = format(value);
  if (pending === undefined || pending <= 0) return { text, title: '' };
  return { text: `≥ ${text}`, title: t(`有 ${pending} 个步骤未结算，显示的是下限`) };
}

/** Reading of one numeric column; turn and step rows share it. */
const COLUMN_READ: Readonly<Record<NumericColumn, (value: MetricsValues) => number | null>> = {
  context: value => value.context,
  output: value => value.output,
  cache: value => value.cacheHit,
  ttft: value => value.ttft,
  model: value => value.model,
  tps: value => value.tps,
  tool: value => value.tool,
};

/** Formatting of one numeric column. */
const COLUMN_FORMAT: Readonly<Record<NumericColumn, (value: number | null) => string>> = {
  context: formatTokensShort,
  output: formatTokensShort,
  cache: formatPercent,
  ttft: formatMs,
  model: formatMs,
  tps: formatTps,
  tool: formatMs,
};

/** Unsettled calls that make a measured duration a lower bound. */
const COLUMN_PARTIAL: Readonly<
  Partial<Record<NumericColumn, (value: MetricsValues) => number | undefined>>
> = {
  ttft: value => value.ttftPending,
  model: value => value.modelPending,
  tool: value => value.toolPending,
};

/** Source breakdown of a cell that has one, replacing the formula tooltip. */
const COLUMN_DETAIL: Readonly<
  Partial<Record<NumericColumn, (value: MetricsValues) => string>>
> = localizeTable({
  cache: (value) => {
    if (!isNumber(value.cacheHit)) return '';
    // A row without a recorded breakdown keeps the column's formula explanation.
    if (!isNumber(value.cacheRead) && !isNumber(value.cacheWrite)) return COLUMN_TITLES.cache;
    const read = value.cacheRead ?? 0;
    const write = value.cacheWrite ?? 0;
    const context = isNumber(value.cacheContext)
      ? value.cacheContext
      : isNumber(value.context) ? value.context : read + write;
    const input = Math.max(0, context - read - write);
    return t(`缓存读取 ${formatTokens(read)} · 未缓存输入 ${formatTokens(input)} · 缓存写入 ${formatTokens(write)}`);
  },
});

/** All numeric cells of one row, in table order. */
function metricsCells(value: MetricsValues): readonly MetricCell[] {
  return COLUMNS.map((name) => {
    const partial = COLUMN_PARTIAL[name];
    const cell = metricCell(
      COLUMN_READ[name](value),
      COLUMN_FORMAT[name],
      partial === undefined ? undefined : partial(value),
    );
    const detail = COLUMN_DETAIL[name];
    if (detail === undefined) return { name, ...cell };
    const title = detail(value);
    return { name, text: cell.text, title: title === '' ? cell.title : title };
  });
}

/** Numeric cells after the context column. */
function MetricCells({ cells }: { readonly cells: readonly MetricCell[] }): ReactNode {
  return (
    <Fragment>
      {cells.slice(1).map(cell => (
        <td key={cell.name} className="border-b border-line px-1.5 py-1 text-right align-top" title={cell.title === '' ? undefined : cell.title}>
          {cell.text}
        </td>
      ))}
    </Fragment>
  );
}

/** Context column: the last measured prompt size of the row. */
function ContextCell({ value, delta = null }: { readonly value: number | null; readonly delta?: number | null }): ReactNode {
  return (
    <td className="border-b border-line px-1.5 py-1 text-right align-top">
      <span className="tabular-nums">{formatTokensShort(value)}</span>
      {isNumber(delta) && delta !== 0
        ? <span className={cn('ml-1 text-[10px]', delta > 0 ? 'text-warn' : 'text-ok')}>{formatTokensDelta(delta)}</span>
        : null}
    </td>
  );
}

/** Time-composition cell: four stacked segments plus the measured total. */
function TimeCell({ value, scale, gap, now }: {
  readonly value: TimeState;
  readonly scale: number;
  readonly gap: number | undefined;
  readonly now: number;
}): ReactNode {
  const total = totalSpan(value, now);
  if (total === null || total <= 0) {
    return <td className="border-b border-line px-1.5 py-1 text-right align-top" title={t("事件流没有记录这个值")}>{DASH}</td>;
  }
  const running = isTimeRunning(value);
  const ttft = isNumber(value.ttft) ? Math.min(value.ttft, total) : 0;
  const model = isNumber(value.model) ? Math.min(value.model, total) : ttft;
  // The bar shows the non-overlapping tool span, not the sum the tool column shows.
  const toolSpan = isNumber(value.toolWall) ? value.toolWall : value.tool;
  const tool = isNumber(toolSpan) ? Math.min(toolSpan, total) : 0;
  const decode = Math.max(0, model - ttft);
  const rest = Math.max(0, total - model - tool);
  const share = barShare(total, scale);
  const parts = [
    `首字 ${formatMs(ttft)}`,
    `生成 ${formatMs(decode)}`,
    `工具 ${formatMs(tool)}`,
    `其余 ${formatMs(rest)}`,
    `总墙钟 ${formatMs(total)}`,
  ];
  if (isNumber(value.startTime)) parts.unshift(`开始 ${formatClock(value.startTime)}`);
  if (gap !== undefined && gap > 0) parts.push(`间隔 ${formatMs(gap)}`);
  if (running) parts.push('进行中');
  return (
    <td className="border-b border-line px-1.5 py-1 text-right align-top" title={parts.join(' · ')}>
      <div className="flex flex-col items-end gap-0.5">
        <div className="h-1.5 w-16 overflow-hidden rounded-full bg-sunken">
          <div className="flex h-full rounded-full" style={{ width: `${Math.round(share * 100)}%` }}>
            {ttft > 0 ? <span className="h-full bg-brand" style={{ flexGrow: ttft, flexBasis: 0 }} /> : null}
            {decode > 0 ? <span className="h-full bg-ok" style={{ flexGrow: decode, flexBasis: 0 }} /> : null}
            {tool > 0 ? <span className="h-full bg-warn" style={{ flexGrow: tool, flexBasis: 0 }} /> : null}
            {rest > 0 ? <span className="h-full bg-line" style={{ flexGrow: rest, flexBasis: 0 }} /> : null}
          </div>
        </div>
        <span className={cn('tabular-nums text-[10.5px]', running ? 'text-brand' : 'text-fg-2')}>
          {running ? `≥ ${formatMs(total)}` : formatMs(total)}
        </span>
      </div>
    </td>
  );
}

/** Props of the totals row. */
interface TotalsRowProps {
  readonly totals: StatsTotals;
  readonly full: boolean;
  readonly now: number;
}

/** Bottom row summing the turns loaded in the current window. */
export function TotalsRow({ totals, full, now }: TotalsRowProps): ReactNode {
  const cells = metricsCells(totals);
  const value: TimeState = {
    running: false,
    startTime: null,
    wall: totals.wall,
    ttft: totals.ttft,
    model: totals.model,
    tool: totals.tool,
    toolWall: totals.toolWall,
  };
  return (
    <tr className="bg-sunken/60 font-medium text-fg-2" title={full ? '整个会话的合计' : '当前窗口内已加载轮次的合计'}>
      <td colSpan={2} className="border-t border-line px-2 py-1.5">
        <span className="text-fg">{full ? t("会话合计") : t("窗口合计")}</span>
        <span className="text-fg-3">{t(` · ${totals.turnCount} 轮 / ${totals.stepCount} 步`)}</span>
      </td>
      <td className="border-t border-line px-1.5 py-1.5" />
      <ContextCell value={totals.context} />
      <MetricCells cells={cells} />
      <TimeCell value={value} scale={totals.wall ?? 0} gap={undefined} now={now} />
    </tr>
  );
}

/** Step did column: tool calls grouped by name and target, with output sizes. */
function answerPreview(answer: string | null): ReactNode {
  if (answer === null) return null;
  const line = answer.split('\n').find(part => part.trim() !== '') ?? '';
  if (line.trim() === '') return null;
  return <span className="text-fg-3" title={answer}>{` · ${line.trim()}`}</span>;
}

function stepDidCell(step: StatsStepMetrics): ReactNode {
  const nodes: ReactNode[] = [];
  if (step.toolErrors > 0) {
    nodes.push(
      <span key="failed" className="rounded bg-danger-soft px-1 py-0.5 text-[10px] text-danger" title={t(`${step.toolErrors} 个工具调用失败`)}>
        {t(`失败 ${step.toolErrors}`)}
      </span>,
    );
  }
  if (step.tools.length === 0) {
    const label = step.running ? '正在处理' : step.aborted ? '未完成' : '已回答';
    nodes.push(<span key="text">{label}</span>);
    nodes.push(<Fragment key="answer">{answerPreview(step.answer)}</Fragment>);
    return <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top"><span className="line-clamp-2 break-words text-fg-2">{nodes}</span></td>;
  }
  const groups = callGroups(step.calls);
  const shown = groups.slice(0, 3);
  let shownCalls = 0;
  shown.forEach((group, index) => {
    shownCalls += group.calls.length;
    if (index > 0) nodes.push(<span key={`sep:${group.key}`} className="mx-1 text-fg-3">·</span>);
    nodes.push(
      <span key={`name:${group.key}`} className={cn('font-mono font-medium', toneClass(group.name))}>
        {group.name ?? '?'}
      </span>,
    );
    if (group.calls.length > 1) {
      nodes.push(<span key={`count:${group.key}`} className="ml-0.5 rounded bg-sunken px-1 text-[10px] text-fg-3">{`×${group.calls.length}`}</span>);
    }
    if (group.hint !== null) {
      nodes.push(<span key={`hint:${group.key}`} className="ml-1 break-all text-fg-3">{group.hint}</span>);
    }
    if (group.name !== null) {
      nodes.push(<Fragment key={`stat:${group.key}`}>{toolStat(group.name, group.calls)}</Fragment>);
    }
  });
  const totalCalls = step.tools.reduce((sum, item) => sum + item.count, 0);
  if (totalCalls > shownCalls) {
    nodes.push(<span key="more" className="text-fg-3">{t(` 还有 ${totalCalls - shownCalls} 个`)}</span>);
  }
  return <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top"><span className="line-clamp-2 break-words text-fg-2">{nodes}</span></td>;
}

/** Turn did column: tool pills, composition bar, and total tool output. */
function turnDidCell(turn: StatsTurnMetrics): ReactNode {
  if (turn.tools.length === 0) {
    const label = turn.running ? '正在处理' : turn.aborted ? '未完成' : '已回答';
    return (
      <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top" title={turn.answer ?? undefined}>
        <span className="line-clamp-2 break-words text-fg-2">{label}{answerPreview(turn.answer)}</span>
      </td>
    );
  }
  const totalCalls = turn.tools.reduce((sum, item) => sum + item.count, 0);
  const shown = turn.tools.slice(0, 3);
  const title = `${totalCalls} 次工具调用：${turn.tools.map(item => `${item.name} ×${item.count}`).join(' · ')}`;
  return (
    <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top" title={title}>
      <div className="flex flex-wrap gap-1">
        {turn.toolErrors > 0 ? (
          <span className="rounded bg-danger-soft px-1 py-0.5 text-[10px] text-danger" title={t(`${turn.toolErrors} 个工具调用失败`)}>
            {t(`失败 ${turn.toolErrors}`)}
          </span>
        ) : null}
        {shown.map(item => <ToolPill key={item.name} item={item} />)}
        {turn.tools.length > shown.length ? (
          <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3">{t(`还有 ${turn.tools.length - shown.length} 种`)}</span>
        ) : null}
        {turn.toolOutput > 0 ? (
          <span className="rounded-md bg-sunken px-1.5 py-0.5 text-[10.5px] text-fg-3" title={t(`工具输出合计 ${formatTokens(turn.toolOutput)} 字符`)}>
            {formatChars(turn.toolOutput)}
          </span>
        ) : null}
      </div>
      <MixBar tools={turn.tools} />
    </td>
  );
}

/** One step's detail row: the full answer and every listed call. */
function stepDetailRow(step: StatsStepMetrics): ReactNode {
  const calls = step.calls;
  const total = calls.reduce((sum, call) => sum + (isNumber(call.chars) ? call.chars : 0), 0);
  const allCalls = step.tools.length > 0
    ? step.tools.reduce((sum, item) => sum + item.count, 0)
    : calls.length;
  const hidden = Math.max(0, allCalls - calls.length);
  const answerBody = step.answerBody;
  const hasCalls = calls.length > 0 || hidden > 0;
  return (
    <tr key={`detail:${step.turn}:${step.step}`}>
      <td colSpan={TOTAL_COLUMNS} className="border-b border-line bg-sunken/40 px-2 py-2">
        {answerBody === null ? null : (
          <section className="mb-2">
            <div className="mb-1 flex items-baseline justify-between gap-2 text-[11px]">
              <span className="font-medium text-fg-2">{t(`回答正文`)}</span>
              <span className="text-fg-3">{t(`${formatTokens(answerBody.length)} 字符`)}</span>
            </div>
            <div className="max-h-72 overflow-auto whitespace-pre-wrap break-words rounded-lg bg-canvas p-2 text-[11.5px] leading-[1.6] text-fg-2">
              {answerBody}
            </div>
            {step.answerTruncated ? <div className="mt-1 text-[10.5px] text-fg-3">{t(`回答过长，只保留前 16,000 字符`)}</div> : null}
          </section>
        )}
        {hasCalls ? (
          <>
            <div className="mb-1 flex items-baseline justify-between gap-2 text-[11px]">
              <span className="font-medium text-fg-2">{t(`工具调用 ${allCalls} 个`)}</span>
              {total > 0 ? <span className="text-fg-3">{t(`${formatTokens(total)} 字符`)}</span> : null}
            </div>
            <div className="grid gap-1.5">
              {calls.map(call => <CallBlock key={call.callId} call={call} />)}
            </div>
            {hidden > 0 ? <div className="mt-1 text-[10.5px] text-fg-3">{t(`还有 ${hidden} 个调用未列出（每步最多 ${CALL_LIMIT} 个）`)}</div> : null}
          </>
        ) : null}
      </td>
    </tr>
  );
}

/** Step-list controls of a long turn: tool filters and tail/all switching. */
function moreRows(
  turn: StatsTurnMetrics,
  state: StepViewState,
  onControl: (patch: Partial<StepViewState>) => void,
): ReactNode {
  const total = turn.steps.length;
  const filter = state.filter ?? null;
  if (total <= STEP_LIMIT && filter === null) return null;
  const { pool, shown } = stepsOf(turn, state);
  const parts: ReactNode[] = [
    <span key="total" className="text-fg-3">{t(`共 ${total} 步`)}</span>,
  ];
  turn.tools.forEach((item) => {
    parts.push(
      <button
        key={`tool:${item.name}`}
        type="button"
        className={cn('inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[10.5px]', filter === item.name ? 'bg-brand-soft text-brand' : 'bg-sunken text-fg-3 hover:text-fg')}
        title={t(`只看 ${item.name}`)}
        aria-pressed={filter === item.name}
        onClick={() => { onControl({ filter: filter === item.name ? null : item.name }); }}
      >
        <span className={cn('size-1.5 rounded-full bg-current', toneClass(item.name))} />
        {`${item.name} ×${item.count}`}
      </button>,
    );
  });
  if (filter !== null) {
    parts.push(<span key="matched" className="text-fg-3">{t(`匹配 ${pool.length} 步`)}</span>);
    parts.push(<button key="clear" type="button" className="rounded-md px-1.5 py-0.5 text-[10.5px] text-fg-2 hover:bg-hover" onClick={() => { onControl({ filter: null }); }}>{t(`清除筛选`)}</button>);
  }
  if (state.mode === 'all' && pool.length > STEP_LIMIT) {
    parts.push(<button key="tail" type="button" className="rounded-md px-1.5 py-0.5 text-[10.5px] text-fg-2 hover:bg-hover" onClick={() => { onControl({ mode: 'tail' }); }}>{t(`只看最近 ${STEP_LIMIT} 步`)}</button>);
  } else if (shown.length < pool.length) {
    parts.push(<button key="all" type="button" className="rounded-md px-1.5 py-0.5 text-[10.5px] text-fg-2 hover:bg-hover" onClick={() => { onControl({ mode: 'all' }); }}>{t(`显示全部 ${pool.length} 步`)}</button>);
  }
  return (
    <tr key={`more:${turn.turn}`}>
      <td colSpan={TOTAL_COLUMNS} className="border-b border-line px-2 py-1">
        <div className="flex flex-wrap items-center gap-1.5">{parts}</div>
      </td>
    </tr>
  );
}

/** Chinese label of one non-step event kind. */
function eventLabel(kind: StatsEventKind): string {
  switch (kind) {
    case 'request-header': return t("请求头");
    case 'system-prompt': return t("系统提示");
    case 'tool-set': return t("工具集");
    case 'context-prune': return t("上下文裁剪");
    case 'request-context': return t("请求上下文");
    case 'model-retry': return t("模型重试");
    case 'model-attempt': return t("模型尝试");
    case 'context-refresh': return t("上下文刷新");
    case 'approval': return t("审批");
    default: return '';
  }
}

/** Chinese label of a request-header reason. */
function eventReason(reason: string | null): string {
  switch (reason) {
    case 'initial': return t("首次请求");
    case 'resume': return t("恢复");
    case 'change': return t("变更");
    case 'series': return t("新序列");
    default: return reason ?? '';
  }
}

/** Chinese label of a system-message operation. */
function eventAction(action: StatsEventMetrics['surfaceOp']): string {
  switch (action) {
    case 'append': return t("追加");
    case 'replace': return t("替换");
    case 'clear': return t("清空");
    default: return '';
  }
}

/** Chinese label of a Context refresh source. */
function eventSource(source: string | null): string {
  switch (source) {
    case 'runtime-context': return t("运行时上下文");
    case 'time-context': return t("时间上下文");
    default: return source ?? '';
  }
}

/** Chinese label of an approval state or outcome. */
function eventApproval(status: string | null): string {
  switch (status) {
    case 'asked': return t("已请求");
    case 'allowed-once': return t("允许一次");
    case 'rejected': return t("拒绝");
    case 'cancelled': return t("取消");
    case 'unavailable': return t("不可用");
    default: return status ?? '';
  }
}

/** One-line explanation of a non-step event. */
function eventDetail(event: StatsEventMetrics): string {
  switch (event.kind) {
    case 'request-header': {
      const detail = `${eventReason(event.reason)} · ${event.toolCount ?? 0} 个工具`;
      return event.series ? `${detail} · 新序列` : detail;
    }
    case 'system-prompt':
      return `${eventAction(event.surfaceOp)} · ${formatChars(event.chars)}`;
    case 'tool-set': {
      const parts: string[] = [];
      if (event.added.length > 0) parts.push(`新增 ${event.added.join(', ')}`);
      if (event.removed.length > 0) parts.push(`移除 ${event.removed.join(', ')}`);
      return parts.join(' · ');
    }
    case 'context-prune':
      return t(`裁剪掉 ${formatTokens(event.shadowedTokens)} tokens`);
    case 'request-context':
      return `${event.provider ?? ''} / ${event.model ?? ''} · ${event.status ?? ''}`;
    case 'model-retry':
      return t(`第 ${event.retry ?? 0} 次重试 · 等待 ${formatMs(event.delayMs)}`);
    case 'model-attempt':
      return t("开始一次模型请求");
    case 'context-refresh':
      return `${eventSource(event.status)} · ${formatChars(event.chars)}`;
    case 'approval':
      return `${eventApproval(event.status)} · ${event.label ?? ''}`;
    default:
      return '';
  }
}

/** One synthetic non-step event row. */
function eventRow(event: StatsEventMetrics): ReactNode {
  const metrics: MetricsValues = {
    context: null,
    output: null,
    cacheHit: null,
    ttft: null,
    model: null,
    tps: null,
    tool: null,
    cacheRead: null,
    cacheWrite: null,
  };
  const detail = eventDetail(event);
  const side = event.provider !== null && event.model !== null
    ? `${event.provider} / ${event.model}`
    : event.kind === 'system-prompt'
      ? eventAction(event.surfaceOp)
      : event.kind === 'tool-set'
        ? '工具集'
        : event.kind === 'context-refresh'
          ? eventSource(event.status)
          : event.kind === 'approval' ? eventApproval(event.status) : '';
  const title = event.error === null ? '非步骤事件' : `非步骤事件\n${event.error}`;
  return (
    <tr className="bg-sunken/30 text-fg-2" title={title}>
      <td className="border-b border-line px-2 py-1 align-top">
        <span className="inline-flex items-center gap-1.5">
          <span className="rounded bg-brand-soft px-1 py-0.5 text-[10px] text-brand">{eventLabel(event.kind)}</span>
          <span className="tabular-nums text-[10.5px] text-fg-3">{formatClock(event.time)}</span>
        </span>
      </td>
      <td className="border-b border-line px-1.5 py-1 align-top text-[10.5px] text-fg-3">{side}</td>
      <td className="border-b border-line px-1.5 py-1 align-top">{detail}</td>
      <ContextCell value={null} />
      <MetricCells cells={metricsCells(metrics)} />
      <td className="border-b border-line px-1.5 py-1 text-right align-top text-fg-3" title={t("非步骤事件")}>{DASH}</td>
    </tr>
  );
}

/**
 * One synthetic compaction row: the summary model call's cost, shown between
 * the steps it ran between but excluded from the turn's step totals.
 */
function compactionRow(compaction: StatsCompactionMetrics, now: number, scale: number): ReactNode {
  const metrics: MetricsValues = {
    context: compaction.context,
    output: compaction.output,
    cacheHit: compaction.cacheHit,
    ttft: null,
    model: null,
    tps: null,
    tool: null,
    cacheRead: compaction.cacheRead,
    cacheWrite: compaction.cacheWrite,
  };
  const cells = metricsCells(metrics);
  const value: TimeState = {
    running: compaction.running,
    startTime: compaction.startTime,
    wall: compaction.wall,
    ttft: null,
    model: null,
    tool: null,
    toolWall: null,
  };
  const range = `${formatClock(compaction.startTime)}${compaction.endTime === null ? '' : `–${formatClock(compaction.endTime)}`}`;
  const parts: string[] = [];
  if (compaction.shadowedTokens !== null) {
    parts.push(`回收 ${formatTokens(compaction.shadowedTokens)} tokens`);
  }
  if (compaction.summaryChars !== null) {
    parts.push(`摘要 ${formatChars(compaction.summaryChars)}`);
  }
  if (parts.length === 0) parts.push(compaction.running ? '进行中' : '已完成');
  const model = compaction.provider !== null && compaction.model !== null
    ? `${compaction.provider} / ${compaction.model}`
    : compaction.running ? '进行中' : '已完成';
  return (
    <tr className="bg-brand-soft/20" title={t("上下文压缩事务（不计入轮次步骤合计）")}>
      <td className="border-b border-line px-2 py-1 align-top">
        <span className="inline-flex items-center gap-1.5">
          <span className="rounded bg-brand-soft px-1 py-0.5 text-[10px] text-brand">{t(`上下文压缩`)}</span>
          <span className="tabular-nums text-[10.5px] text-fg-3">{range}</span>
        </span>
      </td>
      <td className="border-b border-line px-1.5 py-1 align-top text-[10.5px] text-fg-3" title={model}>{model}</td>
      <td className="border-b border-line px-1.5 py-1 align-top">{parts.join(' · ')}</td>
      <ContextCell value={compaction.context} />
      <MetricCells cells={cells} />
      <TimeCell value={value} scale={Math.max(scale, compaction.wall ?? 0)} gap={undefined} now={now} />
    </tr>
  );
}

/** Rendered rows of one turn: step-list controls, compaction and event rows, step rows. */
function stepRows(options: StepRowsOptions): ReactNode[] {
  const { turn, now, state, showEvents, showContextDelta, onToggleDetail } = options;
  const gaps = stepGaps(turn);
  const deltas = showContextDelta ? contextDeltas(turn) : null;
  const open = state.open ?? {};
  // Steps compare only with steps of the same turn.
  const stepScale = turn.steps.reduce((max, step) => {
    const span = totalSpan(step, now);
    return span !== null && span > max ? span : max;
  }, 0);
  const { shown } = stepsOf(turn, state);
  const compactions = showEvents ? turn.compactions : [];
  const events = showEvents ? turn.events : [];
  let nextCompaction = 0;
  let nextEvent = 0;
  const rows: ReactNode[] = [];
  const emitCompactionsUntil = (startTime: number | null): void => {
    while (nextCompaction < compactions.length) {
      const compaction = compactions[nextCompaction];
      if (compaction === undefined || compaction.startTime > (startTime ?? Number.POSITIVE_INFINITY)) break;
      rows.push(compactionRow(compaction, now, stepScale));
      nextCompaction += 1;
    }
  };
  const emitEventsUntil = (startTime: number | null): void => {
    while (nextEvent < events.length) {
      const event = events[nextEvent];
      if (event === undefined || event.time > (startTime ?? Number.POSITIVE_INFINITY)) break;
      rows.push(eventRow(event));
      nextEvent += 1;
    }
  };
  for (const step of shown) {
    emitCompactionsUntil(step.startTime);
    emitEventsUntil(step.startTime);
    const cells = metricsCells(step);
    const gap = gaps.get(step.step);
    const visibleGap = gap !== undefined && gap >= STEP_GAP_MIN_MS ? gap : undefined;
    const expanded = open[step.step] === true;
    const hasDetail = step.calls.length > 0 || step.answerBody !== null;
    rows.push(
      <tr
        key={`step:${turn.turn}:${step.step}`}
        className={cn('hover:bg-hover/40', hasDetail && 'cursor-pointer', step.toolErrors > 0 && 'bg-danger-soft/20')}
        onClick={hasDetail ? () => { onToggleDetail(step.step); } : undefined}
        title={hasDetail ? '点击展开这一步的回答和工具结果' : undefined}
      >
        <td className="border-b border-line px-2 py-1 align-top">
          {hasDetail ? (
            <button
              type="button"
              className="inline-flex items-center gap-0.5 rounded px-0.5 text-[11px] text-fg-2 hover:text-fg"
              aria-expanded={expanded}
              aria-label={t(`第 ${step.step} 步详情`)}
              onClick={(event) => {
                event.stopPropagation();
                onToggleDetail(step.step);
              }}
            >
              {expanded ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
              {t(`第 ${step.step} 步`)}
            </button>
          ) : <span className="text-[11px] text-fg-2">{t(`第 ${step.step} 步`)}</span>}
          {scopeMarkers(step)}
          {isNumber(step.startTime) ? null : <span className="ml-1 text-[10px] text-fg-3" title={t("窗口丢失了这一步的开始事件")}>{t(`部分数据`)}</span>}
        </td>
        <td
          className="border-b border-line px-1.5 py-1 align-top text-[10.5px] text-fg-3"
          title={isNumber(step.startTime)
            ? [
              `开始于 ${formatDateTimeMs(step.startTime)}`,
              ...visibleGap === undefined ? [] : [`距上一步 ${formatMs(visibleGap)}`],
            ].join('\n')
            : undefined}
        >
          {isNumber(step.startTime) ? (
            <span className="inline-flex flex-col">
              <span className="tabular-nums">{formatStepClock(step.startTime)}</span>
              {visibleGap === undefined ? null : <span className="text-[10px]">{t(`间隔 ${formatMs(visibleGap)}`)}</span>}
            </span>
          ) : null}
        </td>
        {stepDidCell(step)}
        <ContextCell value={step.context} delta={deltas === null ? null : deltas.get(step.step) ?? null} />
        <MetricCells cells={cells} />
        <TimeCell value={step} scale={stepScale} gap={gaps.get(step.step)} now={now} />
      </tr>,
    );
    if (expanded) rows.push(stepDetailRow(step));
  }
  emitCompactionsUntil(null);
  emitEventsUntil(null);
  return rows;
}

/** All rows of one turn: the clickable header, then the expanded body. */
export function turnRows(options: TurnRowsOptions): ReactNode[] {
  const {
    turn, now, open, state, turnScale, contextMode, showEvents, showContextDelta,
    contextDelta, onToggle, onToggleDetail, onControl,
  } = options;
  const cells = metricsCells(turn);
  const rows: ReactNode[] = [
    <tr
      key={`turn:${turn.turn}`}
      data-turn={turn.turn}
      className="cursor-pointer bg-sunken/30 hover:bg-hover/40"
      onClick={onToggle}
      title={t("点击展开或收起这一轮的步骤")}
    >
      <td className="border-b border-line px-2 py-1.5 align-top">
        <button
          type="button"
          className="inline-flex items-center gap-0.5 rounded px-0.5 text-[11.5px] font-medium text-fg hover:opacity-80"
          aria-expanded={open}
          aria-label={t(`第 ${turn.turn} 轮步骤`)}
          onClick={(event) => {
            event.stopPropagation();
            onToggle();
          }}
        >
          {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />}
          {t(`第 ${turn.turn} 轮`)}
        </button>
        {isNumber(turn.startTime) ? (
          <span className="ml-1 text-[10px] text-fg-3" title={t(`开始于 ${formatDateTime(turn.startTime)}`)}>
            {formatDateTimeShort(turn.startTime)}
          </span>
        ) : null}
        {scopeMarkers(turn)}
      </td>
      <PromptCell turn={turn} />
      {turnDidCell(turn)}
      <ContextCell value={turnContext(turn, contextMode)} delta={contextDelta} />
      <MetricCells cells={cells} />
      <TimeCell value={turn} scale={turnScale} gap={undefined} now={now} />
    </tr>,
  ];
  if (!open) return rows;
  const controls = moreRows(turn, state, onControl);
  if (controls !== null) rows.push(controls);
  rows.push(...stepRows({ turn, now, state, showEvents, showContextDelta, onToggleDetail, onControl }));
  return rows;
}

/** Prompt column: the turn's user question, clipped with the full text in the title. */
function PromptCell({ turn }: { readonly turn: StatsTurnMetrics }): ReactNode {
  const images = turn.promptImages;
  const pill = images.length === 0
    ? null
    : <span className="ml-1 rounded bg-sunken px-1 py-0.5 text-[10px] text-fg-3" title={images.map((image, index) => image.name ?? `图片 ${index + 1}`).join('、')}>{t(`图片 ×${images.length}`)}</span>;
  const source = turn.promptSource;
  if (source !== null && source !== 'user') {
    const raw = turn.prompt ?? '';
    const base = triggerLabel(source);
    const sender = turn.promptSender;
    const label = sender === null ? base : `${base} · ${sender}`;
    return (
      <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top" title={raw === '' ? label : raw}>
        <span className="inline-flex min-w-0 max-w-full items-center">
          <span className="shrink-0 rounded bg-brand-soft px-1 py-0.5 text-[10px] text-brand">{label}</span>
          {pill}
          {raw === '' ? null : <span className="ml-1 line-clamp-2 break-words text-fg-2">{raw}</span>}
        </span>
      </td>
    );
  }
  if (turn.prompt === null || turn.prompt === '') {
    return <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top">{pill}</td>;
  }
  return (
    <td className="max-w-[260px] border-b border-line px-1.5 py-1 align-top" title={turn.prompt}>
      <span className="line-clamp-2 break-words text-fg-2">{turn.prompt}</span>
      {pill}
    </td>
  );
}

/** Chinese label for one automated turn trigger. */
function triggerLabel(source: string): string {
  switch (source) {
    case 'agent-message': return t("Agent 消息");
    case 'team-message': return t("团队消息");
    case 'subagent-settled': return t("子任务完成");
    case 'schedule': return t("定时任务");
    case 'webhook': return 'Webhook';
    case 'tool-jobs': return t("后台任务");
    case 'cordis-host-runner': return t("宿主任务");
    case 'goal': return t("目标续跑");
    case 'runtime-context':
    case 'time-context': return t("上下文刷新");
    default: return t("自动触发");
  }
}

/** Props of the table body. */
export interface StatsTableProps {
  readonly turns: readonly StatsTurnMetrics[];
  readonly totals: StatsTotals | null;
  readonly fullTotals: boolean;
  readonly view: ViewState;
  readonly now: number;
  readonly isTurnOpen: (turn: number) => boolean;
  readonly onToggleTurn: (turn: number) => void;
  readonly onToggleStep: (turn: number, step: number) => void;
  readonly onControlStep: (turn: number, patch: Partial<StepViewState>) => void;
}

/**
 * Render the turn/step table, its totals footer, and the expand/collapse state.
 * @param props - aggregated turns and the view state the footer controls mutate.
 * @returns the semantic table.
 */
export function StatsTable(props: StatsTableProps): ReactNode {
  const {
    turns, totals, fullTotals, view, now, isTurnOpen, onToggleTurn, onToggleStep, onControlStep,
  } = props;
  const scaleTurns = turns;
  const turnScale = scaleTurns.reduce((max, turn) => {
    const span = totalSpan(turn, now);
    return span !== null && span > max ? span : max;
  }, 0);
  const turnDeltas = new Map<number, number>();
  if (view.showContextDelta) {
    let previous: number | null = null;
    for (const turn of turns) {
      const value = turnContext(turn, view.contextMode);
      if (isNumber(previous) && isNumber(value) && value !== previous) turnDeltas.set(turn.turn, value - previous);
      if (isNumber(value)) previous = value;
    }
  }
  return (
    <table className="w-full border-separate border-spacing-0 text-left text-[11px] tabular-nums" aria-label={t("会话统计")}>
      <colgroup>
        <col className="w-[104px]" />
        <col className="w-[220px]" />
        <col className="w-[240px]" />
        {COLUMNS.map(name => <col key={name} className="w-[62px]" />)}
        <col className="w-[96px]" />
      </colgroup>
      <thead>
        <tr>
          <th className="sticky top-0 z-10 border-b border-line bg-canvas px-2 py-1.5 text-left font-medium text-fg-3" title={t("轮次与步骤编号")}>{t(`范围`)}</th>
          <th className="sticky top-0 z-10 border-b border-line bg-canvas px-1.5 py-1.5 text-left font-medium text-fg-3" title={t("触发这一轮的用户消息")}>{t(`提问`)}</th>
          <th className="sticky top-0 z-10 border-b border-line bg-canvas px-1.5 py-1.5 text-left font-medium text-fg-3" title={t("这一步/这一轮实际调用的工具和输出")}>{t(`做了什么`)}</th>
          {COLUMNS.map(name => (
            <th key={name} className="sticky top-0 z-10 border-b border-line bg-canvas px-1.5 py-1.5 text-right font-medium text-fg-3" title={COLUMN_TITLES[name]}>
              {COLUMN_LABELS[name]}
            </th>
          ))}
          <th className="sticky top-0 z-10 border-b border-line bg-canvas px-1.5 py-1.5 text-right font-medium text-fg-3" title={t("墙钟时间构成：首字、生成、工具、其余")}>{t(`时间`)}</th>
        </tr>
      </thead>
      <tbody>
        {turns.flatMap(turn => turnRows({
          turn,
          now,
          open: isTurnOpen(turn.turn),
          state: view.stepViews[turn.turn] ?? EMPTY_STEP_VIEW,
          turnScale,
          contextMode: view.contextMode,
          showEvents: view.showEvents,
          showContextDelta: view.showContextDelta,
          contextDelta: view.showContextDelta ? turnDeltas.get(turn.turn) ?? null : null,
          onToggle: () => { onToggleTurn(turn.turn); },
          onToggleDetail: (stepNumber) => { onToggleStep(turn.turn, stepNumber); },
          onControl: (patch) => { onControlStep(turn.turn, patch); },
        }))}
      </tbody>
      {totals === null ? null : (
        <tfoot>
          <TotalsRow totals={totals} full={fullTotals} now={now} />
        </tfoot>
      )}
    </table>
  );
}