import type { AgentEvent } from '../../types/runtime';

const TERMINAL = new Set(['run.completed', 'run.failed', 'run.cancelled']);

export interface EventBuffer {
  /** 送进一个事件：流式 delta 攒批，其余立即透传（透传前先冲出攒着的 delta，保证顺序）。 */
  push: (event: AgentEvent) => void;
  /** 立刻冲出攒着的 delta（合并成一条合成事件）。 */
  flush: () => void;
  /** 停止定时器并冲出剩余事件；之后送进的事件直接透传。 */
  dispose: () => void;
}

export interface EventBufferOptions {
  /** 攒批间隔（毫秒）；默认 80ms，约 12.5Hz。 */
  intervalMs?: number;
  /**
   * 每个运行记住的已送出 sequence 区间上限；默认 512。
   * 断线重放可能把很久之前（已被 store 裁剪）的 chunk 再送一遍，区间表只保留最近窗口，
   * 超出后淘汰最旧区间——store 自身仍会按 id/sequence 兜底去重。
   */
  maxReplayRanges?: number;
}

interface SequenceInterval {
  first: number;
  last: number;
}

/** 流式文本块：回复 delta 与内核原始思考块（run.status + status=reasoning）。 */
function isReasoningChunk(event: AgentEvent): boolean {
  return event.type === 'run.status' && event.data.status === 'reasoning' && typeof event.data.text === 'string';
}

function isStreamChunk(event: AgentEvent): boolean {
  return event.type === 'message.delta' || isReasoningChunk(event);
}

/** 一条合成事件真正覆盖的 sequence 区间；单条事件退化为 [sequence, sequence]。 */
function sequenceRange(event: AgentEvent): [number, number] {
  const range = event.data.merged_sequence_range;
  if (Array.isArray(range) && range.length === 2 && typeof range[0] === 'number' && typeof range[1] === 'number') {
    return range[0] <= range[1] ? [range[0], range[1]] : [range[1], range[0]];
  }
  return [event.sequence, event.sequence];
}

function covers(intervals: readonly SequenceInterval[] | undefined, sequence: number): boolean {
  if (!intervals) return false;
  for (const interval of intervals) if (sequence >= interval.first && sequence <= interval.last) return true;
  return false;
}

/** 合并并压缩区间表，把条目数限制在 max 以内（淘汰最旧区间）。 */
function addInterval(intervals: readonly SequenceInterval[], first: number, last: number, max: number): SequenceInterval[] {
  const sorted = [...intervals, first <= last ? { first, last } : { first: last, last: first }].sort((left, right) => left.first - right.first);
  const collapsed: SequenceInterval[] = [];
  for (const interval of sorted) {
    const previous = collapsed[collapsed.length - 1];
    if (previous && interval.first <= previous.last + 1) previous.last = Math.max(previous.last, interval.last);
    else collapsed.push({ ...interval });
  }
  return collapsed.length > max ? collapsed.slice(collapsed.length - max) : collapsed;
}

/** 同一 attempt 的纯文本块才允许拼接；缺失 attempt_id 时只能靠攒批边界（rollback 会先 flush）。 */
function sameAttempt(previous: AgentEvent, event: AgentEvent): boolean {
  return previous.data.attempt_id === event.data.attempt_id;
}

/** 只有严格递增且同一 attempt/run 的相邻块才合并，避免乱序重放把 sequence 拉回去。 */
function extendable(previous: AgentEvent, event: AgentEvent): boolean {
  return previous.runId === event.runId && previous.sequence < event.sequence && sameAttempt(previous, event);
}

function mergedChunk(previous: AgentEvent, event: AgentEvent, contentKey: 'content' | 'text'): AgentEvent {
  const [first, last] = sequenceRange(previous);
  return {
    ...previous,
    sequence: event.sequence,
    // 思考块保留第一条的时间（时间线用它当思考开始时间）；回复块保留最后一条（流式进度）。
    timestamp: contentKey === 'text' ? previous.timestamp : event.timestamp,
    data: {
      ...previous.data,
      [contentKey]: String(previous.data[contentKey] ?? '') + String(event.data[contentKey] ?? ''),
      merged_sequence_range: [Math.min(first, event.sequence), Math.max(last, event.sequence)],
    },
  };
}

/**
 * 相邻的流式块合成一条；不同类型/attempt/run 的块保持独立。攒批里通常只有流式块，
 * 非流式事件在 push 时已先 flush，绝不会跨 rollback 边界合流。
 */
function coalesce(chunks: AgentEvent[]): AgentEvent[] {
  const merged: AgentEvent[] = [];
  for (const event of chunks) {
    const previous = merged[merged.length - 1];
    if (previous && isReasoningChunk(previous) && isReasoningChunk(event) && extendable(previous, event)) {
      merged[merged.length - 1] = mergedChunk(previous, event, 'text');
    } else if (previous && previous.type === 'message.delta' && event.type === 'message.delta' && extendable(previous, event)) {
      // 不同 attempt 是同一回复的不同重新生成：拼接会把旧 attempt 的残文混进新回复并让回滚失效。
      // 保留 [first, last] 区间，断线重放时 store 才能丢掉已合并的原始 chunk。
      merged[merged.length - 1] = mergedChunk(previous, event, 'content');
    } else {
      merged.push(event);
    }
  }
  return merged;
}

/**
 * 流式事件合流器：message.delta 与思考块按 ~12.5Hz 合并成一条合成事件再进 store
 * （内容拼接、id 取第一条保持时间线 reply 的稳定 key、sequence 取最新一条），
 * 让长回复流式时 React 每秒最多重渲染十几次而不是每个 delta 一次。其余事件零延迟透传。
 *
 * 去重：每个 run 记录已经送出的 sequence 区间；断线重放（同一 sequence 再次到达）
 * 不会再被追加一次文本/思考文本，即使它们落在同一个攒批窗口里。
 */
export function createEventBuffer(sink: (events: AgentEvent[]) => void, options: EventBufferOptions = {}): EventBuffer {
  const intervalMs = Math.max(1, options.intervalMs ?? 80);
  const maxReplayRanges = Math.max(1, options.maxReplayRanges ?? 512);
  let pending: AgentEvent[] = [];
  const pendingKeys = new Set<string>();
  const streamed = new Map<string, SequenceInterval[]>();
  let timer: ReturnType<typeof setTimeout> | null = null;
  let disposed = false;

  const eventKey = (event: AgentEvent) => `${event.runId}\u0000${event.sequence}`;

  const remember = (event: AgentEvent) => {
    if (!isStreamChunk(event)) return;
    const [first, last] = sequenceRange(event);
    streamed.set(event.runId, addInterval(streamed.get(event.runId) ?? [], first, last, maxReplayRanges));
  };

  const alreadyStreamed = (event: AgentEvent) => {
    if (!isStreamChunk(event)) return false;
    if (pendingKeys.has(eventKey(event))) return true;
    return covers(streamed.get(event.runId), event.sequence);
  };

  const flush = () => {
    if (timer) { clearTimeout(timer); timer = null; }
    if (!pending.length) return;
    const batch = pending;
    pending = [];
    pendingKeys.clear();
    const events = coalesce(batch);
    // 先登记区间再交给 sink：sink 内部若同步重入 push，也能看见刚送出的 sequence。
    for (const event of events) remember(event);
    sink(events);
  };
  const schedule = () => {
    if (timer) return;
    timer = setTimeout(() => { timer = null; flush(); }, intervalMs);
  };
  const dispose = () => {
    disposed = true;
    flush();
  };

  return {
    push: (event) => {
      // 同一 sequence 重复到达（断线重放/重复投递）：已经追加过的文本不再追加。
      if (alreadyStreamed(event)) return;
      if (!disposed && isStreamChunk(event)) {
        pending.push(event);
        pendingKeys.add(eventKey(event));
        schedule();
        return;
      }
      // 非流式事件立即透传，但先把攒着的 delta 冲出去，run.events 的顺序保持到达顺序。
      flush();
      if (isStreamChunk(event)) remember(event);
      sink([event]);
      if (TERMINAL.has(event.type)) dispose();
    },
    flush,
    dispose,
  };
}
