/**
 * Mobile task-view contract (epoch/seq deltas + expected-unread mark-read).
 *
 * The phone page renders the same projection the backend publishes from
 * `GET /api/remote/task-view` and `/ws/remote/task-view`. This helper keeps
 * the compare-and-set shape explicit so a UI cannot silently clear a newer
 * unread state: `markReadRequest` copies the `unread_at` the row was rendered
 * with and the caller sends it back as `expected_unread_at`.
 */

export interface MobileTaskViewTask {
  id: string;
  title: string;
  workspace: string;
  workspace_identity?: string;
  status: string;
  preview?: string;
  run_id?: string | null;
  waiting_for?: string | null;
  unread_at?: number | null;
  updated_at?: number;
}

export interface MobileTaskView {
  type: 'task-view.snapshot' | 'task-view.update';
  epoch: number;
  seq: number;
  tasks: MobileTaskViewTask[];
  removed?: string[];
  unread_count: number;
  view?: { task_id: string; workspace?: string; workspace_identity?: string; updated_at?: number } | null;
  generated_at?: number;
}

export interface MarkReadRequest {
  task_id: string;
  expected_unread_at?: number;
}

/** The CAS payload for one rendered row; undefined means nothing to clear. */
export function markReadRequest(task: MobileTaskViewTask): MarkReadRequest | undefined {
  if (task.unread_at === null || task.unread_at === undefined) return undefined;
  return { task_id: task.id, expected_unread_at: task.unread_at };
}

/** Merge one delta frame into the current snapshot (seq/epoch replace). */
export function applyTaskViewFrame(current: MobileTaskView | null, frame: MobileTaskView): MobileTaskView {
  if (current === null || frame.type === 'task-view.snapshot' || frame.epoch !== current.epoch) return frame;
  const byId = new Map(current.tasks.map((task) => [task.id, task]));
  for (const task of frame.tasks) byId.set(task.id, task);
  for (const id of frame.removed ?? []) byId.delete(id);
  return { ...frame, tasks: [...byId.values()] };
}
