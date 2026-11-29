// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mockBackend = vi.hoisted(() => ({
  apiBaseUrl: 'http://127.0.0.1:8765',
  getWorkspaceTree: vi.fn(async (): Promise<unknown[]> => []),
  getWorkspaceFile: vi.fn(),
  saveWorkspaceFile: vi.fn(),
  searchWorkspace: vi.fn(async () => []),
  rawFileUrl: vi.fn((root: string, path: string) => `http://127.0.0.1:8765/api/workspace/raw?root=${encodeURIComponent(root)}&path=${encodeURIComponent(path)}`),
  officePreviewUrl: vi.fn(() => 'http://127.0.0.1:8765/api/workspace/preview'),
  restoreVersion: vi.fn(),
  getFileHistory: vi.fn(async () => []),
  getVersionContent: vi.fn(),
}));

vi.mock('../../store/useAtlasStore', () => ({
  backend: mockBackend,
  useAtlasStore: (selector: (state: { fileOpenRequest: null }) => unknown) => selector({ fileOpenRequest: null }),
}));

import type { WorkspaceEntry } from '@atlas/backend-adapter';
import FilesPanel, {
  buildSshRemoteUri,
  editorMenuIds,
  remoteEditorEndpoint,
  resolveRemoteEditorTarget,
} from './FilesPanel';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const ENTRY: WorkspaceEntry = { name: 'app.py', path: 'app.py', type: 'file', size: 10, git: null };
const REMOTE_WORKSPACE = 'ssh://build-host/srv/app';
const REMOTE_TARGET = {
  kind: 'ssh-remote', editor: 'vscode', editor_label: 'VS Code',
  workspace: REMOTE_WORKSPACE, path: 'app.py', host: 'build-host', remote_path: '/srv/app/app.py',
  uri: 'vscode-remote://ssh-remote+build-host/srv/app/app.py', command: null,
};

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  closed = false;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  constructor(url: string) { this.url = url; FakeEventSource.instances.push(this); }
  addEventListener() { /* noop */ }
  close() { this.closed = true; }
}

const flush = (ms = 30) => new Promise((resolve) => setTimeout(resolve, ms));

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ message: '', enabled: false }), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })));
  mockBackend.getWorkspaceTree.mockResolvedValue([ENTRY]);
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
});

async function renderPanel(workspace: string): Promise<void> {
  await act(async () => {
    root.render(<FilesPanel workspace={workspace} onChooseWorkspace={() => undefined} refreshKey="r" onPreview={() => undefined} />);
    await flush();
  });
  await act(async () => { await flush(); });
}

async function openTreeContextMenu(): Promise<HTMLDivElement> {
  const row = container.querySelector<HTMLButtonElement>('button[role="treeitem"]');
  if (!row) throw new Error('tree row not rendered');
  await act(async () => {
    row.dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true, clientX: 24, clientY: 24 }));
    await flush();
  });
  const menu = container.querySelector<HTMLDivElement>('[data-file-context-menu]');
  if (!menu) throw new Error('context menu not rendered');
  return menu;
}

function menuButtons(menu: HTMLElement): HTMLButtonElement[] {
  return Array.from(menu.querySelectorAll<HTMLButtonElement>('button[role="menuitem"]'));
}

describe('buildSshRemoteUri', () => {
  it('maps an ssh:// alias and relative path to the VS Code Remote URI shape used by the backend', () => {
    expect(buildSshRemoteUri('ssh://build-host/srv/project', 'src/main app.ts')).toEqual({
      host: 'build-host',
      remotePath: '/srv/project/src/main app.ts',
      uri: 'vscode-remote://ssh-remote+build-host/srv/project/src/main%20app.ts',
    });
    expect(buildSshRemoteUri('ssh://build-host/srv/project', 'src/a#b?.ts')?.uri)
      .toBe('vscode-remote://ssh-remote+build-host/srv/project/src/a%23b%3F.ts');
    expect(buildSshRemoteUri('ssh://build-host/srv/project', 'src/a.ts', 'cursor')?.uri)
      .toBe('cursor://vscode-remote/ssh-remote+build-host/srv/project/src/a.ts');
  });

  it('rejects credentials, traversal, absolute paths and non-remote editors', () => {
    expect(buildSshRemoteUri('ssh://user@build-host/srv/project', 'a.ts')).toBeNull();
    expect(buildSshRemoteUri('ssh://build-host/srv/project', '../etc/passwd')).toBeNull();
    expect(buildSshRemoteUri('ssh://build-host/srv/project', '/etc/passwd')).toBeNull();
    expect(buildSshRemoteUri('ssh://build-host/srv/project', 'a.ts', 'zed')).toBeNull();
    expect(buildSshRemoteUri('C:/repo', 'a.ts')).toBeNull();
  });
});

describe('editorMenuIds', () => {
  it('offers only remote-capable editors for ssh:// workspaces', () => {
    expect(editorMenuIds(REMOTE_WORKSPACE)).toEqual(['vscode', 'cursor']);
    expect(editorMenuIds('C:/repo')).toEqual(['vscode', 'cursor', 'zed', 'idea', 'pycharm']);
  });
});

describe('resolveRemoteEditorTarget', () => {
  it('posts the documented /api/workspace/remote-editor contract and returns its URI', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(REMOTE_TARGET), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }));
    await expect(resolveRemoteEditorTarget('http://atlas/', REMOTE_WORKSPACE, 'app.py', 'vscode', fetchMock))
      .resolves.toMatchObject({ uri: REMOTE_TARGET.uri });
    expect(fetchMock).toHaveBeenCalledWith(remoteEditorEndpoint('http://atlas/'), expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ workspace: REMOTE_WORKSPACE, path: 'app.py', editor: 'vscode' }),
    }));
  });

  it('surfaces the backend detail on rejection', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ detail: '文件路径必须位于工作区内' }), {
      status: 400,
      headers: { 'content-type': 'application/json' },
    }));
    await expect(resolveRemoteEditorTarget('http://atlas', REMOTE_WORKSPACE, '../secret', 'vscode', fetchMock))
      .rejects.toThrow('文件路径必须位于工作区内');
  });
});

describe('FilesPanel remote editor menu', () => {
  it('shows VS Code / Cursor actions for ssh workspaces and keeps local-only actions out', async () => {
    const openFileInEditor = vi.fn(async () => undefined);
    const openPath = vi.fn(async () => 'opened');
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openFileInEditor, openPath };
    await renderPanel(REMOTE_WORKSPACE);
    const menu = await openTreeContextMenu();
    const labels = menuButtons(menu).map((button) => button.textContent ?? '');
    expect(labels.some((label) => label.includes('在 VS Code 中打开'))).toBe(true);
    expect(labels.some((label) => label.includes('在 Cursor 中打开'))).toBe(true);
    expect(labels.some((label) => label.includes('在 Zed 中打开'))).toBe(false);
    expect(labels.some((label) => label.includes('在 IntelliJ IDEA 中打开'))).toBe(false);
    expect(labels.some((label) => label.includes('在外部程序中打开'))).toBe(false);
    expect(menu.textContent).toContain('通过 SSH Remote 打开远端文件');
  });

  it('keeps editor actions hidden when the desktop bridge cannot open files', async () => {
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openPath: vi.fn(async () => 'opened') };
    await renderPanel(REMOTE_WORKSPACE);
    const menu = await openTreeContextMenu();
    expect(menu.textContent).not.toContain('在 VS Code 中打开');
    expect(menu.textContent).not.toContain('通过 SSH Remote');
  });

  it('resolves the SSH URI through the backend and hands it to the Electron editor IPC', async () => {
    const openFileInEditor = vi.fn(async () => undefined);
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openFileInEditor };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/workspace/remote-editor')) {
        return new Response(JSON.stringify(REMOTE_TARGET), { status: 200, headers: { 'content-type': 'application/json' } });
      }
      return new Response(JSON.stringify({ message: '', enabled: false }), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    await renderPanel(REMOTE_WORKSPACE);
    const menu = await openTreeContextMenu();
    const button = menuButtons(menu).find((item) => item.textContent?.includes('VS Code'));
    await act(async () => { button!.click(); await flush(60); });

    expect(fetchMock).toHaveBeenCalledWith(remoteEditorEndpoint(mockBackend.apiBaseUrl), expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ workspace: REMOTE_WORKSPACE, path: 'app.py', editor: 'vscode' }),
    }));
    expect(openFileInEditor).toHaveBeenCalledWith('vscode', REMOTE_WORKSPACE, 'app.py', REMOTE_TARGET.uri);
  });

  it('falls back to the locally built URI while the backend route is not merged yet', async () => {
    const openFileInEditor = vi.fn(async () => undefined);
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openFileInEditor };
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('/api/workspace/remote-editor')) {
        return new Response(JSON.stringify({ detail: 'Not Found' }), { status: 404, headers: { 'content-type': 'application/json' } });
      }
      return new Response(JSON.stringify({ message: '', enabled: false }), { status: 200, headers: { 'content-type': 'application/json' } });
    });
    vi.stubGlobal('fetch', fetchMock);
    await renderPanel(REMOTE_WORKSPACE);
    const menu = await openTreeContextMenu();
    const button = menuButtons(menu).find((item) => item.textContent?.includes('VS Code'));
    await act(async () => { button!.click(); await flush(60); });

    expect(openFileInEditor).toHaveBeenCalledWith(
      'vscode', REMOTE_WORKSPACE, 'app.py', 'vscode-remote://ssh-remote+build-host/srv/app/app.py',
    );
  });

  it('keeps local workspaces on the existing absolute-path desktop IPC without a backend call', async () => {
    const openFileInEditor = vi.fn(async () => undefined);
    const openPath = vi.fn(async () => 'opened');
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openFileInEditor, openPath };
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) => new Response(JSON.stringify({ message: '', enabled: false }), {
      status: 200, headers: { 'content-type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    await renderPanel('C:/repo');
    const menu = await openTreeContextMenu();
    expect(menu.textContent).toContain('在 Zed 中打开');
    expect(menu.textContent).not.toContain('通过 SSH Remote');

    const button = menuButtons(menu).find((item) => item.textContent?.includes('VS Code'));
    await act(async () => { button!.click(); await flush(60); });
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes('/api/workspace/remote-editor'))).toBe(false);
    expect(openFileInEditor).toHaveBeenCalledWith('vscode', 'C:/repo', 'C:/repo/app.py');
  });
});
