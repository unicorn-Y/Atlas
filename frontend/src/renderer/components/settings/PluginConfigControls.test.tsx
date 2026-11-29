import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PluginConfigControls, { type PluginConfigDocument } from './PluginConfigControls';

const mocks = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('../../services/api', () => ({ api: mocks.api }));

const DOCUMENT: PluginConfigDocument = {
  name: 'demo-plugin',
  scope: 'user',
  options: { region: 'us' },
  configured_keys: ['region'],
  fields: [
    { key: 'token', type: 'password', title: 'API Token', sensitive: true, required: true },
    { key: 'region', type: 'enum', title: 'Region', options: [{ value: 'us', label: 'US' }, { value: 'eu', label: 'EU' }] },
    { key: 'verbose', type: 'boolean', title: 'Verbose', default: true },
  ],
};

async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }

afterEach(() => { vi.clearAllMocks(); });

describe('PluginConfigControls', () => {
  it('renders userConfig fields, keeps sensitive values write-only and saves a patch', async () => {
    mocks.api.mockImplementation(async (_base: string, path: string, init?: { method?: string; json?: unknown }) => {
      if (path.endsWith('/config?scope=user')) return DOCUMENT;
      if (path.endsWith('/config') && init?.method === 'PUT') return { name: 'demo-plugin', options: {} };
      throw new Error(`unexpected path ${path}`);
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginConfigControls apiBaseUrl="http://backend" pluginName="demo-plugin" />); });
    await settle();

    const text = JSON.stringify(view.toJSON());
    expect(text).toContain('API Token');
    expect(text).toContain('插件用户配置');
    const token = view.root.findByProps({ 'aria-label': 'API Token' });
    expect(token.props.type).toBe('password');
    const region = view.root.findByProps({ 'aria-label': 'Region' });
    expect(region.props.value).toBe('us');

    const tokenInput = view.root.findByProps({ 'aria-label': 'API Token' });
    await act(async () => { tokenInput.props.onChange({ target: { value: 'secret-value' } }); });
    const save = view.root.findAllByType('button').find((button) => String(button.props.children ?? '').includes('保存插件配置'));
    expect(save).toBeTruthy();
    await act(async () => { save!.props.onClick(); });
    await settle();

    const put = mocks.api.mock.calls.find(([, path, init]) => String(path).endsWith('/config') && (init as { method?: string })?.method === 'PUT');
    expect(put).toBeTruthy();
    expect((put![2] as { json: { options: Record<string, unknown>; clearOptionKeys: string[] } }).json.options).toMatchObject({ token: 'secret-value', region: 'us' });
    expect(text).toContain('用户级');
    act(() => view.unmount());
  });

  it('clears one configured override back to the manifest default', async () => {
    mocks.api.mockImplementation(async (_base: string, path: string) => {
      if (path.endsWith('/config?scope=user')) return DOCUMENT;
      return { name: 'demo-plugin', options: {} };
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<PluginConfigControls apiBaseUrl="http://backend" pluginName="demo-plugin" />); });
    await settle();
    const clear = view.root.findByProps({ 'aria-label': '清除 region 配置' });
    expect(clear).toBeTruthy();
    await act(async () => { clear!.props.onClick(); });
    expect(JSON.stringify(view.toJSON())).toContain('已请求清除');
    act(() => view.unmount());
  });
});
