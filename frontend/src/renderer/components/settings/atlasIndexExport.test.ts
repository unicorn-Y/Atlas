// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import { buildAtlasIndexJson, buildAtlasIndexMarkdown, exportFileName } from './atlasIndexExport';
import type { AtlasIndexData } from './atlasIndexModel';

const DATA: AtlasIndexData = {
  schema_version: 1,
  generated_at: '2026-11-28T12:00:00+00:00',
  sections: [
    {
      kind: 'settings',
      title: '设置面板',
      group: '产品界面',
      source: 'frontend/src/renderer/App.tsx',
      count: 1,
      status: 'ok',
      how_to_add: ['在 App.tsx 的 SheetPane 与 SETTINGS_NAV 里加 id'],
    },
    {
      kind: 'route',
      title: '后端 API 路由',
      group: '工程能力',
      source: 'core/atlas/api/application.py',
      count: 1,
      status: 'ok',
    },
  ],
  entries: [
    { kind: 'settings', name: '模型与服务', group: '模型与能力', description: '设置面板 · models', location: 'frontend/src/renderer/pages/SettingsPage.tsx', status: '设置面板', meta: { pane: 'models' } },
    { kind: 'route', name: 'atlas.api.demo_router', group: 'API 路由模块', description: '2 条路由 | GET', location: 'core/atlas/api/demo_router.py', status: 'mounted', meta: {} },
  ],
};

describe('atlasIndexExport', () => {
  it('builds a markdown index with sections, rows and guides', () => {
    const markdown = buildAtlasIndexMarkdown(DATA, new Date('2026-11-28T12:00:00Z'));
    expect(markdown).toContain('# Atlas 索引');
    expect(markdown).toContain('## 设置面板 (1)');
    expect(markdown).toContain('## 后端 API 路由 (1)');
    expect(markdown).toContain('| 模型与服务 |');
    expect(markdown).toContain('2 条路由 \\| GET');
    expect(markdown).toContain('新增东西时改哪里');
  });

  it('builds valid json', () => {
    expect(JSON.parse(buildAtlasIndexJson(DATA))).toEqual(DATA);
  });

  it('uses a dated file name', () => {
    expect(exportFileName('md', new Date('2026-11-28T18:30:00Z'))).toBe('atlas-index-2026-11-28.md');
    expect(exportFileName('json', new Date('2026-11-28T18:30:00Z'))).toBe('atlas-index-2026-11-28.json');
  });
});
