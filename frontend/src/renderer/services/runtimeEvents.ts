import { localizeTable } from './i18n';
import type { AgentEvent, AgentRun, AgentRunPhase, AgentRunStatus } from '../../types/runtime';

export interface RuntimeEventEnvelope {
  type: 'agent_event';
  event_id: string;
  run_id: string;
  sequence: number;
  timestamp: string;
  event: string;
  data?: Record<string, unknown>;
}

const statuses = new Set<AgentRunStatus>(['idle', 'planning', 'running', 'waiting', 'paused', 'completed', 'failed', 'cancelled']);
const phases = new Set<AgentRunPhase>(['planning', 'reasoning', 'execution', 'verification', 'final']);

export function isRuntimeEvent(value: unknown): value is RuntimeEventEnvelope {
  if (!value || typeof value !== 'object') return false;
  const event = value as Partial<RuntimeEventEnvelope>;
  return event.type === 'agent_event' && typeof event.event_id === 'string' && typeof event.run_id === 'string'
    && Number.isInteger(event.sequence) && typeof event.timestamp === 'string' && typeof event.event === 'string';
}

const DOCUMENT_KIND: Record<string, string> = localizeTable({ document: '生成了 Word 文档', spreadsheet: '生成了 Excel 表格', presentation: '生成了 PPT 演示文稿' });

export function normalizeRuntimeEvent(envelope: RuntimeEventEnvelope): AgentEvent | null {
  // 已知事件才会被渲染；新的 wire 事件（如 lsp.diagnostics、review.findings、X2 的 computer.* / browser.*）加入这里即可显示。
  const known = new Set(['run.started', 'run.status', 'run.phase', 'run.background', 'message.delta', 'message.rollback', 'message.completed', 'tool.preparing', 'tool.started', 'tool.output', 'tool.completed', 'approval.required', 'approval.responded', 'artifact.updated', 'run.paused', 'run.resumed', 'run.plan.updated', 'run.steered', 'run.usage', 'run.todos', 'rules.loaded', 'run.context.sources', 'input.required', 'run.plan.proposed', 'subtask.started', 'subtask.progress', 'subtask.output', 'subtask.completed', 'subtask.group_completed', 'subtask.background_completed', 'check.results', 'rules.trust_required', 'hook.ran', 'run.model_switched', 'run.verify_nudge', 'session.title', 'process.completed', 'run.compaction.progress', 'run.recovery.notice', 'context.window.switched', 'chapter.marked', 'lsp.diagnostics', 'review.findings', 'run.completed', 'run.failed', 'run.cancelled', 'run.stalled',
    // HPACK-56: the backend stall watchdog found outstanding inbound work with no progress.
    // ConversationActivity renders it as a yellow notice (message + hint), never as an error.
    // X2 电脑操控：前台确认、恢复与每一步动作（供 ForegroundConfirmCard / ComputerEdgeBar / ComputerReplayPanel）。
    'computer.foreground_required', 'computer.foreground_resumed', 'computer.foreground_denied', 'computer.step', 'computer.frame',
    // X2 浏览器代理：交接确认与结果、面板地址同步、录制中的每一步（供 BrowserHandoffCard / BrowserRecorderPanel）。
    'browser.handoff_required', 'browser.handoff_resolved', 'browser.panel.sync', 'browser.step', 'browser.artifact',
    'browser.vault_fill_denied', 'mcp.startup.progress', 'mcp.resource.updated', 'mcp.oauth.required', 'media.ocr.progress', 'canvas.update', 'component.push',
    // W9: stream resilience degradation, deliverables and agent-team panels.
    'model.stream.degraded', 'deliverable.presented', 'team.updated',
    // Already rendered elsewhere but dropped here — a name missing from this set is a silent
    // runtime drop, not a type error. Steer feedback (ConversationActivity:322) and the goal
    // notices (timeline goal case) both used to be unreachable for exactly that reason.
    'subtask.steered', 'subtask.steer_rejected', 'run.steer.rejected',
    'goal.updated', 'goal.continuation', 'safety.reviewed', 'moa.references', 'run.context.warning']);
  known.add('process.notification');
  const base = { id: envelope.event_id, runId: envelope.run_id, sequence: envelope.sequence, timestamp: envelope.timestamp };
  // Office files and other generated documents: shown like any other artifact.
  if (envelope.event === 'artifact.created') {
    const data = envelope.data ?? {};
    const path = String(data.path ?? '');
    const title = typeof data.title === 'string' && data.title.trim() ? data.title.trim() : '';
    const summary = typeof data.summary === 'string' && data.summary.trim() ? data.summary.trim() : '';
    return { ...base, type: 'artifact.updated', data: {
      ...data, artifact_id: `created:${path || envelope.event_id}`, artifact_type: 'file',
      name: title || path.split(/[\\/]/).pop() || '文件',
      summary: summary || DOCUMENT_KIND[String(data.kind)] || '生成了文件',
    } };
  }
  if (!known.has(envelope.event)) return null;
  return { ...base, type: envelope.event as AgentEvent['type'], data: envelope.data ?? {} };
}

/** 单次运行的常驻事件上限；超出后丢弃中段的流式 delta，保留首尾与关键事件。 */
export const MAX_RUN_EVENTS = 2_000;
/** 裁剪后保留的头尾事件数：开头保留 run.started 等上下文，尾部保留当前流式进度。 */
const TRIM_HEAD_EVENTS = 12;
const TRIM_TAIL_EVENTS = 1_200;

/**
 * 把事件数组裁剪到上限以内。
 *
 * 优先级：头部 12 条（run.started 等）→ 尾部最新 1200 条（当前流式内容）→ 中段全部非 delta 事件
 * （审批、工具、计划等关键节点）→ 中段最早的 delta 补齐剩余预算。整个过程中事件顺序保持不变。
 * @param events 当前事件数组。
 * @param max 上限（默认 {@link MAX_RUN_EVENTS}）。
 * @returns 裁剪后的事件与真实丢弃条数。
 */
export function trimRunEvents(
  events: readonly AgentEvent[],
  max: number = MAX_RUN_EVENTS,
): { events: AgentEvent[]; dropped: number } {
  if (events.length <= max) return { events: events as AgentEvent[], dropped: 0 };
  const headCount = Math.min(TRIM_HEAD_EVENTS, max);
  const tailCount = Math.min(TRIM_TAIL_EVENTS, max - headCount);
  const middleBudget = max - headCount - tailCount;
  const middleEnd = events.length - tailCount;
  const head = events.slice(0, headCount);
  const middle = events.slice(headCount, middleEnd);
  const tail = events.slice(middleEnd);
  const nonDelta = middle.filter((event) => event.type !== 'message.delta');
  const chosenNonDelta = nonDelta.length <= middleBudget ? nonDelta : nonDelta.slice(nonDelta.length - middleBudget);
  const chosenSet = new Set(chosenNonDelta);
  const remaining = middleBudget - chosenNonDelta.length;
  const chosenDelta = remaining > 0
    ? middle.filter((event) => event.type === 'message.delta' && !chosenSet.has(event)).slice(0, remaining)
    : [];
  const keptMiddle = [...chosenNonDelta, ...chosenDelta].sort((left, right) => left.sequence - right.sequence);
  const kept = [...head, ...keptMiddle, ...tail];
  return { events: kept, dropped: events.length - kept.length };
}

export interface AttemptTextState { text: string; attemptChunks?: Record<string, string> }

export function reduceAttemptText(
  state: AttemptTextState,
  event: string,
  data: Record<string, unknown> = {},
): AttemptTextState {
  if (event === 'message.rollback') {
    const attemptId = String(data.attempt_id ?? '');
    if (!attemptId || !state.attemptChunks || !(attemptId in state.attemptChunks)) return state;
    const attemptChunks = { ...state.attemptChunks };
    delete attemptChunks[attemptId];
    return { text: Object.values(attemptChunks).join(''), attemptChunks };
  }
  if (event === 'message.completed') {
    return typeof data.content === 'string' ? { text: data.content, attemptChunks: {} } : state;
  }
  if (event !== 'message.delta') return state;
  const content = String(data.content ?? '');
  const attemptId = String(data.attempt_id ?? '');
  const attemptChunks = { ...(state.attemptChunks ?? {}) };
  const key = attemptId || '';
  attemptChunks[key] = (attemptChunks[key] ?? '') + content;
  return { text: Object.values(attemptChunks).join(''), attemptChunks };
}

export function applyRuntimeEvent(run: AgentRun, event: AgentEvent): AgentRun {
  const data = event.data;
  let status = run.status;
  let phase = run.phase;
  const background = event.type === 'run.background' && typeof data.background === 'boolean' ? data.background : run.background;
  if (event.type === 'run.status' && typeof data.status === 'string' && statuses.has(data.status as AgentRunStatus)) status = data.status as AgentRunStatus;
  if (event.type === 'run.phase' && typeof data.phase === 'string' && phases.has(data.phase as AgentRunPhase)) phase = data.phase as AgentRunPhase;
  if (event.type === 'run.paused') status = 'paused';
  if (event.type === 'run.resumed') status = 'running';
  if (event.type === 'run.cancelled') status = 'cancelled';
  if (event.type === 'approval.required' || event.type === 'input.required' || event.type === 'run.plan.proposed' || event.type === 'rules.trust_required') status = 'waiting';
  // The answer to a question or plan arrives as ordinary progress, not as its own event.
  if ((event.type === 'message.delta' || event.type === 'tool.started') && status === 'waiting') status = 'running';
  if (event.type === 'run.completed') { status = 'completed'; phase = 'final'; }
  if (event.type === 'run.failed') status = 'failed';
  // 去重：sequence 单调递增是 wire 契约，新 sequence 不可能重复，免去每个事件两次 O(n) 扫描；
  // 乱序/重放（sequence <= lastEventSequence，例如断线续传）才做完整查重并按 sequence 排回原位。
  let events: AgentEvent[];
  if (event.type === 'tool.preparing' && event.sequence > run.lastEventSequence) {
    // Argument-growth updates replace the previous one for the same call, keeping when it started,
    // so a long write_file does not create a row for every argument update.
    let previous: AgentEvent | undefined;
    for (let i = run.events.length - 1; i >= 0; i -= 1) {
      const item = run.events[i];
      if (item.type === 'tool.started' || item.type === 'run.started') break;
      if (item.type === 'tool.preparing' && item.data.index === data.index && item.data.attempt === data.attempt) { previous = item; break; }
    }
    if (previous) {
      const kept = { ...event, data: { ...data, started_at: previous.data.started_at ?? previous.timestamp } };
      events = run.events.filter((item) => item !== previous);
      events.push(kept);
    } else events = [...run.events, event];
  } else if (event.sequence > run.lastEventSequence) {
    events = [...run.events, event];
  } else {
    // The eventBuffer compresses adjacent deltas into one event whose `sequence` is the
    // last chunk. On reconnect the server replays the raw chunks; sequences inside the
    // stored [first, last] interval are already part of the merged text and must not be
    // appended again (that duplicated reply text).
    const alreadyCovered = (item: AgentEvent) => {
      const range = item.data.merged_sequence_range;
      if (!Array.isArray(range) || range.length !== 2) return false;
      const [first, last] = range;
      return typeof first === 'number' && typeof last === 'number'
        && event.sequence >= Math.min(first, last) && event.sequence <= Math.max(first, last);
    };
    if (run.events.some((item) => item.id === event.id) || run.events.some((item) => item.sequence === event.sequence)
        || run.events.some(alreadyCovered)) return run;
    events = [...run.events, event].sort((a, b) => a.sequence - b.sequence);
  }
  const trimmed = events.length > MAX_RUN_EVENTS ? trimRunEvents(events) : null;
  const finalEvents = trimmed?.events ?? events;
  const droppedEventCount = (run.droppedEventCount ?? 0) + (trimmed?.dropped ?? 0);
  return { ...run, status, phase, background, updatedAt: event.timestamp, lastEventSequence: Math.max(run.lastEventSequence, event.sequence), events: finalEvents,
    eventsTruncated: Boolean(run.eventsTruncated) || droppedEventCount > 0, droppedEventCount };
}
