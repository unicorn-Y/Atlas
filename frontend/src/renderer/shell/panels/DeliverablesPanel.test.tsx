import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DeliverablesPanel, { deliverableDisplayPath, deliverableInsideWorkspace } from './DeliverablesPanel';
import type { DeliverableRecord } from '../../services/deliverablesApi';

const RECORD: DeliverableRecord = {
  deliverable_id: 'd1', conversation_id: 'c1', run_id: 'r1',
  path: 'C:\\ws\\reports\\check.md', title: '检查报告', summary: '列出检查结果',
  kind: 'document', mime: 'text/markdown', size: 2048, sha256: 'abc',
  source_tool: 'write_file', presented: 1, exists_on_disk: 1,
  created_at: '2026-11-24T10:00:00Z', updated_at: '2026-11-24T10:00:05Z',
};

const MISSING: DeliverableRecord = {
  ...RECORD, deliverable_id: 'd2', title: '已删除文件', path: 'C:\\ws\\reports\\gone.md', exists_on_disk: 0, size: null,
};

type Call = { url: string; init?: RequestInit };

function stubFetch(handler: (url: string, init?: RequestInit) => { ok: boolean; status: number; body: unknown }): Call[] {
  const calls: Call[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    const result = handler(url, init);
    return { ok: result.ok, status: result.status, json: async () => result.body, text: async () => JSON.stringify(result.body) } as Response;
  }));
  return calls;
}

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  return flatten(renderer.toJSON());
}

function buttonByText(renderer: ReactTestRenderer, label: string) {
  return renderer.root.findAllByType('button').find((button) => button.children.includes(label));
}

async function renderPanel(props: Partial<Parameters<typeof DeliverablesPanel>[0]> = {}): Promise<ReactTestRenderer> {
  let renderer!: ReactTestRenderer;
  await act(async () => {
    renderer = create(<DeliverablesPanel conversationId="c1" apiBaseUrl="http://backend" connected workspace="C:/ws" onToast={() => undefined} {...props} />);
  });
  await act(async () => { await Promise.resolve(); });
  return renderer;
}

afterEach(() => { vi.unstubAllGlobals(); });

describe('DeliverablesPanel', () => {
  it('recognizes workspace-contained paths and shows them relative', () => {
    expect(deliverableInsideWorkspace('C:\\ws\\reports\\check.md', 'c:/ws')).toBe(true);
    expect(deliverableInsideWorkspace('C:\\other\\check.md', 'C:\\ws')).toBe(false);
    expect(deliverableDisplayPath('C:\\ws\\reports\\check.md', 'C:\\ws')).toBe('reports/check.md');
    expect(deliverableDisplayPath('D:\\elsewhere\\x.md', 'C:\\ws')).toBe('D:/elsewhere/x.md');
  });

  it('lists persisted deliverables with kind, size and presentation state', async () => {
    const calls = stubFetch(() => ({ ok: true, status: 200, body: { conversation_id: 'c1', count: 2, deliverables: [RECORD, MISSING] } }));
    const renderer = await renderPanel();
    const text = textOf(renderer);
    expect(calls[0].url).toBe('http://backend/api/conversations/c1/deliverables');
    expect(text).toContain('交付物 2');
    expect(text).toContain('检查报告');
    expect(text).toContain('reports/check.md');
    expect(text).toContain('2.0 KB');
    expect(text).toContain('已展示');
    expect(text).toContain('文件已移动或删除');
    expect(text).not.toContain('正在读取交付物');
  });

  it('opens a deliverable through the backend safe-open route', async () => {
    const toast = vi.fn();
    const calls = stubFetch((url) => url.endsWith('/deliverables/open')
      ? { ok: true, status: 200, body: { path: RECORD.path, mode: 'default', requested_mode: 'default', downgraded: false, downgraded_reason: '', opened: true, kind: 'document' } }
      : { ok: true, status: 200, body: { conversation_id: 'c1', count: 1, deliverables: [RECORD] } });
    const renderer = await renderPanel({ onToast: toast });
    await act(async () => { buttonByText(renderer, '打开')!.props.onClick(); });
    const openCall = calls.find((call) => call.url.endsWith('/api/deliverables/open'))!;
    expect(JSON.parse(String(openCall.init?.body))).toMatchObject({ path: RECORD.path, mode: 'default', conversation_id: 'c1', deliverable_id: 'd1' });
    expect(toast).toHaveBeenCalledWith('已用本机程序打开 检查报告。');
    expect(openCall.init?.signal).toBeInstanceOf(AbortSignal);
  });

  it('confirms a successful reveal as a distinct action', async () => {
    const toast = vi.fn();
    stubFetch((url) => url.endsWith('/deliverables/open')
      ? { ok: true, status: 200, body: { path: RECORD.path, mode: 'reveal', requested_mode: 'reveal', downgraded: false, downgraded_reason: '', opened: true, kind: 'document' } }
      : { ok: true, status: 200, body: { conversation_id: 'c1', count: 1, deliverables: [RECORD] } });
    const renderer = await renderPanel({ onToast: toast });
    await act(async () => { buttonByText(renderer, '在文件夹中显示')!.props.onClick(); });
    expect(toast).toHaveBeenCalledWith('已在文件夹中定位 检查报告。');
  });

  it('routes an in-workspace preview to the Inspector and confirms the action', async () => {
    const toast = vi.fn();
    const calls = stubFetch(() => ({ ok: true, status: 200, body: { conversation_id: 'c1', count: 1, deliverables: [RECORD] } }));
    const previewEvent = vi.fn();
    vi.stubGlobal('window', { dispatchEvent: previewEvent });
    const renderer = await renderPanel({ onToast: toast });
    await act(async () => { buttonByText(renderer, '预览')!.props.onClick(); });
    expect(previewEvent).toHaveBeenCalledOnce();
    expect(previewEvent.mock.calls[0][0]).toMatchObject({ type: 'atlas:open-file-preview', detail: { path: RECORD.path } });
    expect(toast).toHaveBeenCalledWith('已在任务面板预览 检查报告。');
    expect(calls).toHaveLength(1);
  });

  it('cancels a pending open wait without claiming the host action was undone', async () => {
    const toast = vi.fn();
    let openSignal: AbortSignal | undefined;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).endsWith('/deliverables/open')) {
        openSignal = init?.signal as AbortSignal | undefined;
        return await new Promise<Response>((_resolve, reject) => {
          openSignal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true });
        });
      }
      return { ok: true, status: 200, json: async () => ({ conversation_id: 'c1', count: 1, deliverables: [RECORD] }) } as Response;
    }));
    const renderer = await renderPanel({ onToast: toast });
    await act(async () => { buttonByText(renderer, '打开')!.props.onClick(); await Promise.resolve(); });
    expect(openSignal?.aborted).toBe(false);
    expect(buttonByText(renderer, '取消等待')).toBeDefined();
    await act(async () => { buttonByText(renderer, '取消等待')!.props.onClick(); await Promise.resolve(); });
    expect(openSignal?.aborted).toBe(true);
    expect(toast).toHaveBeenCalledWith('已停止等待交付物操作；如果系统已开始打开或定位，取消请求无法撤回该动作。');
    expect(textOf(renderer)).not.toContain('读取或操作交付物失败');
    await act(async () => { renderer.unmount(); });
  });

  it('reports a saved launch downgrade and a failed list with retry affordance', async () => {
    const toast = vi.fn();
    let listFails = true;
    const calls = stubFetch((url) => {
      if (url.endsWith('/deliverables/open')) {
        return { ok: true, status: 200, body: { path: RECORD.path, mode: 'reveal', requested_mode: 'default', downgraded: true, downgraded_reason: 'unsafe_extension', opened: true, kind: 'code' } };
      }
      return listFails
        ? { ok: false, status: 500, body: { detail: 'registry unavailable' } }
        : { ok: true, status: 200, body: { conversation_id: 'c1', count: 1, deliverables: [RECORD] } };
    });
    let renderer = await renderPanel({ onToast: toast });
    expect(textOf(renderer)).toContain('读取或操作交付物失败');
    listFails = false;
    await act(async () => { buttonByText(renderer, '重新读取列表')!.props.onClick(); });
    expect(textOf(renderer)).toContain('检查报告');
    expect(calls.some((call) => call.url.endsWith('/deliverables/open'))).toBe(false);
    await act(async () => { buttonByText(renderer, '打开')!.props.onClick(); });
    expect(toast).toHaveBeenCalledWith('出于安全考虑，改为在文件管理器中定位 检查报告。');
  });
});
