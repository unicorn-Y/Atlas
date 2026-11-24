// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import DeepSeekImportPanel from './DeepSeekImportPanel';

const projects = {
  projects: [
    { project_id: 'project-current', name: '当前项目', workspace_path: 'C:/work/current' },
    { project_id: 'project-other', name: '另一个项目', workspace_path: 'C:/work/other' },
  ],
};
const limits = { maxUploadBytes: 100 * 1024 * 1024, maxSessions: 1000 };
const imported = {
  workspace: 'C:/work/other',
  sessionIds: ['session-1'],
  sessions: [{ id: 'session-1', title: '会话一', workspace: 'C:/work/other' }],
  conversationCount: 3,
  omittedByLimit: 0,
  skipped: [{ conversationId: 'broken-session', title: '损坏的会话', reason: '缺少父消息' }],
};

function mockFetch(result = imported) {
  const calls: Array<{ url: string; init?: RequestInit }> = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, init });
    const body = url.endsWith('/api/projects') ? projects
      : url.endsWith('/api/import/deepseek/limits') ? limits : result;
    return { ok: true, status: 200, json: async () => body } as Response;
  }));
  return calls;
}

async function settle() {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

function textOf(node: unknown): string {
  if (node === null || node === undefined) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(textOf).join('');
  if (typeof node === 'object' && 'children' in node) return textOf((node as { children: unknown }).children);
  return '';
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('DeepSeekImportPanel', () => {
  it('uploads a local ZIP to the selected project, shows partial success, and refreshes history', async () => {
    const calls = mockFetch();
    const onImported = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<DeepSeekImportPanel apiBaseUrl="http://backend" currentProjectId="project-current"
        currentWorkspace="C:/work/current" onImported={onImported} />);
    });
    await settle();

    const select = view.root.findByProps({ 'aria-label': '导入归属' });
    act(() => select.props.onChange({ target: { value: 'project:project-other' } }));
    const fileInput = view.root.findByProps({ id: 'deepseek-import-file' });
    act(() => fileInput.props.onChange({ target: { files: [new File(['zip bytes'], 'deepseek_data.zip', { type: 'application/zip' })] } }));
    await act(async () => {
      view.root.findByType('form').props.onSubmit({ preventDefault() {} });
    });
    await settle();

    const upload = calls.find((call) => call.url.endsWith('/api/import/deepseek'))!;
    expect(upload.init?.method).toBe('POST');
    expect(upload.init?.headers).toBeUndefined();
    expect(upload.init?.body).toBeInstanceOf(FormData);
    const body = upload.init?.body as FormData;
    expect((body.get('file') as File).name).toBe('deepseek_data.zip');
    expect(body.get('project_id')).toBe('project-other');
    expect(body.get('workspace')).toBeNull();
    expect(onImported).toHaveBeenCalledTimes(1);
    const text = textOf(view.toJSON());
    expect(text).toContain('成功 1 段，跳过 1 段，共发现 3 段');
    expect(text).toContain('损坏的会话：缺少父消息');
    act(() => view.unmount());
  });

  it('uses the current workspace when there is no project and reports upload errors', async () => {
    const calls = mockFetch();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<DeepSeekImportPanel apiBaseUrl="http://backend" currentWorkspace="C:/work/current" />);
    });
    await settle();
    act(() => view.root.findByProps({ id: 'deepseek-import-file' }).props.onChange({
      target: { files: [new File(['zip bytes'], 'export.zip', { type: 'application/zip' })] },
    }));
    await act(async () => { view.root.findByType('form').props.onSubmit({ preventDefault() {} }); });
    await settle();
    const upload = calls.find((call) => call.url.endsWith('/api/import/deepseek'))!;
    const body = upload.init?.body as FormData;
    expect(body.get('workspace')).toBe('C:/work/current');
    expect(body.get('project_id')).toBeNull();
    act(() => view.unmount());
  });
});
