import { t } from '../../services/i18n';
import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';

export interface TrajectoryDescription { label: string; detail?: string }

const text = (value: unknown): string | undefined => {
  if (typeof value === 'string') return value;
  if (value === null || value === undefined) return undefined;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try { return JSON.stringify(value); } catch { return undefined; }
};

/**
 * Runtime events carry their name in `type`; archived transcript/rollout rows carried `event`.
 * Accept both so live runs and replayed history describe identically.
 */
export function describeTrajectoryEvent(event: Record<string, unknown>): TrajectoryDescription {
  const type = typeof event.type === 'string' ? event.type
    : typeof event.event === 'string' ? event.event : 'unknown';
  const data = event.data && typeof event.data === 'object' && !Array.isArray(event.data)
    ? event.data as Record<string, unknown>
    : {};
  const tool = typeof data.name === 'string' ? data.name : typeof data.tool_name === 'string' ? data.tool_name : '工具';
  const content = typeof data.content === 'string' ? data.content : undefined;
  switch (type) {
    case 'tool.started': return { label: t(`开始工具 · ${tool}`), detail: text(data.arguments) };
    case 'tool.completed': return { label: data.is_error === true || data.status === 'failed' ? t(`工具失败 · ${tool}`) : t(`完成工具 · ${tool}`),
      detail: typeof data.content === 'string' ? data.content : text(data.result) };
    case 'tool.output': return { label: t(`工具输出 · ${tool}`), detail: content };
    case 'message.delta': return { label: t("生成回复"), detail: content };
    case 'message.completed': return { label: data.role === 'user' ? t("用户消息") : t("助手回复"), detail: content };
    case 'approval.required': return { label: t(`等待审批 · ${typeof data.tool_name === 'string' ? data.tool_name : t("请求")}`) };
    case 'approval.responded': return { label: t("审批已处理"), detail: typeof data.outcome === 'string' ? data.outcome : undefined };
    case 'goal.updated': return { label: t("目标更新"), detail: typeof data.message === 'string' ? data.message : undefined };
    case 'run.completed': return { label: t("运行完成") };
    case 'run.failed': return { label: t("运行失败"), detail: typeof data.error === 'string' ? data.error : undefined };
    case 'run.cancelled': return { label: t("运行已取消") };
    default: return { label: type };
  }
}

/* ------------------------------------------------------------------ *
 * Inspector trajectory: per-turn timeline, redacted tool previews and
 * cross-panel navigation. All pure except `emitAtlasNavigate`, which
 * only dispatches the event the shell listens for.
 * ------------------------------------------------------------------ */

export type TrajectoryEntryState = 'running' | 'ok' | 'failed' | 'cancelled' | 'info';

export interface TrajectoryFileTarget { path: string; line?: number }

export interface TrajectoryToolDetail {
  name: string;
  callId?: string;
  /** Redacted, length-bounded arguments preview. */
  inputPreview?: string;
  /** Redacted, length-bounded result/stdout preview. */
  outputPreview?: string;
}

export interface TrajectoryEntry {
  id: string;
  type: string;
  label: string;
  timestamp: string;
  state: TrajectoryEntryState;
  detail?: string;
  durationMs?: number;
  tool?: TrajectoryToolDetail;
  file?: TrajectoryFileTarget;
}

export interface TrajectoryTurn {
  number: number;
  prompt?: string;
  startedAt?: string;
  endedAt?: string;
  durationMs?: number;
  /** Every runtime frame assigned to this turn, including ones the timeline folds away. */
  eventCount: number;
  toolCount: number;
  errorCount: number;
  entries: TrajectoryEntry[];
}

export interface TrajectoryInput {
  events: readonly AgentEvent[];
  /** Conversation transcript, oldest first; user messages seed turn boundaries. */
  messages?: readonly ConversationMessage[];
  /** Terminal status folds still-running tools into `cancelled`. */
  runStatus?: string;
}

export interface AtlasNavigateDetail {
  target: 'file' | 'chat-turn';
  path?: string;
  line?: number;
  conversationId?: string;
  turnNumber?: number;
}

/** W7-2 consumes this event in App.tsx; the Inspector only publishes it. */
export function emitAtlasNavigate(detail: AtlasNavigateDetail): boolean {
  if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return false;
  const event = typeof CustomEvent === 'function'
    ? new CustomEvent('atlas:navigate', { detail })
    : ({ type: 'atlas:navigate', detail } as unknown as Event);
  window.dispatchEvent(event);
  return true;
}

const SENSITIVE_KEY = /(api[-_]?key|secret|token|passw(?:or)?d|authorization|cookie|credential|private[-_]?key|access[-_]?key|session[-_]?key)/i;
const SECRET_PATTERNS: ReadonlyArray<readonly [RegExp, string]> = [
  [/\bsk-[A-Za-z0-9_-]{8,}/g, 'sk-***'],
  [/\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}/g, '$1_***'],
  [/\bAKIA[0-9A-Z]{12,}/g, 'AKIA***'],
  [/\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi, 'Bearer ***'],
  [/(https?:\/\/[^\s:@/]+):[^\s@/]+@/g, '$1:***@'],
  [/(api[-_]?key|token|secret|passw(?:or)?d)\s*[:=]\s*["']?[^\s"',;]{4,}/gi, '$1=***'],
];

/** Remove obvious credential material from any text that reaches the timeline. */
export function scrubSecrets(value: string): string {
  let output = value;
  for (const [pattern, replacement] of SECRET_PATTERNS) output = output.replace(pattern, replacement);
  return output;
}

function sanitizeForPreview(value: unknown, depth: number): unknown {
  if (value === null || typeof value === 'number' || typeof value === 'boolean') return value;
  if (typeof value === 'string') return value.length > 1200 ? `${value.slice(0, 1200)}…` : value;
  if (depth >= 4) return '…';
  if (Array.isArray(value)) {
    const head = value.slice(0, 30).map((item) => sanitizeForPreview(item, depth + 1));
    return value.length > 30 ? [...head, `…共 ${value.length} 项`] : head;
  }
  if (typeof value === 'object') {
    const entries = Object.entries(value as Record<string, unknown>);
    const output: Record<string, unknown> = {};
    for (const [key, item] of entries.slice(0, 50)) output[key] = SENSITIVE_KEY.test(key) ? '***' : sanitizeForPreview(item, depth + 1);
    if (entries.length > 50) output['…'] = `共 ${entries.length} 个字段`;
    return output;
  }
  return String(value);
}

/** JSON-ish, secret-scrubbed and length-bounded preview of a tool argument or result. */
export function previewValue(value: unknown, maxChars = 600): string {
  let raw: string;
  if (typeof value === 'string') raw = value;
  else {
    try { raw = JSON.stringify(sanitizeForPreview(value, 0)) ?? String(value); }
    catch { raw = String(value); }
  }
  const scrubbed = scrubSecrets(raw);
  return scrubbed.length > maxChars ? `${scrubbed.slice(0, maxChars)}…（已截断，原长 ${scrubbed.length} 字符）` : scrubbed;
}

function asRecord(value: unknown): Record<string, unknown> | undefined {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

function nonEmptyString(value: unknown): string | undefined {
  return typeof value === 'string' && value.trim() ? value : undefined;
}

/** Where a tool call scrolled to, when its arguments name a file. */
export function navigationTargetFromArguments(args: unknown): TrajectoryFileTarget | undefined {
  let record = asRecord(args);
  if (!record && typeof args === 'string') {
    try { record = asRecord(JSON.parse(args)); } catch { record = undefined; }
  }
  if (!record) return undefined;
  const path = nonEmptyString(record.path) ?? nonEmptyString(record.file_path) ?? nonEmptyString(record.filepath) ?? nonEmptyString(record.file);
  if (!path) return undefined;
  const candidate = record.line ?? record.line_number ?? record.start_line;
  const line = typeof candidate === 'number' && Number.isFinite(candidate) && candidate > 0 ? Math.floor(candidate)
    : typeof candidate === 'string' && /^\d+$/.test(candidate) ? Number(candidate) : undefined;
  return line === undefined ? { path } : { path, line };
}

function contentText(value: unknown): string {
  if (typeof value === 'string') return value;
  if (Array.isArray(value)) {
    return value.map((item) => {
      if (typeof item === 'string') return item;
      const record = asRecord(item);
      if (!record) return previewValue(item, 300);
      if (typeof record.text === 'string') return record.text;
      if (record.type === 'image') return t("[图片]");
      return previewValue(record, 300);
    }).join('\n');
  }
  return previewValue(value, 1200);
}

function toolOutputPreview(data: Record<string, unknown>): string | undefined {
  const parts: string[] = [];
  if (data.result !== undefined) parts.push(contentText(data.result));
  const execution = asRecord(data.execution);
  if (execution) {
    if (typeof execution.stdout === 'string' && execution.stdout.trim()) parts.push(execution.stdout);
    if (typeof execution.stderr === 'string' && execution.stderr.trim()) parts.push(execution.stderr);
    if (typeof execution.error === 'string' && execution.error.trim()) parts.push(execution.error);
  }
  if (typeof data.error === 'string' && data.error.trim()) parts.push(data.error);
  if (typeof data.full_output_path === 'string' && data.full_output_path) parts.push(`完整输出：${data.full_output_path}`);
  const joined = parts.map((part) => part.trim()).filter(Boolean).join('\n');
  return joined ? previewValue(joined, 1200) : undefined;
}

function planSummary(value: Record<string, unknown>): string | undefined {
  // Accept both the plain plan payload and the kernel's nested snapshot.
  const outer = asRecord(value.plan) ?? value;
  const plan = asRecord(outer.plan) ?? outer;
  const items = Array.isArray(plan.subtasks) ? plan.subtasks : Array.isArray(plan.steps) ? plan.steps : undefined;
  if (!items?.length) return undefined;
  const lines = items.slice(0, 8).map((item, index) => {
    const record = asRecord(item);
    const title = record ? nonEmptyString(record.title) ?? nonEmptyString(record.description) ?? nonEmptyString(record.id) : undefined;
    const status = record ? nonEmptyString(record.status) : undefined;
    return `${index + 1}. ${title ?? '未命名步骤'}${status ? `（${status}）` : ''}`;
  });
  if (items.length > lines.length) lines.push(`…共 ${items.length} 个步骤`);
  return lines.join('\n');
}

function todoSummary(value: Record<string, unknown>): string | undefined {
  const todos = Array.isArray(value.todos) ? value.todos : undefined;
  if (!todos?.length) return undefined;
  const done = todos.filter((item) => asRecord(item)?.status === 'completed').length;
  return t(`${todos.length} 项待办，${done} 项完成`);
}

interface TurnSeed { time: number; prompt: string; turnNumber: number }

function parseTime(value: unknown): number | null {
  if (typeof value !== 'string' || !value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function buildSeeds(events: readonly AgentEvent[], messages: readonly ConversationMessage[]): TurnSeed[] {
  const seeds: Array<{ time: number; prompt: string }> = [];
  for (const message of messages) {
    if (message.role !== 'user') continue;
    const prompt = typeof message.content === 'string' ? message.content.trim() : '';
    const time = parseTime(message.created_at);
    if (prompt && time !== null) seeds.push({ time, prompt });
  }
  for (const event of events) {
    if (event.type !== 'run.started') continue;
    const content = nonEmptyString(event.data.content)?.trim();
    const time = parseTime(event.timestamp);
    if (content && time !== null) seeds.push({ time, prompt: content });
  }
  seeds.sort((left, right) => left.time - right.time);
  const unique: TurnSeed[] = [];
  for (const seed of seeds) {
    const duplicate = unique.find((item) => item.prompt === seed.prompt && Math.abs(item.time - seed.time) < 10_000);
    if (duplicate) continue;
    unique.push({ ...seed, turnNumber: unique.length + 1 });
  }
  if (unique.length === 0) {
    // Timestamp-less transcripts still deserve one turn; the prompt is real, the order is just unknown.
    const lastUser = [...messages].reverse().find((message) => message.role === 'user' && typeof message.content === 'string' && message.content.trim());
    unique.push({ time: -Infinity, prompt: lastUser?.content.trim() ?? '', turnNumber: 1 });
  }
  return unique;
}

function turnAt(seeds: readonly TurnSeed[], time: number | null): number {
  if (seeds.length === 0) return 1;
  if (time === null) return seeds[seeds.length - 1]!.turnNumber;
  let found = seeds[0]!.turnNumber;
  for (const seed of seeds) {
    if (seed.time <= time) found = seed.turnNumber;
    else break;
  }
  return found;
}

const TERMINAL_RUN_STATUS = new Set(['completed', 'failed', 'cancelled']);

function toolFailed(data: Record<string, unknown>): boolean {
  return data.is_error === true || data.status === 'failed';
}

/** Human-readable elapsed time for a tool call or turn. */
export function formatDurationMs(ms?: number): string {
  if (ms === undefined || !Number.isFinite(ms) || ms < 0) return '';
  if (ms < 1000) return t("不到 1 秒");
  const seconds = Math.round(ms / 1000);
  if (seconds < 60) return t(`${seconds} 秒`);
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return rest ? `${minutes} 分 ${rest} 秒` : `${minutes} 分`;
}

interface TurnBucket {
  seed: TurnSeed;
  entries: TrajectoryEntry[];
  firstTime: number | null;
  lastTime: number | null;
  eventCount: number;
}

/**
 * Group a run's runtime events into user turns and fold tool lifecycle pairs
 * into one entry with its elapsed time. The panel renders this directly; no
 * backend call and no synthetic event is involved.
 */
export function buildTrajectoryTurns({ events, messages = [], runStatus }: TrajectoryInput): TrajectoryTurn[] {
  if (events.length === 0) return [];
  const seeds = buildSeeds(events, messages);
  const buckets = new Map<number, TurnBucket>();
  for (const seed of seeds) {
    buckets.set(seed.turnNumber, { seed, entries: [], firstTime: null, lastTime: null, eventCount: 0 });
  }
  const tools = new Map<string, TrajectoryEntry>();
  const approvals = new Map<string, TrajectoryEntry>();

  const bucketFor = (turnNumber: number): TurnBucket => {
    let bucket = buckets.get(turnNumber);
    if (!bucket) {
      bucket = { seed: { time: -Infinity, prompt: '', turnNumber }, entries: [], firstTime: null, lastTime: null, eventCount: 0 };
      buckets.set(turnNumber, bucket);
    }
    return bucket;
  };

  for (const event of events) {
    const timestamp = parseTime(event.timestamp);
    const turnNumber = turnAt(seeds, timestamp);
    const bucket = bucketFor(turnNumber);
    bucket.eventCount += 1;
    if (timestamp !== null) {
      bucket.firstTime = bucket.firstTime === null ? timestamp : Math.min(bucket.firstTime, timestamp);
      bucket.lastTime = bucket.lastTime === null ? timestamp : Math.max(bucket.lastTime, timestamp);
    }
    const data = asRecord(event.data) ?? {};
    const toolName = nonEmptyString(data.name) ?? nonEmptyString(data.tool_name) ?? '工具';
    const callId = nonEmptyString(data.tool_call_id) ?? nonEmptyString(data.call_id);
    const args = data.arguments ?? data.input;
    const push = (entry: TrajectoryEntry) => { bucket.entries.push(entry); return entry; };

    switch (event.type) {
      case 'tool.started': {
        const entry = push({
          id: event.id, type: event.type, label: t(`开始工具 · ${toolName}`), timestamp: event.timestamp,
          state: 'running', tool: { name: toolName, callId, inputPreview: args === undefined ? undefined : previewValue(args, 500) },
          file: navigationTargetFromArguments(args),
        });
        if (callId) tools.set(callId, entry);
        break;
      }
      case 'tool.completed': {
        const failed = toolFailed(data);
        const existing = callId ? tools.get(callId) : undefined;
        const outputPreview = toolOutputPreview(data);
        if (existing) {
          existing.state = failed ? 'failed' : 'ok';
          existing.label = failed ? `工具失败 · ${toolName}` : `完成工具 · ${toolName}`;
          existing.tool = { ...existing.tool, name: toolName, outputPreview };
          if (!existing.tool.inputPreview && args !== undefined) existing.tool.inputPreview = previewValue(args, 500);
          if (!existing.file) existing.file = navigationTargetFromArguments(args);
          if (timestamp !== null) {
            const start = parseTime(existing.timestamp);
            if (start !== null) existing.durationMs = Math.max(0, timestamp - start);
          }
        } else {
          push({
            id: event.id, type: event.type, label: failed ? t(`工具失败 · ${toolName}`) : t(`完成工具 · ${toolName}`),
            timestamp: event.timestamp, state: failed ? 'failed' : 'ok',
            tool: { name: toolName, callId, inputPreview: args === undefined ? undefined : previewValue(args, 500), outputPreview },
            file: navigationTargetFromArguments(args),
          });
        }
        break;
      }
      case 'tool.output': {
        const existing = callId ? tools.get(callId) : undefined;
        const chunk = nonEmptyString(data.text) ?? nonEmptyString(data.content);
        if (existing) {
          if (chunk) existing.tool = { ...existing.tool, name: toolName, outputPreview: previewValue(`${existing.tool?.outputPreview ?? ''}${existing.tool?.outputPreview ? '\n' : ''}${chunk}`, 1200) };
        } else if (chunk) {
          push({
            id: event.id, type: event.type, label: t(`工具输出 · ${toolName}`), timestamp: event.timestamp,
            state: 'info', tool: { name: toolName, callId, outputPreview: previewValue(chunk, 1200) },
          });
        }
        break;
      }
      case 'approval.required': {
        const approvalId = nonEmptyString(data.approval_id) ?? nonEmptyString(data.event_id);
        const entry = push({
          id: event.id, type: event.type, label: t(`等待审批 · ${toolName}`), timestamp: event.timestamp,
          state: 'running', detail: nonEmptyString(data.reason) ?? nonEmptyString(data._approval_reason),
          tool: { name: toolName, callId, inputPreview: args === undefined ? undefined : previewValue(args, 500) },
          file: navigationTargetFromArguments(args),
        });
        if (approvalId) approvals.set(approvalId, entry);
        break;
      }
      case 'approval.responded': {
        const approvalId = nonEmptyString(data.approval_id) ?? nonEmptyString(data.event_id);
        const outcome = nonEmptyString(data.outcome) ?? nonEmptyString(data.choice) ?? '已处理';
        const existing = approvalId ? approvals.get(approvalId) : undefined;
        if (existing) {
          existing.state = /deny|denied|reject|timeout/i.test(outcome) ? 'failed' : 'ok';
          existing.label = `审批已处理 · ${existing.tool?.name ?? toolName}`;
          existing.detail = outcome;
        } else {
          push({ id: event.id, type: event.type, label: t(`审批已处理 · ${toolName}`), timestamp: event.timestamp, state: 'info', detail: outcome });
        }
        break;
      }
      case 'message.completed': {
        if (data.role === 'user') break;
        const content = nonEmptyString(data.content);
        if (!content) break;
        push({ id: event.id, type: event.type, label: t("助手回复"), timestamp: event.timestamp, state: 'info', detail: previewValue(content, 800) });
        break;
      }
      case 'run.plan.updated':
      case 'run.plan.proposed': {
        push({
          id: event.id, type: event.type, timestamp: event.timestamp, state: 'info',
          label: event.type === 'run.plan.proposed' ? t("计划待批准") : t("计划已更新"),
          detail: planSummary(data),
        });
        break;
      }
      case 'run.todos': {
        push({ id: event.id, type: event.type, label: t("待办更新"), timestamp: event.timestamp, state: 'info', detail: todoSummary(data) });
        break;
      }
      case 'subtask.started': {
        const title = nonEmptyString(data.title) ?? nonEmptyString(data.description) ?? nonEmptyString(data.subtask_id) ?? '子任务';
        push({ id: event.id, type: event.type, label: t(`子任务开始 · ${title}`), timestamp: event.timestamp, state: 'running' });
        break;
      }
      case 'subtask.completed': {
        const title = nonEmptyString(data.title) ?? nonEmptyString(data.subtask_id) ?? '子任务';
        const failed = data.status === 'failed' || data.is_error === true;
        push({ id: event.id, type: event.type, label: `${failed ? t("子任务失败") : t("子任务完成")} · ${title}`, timestamp: event.timestamp, state: failed ? 'failed' : 'ok' });
        break;
      }
      case 'check.results': {
        push({ id: event.id, type: event.type, label: t("检查结果"), timestamp: event.timestamp, state: 'info', detail: previewValue(data, 600) });
        break;
      }
      case 'review.findings': {
        const findings = Array.isArray(data.findings) ? data.findings : [];
        const first = asRecord(findings[0]);
        const findingPath = first ? nonEmptyString(first.file) : undefined;
        const findingLine = first && typeof first.line === 'number' && first.line > 0 ? first.line : undefined;
        push({
          id: event.id, type: event.type, label: t(`代码评审 · ${findings.length} 条发现`), timestamp: event.timestamp, state: 'info',
          detail: previewValue(findings.slice(0, 3), 600),
          file: findingPath ? { path: findingPath, line: findingLine } : undefined,
        });
        break;
      }
      case 'lsp.diagnostics': {
        const diagnostics = Array.isArray(data.diagnostics) ? data.diagnostics : [];
        const diagnosticPath = nonEmptyString(data.path);
        push({
          id: event.id, type: event.type, label: t(`LSP 诊断 · ${diagnostics.length} 条`), timestamp: event.timestamp, state: 'info',
          detail: previewValue(diagnostics.slice(0, 3), 500),
          file: diagnosticPath ? { path: diagnosticPath } : undefined,
        });
        break;
      }
      case 'artifact.updated': {
        const path = nonEmptyString(data.path);
        push({
          id: event.id, type: event.type, label: t(`产物更新 · ${nonEmptyString(data.name) ?? path ?? t("文件")}`),
          timestamp: event.timestamp, state: 'info', detail: nonEmptyString(data.summary), file: path ? { path } : undefined,
        });
        break;
      }
      case 'run.failed': {
        push({
          id: event.id, type: event.type, label: t("运行失败"), timestamp: event.timestamp, state: 'failed',
          detail: nonEmptyString(data.error) ?? nonEmptyString(data.detail) ?? nonEmptyString(data.reason),
        });
        break;
      }
      case 'run.completed': {
        push({ id: event.id, type: event.type, label: t("运行完成"), timestamp: event.timestamp, state: 'ok' });
        break;
      }
      case 'run.cancelled': {
        push({ id: event.id, type: event.type, label: t("运行已取消"), timestamp: event.timestamp, state: 'cancelled', detail: nonEmptyString(data.reason) });
        break;
      }
      case 'goal.updated': {
        push({ id: event.id, type: event.type, label: t("目标更新"), timestamp: event.timestamp, state: 'info', detail: nonEmptyString(data.message) ?? nonEmptyString(data.reason) });
        break;
      }
      default:
        break;
    }
  }

  const turns: TrajectoryTurn[] = [];
  for (const [number, bucket] of buckets) {
    if (bucket.entries.length === 0) continue;
    bucket.entries.sort((left, right) => (parseTime(left.timestamp) ?? 0) - (parseTime(right.timestamp) ?? 0));
    if (runStatus && TERMINAL_RUN_STATUS.has(runStatus)) {
      for (const entry of bucket.entries) if (entry.state === 'running') entry.state = 'cancelled';
    }
    turns.push({
      number,
      prompt: bucket.seed.prompt ? previewValue(bucket.seed.prompt, 160) : undefined,
      startedAt: bucket.firstTime === null ? undefined : new Date(bucket.firstTime).toISOString(),
      endedAt: bucket.lastTime === null ? undefined : new Date(bucket.lastTime).toISOString(),
      durationMs: bucket.firstTime !== null && bucket.lastTime !== null ? Math.max(0, bucket.lastTime - bucket.firstTime) : undefined,
      eventCount: bucket.eventCount,
      toolCount: bucket.entries.filter((entry) => entry.tool !== undefined && entry.type !== 'tool.output').length,
      errorCount: bucket.entries.filter((entry) => entry.state === 'failed').length,
      entries: bucket.entries,
    });
  }
  turns.sort((left, right) => left.number - right.number);
  return turns;
}