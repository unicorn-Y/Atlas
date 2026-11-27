import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ArtifactSitesPanel from './ArtifactSitesPanel';

const { apiMock } = vi.hoisted(() => ({ apiMock: vi.fn() }));
vi.mock('../../services/api', () => ({ api: apiMock }));

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node == null) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  return flatten(renderer.toJSON());
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => { resolve = done; });
  return { promise, resolve };
}

describe('ArtifactSitesPanel workspace scope', () => {
  beforeEach(() => apiMock.mockReset());

  it('queries the active workspace and ignores responses from an older navigation generation', async () => {
    const oldRequest = deferred<{ sites: Array<{ id: string; title: string; version: number; source_path: string }>; hosting: Record<string, unknown> }>();
    const newRequest = deferred<{ sites: Array<{ id: string; title: string; version: number; source_path: string }>; hosting: Record<string, unknown> }>();
    apiMock.mockReturnValueOnce(oldRequest.promise).mockReturnValueOnce(newRequest.promise);
    const onToast = vi.fn();
    const onPreview = vi.fn();
    const hosting = { adapter: 'filesystem', target_root: '', public_base_url: '', terms_title: 'Terms', terms_text: '', terms_url: '', terms_version: '' };
    let renderer!: ReactTestRenderer;
    await act(async () => {
      renderer = create(<ArtifactSitesPanel apiBaseUrl="http://atlas" workspace="C:/workspace/one" onPreview={onPreview} onToast={onToast} />);
    });
    expect(apiMock.mock.calls[0][1]).toContain('workspace=C%3A%2Fworkspace%2Fone');

    await act(async () => {
      renderer.update(<ArtifactSitesPanel apiBaseUrl="http://atlas" workspace="C:/workspace/two" onPreview={onPreview} onToast={onToast} />);
    });
    expect(apiMock.mock.calls[1][1]).toContain('workspace=C%3A%2Fworkspace%2Ftwo');

    await act(async () => {
      newRequest.resolve({ sites: [{ id: 'new', title: 'Workspace two', version: 1, source_path: 'index.html' }], hosting });
      await Promise.resolve();
    });
    await act(async () => {
      oldRequest.resolve({ sites: [{ id: 'old', title: 'Workspace one', version: 1, source_path: 'index.html' }], hosting });
      await Promise.resolve();
    });
    expect(textOf(renderer)).toContain('Workspace two');
    expect(textOf(renderer)).not.toContain('Workspace one');
    expect(onToast).not.toHaveBeenCalled();
    renderer.unmount();
  });
});
