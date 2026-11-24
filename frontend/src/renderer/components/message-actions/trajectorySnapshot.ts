import type { AgentEvent } from '../../../types/runtime';

/**
 * The desensitized half of a negative rating (Atlas's addition over DSH).
 *
 * A reviewer needs to know *which turn* went wrong, not what was said in it.
 * This builder therefore keeps only structural facts:
 *
 * - the turn index and event count;
 * - the distinct tool **names** (normalized identifiers, never arguments);
 * - error counts and a duration;
 * - a stable `traj_<hex>` id derived from those facts.
 *
 * Message text, tool arguments/results, file paths, URLs, emails, token-like
 * strings and timestamps never enter the summary, and the id is a hash of the
 * summary itself, so it cannot be reversed into transcript content.
 */

export interface TrajectorySummary {
  /** Stable id stored with feedback: `traj_` + 16 lowercase hex characters. */
  id: string;
  turn: number | null;
  events: number;
  tools: string[];
  errors: number;
  duration_ms: number | null;
}

const MAX_TOOLS = 24;
const TOOL_NAME = /^[a-zA-Z0-9_.:-]{1,40}$/;

/** Normalize a tool name to an identifier; anything else becomes `other`. */
export function normalizeToolName(value: unknown): string {
  if (typeof value !== 'string') return 'other';
  const name = value.trim().toLowerCase();
  return TOOL_NAME.test(name) ? name : 'other';
}

function numberValue(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** FNV-1a over a string, rendered as 8 hex characters. */
function fnv1a(text: string, seed: number): number {
  let hash = seed >>> 0;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return hash >>> 0;
}

/** Deterministic 16-hex digest of the structural summary. */
export function trajectorySummaryId(summary: Omit<TrajectorySummary, 'id'>): string {
  const canonical = JSON.stringify([
    summary.turn, summary.events, summary.errors, summary.duration_ms, summary.tools,
  ]);
  const first = fnv1a(canonical, 0x811c9dc5).toString(16).padStart(8, '0');
  const second = fnv1a(canonical, 0x9e3779b9).toString(16).padStart(8, '0');
  return `traj_${first}${second}`;
}

function timestampOf(event: AgentEvent): number | null {
  const parsed = Date.parse(event.timestamp);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * Build the summary for one turn. Pass the run's events; `turn` may be
 * supplied by the host when it knows the index.
 */
export function buildTrajectorySummary(
  events: readonly AgentEvent[],
  options: { turn?: number | null } = {},
): TrajectorySummary {
  const tools: string[] = [];
  let errors = 0;
  let startedAt: number | null = null;
  let endedAt: number | null = null;
  for (const event of events) {
    const at = timestampOf(event);
    if (at !== null) {
      startedAt = startedAt === null ? at : Math.min(startedAt, at);
      endedAt = endedAt === null ? at : Math.max(endedAt, at);
    }
    if (event.type === 'tool.started' || event.type === 'tool.completed' || event.type === 'tool.preparing') {
      const name = normalizeToolName(event.data.name ?? event.data.tool ?? event.data.tool_name);
      if (!tools.includes(name) && tools.length < MAX_TOOLS) tools.push(name);
    }
    if (event.type === 'run.failed') errors += 1;
    if (event.type === 'tool.completed' && (event.data.is_error === true || event.data.error != null)) errors += 1;
    if (event.type === 'check.results') {
      const failed = numberValue((event.data.results as { failed?: unknown } | undefined)?.failed) ?? 0;
      errors += Math.max(0, failed);
    }
  }
  const derivedTurn = options.turn !== undefined
    ? options.turn
    : numberValue(events.find((event) => event.type === 'run.started')?.data.turn);
  const structural = {
    turn: derivedTurn,
    events: events.length,
    tools,
    errors,
    duration_ms: startedAt !== null && endedAt !== null ? Math.max(0, endedAt - startedAt) : null,
  };
  return { id: trajectorySummaryId(structural), ...structural };
}

/** The payload sent to the backend: identity and structure, nothing else. */
export function trajectoryPayload(summary: TrajectorySummary): {
  trajectory_summary_id: string;
  trajectory_summary: { turn: number | null; events: number; tools: string[]; errors: number; duration_ms: number | null };
} {
  return {
    trajectory_summary_id: summary.id,
    trajectory_summary: {
      turn: summary.turn,
      events: summary.events,
      tools: [...summary.tools],
      errors: summary.errors,
      duration_ms: summary.duration_ms,
    },
  };
}