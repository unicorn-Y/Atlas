/**
 * Cross-category settings index.
 *
 * The settings dialog used to filter only category labels and scan controls of
 * the currently open pane. This index lists concrete settings (provider API
 * key, font size, notification sound, ...) with their pane and keywords so a
 * global query can jump straight to the right category. `platforms` hides
 * entries the current host cannot act on.
 */

import { localizeTable, t } from '../../services/i18n';
import { fuzzyScore } from '../../services/fuzzy';

export type SettingsSearchPane =
  | 'models' | 'secrets' | 'teach' | 'mainConfig' | 'expert' | 'network' | 'webSearch'
  | 'security' | 'channels' | 'localModels' | 'advanced' | 'u4' | 'memories' | 'usage' | 'limits'
  | 'profiles' | 'hooks' | 'commands' | 'tools' | 'telegram' | 'devices' | 'pets'
  | 'shortcuts' | 'appearance' | 'plugins' | 'pluginUi' | 'skills' | 'mcp' | 'recipes'
  | 'extensions' | 'transfer' | 'diagnostics' | 'resources' | 'feedback' | 'developer'
  | 'introspection' | 'storage' | 'platform' | 'integrations';

export type SettingsSearchPlatform = 'desktop' | 'web';

export interface SettingsSearchItem {
  /** Stable key; also used as the DOM anchor (`data-settings-search-item`). */
  readonly id: string;
  readonly pane: SettingsSearchPane;
  /** User-facing setting name. */
  readonly title: string;
  /** One-line explanation shown below the title. */
  readonly description?: string;
  /** Extra search terms: synonyms, values, and English identifiers. */
  readonly keywords?: readonly string[];
  /** Hosts that can change this setting. Omitted means every host. */
  readonly platforms?: readonly SettingsSearchPlatform[];
}

const ALL: readonly SettingsSearchPlatform[] = ['desktop', 'web'];

/** Concrete settings surfaced by the global settings search. */
export const SETTINGS_SEARCH_ITEMS: readonly SettingsSearchItem[] = localizeTable([
  // models / providers
  { id: 'models.provider-base-url', pane: 'models', title: t('模型服务地址'), description: t('服务商 API Base URL 与连接测试'), keywords: ['provider', 'base url', 'endpoint', 'api', '服务商', '接口地址', '连接'], platforms: ALL },
  { id: 'models.api-key', pane: 'models', title: t('API 密钥'), description: t('为模型服务商填写并保存 API Key'), keywords: ['api key', 'key', 'token', 'secret', '密钥', '令牌'], platforms: ALL },
  { id: 'models.default-model', pane: 'models', title: t('默认模型'), description: t('主对话使用的模型与备用模型链'), keywords: ['model', '默认', '主模型', 'fallback', '备用', 'reasoning', '推理'], platforms: ALL },
  { id: 'models.status-bar', pane: 'models', title: t('状态栏显示项'), description: t('模型、上下文、Token、费用、Git、权限与后台进程'), keywords: ['status bar', '状态栏', 'tokens', 'cost', 'context'], platforms: ALL },
  { id: 'models.subagent', pane: 'models', title: t('子 Agent 模型'), description: t('子代理默认模型与并发上限'), keywords: ['subagent', '子代理', '并发'], platforms: ALL },
  { id: 'secrets.keyring', pane: 'secrets', title: t('密钥库'), description: t('保存、轮换与删除本机凭据'), keywords: ['secrets', 'keyring', 'credential', 'token', '密钥库', '凭据'], platforms: ['desktop'] },
  { id: 'network.proxy', pane: 'network', title: t('代理与 TLS'), description: t('HTTP 代理、CA 证书与 HTTPS 校验'), keywords: ['proxy', '代理', 'ca', 'certificate', 'tls', '证书'], platforms: ALL },
  { id: 'websearch.provider', pane: 'webSearch', title: t('网页搜索提供方'), description: t('搜索服务、端点和引用摘要'), keywords: ['web search', '搜索', 'provider', 'deepseek', 'snippet'], platforms: ALL },
  { id: 'localModels.runtime', pane: 'localModels', title: t('本地模型运行时'), description: t('本机模型目录、端口与启动参数'), keywords: ['local', '本地模型', 'llama', 'ollama', '端口'], platforms: ['desktop'] },

  // conversation behaviour
  { id: 'advanced.compaction-model', pane: 'advanced', title: t('压缩辅助模型'), description: t('会话压缩使用的辅助模型'), keywords: ['compression', 'compact', '压缩', '辅助模型'], platforms: ALL },
  { id: 'u4.conversation-preset', pane: 'u4', title: t('会话预设'), description: t('默认顾问模型、工作目录、推理强度和环境变量'), keywords: ['preset', '预设', 'advisor', '顾问', 'workspace', '工作目录'], platforms: ALL },
  { id: 'memories.conversation', pane: 'memories', title: t('会话记忆'), description: t('当前对话的读取与生成记忆'), keywords: ['memory', 'memories', '记忆', 'remember', '记住'], platforms: ALL },
  { id: 'memories.device', pane: 'memories', title: t('本设备记忆'), description: t('本设备是否读取与生成记忆'), keywords: ['memory', 'device', '设备', '本机', '记忆开关'], platforms: ALL },
  { id: 'profiles.output-style', pane: 'profiles', title: t('输出风格'), description: t('默认、简洁、详细、解释型、学习型与自定义 persona'), keywords: ['output style', 'style', 'tone', 'persona', '输出风格', '表达', '语气'], platforms: ALL },
  { id: 'limits.run', pane: 'limits', title: t('运行限制'), description: t('最大轮数、Token 预算和费用上限'), keywords: ['max turns', '轮数', 'budget', '预算', 'cost limit', '费用上限'], platforms: ALL },
  { id: 'usage.profile', pane: 'usage', title: t('账户与用量'), description: t('Token 用量、费用、余额与本机资料'), keywords: ['usage', 'token', 'cost', '用量', '费用', '余额', 'profile', '资料'], platforms: ALL },

  // appearance & interaction
  { id: 'appearance.theme', pane: 'appearance', title: t('主题与配色'), description: t('深色 / 浅色 / 跟随系统与代码配色'), keywords: ['theme', 'dark', 'light', 'system', '主题', '深色', '浅色', '配色'], platforms: ALL },
  { id: 'appearance.font', pane: 'appearance', title: t('字体与字号'), description: t('界面字体、等宽字体和界面字号'), keywords: ['font', 'font size', 'typography', '字体', '字号', '等宽'], platforms: ALL },
  { id: 'appearance.language', pane: 'appearance', title: t('界面语言'), description: t('中文、English、日本語、한국어、Русский'), keywords: ['language', 'locale', '语言', '界面语言'], platforms: ALL },
  { id: 'appearance.notifications', pane: 'appearance', title: t('通知与提示音'), description: t('桌面通知、系统提示音、专注模式和静默时段'), keywords: ['notification', 'sound', 'quiet hours', '通知', '提示音', '静默', '免打扰'], platforms: ALL },
  { id: 'appearance.voice', pane: 'appearance', title: t('语音输入与朗读'), description: t('麦克风、唤醒词、自动发送、朗读语速'), keywords: ['voice', 'microphone', 'wake word', 'speech', '语音', '麦克风', '唤醒词', '朗读'], platforms: ALL },
  { id: 'shortcuts.keys', pane: 'shortcuts', title: t('快捷键'), description: t('全局快捷键、语音快捷键和截图'), keywords: ['shortcut', 'keybinding', '快捷键', '按键'], platforms: ALL },
  { id: 'pets.overlay', pane: 'pets', title: t('桌宠与悬浮窗'), description: t('桌宠孵化、市场安装与切换'), keywords: ['pet', 'overlay', '桌宠', '悬浮窗'], platforms: ['desktop'] },

  // tools & extensions
  { id: 'mcp.servers', pane: 'mcp', title: t('MCP 服务'), description: t('MCP 服务器、工具与资源'), keywords: ['mcp', 'server', 'tool', '服务', '工具'], platforms: ALL },
  { id: 'skills.discovery', pane: 'skills', title: t('Skills'), description: t('技能发现、安装与安全审查'), keywords: ['skill', '技能', '发现'], platforms: ALL },
  { id: 'plugins.install', pane: 'plugins', title: t('插件与导入'), description: t('安装插件，从 Claude Code / Codex 导入'), keywords: ['plugin', 'import', '插件', '导入', 'claude', 'codex'], platforms: ALL },
  { id: 'plugins.surfaces', pane: 'pluginUi', title: t('插件页面'), description: t('插件提供的侧面板与 UI surface'), keywords: ['plugin ui', 'surface', '插件页面', '面板'], platforms: ALL },
  { id: 'hooks.events', pane: 'hooks', title: t('Hooks'), description: t('生命周期事件钩子'), keywords: ['hook', '事件', '生命周期'], platforms: ALL },
  { id: 'commands.slash', pane: 'commands', title: t('自定义命令'), description: t('斜杠命令与参数'), keywords: ['slash command', '命令', 'prompt', '参数'], platforms: ALL },
  { id: 'tools.scripts', pane: 'tools', title: t('脚本工具'), description: t('本机脚本工具注册'), keywords: ['script', 'tool', '脚本', '工具'], platforms: ALL },
  { id: 'extensions.catalog', pane: 'extensions', title: t('扩展目录与来源'), description: t('扩展包、注册表与来源管理'), keywords: ['extension', 'package', 'registry', '扩展', '来源'], platforms: ALL },
  { id: 'recipes.templates', pane: 'recipes', title: t('配方'), description: t('参数化任务模板'), keywords: ['recipe', 'template', '配方', '模板'], platforms: ALL },
  { id: 'integrations.tasks', pane: 'integrations', title: t('任务与集成'), description: t('GitHub、Slack、Linear 与云任务'), keywords: ['github', 'slack', 'linear', 'integration', '集成'], platforms: ALL },

  // remote & devices
  { id: 'channels.gateway', pane: 'channels', title: t('Gateway 与渠道账号'), description: t('Bot token、私聊 / 群聊策略与配对'), keywords: ['gateway', 'channel', 'bot', '渠道', '配对'], platforms: ALL },
  { id: 'telegram.remote', pane: 'telegram', title: t('手机远程'), description: t('Telegram 远程会话与审批'), keywords: ['telegram', 'remote', '手机', '远程'], platforms: ALL },
  { id: 'devices.pairing', pane: 'devices', title: t('设备配对'), description: t('二维码扫码、可信设备与凭据轮换'), keywords: ['device', 'pairing', 'qr', '设备', '配对', '二维码'], platforms: ALL },
  { id: 'platform.deep-link', pane: 'platform', title: t('平台集成'), description: t('全局快捷键、置顶、VS Code / JetBrains 深链接'), keywords: ['desktop', 'platform', 'vscode', 'jetbrains', 'deep link', '平台'], platforms: ['desktop'] },

  // system
  { id: 'security.workspace-trust', pane: 'security', title: t('工作区安全'), description: t('工作区信任、沙箱和网络权限规则'), keywords: ['workspace trust', 'sandbox', 'permission', '安全', '沙箱', '信任', '权限'], platforms: ALL },
  { id: 'storage.retention', pane: 'storage', title: t('存储与保留'), description: t('磁盘占用、缓存清理与保留期限'), keywords: ['storage', 'disk', 'cache', 'retention', '存储', '清理', '保留'], platforms: ALL },
  { id: 'resources.manager', pane: 'resources', title: t('资源管理器'), description: t('CPU / 内存、进程树、存储与网络标签页'), keywords: ['resources', 'cpu', 'memory', 'process', 'network', '资源', '进程', '内存'], platforms: ['desktop'] },
  { id: 'feedback.tickets', pane: 'feedback', title: t('反馈工单'), description: t('新建反馈、附件、状态时间线与进度'), keywords: ['feedback', 'ticket', 'issue', '反馈', '工单', '附件'], platforms: ALL },
  { id: 'diagnostics.health', pane: 'diagnostics', title: t('诊断'), description: t('健康检查、配置错误与诊断包'), keywords: ['diagnostics', 'health', '诊断', '健康', '错误'], platforms: ALL },
  { id: 'transfer.config', pane: 'transfer', title: t('配置导入导出'), description: t('备份、导出和恢复 Atlas 设置'), keywords: ['export', 'import', 'backup', 'config', '导入', '导出', '备份'], platforms: ALL },
  { id: 'mainConfig.toml', pane: 'mainConfig', title: t('主体配置'), description: t('atlas.toml、用户设置与备份'), keywords: ['atlas.toml', 'config', '配置', '文件'], platforms: ALL },
]);

/** Best-effort runtime host label; tests may pass an explicit platform. */
export function detectSettingsPlatform(): SettingsSearchPlatform {
  if (typeof window === 'undefined') return 'web';
  return window.atlasDesktop ? 'desktop' : 'web';
}

/** Keep only entries the host can act on. Entries without `platforms` are universal. */
export function settingsItemsForPlatform(
  items: readonly SettingsSearchItem[] = SETTINGS_SEARCH_ITEMS,
  platform: SettingsSearchPlatform = detectSettingsPlatform(),
): SettingsSearchItem[] {
  return items.filter((item) => !item.platforms || item.platforms.includes(platform));
}

export interface SettingsSearchHit {
  readonly item: SettingsSearchItem;
  readonly score: number;
}

/**
 * Rank concrete settings for a query. The title is weighted over keywords,
 * which are weighted over the description, so "字体" finds the font row before
 * any panel that merely mentions typography.
 */
export function searchSettings(
  query: string,
  options: {
    readonly items?: readonly SettingsSearchItem[];
    readonly platform?: SettingsSearchPlatform;
    readonly limit?: number;
  } = {},
): SettingsSearchItem[] {
  const trimmed = query.trim();
  if (!trimmed) return [];
  const limit = Math.max(1, options.limit ?? 12);
  const items = settingsItemsForPlatform(options.items ?? SETTINGS_SEARCH_ITEMS, options.platform);
  const hits: SettingsSearchHit[] = [];
  for (const item of items) {
    const titleScore = fuzzyScore(trimmed, item.title);
    let keywordScore = -1;
    for (const keyword of item.keywords ?? []) {
      keywordScore = Math.max(keywordScore, fuzzyScore(trimmed, keyword));
    }
    const descriptionScore = item.description ? fuzzyScore(trimmed, item.description) : -1;
    const score = titleScore >= 0 ? titleScore + 40 : keywordScore >= 0 ? keywordScore + 15 : descriptionScore;
    if (score >= 0) hits.push({ item, score });
  }
  return hits
    .sort((left, right) => right.score - left.score || left.item.title.localeCompare(right.item.title))
    .slice(0, limit)
    .map((hit) => hit.item);
}
