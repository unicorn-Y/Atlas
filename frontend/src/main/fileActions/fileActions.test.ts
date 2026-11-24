import { EventEmitter } from 'node:events';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { OwnerScopedFileActions, type FileActionEvent, type FileActionOwner } from './index.js';

class FakeOwner extends EventEmitter {
  readonly webContents = Object.assign(new EventEmitter(), { mainFrame: {}, isDestroyed: vi.fn(() => false) });
  readonly isDestroyed = vi.fn(() => false);
  readonly isMinimized = vi.fn(() => false);
  readonly restore = vi.fn();
  readonly show = vi.fn();
  readonly focus = vi.fn();
  event(): FileActionEvent { return { sender: this.webContents as never, senderFrame: this.webContents.mainFrame }; }
}

function fixture() {
  const owners = [new FakeOwner(), new FakeOwner()];
  const showDirectoryDialog = vi.fn(async (_owner: FileActionOwner, _options: { title: string; properties: readonly ['openDirectory', 'createDirectory']; defaultPath?: string }) => ({ canceled: true, filePaths: [] as string[] }));
  const resolveOwner = (event: FileActionEvent): FileActionOwner => {
    const owner = owners.find((candidate) => candidate.webContents === event.sender);
    if (!owner || owner.webContents.mainFrame !== event.senderFrame || owner.isDestroyed()) throw new Error('untrusted file action sender');
    return owner as unknown as FileActionOwner;
  };
  const actions = new OwnerScopedFileActions({ resolveOwner, showDirectoryDialog });
  return { owners, showDirectoryDialog, resolveOwner, actions };
}

afterEach(() => { vi.restoreAllMocks(); });

describe('OwnerScopedFileActions directory selection', () => {
  it('shows a visible native chooser owned by the requesting window and shares same-owner requests', async () => {
    const f = fixture();
    let settle!: (result: { canceled: boolean; filePaths: string[] }) => void;
    f.showDirectoryDialog.mockImplementation(() => new Promise((resolve) => { settle = resolve; }));
    const first = f.actions.selectDirectory(f.owners[0]!.event(), 'C:\\workspace');
    const second = f.actions.selectDirectory(f.owners[0]!.event());
    await vi.waitFor(() => expect(f.showDirectoryDialog).toHaveBeenCalledOnce());
    expect(f.owners[0]!.restore).not.toHaveBeenCalled();
    expect(f.owners[0]!.show).toHaveBeenCalledOnce();
    expect(f.owners[0]!.focus).toHaveBeenCalledOnce();
    expect(f.showDirectoryDialog).toHaveBeenCalledExactlyOnceWith(f.owners[0], {
      title: '选择文件夹', properties: ['openDirectory', 'createDirectory'], defaultPath: 'C:\\workspace',
    });
    settle({ canceled: false, filePaths: ['C:\\workspace\\selected'] });
    await expect(Promise.all([first, second])).resolves.toEqual(['C:\\workspace\\selected', 'C:\\workspace\\selected']);
  });

  it('returns null for native cancellation and empty selection', async () => {
    const f = fixture();
    f.showDirectoryDialog.mockResolvedValueOnce({ canceled: true, filePaths: ['C:\\must-not-leak'] });
    await expect(f.actions.selectDirectory(f.owners[0]!.event())).resolves.toBeNull();
    f.showDirectoryDialog.mockResolvedValueOnce({ canceled: false, filePaths: [] });
    await expect(f.actions.selectDirectory(f.owners[0]!.event())).resolves.toBeNull();
  });

  it('discards a late result when the owning window closes and keeps the native dialog deduplicated until it settles', async () => {
    const f = fixture();
    let settle!: (result: { canceled: boolean; filePaths: string[] }) => void;
    f.showDirectoryDialog.mockImplementation(() => new Promise((resolve) => { settle = resolve; }));
    const event = f.owners[0]!.event();
    const pending = f.actions.selectDirectory(event);
    await vi.waitFor(() => expect(f.showDirectoryDialog).toHaveBeenCalledOnce());
    f.owners[0]!.emit('closed');
    await expect(pending).resolves.toBeNull();
    await expect(f.actions.selectDirectory(event)).resolves.toBeNull();
    expect(f.showDirectoryDialog).toHaveBeenCalledOnce();
    settle({ canceled: false, filePaths: ['C:\\private\\other-window'] });
    await new Promise((resolve) => setTimeout(resolve, 0));
    f.showDirectoryDialog.mockResolvedValue({ canceled: true, filePaths: [] });
    const retry = f.actions.selectDirectory(event);
    await vi.waitFor(() => expect(f.showDirectoryDialog).toHaveBeenCalledTimes(2));
    await expect(retry).resolves.toBeNull();
    expect(f.owners[0]!.listenerCount('closed')).toBe(0);
  });

  it('does not share a selected path across different windows', async () => {
    const f = fixture();
    const dialogs: Array<(result: { canceled: boolean; filePaths: string[] }) => void> = [];
    f.showDirectoryDialog.mockImplementation(() => new Promise((resolve) => { dialogs.push(resolve); }));
    const first = f.actions.selectDirectory(f.owners[0]!.event());
    const second = f.actions.selectDirectory(f.owners[1]!.event());
    await vi.waitFor(() => expect(f.showDirectoryDialog).toHaveBeenCalledTimes(2));
    expect(f.showDirectoryDialog).toHaveBeenCalledTimes(2);
    dialogs[1]!({ canceled: false, filePaths: ['C:\\window-two'] });
    dialogs[0]!({ canceled: false, filePaths: ['C:\\window-one'] });
    await expect(Promise.all([first, second])).resolves.toEqual(['C:\\window-one', 'C:\\window-two']);
    expect(f.showDirectoryDialog.mock.calls[0]?.[0]).toBe(f.owners[0]);
    expect(f.showDirectoryDialog.mock.calls[1]?.[0]).toBe(f.owners[1]);
  });

  it('drops the result after a main-frame navigation', async () => {
    const f = fixture();
    let settle!: (result: { canceled: boolean; filePaths: string[] }) => void;
    f.showDirectoryDialog.mockImplementation(() => new Promise((resolve) => { settle = resolve; }));
    const pending = f.actions.selectDirectory(f.owners[0]!.event());
    await vi.waitFor(() => expect(f.showDirectoryDialog).toHaveBeenCalledOnce());
    f.owners[0]!.webContents.emit('did-start-navigation', {}, 'https://example.test', false, true);
    await expect(pending).resolves.toBeNull();
    settle({ canceled: false, filePaths: ['C:\\stale-document'] });
  });

  it('rejects untrusted senders before showing a dialog', async () => {
    const f = fixture();
    const event = { sender: {}, senderFrame: {} } as unknown as FileActionEvent;
    expect(() => f.actions.selectDirectory(event)).toThrow('untrusted file action sender');
    expect(f.showDirectoryDialog).not.toHaveBeenCalled();
  });
});
