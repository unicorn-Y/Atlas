// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('../../store/useAtlasStore', () => ({
  useAtlasStore: (selector: (state: { apiBaseUrl: string }) => unknown) => selector({ apiBaseUrl: 'http://127.0.0.1:8765' }),
}));

import GitWorkspacePanel from './GitWorkspacePanel';

interface StatusRow { path: string; code: string; status: string }
interface StatusSnapshot { staged: StatusRow[]; unstaged: StatusRow[] }

const flush = (ms = 60) => new Promise((resolve) => setTimeout(resolve, ms));
const response = (payload: unknown) => ({
  ok: true, status: 200, json: async () => payload,
}) as Response;

afterEach(() => vi.unstubAllGlobals());

describe('GitWorkspacePanel staging view', () => {
  it('shows staged and unstaged partitions and stages/unstages individual or all files', async () => {
    let snapshot: StatusSnapshot = {
      staged: [{ path: 'b.txt', code: 'M ', status: 'modified' }],
      unstaged: [{ path: 'a.txt', code: ' M', status: 'modified' }],
    };
    const posts: Array<{ url: string; body: { root: string; paths: string[] } }> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/git/workspace')) {
        return response({
          current: 'main', branches: ['main'],
          status: [{ path: 'a.txt', code: ' M' }, { path: 'b.txt', code: 'M ' }],
        });
      }
      if (url.includes('/api/git/history')) {
        return response({ graph: [], commits: [], nodes: [] });
      }
      if (url.includes('/api/git/status')) {
        return response({ root: 'C:/repo', current: 'main', ...snapshot, untracked: [], clean: false });
      }
      if (url.endsWith('/api/git/stage') || url.endsWith('/api/git/unstage')) {
        const body = JSON.parse(String(init?.body)) as { root: string; paths: string[] };
        posts.push({ url, body });
        const moving = new Set(body.paths);
        if (url.endsWith('/api/git/stage')) {
          snapshot = {
            staged: [...snapshot.staged, ...snapshot.unstaged.filter((row) => moving.has(row.path))],
            unstaged: snapshot.unstaged.filter((row) => !moving.has(row.path)),
          };
        } else {
          snapshot = {
            staged: snapshot.staged.filter((row) => !moving.has(row.path)),
            unstaged: [...snapshot.unstaged, ...snapshot.staged.filter((row) => moving.has(row.path))],
          };
        }
        return response({ root: 'C:/repo', current: 'main', ...snapshot, clean: false });
      }
      return response({});
    });
    vi.stubGlobal('fetch', fetchMock);

    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<GitWorkspacePanel root="C:/repo" conversationId={undefined} refreshKey="r" />);
    });
    await act(async () => { await flush(120); });

    expect(view!.root.findAll((node) => node.props['data-staged-file'] === 'b.txt')).toHaveLength(1);
    expect(view!.root.findAll((node) => node.props['data-unstaged-file'] === 'a.txt')).toHaveLength(1);
    expect(view!.root.findAll((node) => node.type === 'button' && node.props['aria-label'] === '暂存全部改动')).toHaveLength(1);
    expect(view!.root.findAll((node) => node.type === 'button' && node.props['aria-label'] === '取消暂存全部改动')).toHaveLength(1);

    const stageOne = view!.root.find((node) => node.type === 'button' && node.props['aria-label'] === '暂存 a.txt');
    await act(async () => { stageOne.props.onClick(); await flush(140); });
    expect(posts.at(-1)).toEqual({
      url: 'http://127.0.0.1:8765/api/git/stage', body: { root: 'C:/repo', paths: ['a.txt'] },
    });
    expect(view!.root.findAll((node) => node.props['data-staged-file'] === 'a.txt')).toHaveLength(1);
    expect(view!.root.findAll((node) => node.props['data-unstaged-file'] === 'a.txt')).toHaveLength(0);

    const unstageAll = view!.root.find((node) => node.type === 'button' && node.props['aria-label'] === '取消暂存全部改动');
    await act(async () => { unstageAll.props.onClick(); await flush(140); });
    expect(posts.at(-1)).toEqual({
      url: 'http://127.0.0.1:8765/api/git/unstage', body: { root: 'C:/repo', paths: ['b.txt', 'a.txt'] },
    });
    expect(view!.root.findAll((node) => node.props['data-staged-file'])).toHaveLength(0);
    expect(view!.root.findAll((node) => node.props['data-unstaged-file'])).toHaveLength(2);

    act(() => view?.unmount());
  });
});