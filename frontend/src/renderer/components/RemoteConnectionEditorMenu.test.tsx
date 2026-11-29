// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import RemoteConnectionEditorMenu from './RemoteConnectionEditorMenu';
import { buildSshRemoteUri } from './remote/editorTarget';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
async function flush(times = 8): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}
async function render(node: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  await act(async () => { root.render(node); await flush(); });
  return container;
}
async function clickByText(container: HTMLDivElement, text: string): Promise<void> {
  const button = [...container.querySelectorAll('button')].find((item) => item.textContent?.includes(text));
  if (!button) throw new Error(`button ${text} not found`);
  await act(async () => { button.click(); await flush(); });
}

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
});

describe('RemoteConnectionEditorMenu', () => {
  it('builds the same VS Code Remote URI without a backend round trip', () => {
    expect(buildSshRemoteUri('ssh://build-host/srv/project', 'src/main app.ts')).toEqual({
      host: 'build-host',
      remotePath: '/srv/project/src/main app.ts',
      uri: 'vscode-remote://ssh-remote+build-host/srv/project/src/main%20app.ts',
    });
    expect(buildSshRemoteUri('ssh://user@build-host/srv/project', 'a.ts')).toBeNull();
    expect(buildSshRemoteUri('ssh://build-host/srv/project', '../etc/passwd')).toBeNull();
  });

  it('resolves a VS Code Remote URI for ssh workspaces and opens it through the desktop bridge', async () => {
    const openExternal = vi.fn(async () => true);
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openExternal };
    const fetchMock = vi.fn(async () => ({
      ok: true, status: 200,
      json: async () => ({
        kind: 'ssh-remote', editor: 'vscode', editor_label: 'VS Code',
        workspace: 'ssh://build-host/srv/project', path: 'src/main.ts',
        host: 'build-host', remote_path: '/srv/project/src/main.ts',
        uri: 'vscode-remote://ssh-remote+build-host/srv/project/src/main.ts', command: null,
      }),
    } as Response));
    vi.stubGlobal('fetch', fetchMock);

    const container = await render(
      <RemoteConnectionEditorMenu apiBaseUrl="http://atlas" workspace="ssh://build-host/srv/project" path="src/main.ts" />,
    );
    await clickByText(container, '在 VS Code 中打开');

    expect(fetchMock).toHaveBeenCalledWith(
      'http://atlas/api/workspace/remote-editor',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ workspace: 'ssh://build-host/srv/project', path: 'src/main.ts', editor: 'vscode' }),
      }),
    );
    expect(openExternal).toHaveBeenCalledWith('vscode-remote://ssh-remote+build-host/srv/project/src/main.ts');
  });

  it('keeps local workspaces on the existing desktop file IPC', async () => {
    const openFileInEditor = vi.fn(async () => undefined);
    (window as unknown as { atlasDesktop: unknown }).atlasDesktop = { openFileInEditor };
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const container = await render(
      <RemoteConnectionEditorMenu apiBaseUrl="http://atlas" workspace="/repo" path="src/a.ts" />,
    );
    await clickByText(container, '在 VS Code 中打开');
    expect(fetchMock).not.toHaveBeenCalled();
    expect(openFileInEditor).toHaveBeenCalledWith('vscode', '/repo', '/repo/src/a.ts');
  });
});
