import { describe, expect, it } from 'vitest';
import { applyTaskViewFrame, markReadRequest, type MobileTaskView } from './taskView';

const TASK = { id: 'conv-a', title: 'A', workspace: '/a', status: 'completed', unread_at: 1_900_000_000_000 };

describe('mobile task-view contract', () => {
  it('builds the expected-unread compare-and-set payload only for unread rows', () => {
    expect(markReadRequest(TASK)).toEqual({ task_id: 'conv-a', expected_unread_at: 1_900_000_000_000 });
    expect(markReadRequest({ ...TASK, unread_at: null })).toBeUndefined();
    expect(markReadRequest({ ...TASK, unread_at: undefined })).toBeUndefined();
  });

  it('merges epoch deltas and replaces the whole projection on epoch change', () => {
    const current: MobileTaskView = {
      type: 'task-view.snapshot', epoch: 4, seq: 2, unread_count: 0,
      tasks: [{ id: 'a', title: 'A', workspace: '/a', status: 'running' }],
    };
    const delta: MobileTaskView = {
      type: 'task-view.update', epoch: 4, seq: 3, unread_count: 1,
      tasks: [{ id: 'a', title: 'A', workspace: '/a', status: 'completed', unread_at: 10 }],
      removed: [],
    };
    const merged = applyTaskViewFrame(current, delta);
    expect(merged.seq).toBe(3);
    expect(merged.tasks[0]?.status).toBe('completed');
    expect(merged.tasks[0]?.unread_at).toBe(10);

    const rebuilt: MobileTaskView = {
      type: 'task-view.update', epoch: 5, seq: 1, unread_count: 0,
      tasks: [{ id: 'b', title: 'B', workspace: '/b', status: 'idle' }],
    };
    expect(applyTaskViewFrame(merged, rebuilt).tasks.map((task) => task.id)).toEqual(['b']);
  });

  it('removes tasks named by a delta', () => {
    const current: MobileTaskView = {
      type: 'task-view.snapshot', epoch: 1, seq: 1, unread_count: 0,
      tasks: [
        { id: 'a', title: 'A', workspace: '/a', status: 'idle' },
        { id: 'b', title: 'B', workspace: '/b', status: 'idle' },
      ],
    };
    const next = applyTaskViewFrame(current, {
      type: 'task-view.update', epoch: 1, seq: 2, unread_count: 0,
      tasks: [], removed: ['a'],
    });
    expect(next.tasks.map((task) => task.id)).toEqual(['b']);
  });
});
