import { localizeTable, t } from '../services/i18n';
import { isImeComposing, isSubmitEnter } from '../ui/inputModality';
import { memo, useEffect, useMemo, useRef, useState, type ComponentType, type ReactNode } from 'react';
import { BookMarked, Check, ClipboardCopy, FileCheck2, FileWarning, SearchCheck, ChevronRight, CircleDashed, LoaderCircle, FileText, FlaskConical, ListChecks, MessageCircleQuestion, Repeat2, RotateCcw, Send, ShieldAlert, Square, Target, TriangleAlert, Users, X } from 'lucide-react';
import type { AgentEvent } from '../../types/runtime';
import { useAtlasStore } from '../store/useAtlasStore';
import { Button } from '../ui/Button';
import { cn } from '../ui/cn';
import ToolExecutionCard, { CATEGORY, Detail } from './tool-cards/ToolExecutionCard';
import { ApprovalPanel, ApprovalWarning, approvalWarningForRisk, type ApprovalPrompt, type ApprovalWarningContent } from './approval';
import ConversationMessage from './ConversationMessage';
import ReasoningBlock from './ReasoningBlock';
import Mark from './Mark';
import ReviewFindingsCard from './ReviewFindingsCard';
import StructuredComponentCard from './StructuredComponentCard';
import ForegroundConfirmCard from './x2/ForegroundConfirmCard';
import BrowserHandoffCard from './x2/BrowserHandoffCard';
import { DiagnosticsList } from './diagnostics';
import ToolFailureDiagnosis from './messages/ToolFailureDiagnosis';
import { PendingQuestionRow } from './interaction';
import { buildTimeline, cacheShare, describeTool, duration, isPlanReviewIntent, registerExtensionNodeClaim, tokenCount, type Step, type TimelineItem } from './timeline';
import { TimelineProjection } from './timelineProjection';
import type { InspectorTab } from '../shell/Inspector';
import { TokenUsageCard, TokenUsageToggle } from './TokenUsage';
import { usageSummary } from './runInsights';
import { api } from '../services/api';

interface ConversationActivityProps {
  events: AgentEvent[];
  store: ReturnType<typeof useAtlasStore.getState>;
  username: string;
  setTab: (tab: InspectorTab) => void;
  /** X2 交接卡「在浏览器面板打开」时由宿主打开浏览器面板并带上网址。 */
  onOpenBrowser?: (url: string) => void;
}

/** 一条时间线渲染所需的上下文；由 ConversationActivity / MessageThread（虚拟列表）提供。 */
export interface TimelineRowContext {
  events: AgentEvent[];
  store: ReturnType<typeof useAtlasStore.getState>;
  username: string;
  setTab: (tab: InspectorTab) => void;
  busy: boolean;
  onOpenBrowser?: (url: string) => void;
}

export interface ConversationNodeProps {
  item: TimelineItem;
  context: TimelineRowContext;
  firstInTurn: boolean;
  last: boolean;
}

export interface ConversationNodeDefinition {
  kind: string;
  renderer: ComponentType<ConversationNodeProps>;
  /** X27: claim runtime events the built-in timeline does not render; matching events
   *  become kind:'extension' nodes with nodeType === kind, drawn by this renderer. */
  match?: (event: AgentEvent) => boolean;
}

const conversationNodeRenderers = new Map<string, ComponentType<ConversationNodeProps>>();

/** Register a keyed timeline renderer; the returned disposer unregisters only this renderer
 *  (and its event claim, when the definition declared one). */
export function registerConversationNode(definition: ConversationNodeDefinition): () => void {
  if (!definition.kind.trim()) throw new Error('Conversation node kind is required');
  if (conversationNodeRenderers.has(definition.kind)) {
    throw new Error(`Conversation node renderer already registered: ${definition.kind}`);
  }
  const { kind, renderer } = definition;
  conversationNodeRenderers.set(kind, renderer);
  const disposeClaim = definition.match ? registerExtensionNodeClaim({ nodeType: kind, match: definition.match }) : null;
  return () => {
    disposeClaim?.();
    if (conversationNodeRenderers.get(kind) === renderer) conversationNodeRenderers.delete(kind);
  };
}

/** 渲染单条时间线（用户消息、步骤、回复、审批卡片…）；虚拟列表按条复用，输出与整段渲染完全一致。 */
export const TimelineRow = memo(function TimelineRow({ item, context, firstInTurn, last }: { item: TimelineItem; context: TimelineRowContext; firstInTurn: boolean; last: boolean }) {
  const nodeKind = item.kind === 'extension' ? item.nodeType : item.kind;
  const RegisteredRenderer = conversationNodeRenderers.get(nodeKind);
  return RegisteredRenderer ? <RegisteredRenderer item={item} context={context} firstInTurn={firstInTurn} last={last} /> : null;
});

export default function ConversationActivity({ events, store, username, setTab, onOpenBrowser }: ConversationActivityProps) {
  const projectionRef = useRef<{ runId: string; projection: TimelineProjection } | null>(null);
  const runId = events[0]?.runId ?? '';
  const items = useMemo(() => {
    if (projectionRef.current?.runId !== runId) projectionRef.current = { runId, projection: new TimelineProjection() };
    return projectionRef.current.projection.project(events);
  }, [events, runId]);
  // A stall notice stays until the run produces another event; the backend only
  // emits a new notice after a genuine recovery → stall episode.
  const stalled = useMemo(() => latestStallNotice(events), [events]);
  const busy = store.busy && !store.paused;
  // Each Atlas turn shows its header once; later steps and replies in the same turn hang beneath it.
  let headed = false;
  return <>{items.map((item, index) => {
    const last = index === items.length - 1;
    if (item.kind === 'user') headed = false;
    const firstInTurn = item.kind !== 'user' && !headed;
    if (item.kind !== 'user') headed = true;
    return <TimelineRow key={item.id} item={item} context={{ events, store, username, setTab, busy, onOpenBrowser }} firstInTurn={firstInTurn} last={last} />;
  })}{stalled && <StallNoticeLine event={stalled} />}</>;
}

/** The latest `run.stalled` only while no event has arrived after it. */
export function latestStallNotice(events: readonly AgentEvent[]): AgentEvent | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    if (events[index].type === 'run.stalled') return index === events.length - 1 ? events[index] : null;
  }
  return null;
}

/** A yellow notice, not an error: the run has outstanding inbound work but no progress. */
function StallNoticeLine({ event }: { event: AgentEvent }) {
  const message = typeof event.data.message === 'string' && event.data.message.trim()
    ? event.data.message.trim()
    : '我似乎卡住了，已经很久没有新的进展。';
  const hint = typeof event.data.hint === 'string' && event.data.hint.trim() ? event.data.hint.trim() : '';
  return <div role="status" data-run-stalled={event.runId}
    className="my-3 flex items-start gap-2 rounded-lg border border-warn/30 bg-warn-soft px-3 py-2 text-[12.5px] text-fg-2">
    <TriangleAlert size={14} className="mt-0.5 shrink-0 text-warn" aria-hidden="true" />
    <span className="min-w-0 [overflow-wrap:anywhere]">
      <span className="font-medium text-warn">{message}</span>
      {hint && !message.includes(hint) && <span className="ml-1">{hint}</span>}
    </span>
  </div>;
}


/** The finished-turn line: duration, token usage (unfolds into a breakdown card), changed files, follow-up actions. */
function DoneLine({ item, events, store, setTab }: { item: Extract<TimelineItem, { kind: 'done' }>; events: AgentEvent[]; store: Store; setTab: (tab: InspectorTab) => void }) {
  const [usageOpen, setUsageOpen] = useState(false);
  const summary = useMemo(() => usageSummary(events), [events]);
  const tokens = summary ? null : tokenCount(item.usage);
  const cached = summary ? null : cacheShare(item.usage);
  const changed = item.changes && item.changes.files > 0 ? item.changes : null;
  return <div className="my-4 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12.5px] tabular-nums text-fg-2">
    <Check size={14} className="text-ok" />{t("完成")}{item.startedAt ? t(`，用时 ${duration(item.startedAt, item.endedAt)}`) : ''}
    {summary && <TokenUsageToggle usage={summary} open={usageOpen} onToggle={() => setUsageOpen((value) => !value)} />}
    {tokens && <span className="tabular-nums">· {tokens} tokens{cached ? `（${cached}）` : ''}</span>}
    {changed && <RunChangesSummary changes={changed} onOpen={() => setTab('changes')} />}
    <button className="ml-2 text-fg-2 underline decoration-line-strong underline-offset-[3px] hover:text-fg" onClick={() => setTab('activity')}>{t(`全部步骤`)}</button>
    {changed && <button className="ml-2 inline-flex items-center gap-1 text-fg-2 hover:text-fg"
      onClick={() => void store.sendMessage('/review')}><SearchCheck size={13} />{t("审查本次改动")}</button>}
    {events[0] && <SaveRecipe runId={events[0].runId} store={store} />}
    {summary && usageOpen && <TokenUsageCard usage={summary} />}
    <RunTraceDetails events={events} usage={summary} />
  </div>;
}

export function RunChangesSummary({ changes, onOpen }: { changes: { files: number; additions: number; deletions: number }; onOpen: () => void }) {
  return <button type="button" onClick={onOpen} aria-label={t("查看本回合文件改动摘要")}
    className="mt-1 flex basis-full items-center gap-3 rounded-lg bg-card px-3 py-2 text-left text-[13px] text-fg-2 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)] hover:bg-hover">
    <FileText size={15} aria-hidden="true" />
    <span className="min-w-0 flex-1 tabular-nums">{t(`本回合改了 ${changes.files} 个文件`)}</span>
    <span className="tabular-nums text-ok">+{changes.additions}</span>
    <span className="tabular-nums text-danger">−{changes.deletions}</span>
    <ChevronRight size={13} aria-hidden="true" />
  </button>;
}

function reportedReasoningTokens(events: AgentEvent[]): number | null {
  const rows = new Map<string, Record<string, unknown>>();
  let anonymous = 0;
  for (const event of events) {
    if (event.type !== 'run.usage') continue;
    const id = typeof event.data.request_id === 'string' && event.data.request_id ? event.data.request_id : `anon-${anonymous++}`;
    rows.set(id, event.data);
  }
  let total = 0;
  let reported = false;
  for (const row of rows.values()) {
    const completion = row.completion_tokens_details && typeof row.completion_tokens_details === 'object'
      ? row.completion_tokens_details as Record<string, unknown> : undefined;
    const output = row.output_tokens_details && typeof row.output_tokens_details === 'object'
      ? row.output_tokens_details as Record<string, unknown> : undefined;
    const value = [row.reasoning_tokens, completion?.reasoning_tokens, output?.reasoning_tokens]
      .find((candidate) => typeof candidate === 'number' && Number.isFinite(candidate));
    if (typeof value === 'number') { total += value; reported = true; }
  }
  return reported ? total : null;
}

/** Model text is shown only when a run.status event explicitly carries status=reasoning and text. */
function RunTraceDetails({ events, usage }: { events: AgentEvent[]; usage: ReturnType<typeof usageSummary> }) {
  const steps = useMemo(() => buildTimeline(events).flatMap((item) => item.kind === 'steps' ? item.steps : []), [events]);
  const switches = events.filter((event) => event.type === 'run.model_switched');
  const reasoningTokens = useMemo(() => reportedReasoningTokens(events), [events]);
  const sources = useMemo(() => [
    events.some((event) => event.type === 'run.usage') && 'run.usage',
    switches.length > 0 && 'run.model_switched',
    events.some((event) => event.type === 'tool.started' || event.type === 'tool.output' || event.type === 'tool.completed') && 'tool.started/tool.output/tool.completed',
    events.some((event) => event.type.startsWith('subtask.')) && 'subtask.*',
  ].filter(Boolean).join(' · '), [events, switches.length]);
  const traceText = useMemo(() => {
    const lines = ['Atlas 本次运行轨迹'];
    if (usage) {
      lines.push(`模型调用：${usage.requests} 次`);
      for (const model of usage.byModel) lines.push(`- ${model.model}：${model.requests} 次，输入 ${model.input} tokens，输出 ${model.output} tokens，缓存 ${model.cached} tokens`);
      lines.push(`推理 token：${reasoningTokens === null ? '提供方未返回' : reasoningTokens.toLocaleString()}`);
      if (usage.cost !== null) lines.push(`费用：$${usage.cost.toFixed(4)}`);
    } else lines.push('模型用量：运行事件未提供');
    if (switches.length) lines.push(`模型切换：${switches.map((event) => `${String(event.data.from ?? '未知模型')} → ${String(event.data.to ?? '未知模型')}`).join('；')}`);
    if (sources) lines.push(`事件来源：${sources}`);
    lines.push(`工具步骤：${steps.length} 项`);
    for (const step of steps) {
      lines.push(`- ${step.verb}${step.target ? ` ${step.target}` : ''}：${step.state === 'failed' ? '失败' : step.state === 'cancelled' ? '已取消' : step.state === 'running' ? '进行中' : '完成'}`);
      if (step.summary || step.failureReason) lines.push(`  ${step.failureReason ?? step.summary}`);
    }
    return lines.join('\n');
  }, [reasoningTokens, sources, steps, switches, usage]);
  const [copyStatus, setCopyStatus] = useState('');
  const requests = usage?.requests ?? 0;
  const label = requests ? `模型与工具轨迹 · ${requests} 次模型调用 · ${steps.length} 个工具步骤` : `运行轨迹 · ${steps.length} 个工具步骤`;
  if (!usage && !steps.length && !switches.length) return null;
  return <details className="basis-full rounded-lg bg-card px-2.5 py-2 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]">
    <summary className="cursor-pointer text-[12px] tabular-nums text-fg-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">{label}</summary>
    <div className="mt-2 grid gap-2 text-left">
      <p className="m-0 text-[11.5px] text-fg-3">{t("模型和用量来自")} <code>run.usage</code>{t("，工具步骤来自运行时工具事件。推理文本只有在")} <code>run.status</code> {t("明确提供时才会单独显示。")}</p>
      {usage && <div className="grid gap-1 text-[12px] text-fg-2">
        {usage.byModel.map((model) => <p key={model.model} className="m-0">{t(`${model.model} · ${model.requests} 次 · 输入 ${model.input.toLocaleString()} / 输出 ${model.output.toLocaleString()} tokens`)}</p>)}
        <p className="m-0">{t(`推理 tokens：${reasoningTokens === null ? '提供方未返回' : reasoningTokens.toLocaleString()}${usage.cost !== null ? ` · 费用 $${usage.cost.toFixed(4)}` : ''}`)}</p>
      </div>}
      {switches.map((event) => <p key={event.id} className="m-0 text-[12px] text-fg-2">{t(`模型切换：${String(event.data.from ?? '未知模型')} → ${String(event.data.to ?? '未知模型')}${typeof event.data.reason === 'string' && event.data.reason ? `（${event.data.reason}）` : ''}`)}</p>)}
      {steps.length > 0 && <ol className="scroll-contain m-0 grid max-h-48 gap-1 overflow-auto pl-5 text-[12px] text-fg-2">
        {steps.map((step) => <li key={step.id}>{step.verb}{step.target ? ` · ${step.target}` : ''} · {step.state === 'failed' ? t(`失败：${step.failureReason ?? '未提供原因'}`) : step.state === 'cancelled' ? t("已取消") : step.state === 'running' ? t("进行中") : step.summary ?? t("完成")}</li>)}
      </ol>}
      <button type="button" onClick={() => {
        if (!navigator.clipboard) { setCopyStatus('复制失败，浏览器未提供剪贴板权限'); return; }
        void navigator.clipboard.writeText(traceText).then(() => setCopyStatus('已复制轨迹摘要')).catch(() => setCopyStatus('复制失败，浏览器未提供剪贴板权限'));
      }}
        className="inline-flex w-fit items-center gap-1 rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">
        <ClipboardCopy size={13} aria-hidden="true" />{t("复制轨迹摘要")}
      </button>
      <span role="status" aria-live="polite" className="sr-only">{copyStatus}</span>
    </div>
  </details>;
}

function TurnHeader({ working }: { working: boolean }) {
  // No avatar or name column any more; only a working line while Atlas is busy.
  if (!working) return <div className="mt-5" />;
  return <div className="mt-5 flex items-center gap-2 text-[12px] text-fg-3">
    <Mark className="size-4" working />
    <span className="text-shimmer">{t(`正在处理`)}</span>
  </div>;
}

/** Claude Code / Codex style work log: one quiet line per step; a finished batch folds into a single summary line. */
function StepTrack({ steps, live, runId, store, onCancelSubtask }: { steps: Step[]; live: boolean; runId: string; store: Store; onCancelSubtask: (subtaskId: string) => void }) {
  const [open, setOpen] = useState<boolean | null>(null);
  const running = live && steps.some((step) => step.state === 'running');
  const failed = steps.filter((step) => step.state === 'failed').length;
  const foldable = steps.length > 2;
  const expanded = !foldable || (open ?? running);
  const startedAt = steps[0]?.startedAt;
  const endedAt = steps.reduce<string | undefined>((latest, step) => (step.endedAt && (!latest || step.endedAt > latest) ? step.endedAt : latest), undefined);
  const summary = summarizeSteps(steps, running);
  const stages: Step[][] = [];
  for (const step of steps) {
    const readOnly = !step.subtaskId && ['file-read', 'search', 'web', 'browser'].includes(step.category);
    const previous = stages.at(-1);
    const previousReadOnly = previous?.[0] && !previous[0].subtaskId && ['file-read', 'search', 'web', 'browser'].includes(previous[0].category);
    if (readOnly && previousReadOnly && previous?.[0].category === step.category) previous.push(step);
    else stages.push([step]);
  }
  const renderStage = (stage: Step[]) => {
    if (stage.length < 2) {
      const step = stage[0];
      return step.subtaskId
        ? <SubtaskRow key={step.id} step={step} live={live} runId={runId} store={store} onCancelSubtask={onCancelSubtask} />
        : <StepLine key={step.id} step={step} live={live} runId={runId} />;
    }
    const label = stage[0].category === 'file-read' ? '读取阶段' : stage[0].category === 'search' ? '搜索阶段' : '网页浏览阶段';
    return <li key={`stage-${stage[0].id}`} className="my-1 rounded-lg bg-sunken/60 px-1.5 py-1">
      <details open={running}>
        <summary className="cursor-pointer px-1 py-0.5 text-[11.5px] text-fg-3">{t(`${label} · ${stage.length} 项${stage.some((step) => step.state === 'running') && live ? ' · 进行中' : ''}`)}</summary>
        <ol className="m-0 list-none border-l border-line pl-1">{stage.map((step) => <StepLine key={step.id} step={step} live={live} runId={runId} />)}</ol>
      </details>
    </li>;
  };
  return <div className="my-2 overflow-hidden rounded-xl bg-card ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]">
    {foldable && <button type="button" onClick={() => setOpen(!expanded)} aria-expanded={expanded}
      className="pressable flex h-9 min-h-9 w-full max-w-full items-center gap-2 px-3 text-left text-[12.5px] text-fg-2 hover:bg-hover hover:text-fg">
      {running
        ? <LoaderCircle size={13} className="spin shrink-0 text-brand" aria-hidden="true" />
        : <ListChecks size={13} aria-hidden="true" className={cn('shrink-0', failed > 0 ? 'text-danger' : 'text-fg-3')} />}
      <span className="min-w-0 flex-1 truncate" title={summary}>{summary}</span>
      {failed > 0 && <span className="shrink-0 tabular-nums text-danger">{t(`· ${failed} 步失败`)}</span>}
      {!running && startedAt && endedAt && <span className="shrink-0 text-[11.5px] tabular-nums text-fg-2">· {duration(startedAt, endedAt)}</span>}
      <ChevronRight size={13} className={cn('shrink-0 text-fg-3 transition-transform duration-150 ease-[var(--ease-out)]', expanded && 'rotate-90')} />
    </button>}
    {expanded && <ol className={cn('m-0 list-none p-0 px-2 py-1.5', foldable && 'border-t border-line bg-sunken/50')} aria-label={t("Atlas 的步骤")}>
      {stages.map(renderStage)}
    </ol>}
  </div>;
}

const STEP_GROUPS: Array<{ match: (step: Step) => boolean; done: (n: number) => string; doing: (n: number) => string }> = localizeTable([
  { match: (s) => s.category === 'file-read', done: (n) => `读取了 ${n} 个文件`, doing: (n) => `读取 ${n} 个文件` },
  { match: (s) => s.category === 'file-write' || s.category === 'file-edit' || s.category === 'file-patch', done: (n) => `改动了 ${n} 个文件`, doing: (n) => `改动 ${n} 个文件` },
  { match: (s) => s.category === 'shell' || s.category === 'exec' || s.category === 'process', done: (n) => `运行了 ${n} 条命令`, doing: (n) => `运行 ${n} 条命令` },
  { match: (s) => s.category === 'search', done: (n) => `搜索了 ${n} 次`, doing: (n) => `搜索 ${n} 次` },
  { match: (s) => s.category === 'web' || s.category === 'browser', done: (n) => `访问了 ${n} 次网页`, doing: (n) => `访问 ${n} 次网页` },
]);

function summarizeSteps(steps: Step[], running: boolean): string {
  const parts: string[] = [];
  let rest = steps.length;
  for (const group of STEP_GROUPS) {
    const count = steps.filter(group.match).length;
    if (!count) continue;
    parts.push(running ? group.doing(count) : group.done(count));
    rest -= count;
  }
  if (rest > 0) parts.push(`其他 ${rest} 步`);
  return (running ? '正在工作：' : '') + parts.join('、');
}

function StepLine({ step, live, runId }: { step: Step; live: boolean; runId?: string }) {
  const [open, setOpen] = useState(false);
  const active = step.state === 'running' && live;
  const { icon: Icon } = CATEGORY[step.category] ?? CATEGORY.other;
  const hasDetails = Boolean(step.input || step.result || step.output || step.fullOutputPath || step.summary);
  return <li className="min-w-0">
    <button type="button" onClick={() => { if (hasDetails) setOpen((value) => !value); }} aria-expanded={hasDetails ? open : undefined}
      className={cn('pressable group flex min-h-7 w-full min-w-0 items-center gap-2 rounded-lg px-2 py-1 text-left text-[12.5px]', hasDetails && 'hover:bg-hover')}>
      {active ? <LoaderCircle size={13} className="spin shrink-0 text-brand" />
        : <Icon size={13} className={cn('shrink-0', step.state === 'failed' ? 'text-danger' : 'text-fg-3')} />}
      <span className={cn('shrink-0', step.state === 'failed' ? 'text-danger' : 'text-fg-2')}>{step.verb}</span>
      {step.target
        ? <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] text-fg-2" title={step.target}>{step.target}</span>
        : <span className="flex-1" />}
      {step.state === 'failed' ? <X size={12} className="shrink-0 text-danger" />
        : step.state === 'cancelled' ? <span className="shrink-0 text-[11px] text-fg-2">{t(`已取消`)}</span>
          : step.endedAt ? <span className="shrink-0 text-[11px] tabular-nums text-fg-2 opacity-0 group-hover:opacity-100">{duration(step.startedAt, step.endedAt)}</span> : null}
    </button>
    {step.failureReason && !open && <p className="m-0 ml-[29px] truncate text-[12px] text-danger" title={step.failureReason}>{step.failureReason}</p>}
    {open && <div className="anim-fade mb-1.5 ml-[29px] mt-1 grid gap-2 text-[12.5px]">
      {step.summary && <p className="m-0 break-words text-fg-2">{step.summary.replace(/\s+/g, ' ').trim()}</p>}
      {step.failureReason && <p role="alert" className="m-0 break-words text-danger">{t(`失败原因：${step.failureReason}`)}</p>}
      {step.input && <Detail label={t("输入参数")} value={step.input} copyLabel={t("复制输入")} />}
      {step.result && <Detail label={t("工具结果")} value={step.result} copyLabel={t("复制结果")} />}
      {step.output && <Detail label={t("运行输出")} value={step.output} copyLabel={t("复制输出")} />}
      {step.fullOutputPath && <p className="m-0 text-[11.5px] text-fg-2">{t("完整输出：")}{window.atlasDesktop?.openPath
        ? <button type="button" onClick={() => void window.atlasDesktop!.openPath(step.fullOutputPath!)} className="pressable font-mono text-fg-2 underline decoration-line-strong underline-offset-2 [overflow-wrap:anywhere] hover:text-fg">{step.fullOutputPath}</button>
        : <code className="[overflow-wrap:anywhere]">{step.fullOutputPath}</code>}</p>}
    </div>}
    {step.state === 'failed' && <div className="ml-[29px]"><ToolFailureDiagnosis step={step} runId={runId} /></div>}
  </li>;
}

/** Sub-agents keep the full card: they can be stopped and steered while running. */
function SubtaskRow({ step, live, runId, store, onCancelSubtask }: { step: Step; live: boolean; runId: string; store: Store; onCancelSubtask: (subtaskId: string) => void }) {
  const [steerText, setSteerText] = useState('');
  const [steerState, setSteerState] = useState<{ sequence: number; text: string } | null>(null);
  const running = step.state === 'running' && live;
  const steerFeedback = steerState && store.getRun(runId)?.events.find((event) => event.sequence > steerState.sequence
    && event.data.subtask_id === step.subtaskId
    && (event.type === 'subtask.steered' || event.type === 'subtask.steer_rejected'));
  return <li className="my-1.5">
    <ToolExecutionCard step={step} live={live}>
      {running && step.subtaskId && <div className="flex items-center justify-between gap-2">
        <span className="text-[11.5px] text-fg-3">{t(`子 Agent 正在运行`)}</span>
        <button type="button" onClick={() => onCancelSubtask(step.subtaskId!)} className="rounded-md px-1.5 py-0.5 text-[11.5px] text-fg-3 hover:bg-hover hover:text-danger">{t(`停止这个子任务`)}</button>
      </div>}
    {running && step.subtaskId && <form className="mt-2 flex items-center gap-2" onSubmit={(event) => {
      event.preventDefault();
      const text = steerText.trim();
      if (!text || !runId) return;
      const current = store.getRun(runId);
      const eventId = crypto.randomUUID();
      if (store.steerSubtask(runId, step.subtaskId!, eventId, text)) {
        setSteerState({ sequence: current?.lastEventSequence ?? 0, text });
        setSteerText('');
      }
    }}>
      <input aria-label={t("补充子任务要求")} value={steerText} onChange={(event) => setSteerText(event.target.value)} placeholder={t("补充要求给这个子 Agent…")}
        className="min-w-0 flex-1 rounded-lg border border-line bg-sheet px-2.5 py-1.5 text-[12px] text-fg outline-none placeholder:text-fg-3 focus:border-brand" />
      <Button type="submit" size="sm" variant="ghost" disabled={!steerText.trim()}><Send size={13} />{t("发送")}</Button>
    </form>}
    {steerState && <p role="status" className={cn('m-0 mt-1 text-[11px]', steerFeedback?.type === 'subtask.steer_rejected' ? 'text-danger' : 'text-fg-3')}>
      {steerFeedback?.type === 'subtask.steer_rejected' ? t(`子任务拒绝补充：${String(steerFeedback.data.reason ?? '子任务已不在运行')}`) : steerFeedback?.type === 'subtask.steered' ? t("补充要求已送达") : t(`已发送补充要求：${steerState.text}`)}
    </p>}
    {step.state === 'failed' && <ToolFailureDiagnosis step={step} runId={runId} />}
    </ToolExecutionCard>
  </li>;
}

function respondsToApproval(response: AgentEvent, request: AgentEvent): boolean {
  return response.type === 'approval.responded' && (response.data.event_id === request.id
    || (typeof request.data.approval_id === 'string' && Boolean(request.data.approval_id) && response.data.approval_id === request.data.approval_id));
}

export function pendingApprovalEvents(events: readonly AgentEvent[]): AgentEvent[] {
  return events.filter((event) => event.type === 'approval.required'
    && !events.some((response) => respondsToApproval(response, event)));
}

/** Risk wording attached to every high/critical approval card, regardless of caller. */
function approvalWarningFor(data: AgentEvent['data']): ApprovalWarningContent | undefined {
  return approvalWarningForRisk(
    String(data.risk ?? data.risk_level ?? ''),
    typeof data.description === 'string' ? data.description : undefined,
  );
}

interface ServerPendingApproval {
  request_id: string;
  session_id?: string;
  tool: string;
  call_id?: string | null;
  reason?: string | null;
  risk?: string;
  operation?: string;
  path_prefix?: string | null;
  allow_session_available?: boolean;
}

/** One run-stream approval as an ApprovalPanel prompt. */
function approvalPromptFromEvent(event: AgentEvent): ApprovalPrompt {
  const data = event.data;
  const toolName = String(data.tool ?? data.name ?? '未知工具');
  const args = data.input ?? data.arguments;
  const { verb, target } = describeTool(toolName, args);
  const sessionAllowed = data.allow_session_available === true || data.allow_always_available === true;
  const warning = approvalWarningFor(data);
  return {
    requestKey: event.id,
    toolName,
    callId: typeof data.tool_call_id === 'string' ? data.tool_call_id : undefined,
    reason: typeof data.reason === 'string' ? data.reason : undefined,
    title: t(`需要你确认：${verb}${target ? ` ${target}` : ''}`),
    description: !warning && typeof data.description === 'string' && data.description ? data.description : undefined,
    warning,
    status: 'pending',
    allowLabel: '允许一次',
    rejectLabel: '拒绝并说明',
    allowAlwaysLabel: '始终允许（本会话）',
    allowAlwaysAvailable: sessionAllowed,
  };
}

/** One server-side pending ask (e.g. plugin build) as an ApprovalPanel prompt. */
function approvalPromptFromServer(item: ServerPendingApproval): ApprovalPrompt {
  const risk = String(item.risk ?? 'medium').toLowerCase();
  const warning = approvalWarningForRisk(risk, item.reason ?? undefined);
  return {
    requestKey: item.request_id,
    toolName: item.tool,
    callId: item.call_id ?? undefined,
    reason: item.reason ?? undefined,
    title: t(`需要你确认：${item.tool}`),
    description: warning ? undefined : item.reason ?? undefined,
    warning,
    status: 'pending',
    allowLabel: '允许一次',
    rejectLabel: '拒绝并说明',
    allowAlwaysLabel: '始终允许（本会话）',
    allowAlwaysAvailable: item.allow_session_available === true && risk !== 'critical',
  };
}

/** The composer host mounts this outside the conversation scroller while input is awaiting approval. */
export function PendingApprovalDock({ events, store }: { events: AgentEvent[]; store: ReturnType<typeof useAtlasStore.getState> }) {
  const pending = pendingApprovalEvents(events);
  const [serverPending, setServerPending] = useState<ServerPendingApproval[]>([]);
  const [rejectingKey, setRejectingKey] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState('');
  const apiBaseUrl = typeof store.apiBaseUrl === 'string' ? store.apiBaseUrl : '';
  useEffect(() => {
    if (!apiBaseUrl) return undefined;
    let stopped = false;
    const refresh = async () => {
      try {
        const result = await api<{ pending?: ServerPendingApproval[] }>(apiBaseUrl, '/api/approvals');
        if (!stopped) setServerPending(Array.isArray(result.pending) ? result.pending : []);
      } catch {
        if (!stopped) setServerPending([]);
      }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [apiBaseUrl]);
  if (!pending.length && !serverPending.length) return null;
  const eventPrompts = pending.map(approvalPromptFromEvent);
  const eventKeys = new Set(eventPrompts.map((prompt) => prompt.requestKey));
  const eventCallIds = new Set(pending.flatMap((event) => {
    const approvalId = typeof event.data.approval_id === 'string' ? event.data.approval_id : '';
    return [approvalId, String(event.data.tool_call_id ?? event.id)].filter((value) => value !== '');
  }));
  const serverOnly = serverPending
    .filter((item) => !eventKeys.has(item.request_id) && !eventCallIds.has(String(item.call_id ?? '')))
    .map(approvalPromptFromServer);
  const approvals = [...eventPrompts, ...serverOnly];
  const decideOnServer = (key: string, decision: 'allow_once' | 'allow_session' | 'deny', reason?: string) => {
    void api(apiBaseUrl, `/api/approvals/${encodeURIComponent(key)}/decide`, {
      method: 'POST', json: { decision, ...(reason ? { reason } : {}) },
    }).catch(() => undefined);
  };
  const respond = (key: string, choice: 'allow_once' | 'allow_always' | 'deny', reason?: string) => {
    if (eventKeys.has(key)) {
      store.respondToApproval(key, choice, reason);
    } else {
      decideOnServer(key, choice === 'allow_always' ? 'allow_session' : choice, reason);
    }
    setRejectingKey(null);
    setRejectReason('');
  };
  const rejectOpen = rejectingKey !== null && approvals.some((prompt) => prompt.requestKey === rejectingKey);
  return <section aria-label={t("待处理审批")} aria-live="polite" className="scroll-contain max-h-[min(65vh,28rem)] shrink-0 overflow-auto @min-[520px]:max-h-[min(50vh,28rem)]">
    <ApprovalPanel approvals={approvals} title={t("待审批操作")}
      onAllow={(key) => respond(key, 'allow_once')}
      onReject={(key) => { setRejectingKey(key); setRejectReason(''); }}
      onAlways={(key) => respond(key, 'allow_always')} />
    {rejectOpen && <form aria-label={t("拒绝理由")} className="mt-2 rounded-xl bg-card px-4 py-3 ring-1 ring-line shadow-[inset_0_1px_0_var(--surface-edge)]" onSubmit={(submitEvent) => {
      submitEvent.preventDefault();
      if (!rejectingKey || !rejectReason.trim()) return;
      respond(rejectingKey, 'deny', rejectReason.trim());
    }}>
      <label className="text-[12px] text-fg-2" htmlFor="pending-approval-reason">{t(`拒绝理由`)}</label>
      <textarea id="pending-approval-reason" autoFocus rows={2} maxLength={1000} value={rejectReason}
        onChange={(changeEvent) => setRejectReason(changeEvent.target.value)}
        placeholder={t("说明为什么拒绝这次操作")}
        className="mt-1 block w-full resize-none rounded-lg bg-overlay px-2.5 py-1.5 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
      <div className="mt-2 flex items-center justify-between gap-2">
        <span className="text-[11px] tabular-nums text-fg-3">{rejectReason.length}/1000</span>
        <span className="flex gap-2">
          <Button type="button" variant="ghost" onClick={() => { setRejectingKey(null); setRejectReason(''); }}>{t(`取消`)}</Button>
          <Button type="submit" disabled={!rejectReason.trim()}>{t(`提交拒绝`)}</Button>
        </span>
      </div>
    </form>}
  </section>;
}

function Approval({ event, store }: { event: AgentEvent; store: ReturnType<typeof useAtlasStore.getState> }) {
  const [details, setDetails] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState('');
  const data = event.data;
  const response = store.getRun(event.runId)?.events.find((item) => respondsToApproval(item, event));
  const choice = response?.data.choice;
  const allowAlwaysAvailable = (data.allow_session_available === true || data.allow_always_available === true)
    && String(data.risk ?? data.risk_level ?? '').toLowerCase() !== 'critical';
  const permissionScope = data.permission_scope && typeof data.permission_scope === 'object' ? data.permission_scope as Record<string, unknown> : null;
  const toolName = String(data.tool ?? data.name ?? '未知工具');
  const args = data.input ?? data.arguments;
  const warning = approvalWarningFor(data);
  const { verb, target } = describeTool(toolName, args);
  return <div className={cn('my-4 overflow-hidden rounded-2xl bg-card ring-1 shadow-[inset_0_1px_0_var(--surface-edge),0_1px_2px_rgba(0,0,0,.05),0_10px_24px_-18px_rgba(0,0,0,.22)]',
    warning !== undefined && !choice ? 'ring-danger/35' : 'ring-line')} onKeyDown={(keyEvent) => {
    if (!keyEvent.altKey || keyEvent.ctrlKey || keyEvent.metaKey || keyEvent.shiftKey || keyEvent.nativeEvent.isComposing || (keyEvent.nativeEvent as KeyboardEvent).keyCode === 229) return;
    const target = keyEvent.target;
    if (target instanceof HTMLElement && (target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName))) return;
    if (keyEvent.key === '1') { keyEvent.preventDefault(); if (!choice) store.respondToApproval(event.id, 'allow_once'); }
    else if (keyEvent.key === '2' && allowAlwaysAvailable) { keyEvent.preventDefault(); if (!choice) store.respondToApproval(event.id, 'allow_always'); }
    else if (keyEvent.key === '3') { keyEvent.preventDefault(); if (!choice) setRejecting(true); }
  }}>
    <div role="status" className={cn('flex items-center gap-2 border-b border-line px-4 py-2 text-[12px] font-medium text-fg', choice ? (choice === 'deny' ? 'bg-danger-soft' : 'bg-ok-soft') : 'bg-warn-soft')}>
      {choice === 'deny' ? <X size={14} className="shrink-0 text-danger" aria-hidden="true" />
        : choice ? <Check size={14} className="shrink-0 text-ok" aria-hidden="true" />
          : <ShieldAlert size={14} className="shrink-0 text-warn" aria-hidden="true" />}
      {choice === 'deny' ? t("已拒绝") : choice === 'allow_always' ? t("始终允许") : choice ? t("已允许一次") : t("等待审批")}
    </div>
    <div className="px-4 pb-3.5 pt-3">
      <div className="min-w-0">
        <p className="m-0 [overflow-wrap:anywhere] text-[14px] font-semibold text-heading">{t(`需要你确认：${verb}${target ? <code className="ml-1.5 rounded-[5px] bg-code px-1.5 font-mono text-[12.5px] font-normal text-fg-2">{target}</code> : null}`)}</p>
        {typeof data.description === 'string' && data.description && <p className="mt-1 mb-0 [overflow-wrap:anywhere] text-[13px] text-fg-2">{data.description}</p>}
        {warning !== undefined && <div className="mt-2"><ApprovalWarning warning={warning} /></div>}
        {permissionScope && <p className="mt-1 mb-0 [overflow-wrap:anywhere] text-[12px] text-fg-2">{t(`始终允许范围：${String(permissionScope.workspace ?? '')} · ${String(permissionScope.tool ?? toolName)}${permissionScope.resource ? ` · ${String(permissionScope.resource)}` : ' · 精确调用'}`)}</p>}
        {!permissionScope && Boolean(data.scope || data.resource) && <p className="mt-1 mb-0 [overflow-wrap:anywhere] text-[12px] text-fg-2">{t(`范围：${String(data.scope ?? '单次请求')}${data.resource ? ` · 资源：${String(data.resource)}` : ''}`)}</p>}
        {choice
          ? <p className="mt-2.5 mb-0 flex items-center gap-1.5 text-[13px] text-fg-2">{choice === 'deny' ? <><X size={14} className="text-danger" />{t("已拒绝")}{typeof response?.data.reason === 'string' && response.data.reason ? `：${response.data.reason}` : ''}</> : <><Check size={14} className="text-ok" />{choice === 'allow_always' ? response?.data.source === 'persisted_grant' ? t("按已保存的始终允许规则通过") : t("始终允许") : t("已允许一次")}</>}</p>
          : <>
            <div className="mt-3 flex flex-wrap gap-2">
              <Button variant="primary" title={t("快捷键 Alt+1")} onClick={() => store.respondToApproval(event.id, 'allow_once')}>{t(`允许一次`)}</Button>
              {allowAlwaysAvailable && <Button title={t("快捷键 Alt+2")} onClick={() => store.respondToApproval(event.id, 'allow_always')}>{t(`始终允许`)}</Button>}
              <Button title={t("快捷键 Alt+3")} onClick={() => setRejecting((value) => !value)}>{t(`拒绝并说明`)}</Button>
              {args !== undefined && <Button variant="ghost" onClick={() => setDetails((open) => !open)}>{details ? t("收起详情") : t("查看详情")}</Button>}
            </div>
            {rejecting && <form className="mt-3 grid gap-2" onSubmit={(submitEvent) => { submitEvent.preventDefault(); if (!reason.trim()) return; store.respondToApproval(event.id, 'deny', reason); }}>
              <label className="text-[12px] text-fg-2">{t(`拒绝理由`)}</label>
              <textarea autoFocus rows={2} maxLength={1000} value={reason} onChange={(changeEvent) => setReason(changeEvent.target.value)} placeholder={t("说明为什么拒绝这次操作")} className="rounded-lg bg-overlay px-2.5 py-1.5 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]"
                onKeyDown={(keyEvent) => { if (keyEvent.defaultPrevented || isImeComposing(keyEvent)) return; if (isSubmitEnter(keyEvent) && (keyEvent.ctrlKey || keyEvent.metaKey)) { keyEvent.preventDefault(); if (reason.trim()) store.respondToApproval(event.id, 'deny', reason); } if (keyEvent.key === 'Escape') { keyEvent.preventDefault(); setRejecting(false); } }} />
              <div className="flex items-center justify-between gap-2"><span className="text-[11px] tabular-nums text-fg-3">{reason.length}/1000</span><span className="flex gap-2"><Button type="button" variant="ghost" onClick={() => setRejecting(false)}>{t(`取消`)}</Button><Button type="submit" disabled={!reason.trim()}>{t(`提交拒绝`)}</Button></span></div>
            </form>}
          </>}
        {details && args !== undefined && <pre className="scroll-contain anim-fade mt-3 mb-0 max-h-60 overflow-auto rounded-lg bg-code px-3 py-2.5 font-mono text-[12.5px] leading-[1.6] whitespace-pre-wrap [overflow-wrap:anywhere] text-fg-2 ring-1 ring-line ring-inset">{typeof args === 'string' ? args : JSON.stringify(args, null, 2)}</pre>}
      </div>
    </div>
  </div>;
}

type Store = ReturnType<typeof useAtlasStore.getState>;

function SessionProposal({ event, store }: { event: AgentEvent; store: Store }) {
  const eventId = String(event.data.event_id ?? '');
  const run = store.getRun(event.runId);
  const answer = store.answers[eventId];
  const [starting, setStarting] = useState(false);
  const title = String(event.data.title ?? '后台会话');
  const description = String(event.data.description ?? event.data.question ?? '');
  const task = String(event.data.task ?? '');
  const parentId = run?.conversationId ?? store.activeConversationId;
  const childId = answer?.startsWith('started:') ? answer.slice('started:'.length) : '';
  const childRun = childId ? [...store.runs].reverse().find((item) => item.conversationId === childId) : undefined;
  const [reportedStatus, setReportedStatus] = useState<string | null>(null);
  useEffect(() => {
    if (!childId) { setReportedStatus(null); return; }
    let stopped = false;
    const refresh = async () => {
      try {
        const activity = await api<{ items: Array<{ conversation_id: string; status: string }> }>(store.apiBaseUrl, '/api/conversation-activity?limit=100');
        if (!stopped) setReportedStatus(activity.items.find((item) => item.conversation_id === childId)?.status ?? null);
      } catch { /* The live run event remains the fallback when activity polling is unavailable. */ }
    };
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2000);
    return () => { stopped = true; window.clearInterval(timer); };
  }, [childId, store.apiBaseUrl]);
  const childStatus = reportedStatus ?? childRun?.status;
  const canDecide = answer === undefined && (!run || !['completed', 'failed', 'cancelled'].includes(run.status));
  const openChild = () => {
    if (!childId) return;
    if (window.atlasDesktop?.openConversationWindow) window.atlasDesktop.openConversationWindow(childId);
    else {
      const conversation = store.conversations.find((item) => item.id === childId);
      if (conversation) void store.openConversation(conversation);
    }
  };
  return <div className="my-4 overflow-hidden rounded-xl card-surface">
    <div className="flex items-start gap-3.5 px-4 py-3.5">
      <MessageCircleQuestion size={18} className="mt-0.5 shrink-0 text-brand" />
      <div className="min-w-0 flex-1">
        <p className="m-0 [overflow-wrap:anywhere] text-[14px] font-semibold text-heading">{t(`建议另开会话：${title}`)}</p>
        <p className="mt-1 mb-0 [overflow-wrap:anywhere] text-[13px] text-fg-2">{description}</p>
        {answer?.startsWith('started:') ? <div className="mt-3 flex items-center gap-2 text-[12.5px] text-fg-2">
          <span>{childStatus && !['completed', 'failed', 'cancelled'].includes(childStatus) ? t("后台会话正在运行") : childStatus === 'completed' ? t("后台会话已完成") : childStatus === 'failed' ? t("后台会话失败") : childStatus === 'cancelled' ? t("后台会话已停止") : t("后台会话已启动")}</span>
          <Button size="sm" variant="ghost" onClick={openChild}>{t(`打开会话`)}</Button>
        </div> : answer !== undefined ? <p className="mt-3 mb-0 text-[12.5px] text-fg-3">{t(`已忽略这个建议。`)}</p>
          : canDecide ? <div className="mt-3 flex gap-2">
            <Button variant="primary" disabled={starting} onClick={() => { void (async () => {
              setStarting(true);
              const id = await store.startProposedConversation(title, task, parentId);
              if (id) store.answerInput(event.runId, eventId, `started:${id}`);
              setStarting(false);
            })(); }}>{starting ? t("正在启动…") : t("开始")}</Button>
            <Button variant="ghost" onClick={() => store.answerInput(event.runId, eventId, 'ignored')}>{t(`忽略`)}</Button>
          </div> : <p className="mt-3 mb-0 text-[12.5px] text-fg-3">{t(`任务已经结束，这个建议没有执行。`)}</p>}
      </div>
    </div>
  </div>;
}

interface PlanStep { id?: string; title?: string; verification?: string }

/** Plan mode stops after exploring; nothing changes until the plan is approved. */
function Plan({ event, store }: { event: AgentEvent; store: Store }) {
  const [adding, setAdding] = useState(false);
  const [edits, setEdits] = useState('');
  const eventId = String(event.data.event_id ?? '');
  const plan = (event.data.plan && typeof event.data.plan === 'object' ? event.data.plan : {}) as { goal?: string; subtasks?: PlanStep[]; steps?: string };
  const steps = Array.isArray(plan.subtasks) ? plan.subtasks : [];
  const decided = store.answers[eventId];
  const run = store.getRun(event.runId);
  const open = decided === undefined && (!run || !['completed', 'failed', 'cancelled'].includes(run.status));
  return <div className="my-4 overflow-hidden rounded-xl card-surface">
    <div className="px-4 py-3.5">
      <p className="m-0 flex items-center gap-2 [overflow-wrap:anywhere] text-[14px] font-semibold text-heading"><ListChecks size={17} className="shrink-0 text-brand" />{t("计划：")}{plan.goal ?? t("待确认")}</p>
      {steps.length > 0
        ? <ol className="mt-3 mb-0 grid list-none gap-2 p-0 text-[13.5px]">
          {steps.map((step, index) => <li key={step.id ?? index} className="flex gap-2.5">
            <CircleDashed size={15} className="mt-[3px] shrink-0 text-fg-3" />
            <span className="min-w-0"><span className="text-fg">{step.title ?? step.id}</span>{step.verification && <small className="block text-[12px] text-fg-3">{t(`怎么验证：${step.verification}`)}</small>}</span>
          </li>)}
        </ol>
        : plan.steps && <div className="mt-2 text-[13.5px] whitespace-pre-wrap text-fg-2">{plan.steps}</div>}
      {decided !== undefined
        ? <p className="mt-3 mb-0 flex items-center gap-1.5 text-[13px] text-fg-2"><Check size={14} className="text-ok" />{decided === 'approved' ? t("已批准，按计划执行") : t(`已批准，并补充：${decided}`)}</p>
        : open ? <>
          {adding && <textarea autoFocus value={edits} onChange={(changeEvent) => setEdits(changeEvent.target.value)} rows={3} placeholder={t("描述要调整、删除或新增的步骤")} aria-label={t("修改计划")}
            className="mt-3 block w-full resize-none rounded-[9px] bg-sunken p-2.5 text-[13.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />}
          <div className="mt-3 flex flex-wrap gap-2">
            <Button variant="primary" onClick={() => store.approvePlan(event.runId, eventId, adding ? edits : '')}>{adding && edits.trim() ? t("按修改后的计划执行") : t("按计划执行")}</Button>
            {!adding && <Button onClick={() => setAdding(true)}>{t(`修改计划`)}</Button>}
            <Button variant="ghost" onClick={() => store.stopTask()}>{t(`不执行`)}</Button>
          </div>
        </> : <p className="mt-3 mb-0 text-[13px] text-fg-3">{t(`这个计划没有执行。`)}</p>}
    </div>
  </div>;
}

/** Turn a run that worked into a recipe that can be re-run with new parameters. */
function SaveRecipe({ runId, store }: { runId: string; store: Store }) {
  const [naming, setNaming] = useState(false);
  const [name, setName] = useState('');
  const [saved, setSaved] = useState(false);
  if (saved) return <span className="ml-2 inline-flex items-center gap-1 text-ok"><Check size={13} />{t("已存为配方，/recipe 可以复跑")}</span>;
  if (!naming) return <button className="ml-2 inline-flex items-center gap-1 text-fg-2 hover:text-fg" onClick={() => setNaming(true)}><BookMarked size={13} />{t("存为配方")}</button>;
  return <form className="ml-2 inline-flex items-center gap-1.5" onSubmit={(event) => { event.preventDefault(); if (name.trim()) void store.saveRecipe(runId, name).then((ok) => setSaved(ok)); }}>
    <input autoFocus value={name} onChange={(event) => setName(event.target.value)} placeholder={t("配方名称")} aria-label={t("配方名称")}
      className="h-6 w-36 rounded-md bg-sunken px-2 text-[12.5px] text-fg outline-none shadow-[inset_0_0_0_1px_var(--line)] focus:shadow-[inset_0_0_0_1px_var(--brand)]" />
    <button type="submit" disabled={!name.trim()} className="text-fg-2 hover:text-fg disabled:opacity-40">{t(`保存`)}</button>
    <button type="button" onClick={() => setNaming(false)} className="text-fg-3 hover:text-fg">{t(`取消`)}</button>
  </form>;
}

/** Several workers ran side by side; one line each, then the coordinator's summary. */
function WorkerGroup({ item }: { item: Extract<TimelineItem, { kind: 'group' }> }) {
  const ok = item.results.filter((result) => result.accepted === true).length;
  const unverified = item.results.filter((result) => result.accepted === undefined).length;
  return <div className="my-4 overflow-hidden rounded-xl card-surface px-4 py-3.5 text-[13px]">
    <p className="m-0 flex items-center gap-2 font-semibold text-heading"><Users size={15} className="shrink-0 text-brand" /><span className="tabular-nums">{t(`${item.results.length} 个 Worker 并行完成`)}</span>
      <span className="font-normal tabular-nums text-fg-3">{t(`${ok} 个验收通过${unverified ? `，${unverified} 个未验收` : ''}${item.results.length - ok - unverified ? `，${item.results.length - ok - unverified} 个未通过` : ''}`)}</span></p>
    <ul className="m-0 mt-2 grid list-none gap-1 p-0">
      {item.results.map((result) => {
        const good = result.accepted === true;
        return <li key={result.index} className="flex items-start gap-2" title={result.summary}>
          {good ? <Check size={14} className="mt-0.5 shrink-0 text-ok" /> : <X size={14} className="mt-0.5 shrink-0 text-danger" />}
          <span className="min-w-0 flex-1 text-fg-2">{result.title || `Worker ${result.index + 1}`} <span className="text-fg-3">{good ? t("验收通过") : result.accepted === false ? t("验收未通过") : result.status === 'failed' ? t("执行失败") : t("未验收")}</span>{result.verifier_note && <span className="block text-fg-3">{result.verifier_note}</span>}</span>
          {result.changed_files.length > 0 && <span className="shrink-0 text-[12px] text-fg-3" title={result.changed_files.join('\n')}>{t(`改了 ${result.changed_files.length} 个文件`)}</span>}
          {(result.summary || result.changed_files.length > 0) && <details className="basis-full pl-5 text-[12px] text-fg-3">
            <summary className="cursor-pointer">{t(`查看 Worker 结果和改动`)}</summary>
            {result.summary && <p className="my-1 whitespace-pre-wrap text-fg-2">{result.summary}</p>}
            {result.changed_files.length > 0 && <ul className="my-1 list-disc pl-4">{result.changed_files.map((path) => <li key={path} className="[overflow-wrap:anywhere]">{path}</li>)}</ul>}
          </details>}
        </li>;
      })}
    </ul>
    {item.summary && <p className="m-0 mt-2.5 whitespace-pre-wrap border-t border-line pt-2.5 leading-[1.7] text-fg-2">{item.summary}</p>}
  </div>;
}

const CHECK_KIND: Record<string, string> = localizeTable({ lint: '代码检查', typecheck: '类型检查', test: '测试', all: '全部检查' });

/** Structured lint / type / test results: counts up top, the problems listed with their location. */
function Checks({ item }: { item: Extract<TimelineItem, { kind: 'checks' }> }) {
  const [open, setOpen] = useState(item.results.failed > 0);
  const { results } = item;
  const failed = results.failed > 0 || results.items.some((entry) => entry.severity === 'error');
  const shown = open ? results.items.slice(0, 50) : [];
  return <div className="my-4 overflow-hidden rounded-xl card-surface text-[13px]">
    <button onClick={() => setOpen((value) => !value)} disabled={!results.items.length} className="flex w-full items-center gap-2 px-4 py-3 text-left">
      {failed ? <X size={15} className="shrink-0 text-danger" /> : <Check size={15} className="shrink-0 text-ok" />}
      <b className="shrink-0 font-semibold text-heading">{CHECK_KIND[results.kind] ?? t("检查")}</b>
      <span className="min-w-0 truncate text-fg-3" title={results.tool}>{results.tool}</span>
      <span className="ml-auto flex items-center gap-2 tabular-nums text-[12.5px]">
        <span className="text-ok">{t(`通过 ${results.passed}`)}</span>
        {results.failed > 0 && <span className="text-danger">{t(`失败 ${results.failed}`)}</span>}
        {results.skipped > 0 && <span className="text-fg-3">{t(`跳过 ${results.skipped}`)}</span>}
        {results.items.length > 0 && <ChevronRight size={14} className={cn('text-fg-3 transition-transform duration-150 ease-[var(--ease-out)]', open && 'rotate-90')} />}
      </span>
    </button>
    {shown.length > 0 && <ul className="scroll-contain m-0 grid max-h-[320px] list-none gap-1 overflow-auto border-t border-line px-4 py-2.5 font-mono text-[12px]">
      {shown.map((entry, index) => <li key={index} className="flex gap-2">
        <span className={cn('shrink-0', entry.severity === 'error' ? 'text-danger' : entry.severity === 'warning' ? 'text-brand' : 'text-fg-3')}>{entry.severity === 'error' ? t("错误") : entry.severity === 'warning' ? t("警告") : t("提示")}</span>
        {entry.file && <span className="shrink-0 text-fg-2">{entry.file}{entry.line ? `:${entry.line}` : ''}</span>}
        <span className="min-w-0 text-fg-3">{entry.test ? `${entry.test}：` : ''}{entry.message}</span>
      </li>)}
      {results.items.length > shown.length && <li className="text-fg-3">{t(`还有 ${results.items.length - shown.length} 条…`)}</li>}
    </ul>}
  </div>;
}

const relativeTo = (root: string, path: string) => {
  const base = root.replace(/[\\/]+$/, '');
  return base && path.toLowerCase().startsWith(base.toLowerCase()) ? path.slice(base.length).replace(/^[\\/]+/, '') || path : path;
};

/** LSP 编辑后的新增诊断：默认只占一行，点开看明细（后端最多带 20 条）。 */
function LspNotice({ item }: { item: Extract<TimelineItem, { kind: 'lsp' }> }) {
  const [open, setOpen] = useState(false);
  const name = item.path.split(/[\\/]/).pop() || item.path || '文件';
  const truncated = item.count > item.diagnostics.length;
  return <div className="my-2 text-[12.5px] text-fg-2">
    <button type="button" onClick={() => setOpen((value) => !value)} aria-expanded={open}
      className="pressable -mx-2 flex w-[calc(100%+1rem)] items-center gap-2 rounded-lg px-2 py-0.5 text-left hover:bg-hover">
      <FileWarning size={13} className="shrink-0 text-brand" />
      <span className="min-w-0 flex-1 truncate tabular-nums" title={name}>{t(`发现 ${item.count} 个新问题 · ${name}`)}</span>
      <ChevronRight size={12} className={cn('shrink-0 text-fg-3 transition-transform duration-150 ease-[var(--ease-out)]', open && 'rotate-90')} />
    </button>
    {open && <div className="anim-fade mt-1.5 mb-1">
      <DiagnosticsList diagnostics={item.diagnostics} />
      {truncated && <p className="m-0 mt-1 text-[11.5px] text-fg-3">{t(`仅显示前 20 条`)}</p>}
    </div>}
  </div>;
}

/** First run in a directory: its AGENTS.md / CLAUDE.md only reach the Agent once you trust the directory. */
function Trust({ event, store }: { event: AgentEvent; store: Store }) {
  const eventId = String(event.data.event_id ?? '');
  const files = Array.isArray(event.data.files) ? event.data.files as Array<{ path?: string; bytes?: number }> : [];
  const answer = store.answers[eventId];
  const open = answer === undefined && store.getRun(event.runId)?.status === 'waiting';
  return <div className="my-4 overflow-hidden rounded-xl card-surface">
    <div className="flex items-start gap-3.5 px-4 py-3.5">
      <FileCheck2 size={18} className="mt-0.5 shrink-0 text-brand" />
      <div className="min-w-0 flex-1">
        <p className="m-0 text-[14px] font-semibold text-heading">{t(`要不要信任这个目录的规则文件？`)}</p>
        <p className="mt-1 mb-0 [overflow-wrap:anywhere] text-[13px] text-fg-2">{t(`信任后，下面这些文件会作为指令交给 Atlas。规则文件可以让 Atlas 做任何事，只信任你了解的项目。`)}</p>
        <p className="mt-1.5 mb-0 truncate font-mono text-[12px] text-fg-3" title={String(event.data.root ?? '')}>{String(event.data.root ?? '')}</p>
        <ul className="mt-1 mb-0 list-none p-0 font-mono text-[12px] tabular-nums text-fg-2">{files.map((file) => <li key={file.path} className="truncate" title={file.path}>{relativeTo(String(event.data.root ?? ''), file.path ?? '')}{file.bytes ? `（${Math.max(1, Math.round(file.bytes / 1024))} KB）` : ''}</li>)}</ul>
        {answer !== undefined
          ? <p className="mt-2.5 mb-0 flex items-center gap-1.5 text-[13px] text-fg-2">{answer === 'trusted' ? <><Check size={14} className="text-ok" />{t("已信任，以后不再询问")}</> : <><X size={14} className="text-fg-3" />{t("这次不加载规则文件")}</>}</p>
          : open ? <div className="mt-3 flex gap-2">
            <Button variant="primary" onClick={() => store.trustRules(event.runId, eventId, true)}>{t(`信任并加载`)}</Button>
            <Button onClick={() => store.trustRules(event.runId, eventId, false)}>{t(`不加载，继续`)}</Button>
          </div> : <p className="mt-2 mb-0 text-[13px] text-fg-3">{t(`任务已经结束。`)}</p>}
      </div>
    </div>
  </div>;
}

type BuiltinKind = Exclude<TimelineItem['kind'], 'extension'>;
type BuiltinProps<K extends BuiltinKind> = ConversationNodeProps & { item: Extract<TimelineItem, { kind: K }> };

function builtinRenderer<K extends BuiltinKind>(
  kind: K,
  render: (props: BuiltinProps<K>) => ReactNode,
): readonly [K, ComponentType<ConversationNodeProps>] {
  const Renderer: ComponentType<ConversationNodeProps> = (props) =>
    props.item.kind === kind ? render(props as BuiltinProps<K>) : null;
  return [kind, Renderer];
}

const builtinConversationNodeRenderers: Array<readonly [BuiltinKind, ComponentType<ConversationNodeProps>]> = localizeTable([
  builtinRenderer('user', ({ item, context }) => <ConversationMessage key={item.id} id={item.id} role="user" content={item.content} username={context.username} note={item.steered ? '插话' : undefined} createdAt={item.timestamp} />),
  builtinRenderer('reply', ({ item, context, firstInTurn }) => <ConversationMessage key={item.id} role="assistant" content={item.content} username={context.username} continued={!firstInTurn} streaming={item.streaming} createdAt={item.timestamp}
    status={item.status ?? (item.streaming ? '正在回复' : undefined)} working={item.streaming && context.busy} />),
  builtinRenderer('reasoning', ({ item, context, firstInTurn, last }) => <div key={item.id}>
    {firstInTurn && <TurnHeader working={last && context.busy} />}
    <ReasoningBlock text={item.text} streaming={last && context.busy && item.source === 'run.status'} startedAt={item.startedAt} endedAt={item.endedAt} truncated={item.truncated} />
  </div>),
  builtinRenderer('steps', ({ item, context, firstInTurn, last }) => <div key={item.id}>
    {firstInTurn && <TurnHeader working={last && context.busy} />}
    <StepTrack steps={item.steps} live={last && context.busy} runId={context.events[0]?.runId ?? ''} store={context.store} onCancelSubtask={(subtaskId) => { const runId = context.events[0]?.runId; if (runId) context.store.cancelSubtask(runId, subtaskId); }} />
  </div>),
  builtinRenderer('artifact', ({ item, context }) => <div key={item.id} className="my-3 flex items-center gap-3 rounded-xl card-surface px-3.5 py-2.5 text-[13px]">
    <FileText size={16} className="shrink-0 text-brand" />
    <div className="min-w-0 flex-1"><b className="font-medium text-fg">{item.name}</b>{item.summary && <p className="m-0 truncate text-fg-3">{item.summary}</p>}</div>
    <Button size="sm" variant="ghost" onClick={() => context.setTab('artifacts')}>{t(`查看`)}</Button>
  </div>),
  builtinRenderer('approval', ({ item, context }) => <Approval key={item.id} event={item.event} store={context.store} />),
  builtinRenderer('question', ({ item, context }) => item.event.data.proposal === true
    ? <SessionProposal key={item.id} event={item.event} store={context.store} />
    : isPlanReviewIntent(item.event) ? <Plan key={item.id} event={item.event} store={context.store} />
      : <PendingQuestionRow key={item.id} event={item.event} onStopRun={context.store.stopTask} />),
  builtinRenderer('plan', ({ item, context }) => <Plan key={item.id} event={item.event} store={context.store} />),
  builtinRenderer('trust', ({ item, context }) => <Trust key={item.id} event={item.event} store={context.store} />),
  builtinRenderer('foreground', ({ item, context }) => {
    const data = item.event.data;
    return <div key={item.id} className="my-4"><ForegroundConfirmCard apiBaseUrl={context.store.apiBaseUrl} runId={item.event.runId}
      reason={typeof data.reason === 'string' && data.reason ? data.reason : 'Atlas 想在你正在使用的窗口里操作'}
      target={typeof data.target === 'string' ? data.target : undefined} /></div>;
  }),
  builtinRenderer('handoff', ({ item, context }) => {
    const data = item.event.data;
    const url = typeof data.url === 'string' ? data.url : undefined;
    return <div key={item.id} className="my-4"><BrowserHandoffCard apiBaseUrl={context.store.apiBaseUrl} runId={item.event.runId}
      reason={typeof data.reason === 'string' && data.reason ? data.reason : '浏览器这一步需要你搭把手'} url={url}
      onOpenPanel={() => { if (url && context.onOpenBrowser) context.onOpenBrowser(url); else context.setTab('browser'); }} /></div>;
  }),
  builtinRenderer('group', ({ item }) => <WorkerGroup key={item.id} item={item} />),
  builtinRenderer('checks', ({ item }) => <Checks key={item.id} item={item} />),
  builtinRenderer('notice', ({ item }) => <div key={item.id} className="my-3 flex items-center gap-2 text-[12.5px] text-fg-2">
    {item.tone === 'switch' ? <Repeat2 size={13} className="shrink-0 text-brand" /> : item.tone === 'goal' ? <Target size={13} className="shrink-0 text-brand" /> : item.tone === 'todo' ? <ListChecks size={13} className="shrink-0 text-brand" /> : <FlaskConical size={13} className="shrink-0 text-brand" />}
    <span>{item.text}</span>
  </div>),
  builtinRenderer('lsp', ({ item }) => <LspNotice key={item.id} item={item} />),
  builtinRenderer('review', ({ item, context }) => <ReviewFindingsCard key={item.id} item={item} store={context.store} />),
  builtinRenderer('component', ({ item, context }) => <StructuredComponentCard key={item.component.id} item={item.component} store={context.store} />),
  builtinRenderer('cancelled', ({ item }) => <div key={item.id} className="my-4 flex items-center gap-2 text-[12.5px] text-fg-3"><Square size={12} />{item.reason ? t(`会话已结束：${item.reason}`) : t("你停止了这次任务")}</div>),
  builtinRenderer('done', ({ item, context }) => <DoneLine key={item.id} item={item} events={context.events} store={context.store} setTab={context.setTab} />),
  builtinRenderer('failed', ({ item, context }) => {
    const failedEvent = context.events.find((event) => event.id === item.id && event.type === 'run.failed');
    const runId = failedEvent?.runId ?? '';
    const canRetry = Boolean(runId && context.store.runPrompts[runId]);
    return <div key={item.id} role="alert" className="my-4 rounded-xl bg-card px-4 py-3 text-[13px] text-fg-2 ring-1 ring-danger/30 shadow-[inset_0_1px_0_var(--surface-edge)]">
      {item.reason && <p className="m-0 mb-1 font-medium tabular-nums text-danger">{item.service ? t(`服务 ${item.service}：`) : ''}{item.reason}{item.status ? `（HTTP ${item.status}）` : ''}</p>}
      <p className="m-0 text-fg">{t(`没能完成：${item.detail}`)}</p>
      {item.reason && <p className="m-0 mt-2 text-[12px] tabular-nums text-fg-2">{t(`${item.retryAfterSeconds != null ? `约 ${Math.max(0, Math.ceil(item.retryAfterSeconds))} 秒后可以重试。` : '服务没有提供可用的重试时间，请稍后重试。'}${' '}发送补充说明可以续接这项任务。`)}</p>}
      {canRetry && <div className="mt-2">
        <Button size="sm" variant="secondary" aria-label={t("重试这次任务")} onClick={() => context.store.retryRun(runId)}>
          <RotateCcw size={13} />{t("重试这次任务")}
        </Button>
      </div>}
    </div>;
  }),
]);

for (const [kind, renderer] of builtinConversationNodeRenderers) conversationNodeRenderers.set(kind, renderer);
