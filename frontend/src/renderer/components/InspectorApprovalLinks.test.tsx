import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import InspectorApprovalLinks, { approvalNavigationTargets } from './InspectorApprovalLinks';

const HISTORY = {
  items: [
    {
      event: 'decided', request_id: 'r1', session_id: 'conversation-1', tool: 'write_file',
      outcome: 'allowed-once', arguments: { path: 'src/auth.ts', line: 9 },
    },
    {
      event: 'decided', request_id: 'r2', session_id: 'conversation-1', tool: 'local_shell',
      outcome: 'rejected', arguments: { command: 'npm test' },
    },
    {
      event: 'requested', request_id: 'r1', session_id: 'conversation-1', tool: 'write_file',
      arguments: { path: 'src/auth.ts', line: 9 },
    },
    { event: 'grant_created', request_id: 'r3', session_id: 'conversation-1', tool: 'local_shell' },
  ],
};

const jsonResponse = (payload: unknown) => ({ ok: true, status: 200, json: async () => payload });

async function flush(): Promise<void> {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('InspectorApprovalLinks', () => {
  it('projects only navigable audit rows, de-duplicated by request id', () => {
    const targets = approvalNavigationTargets(HISTORY.items);
    expect(targets).toHaveLength(2);
    expect(targets[0]).toMatchObject({
      id: 'r1', tool: 'write_file', path: 'src/auth.ts', line: 9, conversationId: 'conversation-1', outcome: 'allowed-once',
    });
    expect(targets[1]).toMatchObject({ id: 'r2', path: undefined, conversationId: 'conversation-1' });
    expect(approvalNavigationTargets([{ event: 'grant_created', request_id: 'x', tool: 't' }])).toEqual([]);
  });

  it('dispatches atlas:navigate for the file and the originating conversation', async () => {
    const dispatchEvent = vi.fn();
    vi.stubGlobal('window', { dispatchEvent });
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(HISTORY)));
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<InspectorApprovalLinks apiBaseUrl="http://127.0.0.1:8765" connected />); });
    await flush();
    const links = renderer.root.findByProps({ 'aria-label': '审批记录定位' });
    const openFile = links.findAllByType('button').find((button) => button.children.includes('打开文件'))!;
    await act(async () => { openFile.props.onClick(); });
    expect((dispatchEvent.mock.calls.at(-1)![0] as CustomEvent).detail).toEqual({ target: 'file', path: 'src/auth.ts', line: 9 });

    const backToChat = links.findAllByType('button').find((button) => button.children.includes('回到会话'))!;
    await act(async () => { backToChat.props.onClick(); });
    expect((dispatchEvent.mock.calls.at(-1)![0] as CustomEvent).detail).toEqual({ target: 'chat-turn', conversationId: 'conversation-1' });
  });

  it('renders nothing without navigable rows or a connection', async () => {
    const fetchMock = vi.fn(async () => jsonResponse({ items: [] }));
    vi.stubGlobal('fetch', fetchMock);
    let renderer!: ReactTestRenderer;
    await act(async () => { renderer = create(<InspectorApprovalLinks apiBaseUrl="http://127.0.0.1:8765" connected />); });
    await flush();
    expect(renderer.toJSON()).toBeNull();

    fetchMock.mockClear();
    await act(async () => { renderer = create(<InspectorApprovalLinks apiBaseUrl="http://127.0.0.1:8765" connected={false} />); });
    expect(fetchMock).not.toHaveBeenCalled();
  });
});