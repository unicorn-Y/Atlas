// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, click, mount } from '../primitives/testUtils';
import AtlasIndexPanel from './AtlasIndexPanel';
import type { AtlasIndexData } from './atlasIndexModel';

const apiMock = vi.hoisted(() => vi.fn());

vi.mock('../../services/api', () => ({ api: apiMock }));

const SETTINGS_NAV = [
  ['models', '模型与服务', null, 'provider'],
  ['appearance', '外观与通知', null, 'theme'],
] as const;
const SETTINGS_GROUPS = [
  ['模型与能力', ['models']],
  ['外观与交互', ['appearance']],
] as const;
const VIEWS = [
  { view: 'chat', label: '对话' },
  { view: 'memory', label: '记忆' },
];

const BACKEND: AtlasIndexData = {
  schema_version: 1,
  generated_at: '2026-11-28T12:00:00+00:00',
  sections: [
    { kind: 'view', title: '主界面页面', group: '产品界面', source: 'frontend/src/renderer/shell/Sidebar.tsx', count: null, status: 'frontend' },
    { kind: 'settings', title: '设置面板', group: '产品界面', source: 'frontend/src/renderer/App.tsx', count: null, status: 'frontend' },
    { kind: 'shortcut', title: '键盘快捷键', group: '产品界面', source: 'frontend/src/renderer/services/shortcuts.ts', count: null, status: 'frontend' },
    { kind: 'route', title: '后端 API 路由', group: '工程能力', source: 'core/atlas/api/application.py', count: 1, status: 'ok', how_to_add: ['新建 router'] },
    { kind: 'service', title: '应用服务', group: '工程能力', source: 'core/atlas/api/app_services.py', count: 1, status: 'ok', how_to_add: ['在 AppServices 加字段'] },
  ],
  entries: [
    { kind: 'route', name: 'atlas.api.demo_router', group: 'API 路由模块', description: '2 条路由 · GET', location: 'core/atlas/api/demo_router.py', status: 'mounted', meta: { routes: 2 } },
    { kind: 'service', name: 'memory', group: '已绑定', description: 'AtlasMemory', location: 'core/atlas/api/app_services.py', status: 'bound', meta: { type: 'AtlasMemory' } },
  ],
};

async function settle(): Promise<void> {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

function setInputValue(input: HTMLInputElement, value: string): void {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

describe('AtlasIndexPanel', () => {
  beforeEach(() => {
    apiMock.mockReset();
    apiMock.mockResolvedValue({ provider: 'catalog', method: 'inventory', result: BACKEND });
  });
  afterEach(() => cleanup());

  it('renders product entries from the live navigation registry and backend entries', async () => {
    const { container } = mount(<AtlasIndexPanel apiBaseUrl="http://127.0.0.1:8765" settingsNav={SETTINGS_NAV} settingsGroups={SETTINGS_GROUPS} views={VIEWS} />);
    await settle();
    const text = container.textContent ?? '';
    expect(text).toContain('Atlas 索引');
    expect(text).toContain('模型与服务');
    expect(text).toContain('对话');
    expect(text).toContain('atlas.api.demo_router');
    expect(text).toContain('memory');
  });

  it('filters entries with the search box', async () => {
    const { container } = mount(<AtlasIndexPanel apiBaseUrl="http://127.0.0.1:8765" settingsNav={SETTINGS_NAV} settingsGroups={SETTINGS_GROUPS} views={VIEWS} />);
    await settle();
    const input = container.querySelector<HTMLInputElement>('input[aria-label="搜索 Atlas 索引"]');
    expect(input).toBeTruthy();
    await act(async () => setInputValue(input!, 'demo_router'));
    const text = container.textContent ?? '';
    expect(text).toContain('atlas.api.demo_router');
    expect(text).not.toContain('模型与服务');
  });

  it('opens the matching settings pane from a clickable row', async () => {
    const onOpenSettingsPane = vi.fn();
    const { container } = mount(<AtlasIndexPanel apiBaseUrl="http://127.0.0.1:8765" settingsNav={SETTINGS_NAV} settingsGroups={SETTINGS_GROUPS} views={VIEWS} onOpenSettingsPane={onOpenSettingsPane} />);
    await settle();
    const row = [...container.querySelectorAll('tr[role="button"]')].find((candidate) => candidate.textContent?.includes('模型与服务'));
    expect(row).toBeTruthy();
    click(row!);
    expect(onOpenSettingsPane).toHaveBeenCalledWith('models');
  });

  it('keeps product entries visible and shows the error banner when the backend is down', async () => {
    apiMock.mockRejectedValueOnce(new Error('connection refused'));
    const { container } = mount(<AtlasIndexPanel apiBaseUrl="http://127.0.0.1:8765" settingsNav={SETTINGS_NAV} settingsGroups={SETTINGS_GROUPS} views={VIEWS} />);
    await settle();
    const text = container.textContent ?? '';
    expect(text).toContain('后端自省不可用');
    expect(text).toContain('connection refused');
    expect(text).toContain('模型与服务');
  });
});
