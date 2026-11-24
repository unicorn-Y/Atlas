// @vitest-environment happy-dom
import type { ComponentProps } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApprovalInspectorPanel } from './ApprovalInspectorPanel';
import Inspector from '../../shell/Inspector';

const HISTORY = {
  path: 'C:/Atlas/data/approval-audit.jsonl',
  items: [
    {
      event: 'decided', request_id: 'r1', session_id: 'session-1', tool: 'local_shell',
      risk: 'high', operation: 'workspace_write', outcome: 'allowed-once', decision: 'allow',
      actor: 'user', source: 'http', age_ms: 1500, ts: 1_700_000_000,
      arguments: { path: 'C:/outside/report.txt', token: '***' },
    },
    {
      event: 'grant_created', request_id: 'r2', session_id: 'session-1', tool: 'files_write',
      risk: 'medium', outcome: 'allowed-once', actor: 'user', ts: 1_700_000_100,
      arguments: { path: 'C:/ws/a.txt' },
    },
  ],
};

const GRANTS = {
  grants: [
    {
      session_id: 'session-1', tool: 'local_shell', path_prefix: 'C:/ws',
      risk: 'medium', created_at: 1_700_000_000, request_id: 'r1',
    },
  ],
};

const jsonResponse = (payload: unknown) => ({ ok: true, status: 200, json: async () => payload });

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  const tree = renderer.toJSON();
  // Visible text plus serialized props: assertions can target either the
  // concatenated Chinese copy or a data-* contract attribute.
  return `${JSON.stringify(tree)}\n${flatten(tree)}`;
}

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('ApprovalInspectorPanel', () => {
  it('shows the audit trail, risk badges, scrubbed arguments and standing grants', async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url.includes('/history')) return jsonResponse(HISTORY);
      if (url.includes('/grants')) return jsonResponse(GRANTS);
      throw new Error(`unexpected ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:8765" />); });
    await flush();
    const text = textOf(renderer);
    expect(text).toContain('data-approval-inspector');
    expect(text).toContain('已决策');
    expect(text).toContain('高风险');
    expect(text).toContain('允许一次');
    expect(text).toContain('决策人 user');
    expect(text).toContain('耗时 1.5 s');
    expect(text).toContain('C:/outside/report.txt');
    expect(text).toContain('token');
    expect(text).toContain('记录会话授权');
    expect(text).toContain('local_shell');
    expect(text).toContain('范围 C:/ws');
    expect(text).toContain('C:/Atlas/data/approval-audit.jsonl');
  });

  it('revokes a grant with the literal contract, then refreshes both tables', async () => {
    const calls: string[] = [];
    let revoked = false;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? 'GET'} ${url}`);
      if (url.includes('/history')) return jsonResponse(HISTORY);
      if (url.includes('/grants') && init?.method === 'DELETE') {
        expect(url).toBe('http://127.0.0.1:8765/api/approvals/grants?session_id=session-1&tool=local_shell&path_prefix=C%3A%2Fws');
        revoked = true;
        return jsonResponse({ revoked: true, session_id: 'session-1', tool: 'local_shell', path_prefix: 'C:/ws' });
      }
      if (url.includes('/grants')) return jsonResponse(revoked ? { grants: [] } : GRANTS);
      throw new Error(`unexpected ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:8765" />); });
    await flush();
    expect(calls.some((call) => call.startsWith('DELETE'))).toBe(false);
    const revoke = renderer.root.findAll((node) => node.type === 'button'
      && String(node.props['aria-label'] ?? '').startsWith('撤销'));
    expect(revoke).toHaveLength(1);
    await act(async () => { revoke[0]!.props.onClick(); });
    await flush();
    expect(revoked).toBe(true);
    expect(calls).toContain(
      'DELETE http://127.0.0.1:8765/api/approvals/grants?session_id=session-1&tool=local_shell&path_prefix=C%3A%2Fws',
    );
    // Both datasets are re-read after a successful revoke.
    expect(calls.filter((call) => call.includes('/grants')).length).toBeGreaterThanOrEqual(3);
    expect(calls.filter((call) => call.includes('/history')).length).toBeGreaterThanOrEqual(2);
    const text = textOf(renderer);
    expect(text).toContain('已撤销 local_shell 的会话授权');
    expect(text).toContain('data-approval-grants-empty');
  });

  it('shows a readable message when the grant is already gone', async () => {
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.includes('/history')) return jsonResponse(HISTORY);
      if (url.includes('/grants') && init?.method === 'DELETE') {
        return { ok: false, status: 404, json: async () => ({ detail: 'grant not found' }) };
      }
      if (url.includes('/grants')) return jsonResponse(GRANTS);
      throw new Error(`unexpected ${url}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:8765" />); });
    await flush();
    const revoke = renderer.root.findAll((node) => node.type === 'button'
      && String(node.props['aria-label'] ?? '').startsWith('撤销'));
    await act(async () => { revoke[0]!.props.onClick(); });
    await flush();
    const text = textOf(renderer);
    expect(text).toContain('这条授权已不存在');
    expect(text).toContain('grant not found');
    expect(text).toContain('data-approval-grant');
  });

  it('renders empty and error states instead of a blank panel', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('/history')) return jsonResponse({ path: '', items: [] });
      return jsonResponse({ grants: [] });
    }));
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:1" />); });
    await flush();
    const emptyText = textOf(renderer);
    expect(emptyText).toContain('data-approval-history-empty');
    expect(emptyText).toContain('data-approval-grants-empty');

    vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('connection refused'); }));
    let failing!: ReactTestRenderer;
    await act(async () => { failing = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:1" />); });
    await flush();
    const failingText = textOf(failing);
    expect(failingText).toContain('role');
    expect(failingText).toContain('connection refused');
    expect(failingText).toContain('刷新');
  });

  it('does not fetch while the backend is disconnected', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<ApprovalInspectorPanel apiBaseUrl="http://127.0.0.1:1" connected={false} />); });
    await flush();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(textOf(renderer)).toContain('后端没有连接');
  });
});

describe('Inspector approval tab', () => {
  it('mounts the approval audit panel for the approvals tab', () => {
    vi.stubGlobal('window', { innerWidth: 1200 });
    vi.stubGlobal('localStorage', { getItem: () => null });
    const noop = vi.fn();
    const props: ComponentProps<typeof Inspector> = {
      tab: 'approvals', onTab: noop, onClose: noop, canvasEvents: [], artifacts: [], modelName: 'test',
      tools: [], skills: [], activeSkills: [], capabilities: [], apiBaseUrl: 'http://127.0.0.1:8876', connected: false,
      onToast: noop, workspace: null, onChooseWorkspace: noop, browserUrl: '', onBrowserUrl: noop,
      browserSuggestions: [], onPick: noop, terminalCommand: null, onSendToAtlas: noop, onPreview: noop,
      conversationId: 'session-a', worktree: null, onWorktreeChanged: noop, onAsk: noop,
    };
    const html = renderToStaticMarkup(<Inspector {...props} />);
    expect(html).toContain('审批审计');
    expect(html).toContain('data-approval-inspector');
    expect(html).toContain('后端没有连接');
  });
});