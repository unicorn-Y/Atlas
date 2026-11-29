import { describe, expect, it } from 'vitest';
import { AttachmentQueue, type AttachmentQueueDeps, type AttachmentTask } from './attachmentQueue';
import type { StagedAttachment } from './attachmentStaging';

const file = (name: string, size = 4, type = 'text/plain') => ({ name, size, type } as unknown as File);
const staged = (taskFile: File, kind: 'image' | 'file' = 'file'): StagedAttachment => ({ id: `sha256:${taskFile.name}`, name: taskFile.name, mime: taskFile.type, size: taskFile.size, kind });
const flush = async (rounds = 4) => { for (let index = 0; index < rounds; index += 1) await Promise.resolve(); };
const waitFor = async (predicate: () => boolean, timeout = 500) => {
  const start = Date.now();
  while (!predicate()) {
    if (Date.now() - start > timeout) throw new Error('timed out waiting for attachment state');
    await new Promise((resolve) => setTimeout(resolve, 5));
  }
};

function deps(overrides: Partial<AttachmentQueueDeps> = {}): AttachmentQueueDeps {
  return {
    read: async (taskFile, _signal, onProgress) => {
      onProgress(2, taskFile.size);
      onProgress(taskFile.size, taskFile.size);
      return new Uint8Array([1, 2, 3, 4]);
    },
    store: async (taskFile, _bytes, kind, signal) => {
      if (signal.aborted) throw new DOMException('aborted', 'AbortError');
      return staged(taskFile, kind);
    },
    load: async () => new Blob(['test']),
    encode: async () => 'dGVzdA==',
    ...overrides,
  };
}

describe('attachment queue state machine', () => {
  it('passes an item through reading, uploading, submitting and done with progress', async () => {
    const queue = new AttachmentQueue(deps(), 2);
    const states: string[] = [];
    queue.subscribe(() => {
      const task = queue.list('A')[0];
      if (task && states.at(-1) !== task.state) states.push(task.state);
    });
    queue.enqueue('A', [{ file: file('notes.txt'), kind: 'file' }]);
    await waitFor(() => queue.list('A')[0]?.state === 'done');
    expect(states).toEqual(['waiting', 'reading', 'uploading', 'submitting', 'done']);
    expect(queue.list('A')[0].fileData).toMatchObject({ name: 'notes.txt', data_base64: 'dGVzdA==', size: 4 });
    expect(queue.list('A')[0].loaded).toBe(4);
  });

  it('limits concurrent reads and starts the next waiting item as one finishes', async () => {
    const resolvers: Array<() => void> = [];
    const started: string[] = [];
    const queue = new AttachmentQueue(deps({
      read: (taskFile) => new Promise((resolve) => {
        started.push(taskFile.name);
        resolvers.push(() => resolve(new Uint8Array([1])));
      }),
    }), 2);
    queue.enqueue('A', [file('a'), file('b'), file('c'), file('d')].map((item) => ({ file: item, kind: 'file' as const })));
    await flush();
    expect(started).toEqual(['a', 'b']);
    expect(queue.list('A').filter((task) => task.state === 'waiting')).toHaveLength(2);

    resolvers[0]();
    await waitFor(() => started.length === 3);
    expect(started).toEqual(['a', 'b', 'c']);
  });

  it('cancels one item independently while its sibling completes', async () => {
    const resolvers = new Map<string, (value: Uint8Array) => void>();
    const queue = new AttachmentQueue(deps({
      read: (taskFile) => new Promise((resolve) => resolvers.set(taskFile.name, resolve)),
    }), 2);
    const tasks = queue.enqueue('A', [{ file: file('keep.txt'), kind: 'file' }, { file: file('drop.txt'), kind: 'file' }]);
    await flush();
    expect(queue.cancel(tasks[1].id)).toBe(true);
    resolvers.get('keep.txt')?.(new Uint8Array([1]));
    await waitFor(() => queue.list('A').some((task) => task.name === 'keep.txt' && task.state === 'done'));
    expect(queue.list('A').map((task) => task.name)).toEqual(['keep.txt']);
  });

  it('retries only the failed item and keeps the rest of the batch', async () => {
    let fail = true;
    const queue = new AttachmentQueue(deps({
      read: async (taskFile, _signal, onProgress) => {
        if (taskFile.name === 'broken.txt' && fail) throw new Error('disk error');
        onProgress(taskFile.size, taskFile.size);
        return new Uint8Array([1]);
      },
    }), 2);
    queue.enqueue('A', [{ file: file('ok.txt'), kind: 'file' }, { file: file('broken.txt'), kind: 'file' }]);
    await waitFor(() => queue.list('A').filter((task) => task.state === 'error').length === 1);
    const broken = queue.list('A').find((task) => task.name === 'broken.txt')!;
    expect(broken.error).toContain('disk error');
    fail = false;
    expect(queue.retry(broken.id)).toBe(true);
    await waitFor(() => queue.list('A').every((task) => task.state === 'done'));
    expect(queue.list('A')).toHaveLength(2);
  });

  it('keeps reading for conversation A while B is active and exposes A progress on return', async () => {
    let releaseA!: () => void;
    const queue = new AttachmentQueue(deps({
      read: (taskFile) => taskFile.name === 'a.png'
        ? new Promise((resolve) => { releaseA = () => resolve(new Uint8Array([1])); })
        : Promise.resolve(new Uint8Array([2])),
    }), 2);
    queue.enqueue('conversation:A', [{ file: file('a.png', 10, 'image/png'), kind: 'image' }]);
    queue.enqueue('conversation:B', [{ file: file('b.txt'), kind: 'file' }]);
    await waitFor(() => queue.list('conversation:B')[0]?.state === 'done');
    // A keeps running and B never sees A's file.
    expect(queue.list('conversation:A')[0].state).toBe('reading');
    expect(queue.list('conversation:B').map((task) => task.name)).toEqual(['b.txt']);
    releaseA();
    await waitFor(() => queue.list('conversation:A')[0]?.state === 'done');
    expect(queue.list('conversation:A')[0].dataUrl).toBe('data:image/png;base64,dGVzdA==');
  });

  it('cancels a whole owner without touching another owner', async () => {
    const queue = new AttachmentQueue(deps(), 1);
    queue.enqueue('A', [{ file: file('a1'), kind: 'file' }]);
    queue.enqueue('B', [{ file: file('b1'), kind: 'file' }]);
    expect(queue.cancelOwner('A')).toBe(1);
    await waitFor(() => queue.list('B')[0]?.state === 'done');
    expect(queue.list('A')).toEqual([]);
    expect(queue.list('B')).toHaveLength(1);
  });

  it('retains completed tasks for restoring a background draft', async () => {
    const queue = new AttachmentQueue(deps(), 1);
    queue.enqueue('draft:shared:project-a', [{ file: file('design.pdf', 4, 'application/pdf'), kind: 'file' }]);
    await waitFor(() => queue.list('draft:shared:project-a')[0]?.state === 'done');
    const restored = queue.list('draft:shared:project-a') as AttachmentTask[];
    expect(restored[0].staged?.id).toBe('sha256:design.pdf');
    expect(restored[0].fileData?.stagingId).toBe('sha256:design.pdf');
    expect(queue.list('draft:shared:project-b')).toEqual([]);
  });
});
