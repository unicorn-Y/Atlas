import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { PluginInstallSnapshot, PluginRegistryVersions } from '@atlas/backend-adapter';
import PluginVersionPanel from './PluginVersionPanel';

const mocks = vi.hoisted(() => ({
  check: vi.fn(),
  install: vi.fn(),
  wait: vi.fn(),
  cancel: vi.fn(),
  grant: vi.fn(),
  query: vi.fn(),
}));

vi.mock('../../services/pluginVersions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../services/pluginVersions')>();
  return {
    ...actual,
    checkPluginVersions: mocks.check,
    installPluginVersion: mocks.install,
    waitPluginInstall: mocks.wait,
    cancelPluginInstall: mocks.cancel,
    grantPluginBuildApproval: mocks.grant,
    queryPluginInstall: mocks.query,
  };
});

const registry = 'http://127.0.0.1:18765/';
const mirror = 'http://127.0.0.1:18766/';
const versions: PluginRegistryVersions = {
  name: 'demo-plugin',
  registry,
  registryPlan: {
    registries: [registry, mirror], requested: registry, decision: 'configured',
    registryRefusal: null, specKind: 'registry', specHost: null, directSource: '', fallbackAllowed: true,
  },
  registryAttempts: [{ registry, ok: true, failureKind: null, attribution: null }],
  installed: '1.0.0',
  target_version: '2.0.0',
  newer_versions: ['1.1.0-beta.1', '1.1.0', '2.0.0'],
  facts: {
    peerDependencies: { atlas: '>=2 <3' },
    deprecated: 'use 2.1',
    dsh: { bundle: { entry: 'index.js' } },
  },
};

const button = (view: ReactTestRenderer, label: string) => {
  const found = view.root.findAllByType('button').find((item) => item.children.filter((child) => typeof child === 'string').join('') === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found;
};

const textOf = (view: ReactTestRenderer) => JSON.stringify(view.toJSON());

afterEach(() => { vi.clearAllMocks(); });


async function panelWithResult(onInstalled?: () => void | Promise<void>) {
  mocks.check.mockResolvedValue(versions);
  let view!: ReactTestRenderer;
  await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" onInstalled={onInstalled} />); });
  act(() => button(view, '检查升级').props.onClick());
  act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
  await act(async () => { button(view, '读取版本').props.onClick(); });
  return view;
}

describe('plugin version panel', () => {
  it('shows the installed version before any registry read and marks prereleases', async () => {
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0-beta.2" />); });
    const text = textOf(view);
    expect(text).toContain('当前版本');
    expect(text).toContain('1.0.0-beta.2');
    expect(text).toContain('预发布');
    expect(button(view, '检查升级')).toBeDefined();
    act(() => view.unmount());
  });

  it('reads versions through the backend, showing upgrades, facts and the selected prerelease', async () => {
    mocks.check.mockResolvedValue(versions);
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    act(() => view.root.findByProps({ 'aria-label': '回退注册表' }).props.onChange({ target: { value: `${mirror}\n${registry}` } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });

    expect(mocks.check).toHaveBeenCalledWith('http://backend', {
      name: 'demo-plugin', registry, installed: '1.0.0', fallbackRegistries: [mirror, registry],
    });
    const text = textOf(view);
    expect(text).toContain('当前安装');
    expect(text).toContain('2.0.0');
    expect(text).toContain('1.1.0-beta.1');
    expect(text).toContain('可用升级');
    expect(text).toContain('peerDependencies');
    expect(text).toContain('atlas@>=2 <3');
    expect(text).toContain('use 2.1');
    expect(text).toContain('dsh：');
    expect(text).toContain('entry: index.js');

    const prerelease = button(view, '1.1.0-beta.1');
    await act(async () => { prerelease.props.onClick(); });
    expect(mocks.check).toHaveBeenLastCalledWith('http://backend', {
      name: 'demo-plugin', registry, installed: '1.0.0', version: '1.1.0-beta.1', fallbackRegistries: [mirror, registry],
    });
    act(() => view.unmount());
  });

  it('keeps the registry inputs and the last answer when a later read fails', async () => {
    mocks.check.mockResolvedValueOnce(versions).mockRejectedValueOnce(new Error('注册表读取失败'));
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });
    expect(textOf(view)).toContain('2.0.0');

    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: 'http://127.0.0.1:19999/' } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });

    const text = textOf(view);
    expect(text).toContain('注册表读取失败');
    expect(text).toContain('上一次成功读取的结果');
    expect(text).toContain('2.0.0');
    expect(view.root.findByProps({ 'aria-label': '注册表 URL' }).props.value).toBe('http://127.0.0.1:19999/');
    act(() => view.unmount());
  });

  it('installs the selected version through the backend and reloads the catalog on completion', async () => {
    mocks.check.mockResolvedValue(versions);
    mocks.install.mockResolvedValue({ requestId: 'req-1', status: 'queued' });
    mocks.wait.mockResolvedValue({ requestId: 'req-1', status: 'completed' });
    const onInstalled = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" onInstalled={onInstalled} />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    act(() => view.root.findByProps({ 'aria-label': '回退注册表' }).props.onChange({ target: { value: mirror } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });
    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });

    expect(mocks.install).toHaveBeenCalledWith('http://backend', {
      name: 'demo-plugin', version: '2.0.0', registry, fallbackRegistries: [mirror],
    });
    expect(mocks.wait).toHaveBeenCalledWith('http://backend', 'req-1', 1000, expect.any(AbortSignal));
    expect(onInstalled).toHaveBeenCalled();
    expect(textOf(view)).toContain('安装完成');
    act(() => view.unmount());
  });

  it('shows an approval prompt for blocked builds and resumes after approval', async () => {
    mocks.check.mockResolvedValue(versions);
    mocks.install.mockResolvedValue({ requestId: 'req-2', status: 'queued' });
    mocks.wait.mockResolvedValueOnce({ requestId: 'req-2', status: 'awaiting_approval', approvalRequired: ['esbuild'] })
      .mockResolvedValueOnce({ requestId: 'req-2', status: 'running' })
      .mockResolvedValueOnce({ requestId: 'req-2', status: 'completed' });
    mocks.grant.mockResolvedValue({ status: 'approved' });
    const onInstalled = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" onInstalled={onInstalled} />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });
    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });
    expect(textOf(view)).toContain('等待构建批准');

    await act(async () => { button(view, '允许构建 esbuild').props.onClick(); });
    expect(mocks.grant).toHaveBeenCalledWith('http://backend', 'req-2', 'esbuild');
    expect(onInstalled).toHaveBeenCalled();
    expect(textOf(view)).toContain('安装完成');
    act(() => view.unmount());
  });

  it('exposes a failed install with the redacted backend summary and keeps the inputs', async () => {
    mocks.check.mockResolvedValue(versions);
    mocks.install.mockResolvedValue({ requestId: 'req-3', status: 'queued' });
    mocks.wait.mockResolvedValue({
      requestId: 'req-3', status: 'failed', failureKind: 'network', failureAttribution: 'registry',
      failureSummary: 'ERR_PNPM_FETCH_500 注册表读取失败',
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });
    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });

    const text = textOf(view);
    expect(text).toContain('安装失败');
    expect(text).toContain('ERR_PNPM_FETCH_500');
    expect(text).toContain('归因：registry');
    expect(view.root.findByProps({ 'aria-label': '注册表 URL' }).props.value).toBe(registry);
    act(() => view.unmount());
  });

  it('cancels an install waiting for build approval and shows the cancelled state', async () => {
    mocks.check.mockResolvedValue(versions);
    mocks.install.mockResolvedValue({ requestId: 'req-4', status: 'queued' });
    mocks.wait.mockResolvedValue({ requestId: 'req-4', status: 'awaiting_approval', approvalRequired: ['esbuild'] });
    mocks.cancel.mockResolvedValue({ requestId: 'req-4', status: 'cancelled' });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="1.0.0" />); });
    act(() => button(view, '检查升级').props.onClick());
    act(() => view.root.findByProps({ 'aria-label': '注册表 URL' }).props.onChange({ target: { value: registry } }));
    await act(async () => { button(view, '读取版本').props.onClick(); });
    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });
    expect(textOf(view)).toContain('等待构建批准');

    await act(async () => { button(view, '取消安装').props.onClick(); });
    expect(mocks.cancel).toHaveBeenCalledWith('http://backend', 'req-4');
    expect(textOf(view)).toContain('已取消');
    act(() => view.unmount());
  });


  it('sends only one install request when the create is pending and the button is clicked twice', async () => {
    let resolveInstall!: (snapshot: PluginInstallSnapshot) => void;
    mocks.install.mockImplementation(() => new Promise<PluginInstallSnapshot>((resolve) => { resolveInstall = resolve; }));
    mocks.wait.mockResolvedValue({ requestId: 'req-double', status: 'completed' });
    const view = await panelWithResult();

    act(() => {
      button(view, '安装所选版本 2.0.0').props.onClick();
      button(view, '安装所选版本 2.0.0').props.onClick();
    });
    expect(mocks.install).toHaveBeenCalledTimes(1);

    await act(async () => { resolveInstall({ requestId: 'req-double', status: 'queued' }); });
    expect(textOf(view)).toContain('安装完成');
    act(() => view.unmount());
  });

  it('cancels a running install, aborts the follow and ignores its stale response', async () => {
    const signals: AbortSignal[] = [];
    let resolveStale!: (snapshot: PluginInstallSnapshot) => void;
    mocks.install.mockResolvedValue({ requestId: 'req-running', status: 'queued' });
    mocks.wait.mockImplementation((_base: string, _id: string, _ms: number, signal: AbortSignal) => {
      signals.push(signal);
      if (signals.length === 1) return Promise.resolve({ requestId: 'req-running', status: 'running', phase: 'dependencies' });
      return new Promise<PluginInstallSnapshot>((resolve) => { resolveStale = resolve; });
    });
    mocks.cancel.mockResolvedValue({ requestId: 'req-running', status: 'cancelled' });
    const view = await panelWithResult();

    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });
    expect(textOf(view)).toContain('安装中');
    expect(button(view, '取消安装').props.disabled).toBe(false);

    await act(async () => { button(view, '取消安装').props.onClick(); });
    expect(mocks.cancel).toHaveBeenCalledWith('http://backend', 'req-running');
    expect(textOf(view)).toContain('已取消');
    expect(signals.at(-1)?.aborted).toBe(true);
    expect(button(view, '安装所选版本 2.0.0').props.disabled).toBe(false);

    await act(async () => { resolveStale({ requestId: 'req-running', status: 'running' }); });
    expect(textOf(view)).toContain('已取消');
    expect(textOf(view)).not.toContain('安装中');
    expect(button(view, '安装所选版本 2.0.0').props.disabled).toBe(false);
    act(() => view.unmount());
  });

  it('offers a no-wait status query after polling times out', async () => {
    mocks.install.mockResolvedValue({ requestId: 'req-timeout', status: 'queued' });
    mocks.wait.mockResolvedValue({ requestId: 'req-timeout', status: 'running' });
    mocks.query.mockResolvedValue({ requestId: 'req-timeout', status: 'completed' });
    const onInstalled = vi.fn();
    const view = await panelWithResult(onInstalled);

    await act(async () => { button(view, '安装所选版本 2.0.0').props.onClick(); });
    expect(textOf(view)).toContain('已停止轮询');
    expect(button(view, '安装所选版本 2.0.0').props.disabled).toBe(true);

    await act(async () => { button(view, '查询安装状态').props.onClick(); });
    expect(mocks.query).toHaveBeenCalledWith('http://backend', 'req-timeout');
    expect(textOf(view)).toContain('安装完成');
    expect(textOf(view)).not.toContain('已停止轮询');
    expect(onInstalled).toHaveBeenCalled();
    expect(button(view, '安装所选版本 2.0.0').props.disabled).toBe(false);
    act(() => view.unmount());
  });

  it('refuses to compare a non-semver installed version', async () => {
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginVersionPanel apiBaseUrl="http://backend" name="demo-plugin" version="local-build" />); });
    expect(textOf(view)).toContain('不是语义化版本');
    expect(button(view, '检查升级').props.disabled).toBe(true);
    act(() => view.unmount());
  });
});