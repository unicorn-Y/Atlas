// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ResourceManagerPanel, { mergeElectronMetrics, type ResourceSnapshot } from './ResourceManagerPanel';
import type { ElectronAppMetric } from '../../../shared/ipc';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const MIB = 1024 * 1024;
const GIB = 1024 * MIB;

const SNAPSHOT: ResourceSnapshot = {
  schema_version: 1,
  generated_at: '2026-11-27T12:00:00+00:00',
  sample_seconds: 0.1,
  scope: 'local_process_tree',
  remote_sampled: false,
  system: { cpu_percent: 21.5, memory_total: 16 * GIB, memory_used: 8 * GIB, logical_cpus: 8 },
  atlas: { pid: 4321, cpu_percent: 4.2, memory_rss: 256 * MIB },
  processes: [
    { pid: 4321, ppid: 4000, name: 'python.exe', cmdline: 'python -m uvicorn atlas.server:app', cpu_percent: 4.2, memory_rss: 256 * MIB, role: 'host' },
    { pid: 5001, ppid: 4321, name: 'node.exe', cmdline: 'node mcp-server-filesystem/index.js', cpu_percent: 1.5, memory_rss: 64 * MIB, role: 'mcp' },
    { pid: 5002, ppid: 4321, name: 'bash.exe', cmdline: 'bash -lc pytest', cpu_percent: 0.8, memory_rss: 32 * MIB, role: 'task' },
  ],
  groups: [
    { role: 'host', label: '基础服务', count: 1, cpu_percent: 4.2, memory_rss: 256 * MIB },
    { role: 'electron', label: 'Electron 主进程', count: 0, cpu_percent: 0, memory_rss: 0 },
    { role: 'renderer', label: '渲染进程', count: 0, cpu_percent: 0, memory_rss: 0 },
    { role: 'mcp', label: 'MCP 服务', count: 1, cpu_percent: 1.5, memory_rss: 64 * MIB },
    { role: 'agent', label: 'Agent 进程', count: 0, cpu_percent: 0, memory_rss: 0 },
    { role: 'task', label: '任务进程', count: 1, cpu_percent: 0.8, memory_rss: 32 * MIB },
    { role: 'other', label: '其他进程', count: 0, cpu_percent: 0, memory_rss: 0 },
  ],
  totals: { count: 3, cpu_percent: 6.5, memory_rss: 352 * MIB },
};

/** The same tree with plugin ownership on the MCP row plus the backend rollup. */
const PLUGIN_SNAPSHOT: ResourceSnapshot = {
  ...SNAPSHOT,
  processes: [
    SNAPSHOT.processes[0],
    { ...SNAPSHOT.processes[1], plugin: 'acme-tools' },
    { ...SNAPSHOT.processes[2], plugin: null },
  ],
  plugins: [
    { name: 'acme-tools', count: 1, cpu_percent: 1.5, memory_rss: 64 * MIB },
  ],
};

let calls: string[] = [];
let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];

/** Four Chromium processes that the backend psutil tree cannot see. */
const APP_METRICS: ElectronAppMetric[] = [
  { pid: 7001, type: 'Browser', name: '', cpu_percent: 3.1, memory_rss: 200 * MIB, role: 'electron' },
  { pid: 7002, type: 'Tab', name: '', cpu_percent: 1.2, memory_rss: 150 * MIB, role: 'renderer' },
  { pid: 7003, type: 'GPU', name: 'GPU', cpu_percent: 0.5, memory_rss: 90 * MIB, role: 'gpu' },
  { pid: 7004, type: 'Utility', name: 'Network Service', cpu_percent: 0.4, memory_rss: 40 * MIB, role: 'utility' },
];

function stubDesktopMetrics(metrics: ElectronAppMetric[] | (() => Promise<ElectronAppMetric[]>)) {
  const getAppMetrics = typeof metrics === 'function' ? vi.fn(metrics) : vi.fn(async () => metrics);
  Object.defineProperty(window, 'atlasDesktop', { configurable: true, writable: true, value: { getAppMetrics } });
  return getAppMetrics;
}

function clearDesktopMetrics(): void {
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
}

/** Table row whose PID cell matches; group header rows have no `<td>`. */
function dataRow(container: ParentNode, pid: number): HTMLTableRowElement | null {
  const row = Array.from(container.querySelectorAll('tbody tr'))
    .find((candidate) => Array.from(candidate.querySelectorAll('td')).some((cell) => cell.textContent === String(pid)));
  return (row ?? null) as HTMLTableRowElement | null;
}

function stubFetch(body: ResourceSnapshot = SNAPSHOT) {
  calls = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    calls.push(String(input));
    return { ok: true, status: 200, json: async () => body } as Response;
  }));
}

/** Render and let the first fetch settle inside one act scope. */
async function renderPanel(node: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  await act(async () => {
    root.render(node);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return container;
}

async function wait(ms: number): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
}

async function setVisibility(value: 'visible' | 'hidden'): Promise<void> {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => value });
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'));
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
  clearDesktopMetrics();
  delete (document as unknown as { visibilityState?: string }).visibilityState;
  calls = [];
});

describe('ResourceManagerPanel', () => {
  it('renders the machine, Atlas and process-count cards plus a grouped process table', async () => {
    stubFetch();
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    const systemCard = container.querySelector('[aria-label="整机资源"]')!;
    expect(systemCard.textContent).toContain('21.5%');
    expect(systemCard.textContent).toContain('8 个逻辑核心');
    expect(systemCard.textContent).toContain('8.0 GB / 16.0 GB');
    expect(systemCard.textContent).toContain('50%');

    const atlasCard = container.querySelector('[aria-label="Atlas 自身资源"]')!;
    expect(atlasCard.textContent).toContain('4.2%');
    expect(atlasCard.textContent).toContain('256.0 MB');
    expect(atlasCard.textContent).toContain('PID 4321');

    const countCard = container.querySelector('[aria-label="进程总数"]')!;
    expect(countCard.textContent).toContain('3');
    expect(countCard.textContent).toContain('CPU 合计 6.5%');
    expect(countCard.textContent).toContain('内存合计 352.0 MB');

    const table = container.querySelector('table')!;
    expect(table.textContent).toContain('基础服务');
    expect(table.textContent).toContain('python.exe');
    expect(table.textContent).toContain('4321');
    expect(table.textContent).toContain('MCP 服务');
    expect(table.textContent).toContain('node.exe');
    expect(table.textContent).toContain('任务进程');
    expect(table.textContent).toContain('bash.exe');
    expect(table.textContent).toContain('256.0');
    expect(calls).toEqual(['http://backend/api/resources/snapshot']);
  });

  it('refreshes on demand when the refresh button is pressed', async () => {
    stubFetch();
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);
    expect(calls).toHaveLength(1);

    const button = container.querySelector('[aria-label="刷新资源占用"]') as HTMLButtonElement;
    await act(async () => {
      button.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(calls).toHaveLength(2);
    expect(button.disabled).toBe(false);
  });

  it('polls while visible and stops the timer while the page is hidden', async () => {
    stubFetch();
    const getAppMetrics = stubDesktopMetrics([]);
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" pollIntervalMs={300} />);
    expect(calls).toHaveLength(1);
    expect(getAppMetrics).toHaveBeenCalledTimes(1);

    await wait(350);
    expect(calls.length).toBeGreaterThanOrEqual(2);
    // Every poll samples both the backend and the desktop metrics bridge.
    expect(getAppMetrics.mock.calls.length).toBe(calls.length);

    await setVisibility('hidden');
    const whileHidden = calls.length;
    expect(container.textContent).toContain('页面隐藏，自动刷新已暂停');
    await wait(400);
    expect(calls).toHaveLength(whileHidden);
    expect(getAppMetrics.mock.calls.length).toBe(whileHidden);

    await setVisibility('visible');
    expect(calls.length).toBe(whileHidden + 1);
    expect(getAppMetrics.mock.calls.length).toBe(whileHidden + 1);
    await wait(350);
    expect(calls.length).toBeGreaterThan(whileHidden + 1);
    expect(getAppMetrics.mock.calls.length).toBe(calls.length);
  });

  it('shows an error state and recovers after a retry', async () => {
    calls = [];
    let failing = true;
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      calls.push(String(input));
      if (failing) throw new Error('后端不可用');
      return { ok: true, status: 200, json: async () => SNAPSHOT } as Response;
    }));

    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);
    expect(container.querySelector('[role="alert"]')!.textContent).toContain('读取资源占用失败：后端不可用');

    failing = false;
    const retry = Array.from(container.querySelectorAll('button'))
      .find((button) => button.textContent?.includes('重新读取'))!;
    await act(async () => {
      retry.click();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(container.textContent).toContain('python.exe');
    expect(container.querySelector('[role="alert"]')).toBeNull();
  });

  it('renders an empty state when the backend enumerates no processes', async () => {
    stubFetch({
      ...SNAPSHOT,
      processes: [],
      groups: SNAPSHOT.groups.map((group) => ({ ...group, count: 0, cpu_percent: 0, memory_rss: 0 })),
      totals: { count: 0, cpu_percent: 0, memory_rss: 0 },
    });
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);
    expect(container.textContent).toContain('当前没有可枚举的进程。');
    expect(container.querySelector('table')).toBeNull();
    expect(container.querySelector('[aria-label="进程总数"]')!.textContent).toContain('0');
  });

  it('merges Electron metrics into extra rows, role groups and totals', async () => {
    stubFetch();
    const getAppMetrics = stubDesktopMetrics(APP_METRICS);
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);
    expect(getAppMetrics).toHaveBeenCalledTimes(1);

    const atlasCard = container.querySelector('[aria-label="Atlas 自身资源"]')!;
    expect(atlasCard.textContent).toContain('Electron 4 个进程 · CPU 5.2% · 内存 480.0 MB');

    const countCard = container.querySelector('[aria-label="进程总数"]')!;
    expect(countCard.querySelector('p')!.textContent).toBe('7');
    expect(countCard.textContent).toContain('CPU 合计 11.7%');
    expect(countCard.textContent).toContain('内存合计 832.0 MB');

    const table = container.querySelector('table')!;
    expect(table.textContent).toContain('Electron 主进程 · 1 个 · CPU 3.1% · 内存 200.0 MB');
    expect(table.textContent).toContain('渲染进程 · 1 个 · CPU 1.2% · 内存 150.0 MB');
    expect(table.textContent).toContain('GPU 进程');
    expect(table.textContent).toContain('Utility 进程');
    expect(table.textContent).toContain('Network Service');
    expect(dataRow(container, 7001)).not.toBeNull();
    expect(dataRow(container, 7002)).not.toBeNull();
    expect(dataRow(container, 7003)!.children[3].textContent).toBe('0.5%');
    expect(dataRow(container, 7004)!.children[4].textContent).toBe('40.0');
    // Backend rows are untouched.
    expect(dataRow(container, 4321)!.children[4].textContent).toBe('256.0');
  });

  it('dedupes by pid: Electron CPU/memory win but the backend role group is kept', async () => {
    stubFetch();
    stubDesktopMetrics([
      { pid: 5002, type: 'Utility', name: 'Network Service', cpu_percent: 9.9, memory_rss: 128 * MIB, role: 'utility' },
      { pid: 7003, type: 'GPU', name: 'GPU', cpu_percent: 0.5, memory_rss: 90 * MIB, role: 'gpu' },
    ]);
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    const row = dataRow(container, 5002)!;
    expect(row.children[0].textContent).toBe('任务进程');
    expect(row.children[1].textContent).toBe('5002');
    expect(row.children[2].textContent).toContain('bash.exe');
    expect(row.children[3].textContent).toBe('9.9%');
    expect(row.children[4].textContent).toBe('128.0');
    // The Electron name/role of the deduped process must not replace the backend row.
    expect(container.textContent).not.toContain('Network Service');
    expect(container.textContent).not.toContain('Utility 进程');

    const countCard = container.querySelector('[aria-label="进程总数"]')!;
    expect(countCard.querySelector('p')!.textContent).toBe('4');
    expect(countCard.textContent).toContain('CPU 合计 16.1%');
    expect(countCard.textContent).toContain('内存合计 538.0 MB');
    expect(dataRow(container, 7003)).not.toBeNull();
  });

  it('keeps the backend-only view when the desktop bridge is absent', async () => {
    clearDesktopMetrics();
    stubFetch();
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    const table = container.querySelector('table')!;
    expect(table.textContent).toContain('python.exe');
    expect(table.textContent).not.toContain('GPU 进程');
    expect(table.textContent).not.toContain('Utility 进程');
    const countCard = container.querySelector('[aria-label="进程总数"]')!;
    expect(countCard.querySelector('p')!.textContent).toBe('3');
    expect(countCard.textContent).toContain('CPU 合计 6.5%');
    expect(countCard.textContent).toContain('内存合计 352.0 MB');
    expect(container.querySelector('[aria-label="Atlas 自身资源"]')!.textContent).not.toContain('Electron');
  });

  it('ignores a failing metrics bridge and keeps rendering the backend tree', async () => {
    stubFetch();
    stubDesktopMetrics(async () => { throw new Error('metrics unavailable'); });
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    expect(container.querySelector('[role="alert"]')).toBeNull();
    expect(container.querySelector('table')!.textContent).toContain('python.exe');
    expect(container.querySelector('table')!.textContent).not.toContain('GPU 进程');
    expect(container.querySelector('[aria-label="进程总数"]')!.querySelector('p')!.textContent).toBe('3');
  });

  it('renders the plugin column, MCP sub-labels and the plugin summary', async () => {
    stubFetch(PLUGIN_SNAPSHOT);
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    const headers = Array.from(container.querySelectorAll('thead th')).map((cell) => cell.textContent);
    expect(headers).toEqual(['角色', '插件', 'PID', '名称', 'CPU', '内存（MB）']);

    const mcpRow = dataRow(container, 5001)!;
    expect(mcpRow.children[0].textContent).toBe('MCP 服务');
    expect(mcpRow.children[1].textContent).toBe('acme-tools');
    expect(mcpRow.children[2].textContent).toBe('5001');
    expect(mcpRow.children[5].textContent).toBe('64.0');

    // A process no plugin owns keeps an explicit empty marker.
    expect(dataRow(container, 4321)!.children[1].textContent).toBe('—');
    expect(dataRow(container, 5002)!.children[1].textContent).toBe('—');

    const mcpHeader = Array.from(container.querySelectorAll('tbody th'))
      .find((cell) => cell.textContent?.includes('MCP 服务'))!;
    expect(mcpHeader.textContent).toContain('插件 acme-tools ×1');

    const summary = container.querySelector('[aria-label="MCP 插件"]')!;
    expect(summary.textContent).toContain('acme-tools');
    expect(summary.textContent).toContain('1 个进程');
    expect(summary.textContent).toContain('CPU 1.5%');
    expect(summary.textContent).toContain('内存 64.0 MB');
  });

  it('derives the plugin summary from rows when the backend omits the rollup', async () => {
    stubFetch({ ...PLUGIN_SNAPSHOT, plugins: undefined });
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    expect(Array.from(container.querySelectorAll('thead th')).map((cell) => cell.textContent)).toContain('插件');
    expect(dataRow(container, 5001)!.children[1].textContent).toBe('acme-tools');
    expect(container.querySelector('[aria-label="MCP 插件"]')!.textContent).toContain('acme-tools');
  });

  it('keeps the pre-plugin table and hides the summary without plugin data', async () => {
    stubFetch(SNAPSHOT);
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    const headers = Array.from(container.querySelectorAll('thead th')).map((cell) => cell.textContent);
    expect(headers).toEqual(['角色', 'PID', '名称', 'CPU', '内存（MB）']);
    expect(container.querySelector('[aria-label="MCP 插件"]')).toBeNull();
    // Row layout is the original five-cell one.
    expect(dataRow(container, 5001)!.children[3].textContent).toBe('1.5%');
  });

  it('shows the plugin column with empty markers when only the rollup is present', async () => {
    stubFetch({
      ...SNAPSHOT,
      plugins: [{ name: 'beta', count: 1, cpu_percent: 0.5, memory_rss: 32 * MIB }],
    });
    const container = await renderPanel(<ResourceManagerPanel apiBaseUrl="http://backend" />);

    expect(Array.from(container.querySelectorAll('thead th')).map((cell) => cell.textContent)).toContain('插件');
    expect(dataRow(container, 5001)!.children[1].textContent).toBe('—');
    expect(container.querySelector('[aria-label="MCP 插件"]')!.textContent).toContain('beta');
  });
});

describe('mergeElectronMetrics', () => {
  it('returns the same snapshot when no metrics are available', () => {
    expect(mergeElectronMetrics(SNAPSHOT, [])).toBe(SNAPSHOT);
    expect(mergeElectronMetrics(SNAPSHOT, null)).toBe(SNAPSHOT);
    expect(mergeElectronMetrics(SNAPSHOT, undefined)).toBe(SNAPSHOT);
  });

  it('ignores rows with an unusable pid', () => {
    const metrics: ElectronAppMetric[] = [
      { pid: 0, type: 'Browser', name: '', cpu_percent: 1, memory_rss: 1, role: 'electron' },
      { pid: -9, type: 'GPU', name: '', cpu_percent: 1, memory_rss: 1, role: 'gpu' },
    ];
    expect(mergeElectronMetrics(SNAPSHOT, metrics)).toBe(SNAPSHOT);
  });
});