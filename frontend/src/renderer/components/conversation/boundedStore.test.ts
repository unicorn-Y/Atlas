import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent, AgentRun } from '../../../types/runtime';
import type { Artifact } from '../../../types/artifact';
import { MAX_RUN_EVENTS } from '../../services/runtimeEvents';
import {
  backend,
  boundRunEvents,
  capRunPrompts,
  MAX_RETAINED_RUN_PROMPTS,
  MAX_RETAINED_RUNS,
  runAttachFailureState,
  slimPrompt,
  useAtlasStore,
  type Outgoing,
} from '../../store/useAtlasStore';

const event = (runId: string, sequence: number, type: AgentEvent['type'], data: Record<string, unknown> = {}, id = `${runId}-${sequence}`): AgentEvent =>
  ({ id, runId, sequence, type, timestamp: `2026-11-24T10:00:0${sequence % 10}Z`, data });

function makeRun(id: string, status: AgentRun['status'], events: AgentEvent[] = [], conversationId = 'conv-1'): AgentRun {
  return {
    id, conversationId, title: id, status, phase: 'execution',
    startedAt: '2026-11-24T10:00:00Z', updatedAt: '2026-11-24T10:00:00Z',
    lastEventSequence: events[events.length - 1]?.sequence ?? 0, events,
  };
}

function prompt(content = '带图提问'): Outgoing {
  return {
    content,
    attachments: ['data:image/png;base64,AAAA'],
    files: [{ name: 'a.png', mime: 'image/png', data_base64: 'AAAA' }],
  };
}

beforeEach(() => {
  vi.stubGlobal('window', new EventTarget());
  useAtlasStore.setState({
    runs: [], runPrompts: {}, artifacts: [], answers: {}, profiles: [],
    activeRunId: null, activeConversationId: 'conv-1', busy: false, paused: false, queue: {}, pendingSteers: {},
  });
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('bounded run.events', () => {
  it('boundRunEvents enforces the cap and keeps head/tail ordering', () => {
    const events = Array.from({ length: MAX_RUN_EVENTS + 25 }, (_, index) => event('r1', index + 1, 'message.delta', { content: 'x' }));
    const run = makeRun('r1', 'running', events);
    const bounded = boundRunEvents(run);
    expect(bounded.events.length).toBeLessThanOrEqual(MAX_RUN_EVENTS);
    expect(bounded.eventsTruncated).toBe(true);
    expect(bounded.droppedEventCount).toBe(events.length - bounded.events.length);
    expect(bounded.events[0]).toBe(events[0]);
    expect(bounded.events[bounded.events.length - 1]).toBe(events[events.length - 1]);
    expect(boundRunEvents(bounded)).toBe(bounded);
  });

  it('appendEvent still trims when the reducer deduped the incoming event', () => {
    const events = Array.from({ length: MAX_RUN_EVENTS + 8 }, (_, index) => event('r1', index + 1, 'message.delta', { content: 'x' }));
    useAtlasStore.setState({ runs: [makeRun('r1', 'running', events)], busy: true });
    const duplicate = events[events.length - 1];
    useAtlasStore.getState().appendEvent(duplicate);
    const run = useAtlasStore.getState().getRun('r1');
    expect(run?.events.length).toBeLessThanOrEqual(MAX_RUN_EVENTS);
    expect(run?.eventsTruncated).toBe(true);
    expect(run?.droppedEventCount).toBeGreaterThan(0);
  });
});

describe('bounded runPrompts', () => {
  it('slimPrompt releases attachment data URLs and Base64 payloads', () => {
    const slimmed = slimPrompt(prompt());
    expect(slimmed.attachments).toEqual([]);
    expect(slimmed.files).toEqual([{ name: 'a.png', mime: 'image/png', data_base64: '' }]);
    expect(slimmed.content).toBe('带图提问');
  });

  it('capRunPrompts keeps the newest entries and never evicts the just-created run', () => {
    const prompts = Object.fromEntries(Array.from({ length: MAX_RETAINED_RUN_PROMPTS + 4 }, (_, index) => [`run-${index}`, prompt(`p${index}`)]));
    const capped = capRunPrompts(prompts, 'run-0');
    expect(Object.keys(capped)).toHaveLength(MAX_RETAINED_RUN_PROMPTS);
    expect(capped['run-0']).toBeDefined();
    expect(capped['run-1']).toBeUndefined();
    expect(capped[`run-${MAX_RETAINED_RUN_PROMPTS + 3}`]).toBeDefined();
  });

  it('appendEvent slims the prompt when the run reaches a terminal state', () => {
    vi.spyOn(backend, 'getMessages').mockResolvedValue([]);
    vi.spyOn(backend, 'getConversations').mockResolvedValue([]);
    const run = makeRun('run-prompt', 'running', [event('run-prompt', 1, 'run.started', { content: '带图提问' })]);
    useAtlasStore.setState({ runs: [run], runPrompts: { 'run-prompt': prompt() }, busy: true });
    useAtlasStore.getState().appendEvent(event('run-prompt', 2, 'run.completed', {}));
    const state = useAtlasStore.getState();
    expect(state.getRun('run-prompt')?.status).toBe('completed');
    expect(state.busy).toBe(false);
    expect(state.runPrompts['run-prompt']?.attachments).toEqual([]);
    expect(state.runPrompts['run-prompt']?.files[0]?.data_base64).toBe('');
  });

  it('createRun releases prompts and artifacts of the runs its LRU cap evicted', () => {
    const existing = Array.from({ length: MAX_RETAINED_RUNS }, (_, index) => makeRun(`old-${index}`, 'completed'));
    const runPrompts = Object.fromEntries(existing.map((run) => [run.id, prompt(run.id)]));
    const artifacts: Artifact[] = existing.map((run, index) => ({
      id: `artifact-${index}`, runId: run.id, type: 'file', name: `file-${index}`, summary: '', createdAt: '2026-11-24T10:00:00Z',
    }));
    useAtlasStore.setState({ runs: existing, runPrompts, artifacts, busy: false });
    const created = useAtlasStore.getState().createRun('conv-1', 'new task');
    const state = useAtlasStore.getState();
    expect(state.runs).toHaveLength(MAX_RETAINED_RUNS);
    expect(state.runs.some((run) => run.id === created.id)).toBe(true);
    expect(state.runPrompts['old-0']).toBeUndefined();
    expect(state.runPrompts[`old-${MAX_RETAINED_RUNS - 1}`]).toBeDefined();
    expect(state.artifacts.some((artifact) => artifact.runId === 'old-0')).toBe(false);
  });
});

describe('runAttachFailureState', () => {
  const failure = { error: '恢复运行中的任务失败', errorDetail: 'attach rejected' };

  it('clears busy when the failed attach was the only live run, even for a background conversation', () => {
    const background = makeRun('bg', 'running', [], 'conv-bg');
    const state = runAttachFailureState({ runs: [background], activeRunId: null }, 'bg', failure, '2026-11-24T11:00:00Z');
    expect(state.runs[0]?.status).toBe('failed');
    expect(state.runs[0]?.updatedAt).toBe('2026-11-24T11:00:00Z');
    expect(state.busy).toBe(false);
    expect(state.paused).toBe(false);
    expect(state.error).toBe(failure.error);
    expect(state.activeRunId).toBeNull();
  });

  it('detaches activeRunId when the failed active run has nothing to render', () => {
    const active = makeRun('active', 'running', []);
    useAtlasStore.setState({ runs: [active], activeRunId: 'active', busy: true });
    const state = runAttachFailureState({ runs: [active], activeRunId: 'active' }, 'active', failure);
    expect(state.busy).toBe(false);
    expect(state.activeRunId).toBeNull();
  });

  it('keeps the active run visible when it already replayed events, but unlocks busy', () => {
    const active = makeRun('active', 'running', [event('active', 1, 'run.started', { content: 'q' })]);
    const state = runAttachFailureState({ runs: [active], activeRunId: 'active' }, 'active', failure);
    expect(state.activeRunId).toBe('active');
    expect(state.runs[0]?.status).toBe('failed');
    expect(state.busy).toBe(false);
  });

  it('does not rewrite a run that already finished, and keeps other live runs busy', () => {
    const done = makeRun('done', 'completed', [event('done', 1, 'run.completed', {})]);
    const live = makeRun('live', 'running', []);
    const state = runAttachFailureState({ runs: [done, live], activeRunId: 'live' }, 'done', failure);
    expect(state.runs[0]?.status).toBe('completed');
    expect(state.busy).toBe(true);
    expect(state.activeRunId).toBe('live');
  });

  it('recomputes paused from the surviving active run', () => {
    const paused = makeRun('paused', 'paused', []);
    const failed = makeRun('failed', 'running', []);
    const state = runAttachFailureState({ runs: [failed, paused], activeRunId: 'paused' }, 'failed', failure);
    expect(state.paused).toBe(true);
    expect(state.busy).toBe(true);
  });
});