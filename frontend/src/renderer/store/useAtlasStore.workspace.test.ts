import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { backend, useAtlasStore } from './useAtlasStore';
import * as apiService from '../services/api';

const created = (id: string) => ({ id, title: 'Draft', created_at: '2026-11-27', updated_at: '2026-11-27' });

beforeEach(() => {
  const values = new Map<string, string>();
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  });
  vi.stubGlobal('window', new EventTarget());
  vi.stubGlobal('crypto', { randomUUID: () => 'stable-draft-id' });
  useAtlasStore.setState({ activeConversationId: '', conversations: [], draftWorkspace: null, creatingConversation: false });
});

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe('blank draft workspace assignment', () => {
  it('persists the draft project identity and clears it for a plain blank task', () => {
    useAtlasStore.getState().beginConversationDraft('C:/work/shared', 'project-a');
    expect(localStorage.getItem('atlas.conversations.draft-project')).toBe('project-a');
    expect(useAtlasStore.getState().draftProjectId).toBe('project-a');

    useAtlasStore.getState().beginConversationDraft('C:/work/shared');
    expect(localStorage.getItem('atlas.conversations.draft-project')).toBeNull();
    expect(useAtlasStore.getState().draftProjectId).toBeNull();
  });

  it('assigns and persists one stable directory before binding the conversation', async () => {
    const allocation = vi.spyOn(apiService, 'api').mockResolvedValue({ workspace_path: 'C:/Atlas/draft-workspaces/draft-stable-draft-id' } as never);
    vi.spyOn(backend, 'summarizeConversationBranch').mockResolvedValue({} as never);
    vi.spyOn(backend, 'createConversation').mockResolvedValue(created('draft-conv') as never);
    const update = vi.spyOn(backend, 'updateConversation').mockResolvedValue(created('draft-conv') as never);

    await useAtlasStore.getState().createConversation();

    const workspace = 'C:/Atlas/draft-workspaces/draft-stable-draft-id';
    expect(allocation).toHaveBeenCalledWith(backend.apiBaseUrl, '/api/projects/draft-workspaces/stable-draft-id', { method: 'POST' });
    expect(update).toHaveBeenCalledWith('draft-conv', { workspace });
    expect(useAtlasStore.getState().conversations[0]).toMatchObject({ id: 'draft-conv', workspace });
    expect(localStorage.getItem('atlas.conversations.draft-workspace')).toBeNull();
  });

  it('keeps the assigned directory across a failed creation retry', async () => {
    const allocation = vi.spyOn(apiService, 'api').mockResolvedValue({ workspace_path: 'C:/Atlas/draft-workspaces/draft-stable-draft-id' } as never);
    vi.spyOn(backend, 'summarizeConversationBranch').mockResolvedValue({} as never);
    const create = vi.spyOn(backend, 'createConversation')
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce(created('retry-conv') as never);
    const update = vi.spyOn(backend, 'updateConversation').mockResolvedValue(created('retry-conv') as never);

    await useAtlasStore.getState().createConversation();
    const assigned = useAtlasStore.getState().draftWorkspace;
    await useAtlasStore.getState().createConversation();

    expect(create).toHaveBeenCalledTimes(2);
    expect(update).toHaveBeenCalledWith('retry-conv', { workspace: assigned });
    expect(assigned).toBe('C:/Atlas/draft-workspaces/draft-stable-draft-id');
    expect(allocation).toHaveBeenCalledTimes(1);
  });
});
