// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChangesPanel from './ChangesPanel';

interface StatusRow { path: string; code: string; status: string }

const flush = (ms = 60) => new Promise((resolve) => setTimeout(resolve, ms));

const response = (payload: unknown) => ({
  ok: true, status: 200, json: async () => payload,
}) as Response;

afterEach(() => vi.unstubAllGlobals());

describe('ChangesPanel review composer integration', () => {
  it('renders the queue/publish composer inside the diff panel', () => {
    vi.stubGlobal('window', {});
    const html = renderToStaticMarkup(<ChangesPanel apiBaseUrl="http://127.0.0.1:8765" connected={false}
      onToast={vi.fn()} onAsk={vi.fn()} />);
    expect(html).toContain('data-review-composer');
    expect(html).toContain('代码评审评论');
    expect(html).toContain('排队');
    expect(html).toContain('立即发布');
    expect(html).toContain('后端未连接，评注暂时不能发布。');
  });

  it('explains when the conversation cannot send review comments', () => {
    vi.stubGlobal('window', {});
    const html = renderToStaticMarkup(<ChangesPanel apiBaseUrl="http://127.0.0.1:8765" connected
      onToast={vi.fn()} />);
    expect(html).toContain('当前会话不支持把评注发送给 Atlas。');
  });
});

describe('ChangesPanel git staging view', () => {
  it('partitions staged/unstaged files and posts per-file stage and unstage actions', async () => {
    let staged: StatusRow[] = [];
    let unstaged: StatusRow[] = [{ path: 'a.txt', code: ' M', status: 'modified' }];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/workspace/git-diff')) {
        return response({ tracked_diff: '', untracked: [], tracked_truncated: false });
      }
      if (url.includes('/api/git/status')) {
        return response({
          root: 'C:/repo', current: 'main', staged, unstaged, untracked: [],
          clean: false, counts: { staged: staged.length, unstaged: unstaged.length, untracked: 0 },
        });
      }
      if (url.endsWith('/api/git/stage')) {
        expect(init?.method).toBe('POST');
        const body = JSON.parse(String(init?.body)) as { root: string; paths: string[] };
        expect(body).toEqual({ root: 'C:/repo', paths: ['a.txt'] });
        staged = [{ path: 'a.txt', code: 'M ', status: 'modified' }];
        unstaged = [];
        return response({ root: 'C:/repo', current: 'main', staged, unstaged });
      }
      if (url.endsWith('/api/git/unstage')) {
        expect(init?.method).toBe('POST');
        staged = [];
        unstaged = [{ path: 'a.txt', code: ' M', status: 'modified' }];
        return response({ root: 'C:/repo', current: 'main', staged, unstaged });
      }
      if (url.includes('/api/checkpoints')) return response([]);
      return response({});
    });
    vi.stubGlobal('fetch', fetchMock);

    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(
        <ChangesPanel apiBaseUrl="http://127.0.0.1:8765" connected workspace="C:/repo" onToast={vi.fn()} />,
        { createNodeMock: () => ({ offsetWidth: 320 }) },
      );
    });
    await act(async () => { await flush(); });
    const workspaceTab = view!.root.find((node) => node.type === 'button'
      && node.props.role === 'tab' && node.props.children === '工作区 Git diff（含未跟踪）');
    act(() => workspaceTab.props.onClick());
    await act(async () => { await flush(120); });

    expect(view!.root.findAll((node) => node.props['data-unstaged-file'] === 'a.txt')).toHaveLength(1);
    const stageButton = view!.root.find((node) => node.type === 'button' && node.props['aria-label'] === '暂存 a.txt');
    await act(async () => { stageButton.props.onClick(); await flush(120); });
    expect(view!.root.findAll((node) => node.props['data-staged-file'] === 'a.txt')).toHaveLength(1);
    expect(view!.root.findAll((node) => node.type === 'button' && node.props['aria-label'] === '暂存 a.txt')).toHaveLength(0);

    const unstageButton = view!.root.find((node) => node.type === 'button' && node.props['aria-label'] === '取消暂存 a.txt');
    await act(async () => { unstageButton.props.onClick(); await flush(120); });
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/api/git/unstage'))).toBe(true);
    expect(view!.root.findAll((node) => node.props['data-unstaged-file'] === 'a.txt')).toHaveLength(1);

    act(() => view?.unmount());
  });
});