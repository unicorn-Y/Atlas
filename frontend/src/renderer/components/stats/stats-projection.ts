/**
 * Read-only projection from the Atlas renderer's existing session props to a
 * Statistics snapshot.
 *
 * Inputs are the props the Inspector already receives: the loaded conversation
 * `messages`, the current run's timeline `steps`, and (optionally) that run's
 * raw `events` for provider token usage and compaction reports. Nothing here
 * fetches, subscribes, emits an event, or invents a value: every number comes
 * from a recorded field, and an unknown token/timing measurement stays null so
 * the table renders "—".
 */

import type { ConversationMessage } from '@atlas/backend-adapter';
import type { AgentEvent } from '../../../types/runtime';
import type { Step } from '../timeline';
import {
  type StatsCall, type StatsCompactionMetrics, type StatsImageRef, type StatsStepMetrics,
  type StatsViewNode,
} from './stats-contract';
import { buildStatsSnapshot } from './stats-snapshot-builder';
import { countLines, editDelta } from './stats-fold';

/** Everything the projection reads, all already available to the Inspector. */
export interface StatsProjectionInput {
  /** Conversation transcript, oldest first. */
  readonly messages: readonly ConversationMessage[];
  /** Timeline steps of the current (or most recent) run. */
  readonly steps: readonly Step[];
  /** Raw events of the current run, used only for recorded usage and compaction reports. */
  readonly events?: readonly AgentEvent[];
}

/** Answer characters kept for the one-line Did preview. */
const ANSWER_PREVIEW_LIMIT = 400;
/** Answer characters kept for the expandable body. */
const ANSWER_BODY_LIMIT = 16_000;
/** Result text kept per call, matching the fold's budget. */
const CALL_TEXT_LIMIT = 16_000;

/** One user message that opened a turn. */
interface TurnSeed {
  readonly turn: number;
  readonly prompt: string | null;
  readonly images: readonly StatsImageRef[];
  readonly time: number | null;
  answer: { readonly preview: string; readonly body: string; readonly truncated: boolean; readonly time: number | null } | null;
}

/** One candidate step row before its turn-local number is assigned. */
interface PendingRow {
  readonly sortTime: number;
  readonly row: StatsStepMetrics;
}

/** Finite number or null; the renderer's wire payloads are `unknown`. */
function numberOrNull(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** Non-empty string or null. */
function stringOrNull(value: unknown): string | null {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** Epoch milliseconds of an ISO timestamp, or null when absent/unparseable. */
function parseTime(value: unknown): number | null {
  if (typeof value !== 'string' || value === '') return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/** Text content of a wire `content` value: a string or a block list. */
function textOfContent(content: unknown): string {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  const parts: string[] = [];
  for (const block of content) {
    if (block === null || typeof block !== 'object') continue;
    const record = block as Record<string, unknown>;
    if (record.type === 'text' && typeof record.text === 'string') parts.push(record.text);
  }
  return parts.join('\n');
}

/** Image references of a wire content list; data URLs are not copied into stats rows. */
function imagesOfContent(content: unknown): StatsImageRef[] {
  if (!Array.isArray(content)) return [];
  const images: StatsImageRef[] = [];
  content.forEach((block, index) => {
    if (block === null || typeof block !== 'object') return;
    const record = block as Record<string, unknown>;
    if (record.type !== 'image') return;
    const attachment = record.attachment;
    const attachmentRecord = attachment !== null && typeof attachment === 'object' && !Array.isArray(attachment)
      ? attachment as Record<string, unknown>
      : null;
    const attachmentId = stringOrNull(attachmentRecord?.attachmentId)
      ?? stringOrNull(attachmentRecord?.attachment_id)
      ?? stringOrNull(record.attachment_id)
      ?? `image-${index + 1}`;
    const name = stringOrNull(attachmentRecord?.name) ?? stringOrNull(record.name) ?? undefined;
    images.push(name === undefined ? { attachmentId } : { attachmentId, name });
  });
  return images;
}

/** Trimmed answer text, its bounded body, and whether the body was clipped. */
function answerOfContent(content: unknown): { preview: string; body: string; truncated: boolean } | null {
  const text = textOfContent(content).trim();
  if (text === '') return null;
  return {
    preview: text.length > ANSWER_PREVIEW_LIMIT ? text.slice(0, ANSWER_PREVIEW_LIMIT) : text,
    body: text.length > ANSWER_BODY_LIMIT ? text.slice(0, ANSWER_BODY_LIMIT) : text,
    truncated: text.length > ANSWER_BODY_LIMIT,
  };
}

/** Clip a prompt to one line for the table cell. */
function promptTextOf(content: unknown): string | null {
  const text = textOfContent(content).trim().replace(/\s+/g, ' ');
  if (text === '') return null;
  return text.length <= 400 ? text : `${text.slice(0, 399)}…`;
}

/** The turn a timestamp belongs to: the latest prompt recorded at or before it. */
function turnAt(seeds: readonly TurnSeed[], time: number | null, lastTurn: number): number {
  if (seeds.length === 0) return lastTurn;
  if (time === null) return seeds[seeds.length - 1]!.turn;
  let found: number | null = null;
  for (const seed of seeds) {
    if (seed.time !== null && seed.time <= time) found = seed.turn;
  }
  return found ?? seeds[0]!.turn;
}

/** Atlas tool names mapped onto the fold's edit/write vocabulary for line deltas. */
function editNameOf(name: string | null): string | null {
  if (name === null) return null;
  if (name === 'write_file') return 'write';
  if (name === 'patch' || name === 'edit_file') return 'apply_patch';
  return name;
}

/** One timeline step as a Statistics step row (one tool call per row). */
function toolRow(step: Step, turn: number, seq: number): StatsStepMetrics {
  const startedAt = parseTime(step.startedAt);
  const endedAt = parseTime(step.endedAt);
  const wall = startedAt !== null && endedAt !== null ? Math.max(0, endedAt - startedAt) : null;
  const name = stringOrNull(step.toolName);
  const rawText = typeof step.result === 'string' && step.result !== ''
    ? step.result
    : typeof step.output === 'string' && step.output !== '' ? step.output : null;
  const chars = rawText === null ? null : rawText.length;
  const lines = rawText === null ? null : countLines(rawText);
  const editName = editNameOf(name);
  const delta = editName === null ? null : editDelta(editName, step.input);
  const failed = step.state === 'failed';
  const running = step.state === 'running';
  const call: StatsCall = {
    callId: step.id,
    seq,
    name,
    hint: step.target === undefined || step.target === '' ? null : step.target.slice(0, 34),
    chars,
    lines,
    error: failed,
    added: delta === null ? null : delta.added,
    removed: delta === null ? null : delta.removed,
    before: delta === null ? null : delta.before,
    after: delta === null ? null : delta.after,
    args: typeof step.input === 'string' && step.input !== '' ? step.input.slice(0, 2_000) : null,
    inner: false,
    text: rawText === null ? null : rawText.slice(0, CALL_TEXT_LIMIT),
    truncated: rawText !== null && rawText.length > CALL_TEXT_LIMIT,
    ms: wall,
    startedAt,
    endedAt,
  };
  return {
    turn,
    step: 0,
    startTime: startedAt,
    endTime: endedAt,
    context: null,
    ttft: null,
    model: null,
    decode: null,
    tps: null,
    output: null,
    tool: wall,
    toolWall: wall,
    tools: name === null ? [] : [{ name, count: 1 }],
    calls: [call],
    toolOutput: chars,
    retries: 0,
    toolErrors: failed ? 1 : 0,
    answer: null,
    answerBody: null,
    answerTruncated: false,
    cacheRead: null,
    cacheWrite: null,
    cacheHit: null,
    wall,
    toolPending: endedAt === null ? 1 : 0,
    running,
    interrupted: false,
    aborted: step.state === 'cancelled',
    provider: null,
    modelId: null,
  };
}

/**
 * One recorded `run.usage` sample as a step row. Atlas reports prompt tokens as
 * a total with the cached subset; the harness's bucket model wants uncached
 * input plus cache read, so `context` is the total and `cacheRead` the subset.
 * Cache writes are not reported by Atlas and stay null.
 */
function usageRow(event: AgentEvent, turn: number): StatsStepMetrics | null {
  const data = event.data;
  const input = numberOrNull(data.input_tokens) ?? numberOrNull(data.context_tokens);
  const output = numberOrNull(data.output_tokens);
  const cached = numberOrNull(data.cached_input_tokens) ?? numberOrNull(data.cached_tokens);
  if (input === null && output === null && cached === null) return null;
  const context = input;
  const cacheRead = cached;
  const cacheHit = input !== null && input > 0 && cached !== null
    ? Math.min(1, cached / input)
    : null;
  const time = parseTime(event.timestamp);
  const duration = numberOrNull(data.duration_ms);
  const firstToken = numberOrNull(data.first_token_ms);
  const start = time !== null && duration !== null ? time - Math.max(0, duration) : null;
  const decode = duration !== null && firstToken !== null ? Math.max(0, duration - firstToken) : null;
  const tps = decode !== null && decode > 0 && output !== null && output > 0
    ? output / (decode / 1_000)
    : null;
  return {
    turn,
    step: 0,
    startTime: start,
    endTime: time,
    context,
    ttft: firstToken,
    model: duration,
    decode,
    tps,
    output,
    tool: null,
    toolWall: null,
    tools: [],
    calls: [],
    toolOutput: null,
    retries: 0,
    toolErrors: 0,
    answer: null,
    answerBody: null,
    answerTruncated: false,
    cacheRead,
    cacheWrite: null,
    cacheHit,
    wall: duration !== null ? Math.max(0, duration) : null,
    toolPending: 0,
    running: false,
    interrupted: false,
    aborted: false,
    provider: stringOrNull(data.provider),
    modelId: stringOrNull(data.model),
  };
}

/** One recorded compaction report as the synthetic row the table renders. */
function compactionOf(event: AgentEvent, turn: number | null): StatsCompactionMetrics | null {
  const time = parseTime(event.timestamp);
  if (time === null) return null;
  const data = event.data;
  const duration = numberOrNull(data.duration_ms);
  const before = numberOrNull(data.before_tokens);
  const after = numberOrNull(data.after_tokens);
  return {
    compactionId: `compaction:${event.id}`,
    turn,
    startTime: time - Math.max(0, duration ?? 0),
    endTime: time,
    wall: duration === null ? null : Math.max(0, duration),
    running: false,
    context: null,
    output: null,
    cacheHit: null,
    cacheRead: null,
    cacheWrite: null,
    provider: null,
    model: null,
    shadowedTokens: before !== null && after !== null ? Math.max(0, before - after) : null,
    summaryChars: null,
    error: null,
  };
}

/**
 * Project the renderer's messages, steps, and run events into the Statistics
 * snapshot. Turns are numbered by user-message order; a step or usage sample
 * belongs to the latest turn whose message timestamp precedes it.
 * @param input - conversation messages, run steps, and optional run events.
 * @returns the snapshot the view renders, with unknown measurements left null.
 */
export function projectStats(input: StatsProjectionInput): ReturnType<typeof buildStatsSnapshot> {
  const seeds: TurnSeed[] = [];
  for (const message of input.messages) {
    const role = String(message.role ?? '');
    if (role === 'user') {
      const content = (message as { content?: unknown }).content;
      const prompt = promptTextOf(content);
      const images = imagesOfContent(content);
      if (prompt === null && images.length === 0) continue;
      seeds.push({
        turn: seeds.length + 1,
        prompt,
        images,
        time: parseTime(message.created_at),
        answer: null,
      });
      continue;
    }
    if (role !== 'assistant') continue;
    const content = (message as { content?: unknown }).content;
    const answer = answerOfContent(content);
    if (answer === null) continue;
    const messageTime = parseTime(message.created_at);
    if (seeds.length === 0) {
      seeds.push({ turn: 1, prompt: null, images: [], time: null, answer: null });
    }
    const targetTurn = turnAt(seeds, messageTime, seeds.length);
    const seed = seeds.find(item => item.turn === targetTurn);
    if (seed === undefined) continue;
    seed.answer = { ...answer, time: messageTime };
  }

  // Steps exist without any transcript row (a fresh session, a trimmed window):
  // keep them under an implicit turn rather than dropping the only rows there are.
  if (seeds.length === 0 && (input.steps.length > 0 || input.events !== undefined)) {
    seeds.push({ turn: 1, prompt: null, images: [], time: null, answer: null });
  }
  const lastTurn = Math.max(1, seeds.length);
  const events = input.events ?? [];

  const rowsByTurn = new Map<number, PendingRow[]>();
  const pushRow = (turn: number, row: StatsStepMetrics, sortTime: number): void => {
    const bucket = rowsByTurn.get(turn);
    if (bucket === undefined) rowsByTurn.set(turn, [{ sortTime, row }]);
    else bucket.push({ sortTime, row });
  };
  let rowOrder = 0;
  for (const step of input.steps) {
    const time = parseTime(step.startedAt);
    const turn = turnAt(seeds, time, lastTurn);
    pushRow(turn, toolRow(step, turn, rowOrder), time ?? Number.POSITIVE_INFINITY);
    rowOrder += 1;
  }
  for (const event of events) {
    if (event.type === 'run.usage') {
      const row = usageRow(event, 0);
      if (row === null) continue;
      const time = parseTime(event.timestamp);
      const turn = turnAt(seeds, time, lastTurn);
      pushRow(turn, { ...row, turn }, time ?? Number.POSITIVE_INFINITY);
      rowOrder += 1;
    }
  }

  const nodes: StatsViewNode[] = [];
  for (const seed of seeds) {
    nodes.push({
      key: `prompt:${seed.turn}`,
      kind: 'stats-prompt',
      id: `${seed.turn}`,
      target: 'stats',
      anchorSeq: seed.turn,
      location: { kind: 'turn', turn: { turn: seed.turn } },
      data: {
        kind: 'prompt',
        turn: seed.turn,
        prompt: seed.prompt,
        images: seed.images,
        source: 'user',
        sender: null,
      },
    });
  }
  for (const seed of seeds) {
    const bucket = rowsByTurn.get(seed.turn) ?? [];
    bucket.sort((left, right) => left.sortTime - right.sortTime);
    const rows = bucket.map(item => item.row);
    // An answer-only turn still needs a row: it carries the settled reply and
    // leaves every unrecorded measurement null.
    if (rows.length === 0 && seed.answer !== null) {
      rows.push({
        turn: seed.turn,
        step: 0,
        startTime: null,
        endTime: seed.answer.time,
        context: null,
        ttft: null,
        model: null,
        decode: null,
        tps: null,
        output: null,
        tool: null,
        toolWall: null,
        tools: [],
        calls: [],
        toolOutput: null,
        retries: 0,
        toolErrors: 0,
        answer: null,
        answerBody: null,
        answerTruncated: false,
        cacheRead: null,
        cacheWrite: null,
        cacheHit: null,
        wall: null,
        toolPending: 0,
        running: false,
        interrupted: false,
        aborted: false,
        provider: null,
        modelId: null,
      });
    }
    const answerTarget = seed.answer === null ? null : rows[rows.length - 1];
    rows.forEach((row, index) => {
      const numbered: StatsStepMetrics = answerTarget === row
        ? {
          ...row,
          answer: seed.answer!.preview,
          answerBody: seed.answer!.body,
          answerTruncated: seed.answer!.truncated,
        }
        : row;
      const step = index + 1;
      nodes.push({
        key: `step:${seed.turn}:${step}`,
        kind: 'stats-step',
        id: `${seed.turn}:${step}`,
        target: 'stats',
        anchorSeq: step,
        location: { kind: 'step', turn: { turn: seed.turn }, step: { step } },
        data: { kind: 'step', metrics: { ...numbered, step } },
      });
    });
  }
  if (seeds.length > 0) {
    for (const event of events) {
      if (event.type !== 'run.compaction.progress') continue;
      const time = parseTime(event.timestamp);
      const turn = turnAt(seeds, time, lastTurn);
      const metrics = compactionOf(event, turn);
      if (metrics === null) continue;
      nodes.push({
        key: metrics.compactionId,
        kind: 'stats-compaction',
        id: metrics.compactionId,
        target: 'stats',
        anchorSeq: turn,
        location: { kind: 'unresolved' },
        data: { kind: 'compaction', metrics },
      });
    }
  }
  return buildStatsSnapshot(nodes);
}