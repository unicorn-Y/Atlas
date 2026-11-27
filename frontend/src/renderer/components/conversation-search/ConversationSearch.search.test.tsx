import { describe, expect, it } from 'vitest';
import { findConversationSummaries, findConversationMatches } from './ConversationSearch';

describe('conversation search summaries', () => {
  it('returns several distinct non-overlapping excerpts per task and preserves row anchors', () => {
    const rows = [
      { id: 'turn-a', taskId: 'task-1', taskLabel: 'Deploy API', text: 'start deploy, then verify logs; deploy complete' },
      { id: 'turn-b', taskId: 'task-1', taskLabel: 'Deploy API', text: 'another deploy later' },
      { id: 'turn-c', taskId: 'task-2', taskLabel: 'Build UI', text: 'deploy UI now' },
    ];
    const summaries = findConversationSummaries(rows, 'deploy', { context: 2, perTask: 3 });
    expect(summaries.map(({ taskId, rowId }) => [taskId, rowId])).toEqual([
      ['task-1', 'turn-a'], ['task-1', 'turn-a'], ['task-1', 'turn-b'], ['task-2', 'turn-c'],
    ]);
    expect(summaries[0].text).not.toContain('deploy complete');
    expect(summaries[1].start).toBeGreaterThanOrEqual(summaries[0].end);
  });

  it('keeps message match anchors available for exact navigation', () => {
    expect(findConversationMatches([{ id: 'turn-42', text: 'a hit and hit' }], 'hit')).toEqual([
      { key: 'turn-42:0', rowId: 'turn-42', occurrence: 0 },
      { key: 'turn-42:1', rowId: 'turn-42', occurrence: 1 },
    ]);
  });
});
