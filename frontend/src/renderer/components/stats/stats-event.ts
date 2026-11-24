/** Non-step event rows: request admission, prompt/tool changes, and model-free prunes. */

import type { StatsEventMetrics, StatsLocation } from './stats-contract';

/** One content block of a system/developer message. */
export interface StatsEventContentBlock {
  readonly type: string;
  readonly text?: string;
  readonly toolName?: string;
}

/** Payload of a request header. */
export interface StatsRequestHeader {
  readonly config: { readonly provider: string | null; readonly model: string | null };
  readonly tools?: readonly unknown[];
}

/** One user/assistant message as the event fold reads it. */
export interface StatsEventMessage {
  readonly content: readonly StatsEventContentBlock[];
  readonly source: { readonly kind: string };
}

/** Events the Statistics table explains besides steps; the members used by `eventMetrics`. */
export type StatsEventInput =
  | {
    readonly type: 'request/header';
    readonly time: number;
    readonly data: { readonly header: StatsRequestHeader; readonly reason: string | null; readonly startsSeries?: boolean };
  }
  | {
    readonly type: 'system/message';
    readonly time: number;
    readonly surfaceOp?: 'append' | 'replace' | 'clear';
    readonly data: { readonly message: { readonly content: readonly StatsEventContentBlock[] } };
  }
  | {
    readonly type: 'developer/message';
    readonly time: number;
    readonly data: { readonly message: StatsEventMessage };
  }
  | {
    readonly type: 'compaction/prune';
    readonly time: number;
    readonly data: { readonly shadowedTokenCount: number | null };
  }
  | {
    readonly type: 'request/context';
    readonly time: number;
    readonly data: {
      readonly provider: string | null;
      readonly model: string | null;
      readonly systemPromptUpdate?: string | null;
      readonly contextWindow?: number | null;
    };
  }
  | {
    readonly type: 'llm/retry';
    readonly time: number;
    readonly data: {
      readonly turn: number;
      readonly step: number;
      readonly provider: string | null;
      readonly mode: string;
      readonly retry: number;
      readonly delayMs: number | null;
      readonly failure: { readonly message: string };
    };
  }
  | {
    readonly type: 'assistant/attempt';
    readonly time: number;
    readonly data: { readonly turn: number; readonly step: number };
  }
  | {
    readonly type: 'user/message';
    readonly time: number;
    readonly data: StatsEventMessage;
  }
  | {
    readonly type: 'approval/asked';
    readonly time: number;
    readonly data: { readonly toolName: string; readonly reason?: string | null };
  }
  | {
    readonly type: 'approval/decided';
    readonly time: number;
    readonly data: { readonly outcome: string };
  };

/**
 * Turn and step a Location resolves.
 * @param location - engine Location of a match.
 * @returns the resolved turn and step, or null when the window lost them.
 */
export function locationTurnStep(
  location: StatsLocation | undefined,
): { readonly turn: number; readonly step: number | null } | null {
  if (location === undefined) return null;
  if (location.kind === 'turn') return { turn: location.turn.turn, step: null };
  if (location.kind === 'step') return { turn: location.turn.turn, step: location.step.step };
  return null;
}

/** Text characters of a message content list. */
function contentChars(content: readonly { readonly type: string; readonly text?: string }[]): number {
  let chars = 0;
  for (const block of content) {
    if (block.type === 'text' && typeof block.text === 'string') chars += block.text.length;
  }
  return chars;
}

/** Tool names added or removed by one developer message. */
function toolChanges(
  content: readonly { readonly type: string; readonly toolName?: string }[],
): { added: string[]; removed: string[] } {
  const added: string[] = [];
  const removed: string[] = [];
  for (const block of content) {
    if (typeof block.toolName !== 'string') continue;
    if (block.type === 'tool-addition') added.push(block.toolName);
    else if (block.type === 'tool-removal') removed.push(block.toolName);
  }
  return { added, removed };
}

/**
 * Normalize one non-step event into row values.
 * @param event - a session event seen by the event fold.
 * @param location - engine Location of the event, for turn and step.
 * @returns row metrics, or null for events the table does not explain.
 */
export function eventMetrics(event: StatsEventInput, location: StatsLocation | undefined): StatsEventMetrics | null {
  const located = locationTurnStep(location);
  const base = {
    turn: located?.turn ?? null,
    step: located?.step ?? null,
    time: event.time,
    reason: null,
    series: false,
    provider: null,
    model: null,
    toolCount: null,
    surfaceOp: null,
    chars: null,
    added: [] as string[],
    removed: [] as string[],
    shadowedTokens: null,
    status: null,
    retry: null,
    delayMs: null,
    error: null,
    label: null,
  } satisfies Omit<StatsEventMetrics, 'kind'>;
  if (event.type === 'request/header') {
    const header = event.data.header;
    return {
      ...base,
      kind: 'request-header',
      reason: event.data.reason,
      series: event.data.startsSeries === true,
      provider: header.config.provider,
      model: header.config.model,
      toolCount: header.tools?.length ?? null,
    };
  }
  if (event.type === 'system/message') {
    const chars = contentChars(event.data.message.content);
    const action = event.surfaceOp === 'append'
      ? 'append'
      : chars === 0 ? 'clear' : 'replace';
    return { ...base, kind: 'system-prompt', surfaceOp: action, chars };
  }
  if (event.type === 'developer/message') {
    if (event.data.message.source.kind !== 'tool-registry') return null;
    const changes = toolChanges(event.data.message.content);
    if (changes.added.length === 0 && changes.removed.length === 0) return null;
    return { ...base, kind: 'tool-set', ...changes };
  }
  if (event.type === 'compaction/prune') {
    return { ...base, kind: 'context-prune', shadowedTokens: event.data.shadowedTokenCount };
  }
  if (event.type === 'request/context') {
    return {
      ...base,
      kind: 'request-context',
      provider: event.data.provider,
      model: event.data.model,
      status: event.data.systemPromptUpdate ?? null,
      chars: event.data.contextWindow ?? null,
    };
  }
  if (event.type === 'llm/retry') {
    const data = event.data;
    return {
      ...base,
      kind: 'model-retry',
      turn: data.turn,
      step: data.step,
      provider: data.provider,
      status: data.mode,
      retry: data.retry,
      delayMs: data.delayMs,
      error: data.failure.message,
    };
  }
  if (event.type === 'assistant/attempt') {
    const data = event.data;
    return {
      ...base,
      kind: 'model-attempt',
      turn: data.turn,
      step: data.step,
      status: 'attempt',
    };
  }
  if (event.type === 'user/message') {
    const data = event.data;
    const kind: string = data.source.kind;
    if (kind !== 'runtime-context' && kind !== 'time-context') return null;
    return {
      ...base,
      kind: 'context-refresh',
      status: kind,
      chars: contentChars(data.content),
    };
  }
  if (event.type === 'approval/asked') {
    const data = event.data;
    return {
      ...base,
      kind: 'approval',
      status: 'asked',
      label: data.toolName,
      error: data.reason ?? null,
    };
  }
  if (event.type === 'approval/decided') {
    return { ...base, kind: 'approval', status: event.data.outcome };
  }
  return null;
}