import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { backend, MAX_RETAINED_ANSWERS, MAX_RETAINED_ARTIFACTS, MAX_RETAINED_RUNS, useAtlasStore } from './useAtlasStore';
import type { AgentRun } from '../../types/runtime';
import type { Artifact } from '../../types/artifact';

/** R2-1: LRU 上限必须真实生效，而不是只声明字段。 */

beforeEach(() => {
  vi.stubGlobal('window', new EventTarget());
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

function run(id: string, status: AgentRun['status'], conversationId = 'c1'): AgentRun {
  return {
    id, conversationId, title: id, status, phase: 'execution', startedAt: '', updatedAt: '',
    lastEventSequence: 0, events: [],
  };
}

describe('bounded store collections', () => {
  it('evicts the oldest terminal runs but keeps active and non-terminal runs', () => {
    const runs = [
      ...Array.from({ length: MAX_RETAINED_RUNS + 10 }, (_, index) => run(`old-${index}`, 'completed')),
      run('live-run', 'running', 'c-live'),
    ];
    useAtlasStore.setState({ runs, activeRunId: '', activeConversationId: 'c1' });
    // createRun 触发一次真实写入并顺带执行 LRU 淘汰。
    const created = useAtlasStore.getState().createRun('c1', 'new task');
    const state = useAtlasStore.getState();
    expect(state.runs).toHaveLength(MAX_RETAINED_RUNS);
    expect(state.runs.some((item) => item.id === created.id)).toBe(true);
    expect(state.runs.some((item) => item.id === 'live-run')).toBe(true);
    expect(state.runs.some((item) => item.id === 'old-0')).toBe(false);
    expect(state.activeRunId).toBe(created.id);
  });

  it('caps the artifact list at the newest entries', () => {
    useAtlasStore.setState({ artifacts: [] });
    const now = new Date().toISOString();
    for (let index = 0; index < MAX_RETAINED_ARTIFACTS + 25; index += 1) {
      const artifact: Artifact = { id: `artifact-${index}`, runId: 'r1', type: 'file', name: `file-${index}`, summary: '', createdAt: now };
      useAtlasStore.getState().addArtifact(artifact);
    }
    const artifacts = useAtlasStore.getState().artifacts;
    expect(artifacts).toHaveLength(MAX_RETAINED_ARTIFACTS);
    expect(artifacts.at(-1)?.id).toBe(`artifact-${MAX_RETAINED_ARTIFACTS + 24}`);
    expect(artifacts[0]?.id).toBe('artifact-25');
  });

  it('caps answered inputs instead of keeping an unbounded answer table', () => {
    useAtlasStore.setState({ answers: {} });
    vi.spyOn(backend, 'respondToInput').mockImplementation(() => undefined);
    for (let index = 0; index < MAX_RETAINED_ANSWERS + 5; index += 1) {
      useAtlasStore.getState().answerInput('run-1', `event-${index}`, `answer-${index}`);
    }
    const answers = useAtlasStore.getState().answers;
    expect(Object.keys(answers)).toHaveLength(MAX_RETAINED_ANSWERS);
    expect(answers['event-0']).toBeUndefined();
    expect(answers[`event-${MAX_RETAINED_ANSWERS + 4}`]).toBe(`answer-${MAX_RETAINED_ANSWERS + 4}`);
  });
});