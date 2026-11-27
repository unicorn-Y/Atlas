import { afterEach, describe, expect, it, vi } from 'vitest';
import { backend, useAtlasStore } from './useAtlasStore';

afterEach(() => { vi.restoreAllMocks(); });

describe('queued conversation settings', () => {
  it('serializes model changes per conversation and keeps the latest selection', async () => {
    useAtlasStore.setState({ activeConversationId: 'model-race', model: 'initial', conversationModels: {} });
    const completions: Array<() => void> = [];
    const select = vi.spyOn(backend, 'selectModel').mockImplementation(() => new Promise<void>((resolve) => completions.push(resolve)));
    const first = useAtlasStore.getState().selectModel('model-a');
    const second = useAtlasStore.getState().selectModel('model-b');
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(select).toHaveBeenCalledTimes(1);
    completions.shift()?.();
    await first;
    await Promise.resolve();
    expect(select).toHaveBeenCalledTimes(2);
    expect(useAtlasStore.getState().conversationModels['model-race']).toBeUndefined();
    completions.shift()?.();
    await second;
    expect(useAtlasStore.getState().conversationModels['model-race']).toBe('model-b');
    expect(useAtlasStore.getState().model).toBe('model-b');
  });

  it('bulk edits only items that have not been reserved for dispatch', () => {
    useAtlasStore.setState({ queue: { q: [
      { id: 'pending', content: 'first', attachments: [], files: [], model: 'old' },
      { id: 'reserved', content: 'second', attachments: [], files: [], model: 'old', dispatched: true },
    ] } });
    useAtlasStore.getState().editQueuedSettings('q', 'new-model', 'read_only', 'plan');
    expect(useAtlasStore.getState().queue.q).toMatchObject([
      { id: 'pending', model: 'new-model', permissionMode: 'read_only', runMode: 'plan' },
      { id: 'reserved', model: 'old' },
    ]);
  });

  it('keeps the queue held during an edit and restores the item when editing is cancelled', () => {
    useAtlasStore.setState({ queue: { q: [
      { id: 'edit-me', content: 'original', attachments: [], files: [], model: 'frozen' },
    ] }, queuePaused: { q: true }, queuePauseReason: { q: 'manual' } });
    const item = useAtlasStore.getState().takeQueued('q', 'edit-me');
    expect(item?.content).toBe('original');
    expect(useAtlasStore.getState().queueEditLocks.q).toBe('edit-me');
    expect(useAtlasStore.getState().queuePaused.q).toBe(true);
    expect(useAtlasStore.getState().queue.q).toEqual([]);

    useAtlasStore.getState().cancelQueueEdit('q');

    expect(useAtlasStore.getState().queueEditLocks.q).toBeUndefined();
    expect(useAtlasStore.getState().queueEditDrafts.q).toBeUndefined();
    expect(useAtlasStore.getState().queue.q).toMatchObject([{ id: 'edit-me', content: 'original', model: 'frozen' }]);
    expect(useAtlasStore.getState().queuePaused.q).toBe(true);
  });
});
