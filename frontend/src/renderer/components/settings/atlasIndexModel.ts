import { localizeTable, t } from '../../services/i18n';
import { SHORTCUTS } from '../../services/shortcuts';

/**
 * Atlas 索引的前端半部分。
 *
 * 产品表面（主界面页面、设置面板、快捷键）的唯一真源是应用自己的注册表：
 * `Sidebar.tsx` 的 `NAV` / `MORE_NAV`、`App.tsx` 的 `SETTINGS_NAV` / `SETTINGS_GROUPS`、
 * `services/shortcuts.ts` 的 `SHORTCUTS`。索引面板不维护第二份列表，只在每次渲染时
 * 把这些注册表摊平成与后端 catalog 相同的行结构，新增入口会自动出现。
 */

export interface AtlasIndexEntry {
  kind: string;
  name: string;
  group: string;
  description: string;
  location: string;
  status: string;
  meta: Record<string, unknown>;
}

export interface AtlasIndexSection {
  kind: string;
  title: string;
  group: string;
  source: string;
  count: number | null;
  status: string;
  note?: string;
  how_to_add?: string[];
}

export interface AtlasIndexData {
  schema_version: number;
  generated_at: string;
  sections: AtlasIndexSection[];
  entries: AtlasIndexEntry[];
  totals?: { entries: number; sections: number; frontend_sections?: number };
}

/** `SETTINGS_NAV` 的元组形状：pane id、标签、图标、搜索关键词。 */
export type SettingsNavTuple = readonly [string, string, unknown, string];
export type SettingsGroups = ReadonlyArray<readonly [string, readonly string[]]>;
export interface ViewNavItem {
  view: string;
  label: string;
  icon?: unknown;
}

/** 设置面板 id → 面板实现文件；找不到时回退到 App.tsx（注册与渲染入口）。 */
const SETTINGS_PANE_SOURCES: Record<string, string> = {
  models: 'frontend/src/renderer/pages/SettingsPage.tsx',
  secrets: 'frontend/src/renderer/components/settings/SecretsPanel.tsx',
  teach: 'frontend/src/renderer/components/settings/DesktopTeachPanel.tsx',
  mainConfig: 'frontend/src/renderer/components/settings/MainConfigPanel.tsx',
  expert: 'frontend/src/renderer/components/settings/ExpertModePanel.tsx',
  network: 'frontend/src/renderer/components/settings/NetworkSettingsPanel.tsx',
  webSearch: 'frontend/src/renderer/components/settings/WebSearchSettingsPanel.tsx',
  security: 'frontend/src/renderer/components/settings/WorkspaceSecurityPanel.tsx',
  channels: 'frontend/src/renderer/pages/settings/ChannelsSettings.tsx',
  localModels: 'frontend/src/renderer/pages/settings/LocalModelsSettings.tsx',
  advanced: 'frontend/src/renderer/App.tsx',
  u4: 'frontend/src/renderer/components/settings/U4SettingsPanel.tsx',
  usage: 'frontend/src/renderer/pages/UsagePanel.tsx',
  limits: 'frontend/src/renderer/components/settings/RunLimitsPanel.tsx',
  profiles: 'frontend/src/renderer/pages/ProfilesPanel.tsx',
  hooks: 'frontend/src/renderer/pages/HooksPanel.tsx',
  commands: 'frontend/src/renderer/components/settings/CustomCommandsPanel.tsx',
  tools: 'frontend/src/renderer/components/settings/ToolSearchModePanel.tsx',
  telegram: 'frontend/src/renderer/pages/TelegramPanel.tsx',
  devices: 'frontend/src/renderer/pages/DevicesPage.tsx',
  pets: 'frontend/src/renderer/pages/PetsPanel.tsx',
  shortcuts: 'frontend/src/renderer/pages/ShortcutsPanel.tsx',
  appearance: 'frontend/src/renderer/components/settings/AppearanceNotificationsPanel.tsx',
  plugins: 'frontend/src/renderer/pages/ConsolePage.tsx',
  pluginUi: 'frontend/src/renderer/components/plugins/PluginUiPanel.tsx',
  skills: 'frontend/src/renderer/pages/SkillsMarketPage.tsx',
  mcp: 'frontend/src/renderer/components/settings/McpServersPanel.tsx',
  recipes: 'frontend/src/renderer/components/settings/RecipeManagerPanel.tsx',
  extensions: 'frontend/src/renderer/components/settings/ExtensionCatalogPanel.tsx',
  transfer: 'frontend/src/renderer/components/settings/ConfigTransferPanel.tsx',
  diagnostics: 'frontend/src/renderer/components/settings/DiagnosticsPanel.tsx',
  resources: 'frontend/src/renderer/components/settings/ResourceManagerPanel.tsx',
  feedback: 'frontend/src/renderer/components/feedback/FeedbackTicketsPanel.tsx',
  developer: 'frontend/src/renderer/components/settings/DeveloperToolsPanel.tsx',
  introspection: 'frontend/src/renderer/components/settings/IntrospectionPanel.tsx',
  storage: 'frontend/src/renderer/components/settings/StorageRetentionPanel.tsx',
  platform: 'frontend/src/renderer/components/settings/PlatformSettingsPanel.tsx',
  integrations: 'frontend/src/renderer/components/settings/SettingsIntegrationsPanel.tsx',
  mobile: 'frontend/src/renderer/components/settings/MobileEntryPanel.tsx',
  memories: 'frontend/src/renderer/components/ConversationMemoryPanel.tsx',
};

/** 主视图 id → 页面实现文件。 */
const VIEW_SOURCES: Record<string, string> = {
  home: 'frontend/src/renderer/shell/HomeView.tsx',
  chat: 'frontend/src/renderer/App.tsx',
  board: 'frontend/src/renderer/pages/BoardPage.tsx',
  agents: 'frontend/src/renderer/pages/agents/AgentsOverview.tsx',
  devices: 'frontend/src/renderer/pages/DevicesPage.tsx',
  workbench: 'frontend/src/renderer/pages/WorkbenchPage.tsx',
  skills: 'frontend/src/renderer/pages/LibraryPage.tsx',
  library: 'frontend/src/renderer/pages/LibraryPage.tsx',
  groups: 'frontend/src/renderer/pages/GroupsView.tsx',
  code: 'frontend/src/renderer/pages/CodePage.tsx',
  create: 'frontend/src/renderer/pages/CreatePage.tsx',
  auto: 'frontend/src/renderer/pages/AutomationPage.tsx',
  schedules: 'frontend/src/renderer/pages/schedules/TaskManagerPage.tsx',
  memory: 'frontend/src/renderer/pages/MemoryPage.tsx',
  evolution: 'frontend/src/renderer/pages/EvolutionPage.tsx',
  'annual-review': 'frontend/src/renderer/pages/ThinkbackPage.tsx',
  'user-page': 'frontend/src/renderer/pages/UserSidebarPage.tsx',
};

const EXTRA_VIEWS = localizeTable([
  { view: 'library', label: '技能与工具库', location: VIEW_SOURCES.library, note: '与 skills 共用页面' },
  { view: 'schedules', label: '计划任务', location: VIEW_SOURCES.schedules, note: '通过命令面板或自动化入口进入' },
  { view: 'user-page', label: '我的页面', location: VIEW_SOURCES['user-page'], note: '用户自定义侧栏页面' },
]);

const EXTRA_SETTINGS = localizeTable([
  { pane: 'mobile', label: '移动入口', group: '隐藏入口', note: '通过 /mobile 打开' },
  { pane: 'memories', label: '会话记忆', group: '隐藏入口', note: '在具体对话中配置记忆读取与生成' },
]);

const PRODUCT_SECTION_SPECS: AtlasIndexSection[] = localizeTable([
  {
    kind: 'view',
    title: '主界面页面',
    group: '产品界面',
    source: 'frontend/src/renderer/shell/Sidebar.tsx',
    count: null,
    status: 'ok',
    how_to_add: [
      '在 Sidebar.tsx 的 NAV 或 MORE_NAV 里加 view',
      '在 pages/ 下实现页面组件',
      '在 App.tsx 的 view 分支里渲染该组件',
    ],
  },
  {
    kind: 'settings',
    title: '设置面板',
    group: '产品界面',
    source: 'frontend/src/renderer/App.tsx',
    count: null,
    status: 'ok',
    how_to_add: [
      '在 App.tsx 的 SheetPane 与 SETTINGS_NAV 里加 id 和搜索关键词',
      '把 id 加进 SETTINGS_GROUPS 的某个分组',
      '在设置内容区加渲染分支，并新建 components/settings 面板',
    ],
  },
  {
    kind: 'shortcut',
    title: '键盘快捷键',
    group: '产品界面',
    source: 'frontend/src/renderer/services/shortcuts.ts',
    count: null,
    status: 'ok',
    how_to_add: [
      '在 services/shortcuts.ts 的 SHORTCUTS 里加 action、label、combo',
      '在键盘处理处消费对应 action',
    ],
  },
]);

function settingsPaneGroup(settingsGroups: SettingsGroups): Map<string, string> {
  const byPane = new Map<string, string>();
  for (const [group, panes] of settingsGroups) {
    for (const pane of panes) byPane.set(pane, group);
  }
  return byPane;
}

function countEntries(entries: AtlasIndexEntry[], kind: string): number {
  return entries.filter((entry) => entry.kind === kind).length;
}

/**
 * Build the product half of the index from the live registries.
 *
 * The caller passes `SETTINGS_NAV` / `SETTINGS_GROUPS` and `NAV` / `MORE_NAV`
 * rather than importing them, so this module stays independent of App.tsx and
 * Sidebar.tsx (no circular imports, no second copy of the registry).
 */
export function buildProductIndex(
  settingsNav: ReadonlyArray<SettingsNavTuple>,
  settingsGroups: SettingsGroups,
  views: ReadonlyArray<ViewNavItem>,
): AtlasIndexData {
  const groupByPane = settingsPaneGroup(settingsGroups);
  const entries: AtlasIndexEntry[] = [];

  for (const [pane, label] of settingsNav) {
    entries.push({
      kind: 'settings',
      name: label,
      group: groupByPane.get(pane) ?? t('设置'),
      description: `${t('设置面板')} · ${pane}`,
      location: SETTINGS_PANE_SOURCES[pane] ?? 'frontend/src/renderer/App.tsx',
      status: t('设置面板'),
      meta: { pane },
    });
  }
  for (const item of EXTRA_SETTINGS) {
    entries.push({
      kind: 'settings',
      name: item.label,
      group: item.group,
      description: `${t('设置面板')} · ${item.pane} · ${item.note}`,
      location: SETTINGS_PANE_SOURCES[item.pane] ?? 'frontend/src/renderer/App.tsx',
      status: t('设置面板'),
      meta: { pane: item.pane },
    });
  }

  const seenViews = new Set<string>();
  const addView = (item: ViewNavItem, location: string, note = '') => {
    if (seenViews.has(item.view)) return;
    seenViews.add(item.view);
    entries.push({
      kind: 'view',
      name: item.label,
      group: t('主界面'),
      description: `${t('主界面视图')} · ${item.view}${note ? ` · ${note}` : ''}`,
      location,
      status: t('页面'),
      meta: { view: item.view },
    });
  };
  for (const item of views) addView(item, VIEW_SOURCES[item.view] ?? 'frontend/src/renderer/App.tsx');
  for (const item of EXTRA_VIEWS) addView(item, item.location, item.note);

  for (const item of SHORTCUTS) {
    entries.push({
      kind: 'shortcut',
      name: item.label,
      group: t('快捷键'),
      description: `${item.combo}${item.hint ? ` · ${item.hint}` : ''}`,
      location: 'frontend/src/renderer/services/shortcuts.ts',
      status: t('默认'),
      meta: { action: item.action, combo: item.combo },
    });
  }

  const sections = PRODUCT_SECTION_SPECS.map((section) => ({
    ...section,
    count: countEntries(entries, section.kind),
  }));
  return {
    schema_version: 1,
    generated_at: new Date().toISOString(),
    sections,
    entries,
    totals: { entries: entries.length, sections: sections.length },
  };
}

/**
 * Merge the frontend product half with the backend catalog response.
 *
 * Product sections always come from the local registries (they stay meaningful
 * when the backend is unreachable). Backend sections supply the engineering
 * surfaces. Counts are recomputed from the actual merged entries so a UI filter
 * can never show a stale number from either side.
 */
export function mergeIndexData(product: AtlasIndexData, backend: AtlasIndexData | null): AtlasIndexData {
  const productKinds = new Set(PRODUCT_SECTION_SPECS.map((section) => section.kind));
  const backendSections = (backend?.sections ?? []).filter((section) => !productKinds.has(section.kind));
  const sections = [...product.sections, ...backendSections];
  const entries = [...product.entries, ...(backend?.entries ?? [])];
  const counts = new Map<string, number>();
  for (const entry of entries) counts.set(entry.kind, (counts.get(entry.kind) ?? 0) + 1);
  return {
    schema_version: 1,
    generated_at: backend?.generated_at ?? product.generated_at,
    sections: sections.map((section) => ({
      ...section,
      count: counts.get(section.kind) ?? 0,
      status: section.status === 'frontend' ? 'ok' : section.status,
    })),
    entries,
    totals: { entries: entries.length, sections: sections.length },
  };
}

export interface IndexFilter {
  query?: string;
  kind?: string;
  group?: string;
}

/** Filter rows for the panel's search box and two dropdowns. */
export function filterIndexEntries(entries: ReadonlyArray<AtlasIndexEntry>, filter: IndexFilter): AtlasIndexEntry[] {
  const query = (filter.query ?? '').trim().toLocaleLowerCase();
  return entries.filter((entry) => {
    if (filter.kind && filter.kind !== 'all' && entry.kind !== filter.kind) return false;
    if (filter.group && filter.group !== 'all' && entry.group !== filter.group) return false;
    if (!query) return true;
    const haystack = `${entry.name} ${entry.group} ${entry.description} ${entry.location} ${entry.status}`.toLocaleLowerCase();
    return haystack.includes(query);
  });
}
