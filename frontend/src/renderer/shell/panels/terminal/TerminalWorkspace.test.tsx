// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mockClient = vi.hoisted(() => ({
  createSession: vi.fn(),
  output: vi.fn(),
  input: vi.fn(),
  resize: vi.fn(),
  terminate: vi.fn(),
  jobs: vi.fn(),
  jobOutput: vi.fn(),
  cancelJob: vi.fn(),
}));

const xterm = vi.hoisted(() => ({
  writes: [] as string[],
  terminals: [] as Array<Record<string, unknown>>,
}));

vi.mock('@xterm/xterm', () => ({
  Terminal: class {
    cols = 80;
    rows = 24;
    write = vi.fn();
    clear = vi.fn();
    dispose = vi.fn();
    focus = vi.fn();
    scrollToLine = vi.fn();
    loadAddon = vi.fn();
    open = vi.fn();
    getSelection = vi.fn(() => '');
    clearSelection = vi.fn();
    onData = vi.fn(() => ({ dispose: vi.fn() }));
    onResize = vi.fn(() => ({ dispose: vi.fn() }));
    onSelectionChange = vi.fn(() => ({ dispose: vi.fn() }));
    constructor() { xterm.terminals.push(this as unknown as Record<string, unknown>); }
  },
}));

vi.mock('@xterm/addon-fit', () => ({
  FitAddon: class { fit = vi.fn(); },
}));

vi.mock('../../../store/useAtlasStore', () => ({
  backend: {
    apiBaseUrl: 'http://127.0.0.1:8765',
    terminalUrl: (cwd: string) => `ws://127.0.0.1:8765/ws/terminal?cwd=${encodeURIComponent(cwd)}`,
  },
}));

vi.mock('./terminalClient', () => ({
  TerminalPtyUnavailable: class TerminalPtyUnavailable extends Error {},
  TerminalHttpError: class TerminalHttpError extends Error {},
  TerminalPtyClient: class {
    constructor() { Object.assign(this, mockClient); }
  },
}));

import TerminalWorkspace, { sshWorkspaceTarget } from './TerminalWorkspace';

class FakeResizeObserver {
  static instances: FakeResizeObserver[] = [];
  observe = vi.fn();
  disconnect = vi.fn();
  unobserve = vi.fn();
  constructor(public callback: () => void) { FakeResizeObserver.instances.push(this); }
}

const flush = (ms = 40) => new Promise((resolve) => setTimeout(resolve, ms));

/** react-test-renderer leaves host refs null unless we provide a node mock. */
const nodeMock = () => ({
  offsetWidth: 320, offsetHeight: 200, scrollTop: 0, scrollHeight: 100, clientHeight: 100,
  addEventListener: () => undefined, removeEventListener: () => undefined,
});

const JOB = {
  id: 'job-42', kind: 'shell', label: '构建固件', title: '构建固件', state: 'running',
  submitted_at: 1, started_at: 1, finished_at: null, exit_code: null, pid: 99,
  error: null, cancel_requested: false, attachable: true,
};

function button(view: ReactTestRenderer, label: string) {
  return view.root.find((node) => node.type === 'button' && node.props['aria-label'] === label);
}

function tabs(view: ReactTestRenderer) {
  return view.root.findAll((node) => node.type === 'button' && node.props['data-terminal-tab'] !== undefined);
}

function textOf(node: { children: Array<unknown> }): string {
  return node.children.map((child) => typeof child === 'string' ? child : (child && typeof child === 'object' && 'children' in child ? textOf(child as { children: Array<unknown> }) : '')).join('');
}

beforeEach(() => {
  FakeResizeObserver.instances = [];
  xterm.writes = [];
  xterm.terminals = [];
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  let session = 0;
  mockClient.createSession.mockImplementation(async () => ({
    id: `term-${++session}`, cwd: 'C:/ws', shell: 'powershell', argv: [], pid: 1000 + session,
    state: 'running', exit_code: null, mode: 'pty', pty_backend: 'winpty', is_pty: true,
    limitation: null, cols: 80, rows: 24, started_at: 0, uptime_seconds: 0,
    output_offset: 0, earliest_offset: 0, dropped_chars: 0, job_attached: false,
  }));
  mockClient.output.mockImplementation(async () => {
    await new Promise((resolve) => setTimeout(resolve, 10));
    return { id: 'term-1', data: '', after: 0, next: 0, total: 0, earliest: 0, reset: false, state: 'running', exit_code: null, is_pty: true };
  });
  mockClient.input.mockResolvedValue({ written: 1 });
  mockClient.resize.mockResolvedValue({});
  mockClient.terminate.mockResolvedValue({ closed: true, orphaned: [], killed: true });
  mockClient.jobs.mockResolvedValue({ available: true, jobs: [JOB] });
  mockClient.jobOutput.mockResolvedValue({
    id: 'job-42', state: 'running', stdout: '\x1b[32mhello job\x1b[0m\n', stderr: '',
    stdout_bytes: 14, stderr_bytes: 0, stdout_dropped_bytes: 0, stderr_dropped_bytes: 0,
    exit_code: null, error: null,
  });
  mockClient.cancelJob.mockResolvedValue({ cancelled: true, job: { ...JOB, state: 'cancelled' } });
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('TerminalWorkspace multi-tab behaviour', () => {
  it('creates, switches, renames and closes tabs, and observes container resizes', async () => {
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<TerminalWorkspace cwd="C:/ws" active bufferScope="draft" onSendToAtlas={() => undefined} />, { createNodeMock: nodeMock });
    });
    await act(async () => { await flush(); });
    expect(tabs(view!)).toHaveLength(1);
    expect(tabs(view!)[0].props['aria-selected']).toBe(true);
    expect(mockClient.createSession).toHaveBeenCalledTimes(1);

    act(() => button(view!, '新建终端').props.onClick());
    await act(async () => { await flush(); });
    expect(tabs(view!)).toHaveLength(2);
    expect(tabs(view!)[1].props['aria-selected']).toBe(true);
    expect(mockClient.createSession).toHaveBeenCalledTimes(2);

    act(() => tabs(view!)[0].props.onClick());
    expect(tabs(view!)[0].props['aria-selected']).toBe(true);

    act(() => tabs(view!)[0].props.onDoubleClick());
    const rename = view!.root.find((node) => node.type === 'input' && String(node.props['aria-label']).startsWith('重命名'));
    act(() => rename.props.onChange({ target: { value: '  部署   前端  ' } }));
    act(() => rename.props.onKeyDown({ key: 'Enter', keyCode: 229, preventDefault: vi.fn() }));
    expect(tabs(view!)[0].props.title).toBe('PowerShell 2（双击重命名）');
    act(() => rename.props.onKeyDown({ key: 'Enter', preventDefault: vi.fn() }));
    expect(tabs(view!)[0].props.title).toBe('部署 前端（双击重命名）');

    act(() => button(view!, '关闭 部署 前端').props.onClick());
    expect(tabs(view!)).toHaveLength(1);
    // Closing the shell unmounted its view, whose cleanup terminates the session.
    expect(mockClient.terminate).toHaveBeenCalled();

    expect(FakeResizeObserver.instances.length).toBeGreaterThan(0);
    expect(FakeResizeObserver.instances.some((observer) => observer.observe.mock.calls.length > 0)).toBe(true);
    act(() => view?.unmount());
    expect(FakeResizeObserver.instances.every((observer) => observer.disconnect.mock.calls.length === 1)).toBe(true);
  });

  it('attaches a JobEngine job, shows the attached state, and cancels its tree', async () => {
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<TerminalWorkspace cwd="C:/ws" active bufferScope="draft" onSendToAtlas={() => undefined} />, { createNodeMock: nodeMock });
    });
    await act(async () => { await flush(); });

    act(() => button(view!, '附着后台作业').props.onClick());
    await act(async () => { await flush(); });
    expect(mockClient.jobs).toHaveBeenCalled();
    const row = view!.root.find((node) => node.props['data-job-row'] === 'job-42');
    const attach = row.find((node) => node.type === 'button' && node.props['aria-label'] === '附着作业 构建固件');
    act(() => attach.props.onClick());
    await act(async () => { await flush(); });

    const jobTab = tabs(view!).find((node) => node.props['data-terminal-tab-kind'] === 'job');
    expect(jobTab).toBeTruthy();
    expect(jobTab!.props['aria-selected']).toBe(true);

    const panel = view!.root.find((node) => node.props['data-job-attached'] === 'job-42');
    expect(textOf(panel)).toContain('已附着');
    expect(mockClient.jobOutput).toHaveBeenCalledWith('job-42');
    const colored = panel.findAll((node) => node.type === 'span' && Boolean((node.props.style ?? {}).color));
    expect(colored.some((node) => node.props.style.color === '#5fd35f')).toBe(true);

    const cancel = panel.find((node) => node.type === 'button' && node.props['aria-label'] === '终止作业并回收进程树');
    expect(cancel.props.disabled).toBe(false);
    await act(async () => { cancel.props.onClick(); await flush(); });
    expect(mockClient.cancelJob).toHaveBeenCalledWith('job-42');
    expect(textOf(panel)).toContain('回收整棵进程树');

    // Detach only removes the view; the job record is not touched again.
    act(() => view!.root.findAll((node) => node.type === 'button' && node.props['aria-label']?.startsWith('关闭 构建固件'))[0].props.onClick());
    await act(async () => { await flush(); });
    expect(view!.root.findAll((node) => node.props['data-job-attached'] === 'job-42')).toHaveLength(0);
    act(() => view?.unmount());
  });

  it('shows an unavailable note when the jobs surface is not mounted', async () => {
    mockClient.jobs.mockResolvedValue({ available: false, jobs: [], reason: 'JobEngine is not wired' });
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<TerminalWorkspace cwd="C:/ws" active bufferScope="draft" onSendToAtlas={() => undefined} />, { createNodeMock: nodeMock });
    });
    act(() => button(view!, '附着后台作业').props.onClick());
    await act(async () => { await flush(); });
    const note = view!.root.find((node) => node.props['aria-label'] === '后台作业列表');
    expect(textOf(note)).toContain('JobEngine is not wired');
    act(() => view?.unmount());
  });
});

describe('TerminalWorkspace remote SSH cwd', () => {
  it('parses only ssh:// workspaces', () => {
    expect(sshWorkspaceTarget('C:/ws')).toBeNull();
    expect(sshWorkspaceTarget('/srv/app')).toBeNull();
    expect(sshWorkspaceTarget('ssh://build-host/srv/app')).toEqual({ host: 'build-host', path: '/srv/app' });
    expect(sshWorkspaceTarget('ssh://build-host/srv/my%20app')).toEqual({ host: 'build-host', path: '/srv/my app' });
    expect(sshWorkspaceTarget('ssh:///srv/app')?.host).toBe('');
  });

  it('requests a PTY with the remote cwd and labels the tab and banner', async () => {
    mockClient.createSession.mockImplementation(async (input: { cwd: string }) => ({
      id: 'term-remote', cwd: input.cwd, shell: 'ssh', argv: ['ssh', '-tt', 'build-host'], pid: 2000,
      state: 'running', exit_code: null, mode: 'pty', pty_backend: 'winpty', is_pty: true,
      limitation: 'SSH terminal limitation', cols: 80, rows: 24, started_at: 0, uptime_seconds: 0,
      output_offset: 0, earliest_offset: 0, dropped_chars: 0, job_attached: false,
      remote: true, host: 'build-host', remote_cwd: '/srv/app', local_cwd: 'C:/Users/me',
    }));
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<TerminalWorkspace cwd="ssh://build-host/srv/app" active bufferScope="draft" onSendToAtlas={() => undefined} />, { createNodeMock: nodeMock });
    });
    await act(async () => { await flush(); });

    expect(mockClient.createSession).toHaveBeenCalledWith(expect.objectContaining({ cwd: 'ssh://build-host/srv/app' }));
    const banner = view!.root.find((node) => node.props['data-terminal-remote'] !== undefined);
    expect(textOf(banner)).toContain('build-host');
    expect(textOf(banner)).toContain('/srv/app');
    const tab = tabs(view!)[0];
    expect(tab.props.title).toContain('build-host');
    expect(textOf(tab)).toContain('build-host');
    act(() => view?.unmount());
  });

  it('shows a clear error for an invalid SSH workspace instead of silently using a local cwd', async () => {
    let view: ReactTestRenderer | null = null;
    await act(async () => {
      view = create(<TerminalWorkspace cwd="ssh:///srv/app" active bufferScope="draft" onSendToAtlas={() => undefined} />, { createNodeMock: nodeMock });
    });
    await act(async () => { await flush(); });
    const alert = view!.root.find((node) => node.props['data-terminal-remote-error'] !== undefined);
    expect(textOf(alert)).toContain('SSH 工作区地址无效');
    expect(mockClient.createSession).toHaveBeenCalledWith(expect.objectContaining({ cwd: 'ssh:///srv/app' }));
    act(() => view?.unmount());
  });
});
