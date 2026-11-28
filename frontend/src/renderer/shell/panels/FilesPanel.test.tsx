// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import FilesPanel, { ancestorPaths, workspaceWatchUrl } from './FilesPanel';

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

const ENTRY: WorkspaceEntry = { name: 'app.py', path: 'app.py', type: 'file', size: 10, git: null };

class FakeEventSource {
  static instances: FakeEventSource[] = [];
  readonly url: string;
  closed = false;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  private listeners: Record<string, Array<(event: Event) => void>> = {};
  constructor(url: string) {
    this.url = url;
    FakeEventSource.instances.push(this);
  }
  addEventListener(type: string, listener: (event: Event) => void) {
    (this.listeners[type] ??= []).push(listener);
  }
  emit(type: string, payload: Record<string, unknown>) {
    for (const listener of this.listeners[type] ?? []) {
      listener({ data: JSON.stringify(payload) } as MessageEvent);
    }
  }
  close() { this.closed = true; }
}

const flush = (ms = 40) => new Promise((resolve) => setTimeout(resolve, ms));

beforeEach(() => {
  FakeEventSource.instances = [];
  vi.stubGlobal('EventSource', FakeEventSource);
  vi.stubGlobal('fetch', vi.fn(async () => ({
    ok: true, status: 200, json: async () => ({ message: '', enabled: false }),
  })));
  mockBackend.getWorkspaceTree.mockResolvedValue([]);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('ancestorPaths', () => {
  it('returns every ancestor directory of a nested file, accumulated', () => {
    expect(ancestorPaths('src/app.py')).toEqual(['src']);
    expect(ancestorPaths('a/b/c.ts')).toEqual(['a', 'a/b']);
  });

  it('returns nothing for a top-level file and filters empty segments', () => {
    expect(ancestorPaths('c.ts')).toEqual([]);
    expect(ancestorPaths('/a/b.ts')).toEqual(['a']);
    expect(ancestorPaths('')).toEqual([]);
  });
});

describe('FilesPanel static rendering', () => {
  it('shows the empty state without a workspace', () => {
    const html = renderToStaticMarkup(<FilesPanel workspace={null} onChooseWorkspace={() => undefined} refreshKey="r" onPreview={() => undefined} />);
    expect(html).toContain('还没有选工作目录');
  });

  it('shows the reading hint while the root listing has not loaded', () => {
    const html = renderToStaticMarkup(<FilesPanel workspace="C:/ws" onChooseWorkspace={() => undefined} refreshKey="r" onPreview={() => undefined} />);
    expect(html).toContain('正在读取目录');
  });
});

describe('FilesPanel workspace watch subscription', () => {
  it('refreshes the open tree on watch events and closes the stream on unmount', async () => {
    mockBackend.getWorkspaceTree.mockImplementation(async () => [ENTRY]);
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(
        <FilesPanel workspace="C:/ws" onChooseWorkspace={() => undefined} refreshKey="r" onPreview={() => undefined} />,
        { createNodeMock: () => ({ offsetWidth: 320 }) },
      );
    });
    await act(async () => { await flush(); });

    expect(workspaceWatchUrl('http://127.0.0.1:8765/', 'C:/ws')).toContain('/api/workspace/watch?');
    const source = FakeEventSource.instances.at(-1);
    expect(source).toBeTruthy();
    expect(source!.url).toContain('/api/workspace/watch?');
    expect(source!.url).toContain(encodeURIComponent('C:/ws'));
    expect(mockBackend.getWorkspaceTree).toHaveBeenCalledWith('C:/ws', '');

    const before = mockBackend.getWorkspaceTree.mock.calls.length;
    await act(async () => {
      source!.emit('modify', { type: 'modify', path: 'app.py' });
      await flush(300);
    });
    expect(mockBackend.getWorkspaceTree.mock.calls.length).toBeGreaterThan(before);

    act(() => view?.unmount());
    expect(source!.closed).toBe(true);
  });

  it('opens a remote watcher for SSH workspaces', async () => {
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(
        <FilesPanel workspace="ssh://build-host/srv/app" onChooseWorkspace={() => undefined} refreshKey="r" onPreview={() => undefined} />,
        { createNodeMock: () => ({ offsetWidth: 320 }) },
      );
    });
    await act(async () => { await flush(); });
    expect(FakeEventSource.instances).toHaveLength(1);
    act(() => view?.unmount());
  });
});