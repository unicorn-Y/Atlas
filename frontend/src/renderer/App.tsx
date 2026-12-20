import { localizeTable, t, getLocaleCatalogRevision, readLocale, saveLocale, subscribeLocaleCatalog, subscribeLocalePreference } from './services/i18n';
import { lazy, startTransition, Suspense, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type DragEvent as ReactDragEvent, type ReactNode } from 'react';
import { useShallow } from 'zustand/react/shallow';
import {
  AudioLines, Bell, BookMarked, Brain, CalendarClock, Copy, Cpu, Keyboard, Monitor, Radio, Smartphone, Wrench, Sparkles, Laptop, Webhook, Server, ShieldCheck, ShieldAlert as ShieldAsk, Lock, Download, FolderOpen, GitBranch, GitBranchPlus, MessagesSquare, UserCog, Image as ImageIcon, ListChecks, MessageCircle, MessageSquare, MessageSquareX, Maximize2, Undo2, Minus, Moon, Columns3, PanelLeft, PanelRight, PanelsTopLeft, PanelTop, Pause, Pencil, Play, Plus, Puzzle, RotateCcw, Settings,
  SlidersHorizontal, Square, Sun, Zap, FileCog, Volume2, X, Gauge, Search, Pin, HardDrive, File as FileIcon, ScanSearch, Code2, ListTree,
} from 'lucide-react';
import { backend, useAtlasStore } from './store/useAtlasStore';
import type { ConversationMessage as HistoryMessage, ReasoningEffort, RunFile } from '@atlas/backend-adapter';
import type { BackendStartupProgress, CuaOverlayContent, CuaOverlayStatus, RecentScreenshot } from '../shared/ipc';
import type { Artifact } from '../types/artifact';
import type { AgentEvent, AgentRun, AgentRunPhase, AgentRunStatus } from '../types/runtime';
import { latestTodos } from './components/runInsights';
import { ConnectionRecovery } from './components/ConnectionRecovery';
import Composer, { type ComposerAttachmentItemStatus, type ComposerMode, type ComposerToolItem, type MentionItem, type SlashCommand } from './components/Composer';
import { ComposerEditBar } from './components/composer-edit-mode';
import { buildComposerEditSubmit, composerEditSummary, createComposerEditSession } from './components/composer-edit-mode/editMode';
import { captureVoiceEditorSnapshot, insertVoiceTranscript, type VoiceEditorSnapshot } from './components/voiceInput/insertion';
import ConversationHost from './shell/ConversationHost';
import { DRAFT_CONVERSATION_OWNER, readConversationHost, writeConversationHost, type ConversationHostState } from './shell/conversationHostState';
import { planModePatch, resolvePlanShortcut, togglePlanMode } from './services/planShortcut';
import { AttachmentQueue } from './services/attachmentQueue';
import KeymapDialog from './components/KeymapDialog';
import { resolveMessageSkillReferences } from './components/skillMentions';
import { cancelRoutedSpeech, speakRouted } from './services/speechPlayback';
import { getSelectedInputStream } from './services/audioDevices';
import { dropItemCount, hasFileDropPayload, isBlockedFileDropTarget, readDroppedItems } from './services/fileDrop';
import { loadStagedAttachment, type StagedAttachment } from './services/attachmentStaging';
import { listPendingCommands, recordPendingCommand, settlePendingCommand, type PendingCommand } from './services/pendingCommandLedger';
import { quotedMessageIds, readComposerDraft, serializeMentionContext, writeComposerDraft } from './services/composerDraft';
import { groupConversationMentions, type MentionProjectSummary } from './services/mentionGroups';
import { composerContextInput, composerEditStateFromMessage } from './services/messageEdit';
import { searchSettings } from './components/settings/settingsSearchIndex';
import { messageText } from './components/media/SentMediaGallery';
import { appendCitation } from './shell/panels/document-preview/document/citation';
import { AnnotatedImageAttachProvider } from './components/message-actions/ImagePreview';
import { PendingApprovalDock } from './components/ConversationActivity';
import { ConversationShareDialog, ShareManagementPanel, buildShareTurns, type ShareSummary } from './components/conversation-share';
import { registerSlashCommands, useSlashCommandSourcesVersion } from './services/slashCommands';
const MessageThread = lazy(() => import('./components/MessageThread'));
const ConversationRewindDialog = lazy(() => import('./components/ConversationRewindDialog'));
const TodoPanel = lazy(() => import('./components/TodoPanel'));
const ProgressCapsule = lazy(() => import('./components/ProgressCapsule'));
const ConversationQueuePanel = lazy(() => import('./components/ConversationQueuePanel'));
const RecipesDialog = lazy(() => import('./components/RecipesDialog'));
const WorkflowManagerDialog = lazy(() => import('./components/WorkflowManagerDialog'));
const ToolSearchModePanel = lazy(() => import('./components/settings/ToolSearchModePanel'));
const SideChat = lazy(() => import('./components/SideChat'));
const PaneWorkspace = lazy(() => import('./components/PaneWorkspace'));
const UltraplanPanel = lazy(() => import('./components/UltraplanPanel'));
const RemoteFolderDialog = lazy(() => import('./components/RemoteFolderDialog'));
const VoiceInputPanel = lazy(() => import('./components/voiceInput'));
const SettingsSearch = lazy(() => import('./components/settings/SettingsSearch'));
const InitDialog = lazy(() => import('./components/InitDialog'));
const LspStatusSection = lazy(() => import('./components/LspStatusSection'));
const TimelineNav = lazy(() => import('./components/TimelineNav'));
const ChaptersNav = lazy(() => import('./components/ChaptersNav'));
const ForkTree = lazy(() => import('./components/ForkTree'));
const RunSetupMenu = lazy(() => import('./components/RunSetupMenu'));
const TabStrip = lazy(() => import('./components/TabStrip'));
const OnboardingDialog = lazy(() => import('./components/OnboardingDialog'));
const FeatureLessons = lazy(() => import('./components/FeatureLessons'));
const ResumePickerDialog = lazy(() => import('./components/ResumePickerDialog'));
const FallbackModelsDialog = lazy(() => import('./components/FallbackModelsDialog'));
const IDEManagerDialog = lazy(() => import('./components/IDEManagerDialog'));
import { applyFileBindings, bindingsForAction, loadBindings, matchShortcut, SHORTCUTS, shortcutSignature } from './services/shortcuts';
import { resolveSlashAvailability, slashCommandUsage } from './services/slashCommands';
import { createPluginSlashCommand } from './services/pluginSlashCommands';
import type { PluginSlashCommandDescriptor } from './services/pluginSlashCommands';
import type { CustomCommandInfo, PermissionMode } from '@atlas/backend-adapter';
import { Menu, MenuContent, MenuItem, MenuLabel, MenuSeparator, MenuTrigger } from './ui/Menu';
import Mark, { MarkDefs } from './components/Mark';
import type { PaletteItem } from './components/Palette';
import { publishDesktopPreference, subscribeDesktopPreferences } from './desktop-surface';
import { ESCAPE_PRIORITY, hasActiveEscapeLayer, registerEscapeHandler } from './ui/escapeLayers';
import { isImeComposing } from './ui/inputModality';
import PersonalTodos from './components/PersonalTodos';
import MobileEntryPanel from './components/settings/MobileEntryPanel';
import type { StatusBarPreferences } from './pages/SettingsPage';
import type { RecipeLaunchRequest } from './components/settings/RecipeManagerPanel';
// Each navigation destination is its own renderer chunk. The initial conversation
// surface therefore does not parse the settings, automation, and workbench pages.
const ShortcutsPanel = lazy(() => import('./pages/ShortcutsPanel'));
const ScriptToolsPanel = lazy(() => import('./pages/ScriptToolsPanel'));
const TelegramPanel = lazy(() => import('./pages/TelegramPanel'));
const UsagePanel = lazy(() => import('./pages/UsagePanel'));
const PetsPanel = lazy(() => import('./pages/PetsPanel'));
const SkillsMarketPage = lazy(() => import('./pages/SkillsMarketPage'));
const LibraryPage = lazy(() => import('./pages/LibraryPage'));
const EvolutionPage = lazy(() => import('./pages/EvolutionPage'));
const MemoryPage = lazy(() => import('./pages/MemoryPage'));
const RadarPage = lazy(() => import('./pages/RadarPage'));
const AutomationPage = lazy(() => import('./pages/AutomationPage'));
const SchedulesPage = lazy(() => import('./pages/schedules/TaskManagerPage'));
const CodePage = lazy(() => import('./pages/CodePage'));
const CreatePage = lazy(() => import('./pages/CreatePage'));
const ThinkbackPage = lazy(() => import('./pages/ThinkbackPage'));
const BoardPage = lazy(() => import('./pages/BoardPage'));
const ProfilesPanel = lazy(() => import('./pages/ProfilesPanel'));
const HooksPanel = lazy(() => import('./pages/HooksPanel'));
const AgentsPage = lazy(() => import('./pages/agents/AgentsPage'));
const AgentsOverview = lazy(() => import('./pages/agents/AgentsOverview'));
const DevicesPage = lazy(() => import('./pages/DevicesPage'));
const WorkbenchPage = lazy(() => import('./pages/WorkbenchPage'));
const GroupsView = lazy(() => import('./pages/GroupsView'));
const ChannelsSettings = lazy(() => import('./pages/settings/ChannelsSettings'));
const LocalModelsSettings = lazy(() => import('./pages/settings/LocalModelsSettings'));
const NotificationsPanel = lazy(() => import('./pages/ConsolePage').then((module) => ({ default: module.NotificationsPanel })));
const PluginsPanel = lazy(() => import('./pages/ConsolePage').then((module) => ({ default: module.PluginsPanel })));
const Palette = lazy(() => import('./components/Palette'));
const Inspector = lazy(() => import('./shell/Inspector'));
const VoiceOverlay = lazy(() => import('./components/VoiceOverlay'));
const SettingsPage = lazy(() => import('./pages/SettingsPage'));
const ImportPanel = lazy(() => import('./components/ImportPanel'));
const DeepSeekImportPanel = lazy(() => import('./components/settings/DeepSeekImportPanel'));
const McpServersPanel = lazy(() => import('./components/settings/McpServersPanel'));
const ConfigTransferPanel = lazy(() => import('./components/settings/ConfigTransferPanel'));
const DiagnosticsPanel = lazy(() => import('./components/settings/DiagnosticsPanel'));
const DeveloperToolsPanel = lazy(() => import('./components/settings/DeveloperToolsPanel'));
const IntrospectionPanel = lazy(() => import('./components/settings/IntrospectionPanel'));
const AtlasIndexPanel = lazy(() => import('./components/settings/AtlasIndexPanel'));
const RecipeManagerPanel = lazy(() => import('./components/settings/RecipeManagerPanel'));
const ExtensionPackagesPanel = lazy(() => import('./components/settings/ExtensionPackagesPanel'));
const ExtensionCatalogPanel = lazy(() => import('./components/settings/ExtensionCatalogPanel'));
const AppearanceNotificationsPanel = lazy(() => import('./components/settings/AppearanceNotificationsPanel'));
const AudioDevicesPanel = lazy(() => import('./components/settings/AudioDevicesPanel'));
const StorageRetentionPanel = lazy(() => import('./components/settings/StorageRetentionPanel'));
const ResourceManagerPanel = lazy(() => import('./components/settings/ResourceManagerPanel'));
const FeedbackTicketsPanel = lazy(() => import('./components/feedback/FeedbackTicketsPanel'));
const PluginUiPanel = lazy(() => import('./components/plugins/PluginUiPanel'));
const WorkspaceSecurityPanel = lazy(() => import('./components/settings/WorkspaceSecurityPanel'));
const ConversationModelSettings = lazy(() => import('./components/settings/ConversationModelSettings'));
const ConversationMemoryPanel = lazy(() => import('./components/ConversationMemoryPanel'));
const U4SettingsPanel = lazy(() => import('./components/settings/U4SettingsPanel'));
const SettingsProposalCards = lazy(() => import('./components/SettingsProposalCards'));
const CustomCommandsPanel = lazy(() => import('./components/settings/CustomCommandsPanel'));
const RunLimitsPanel = lazy(() => import('./components/settings/RunLimitsPanel'));
const PlatformSettingsPanel = lazy(() => import('./components/settings/PlatformSettingsPanel'));
const BackgroundTasksPanel = lazy(() => import('./components/settings/BackgroundTasksPanel'));
const SettingsIntegrationsPanel = lazy(() => import('./components/settings/SettingsIntegrationsPanel'));
const NetworkSettingsPanel = lazy(() => import('./components/settings/NetworkSettingsPanel'));
const WebSearchSettingsPanel = lazy(() => import('./components/settings/WebSearchSettingsPanel'));
const MainConfigPanel = lazy(() => import('./components/settings/MainConfigPanel'));
const ExpertModePanel = lazy(() => import('./components/settings/ExpertModePanel'));
const ExpertModeBadge = lazy(() => import('./components/settings/ExpertModePanel').then((module) => ({ default: module.ExpertModeBadge })));
const OutputStyleSettingsPanel = lazy(() => import('./components/settings/OutputStyleSettingsPanel'));
const McpResourcesPanel = lazy(() => import('./components/settings/McpResourcesPanel'));
const LocalModelsPanel = lazy(() => import('./components/settings/LocalModelsPanel'));
const DesktopTeachPanel = lazy(() => import('./components/settings/DesktopTeachPanel'));
const DesktopTeachOverlay = lazy(() => import('./components/settings/DesktopTeachPanel').then((module) => ({ default: module.DesktopTeachOverlay })));
const SecretsPanel = lazy(() => import('./components/settings/SecretsPanel'));
const LinearIntegrationPanel = lazy(() => import('./components/settings/LinearIntegrationPanel'));
const ConnectorDirectory = lazy(() => import('./components/settings/ConnectorDirectory'));
const OPEN_EXPERT_SETTINGS = 'atlas:open-expert-settings';
import Sidebar, { MORE_NAV, NAV, type SidebarZoom, type View } from './shell/Sidebar';
import Layout, { DEFAULT_LEFT_WIDTH, DEFAULT_RIGHT_WIDTH, readLayoutState, type LayoutState } from './shell/Layout';
import AtmosphereSky from './shell/AtmosphereSky';
import type { ActiveTaskKind } from './shell/SessionList';
import { routeAtlasNavigate } from './shell/SessionList';
import { useGlobalShortcuts } from './hooks/useShortcuts';
/**
 * 计划任务页是独立视图。`View` 联合类型住在只读的 Sidebar.tsx 里，这里不
 * 改它，只在 App 内部拓宽一个值；命令面板给这个视图提供入口。
 */
const SCHEDULES_VIEW = 'schedules' as unknown as View;
import UserSidebarPage, { readUserSidebarPages, USER_SIDEBAR_PAGES_KEY, type UserSidebarPageDefinition } from './pages/UserSidebarPage';
import HomeView, { type Suggestion } from './shell/HomeView';
import type { InspectorTab } from './shell/Inspector';
import type { PickedElement } from './shell/panels/BrowserPanel';
import { THEMES, applyStoredTheme, clearCustomTheme, initialTheme, nextTheme, themeInfo, type Theme } from './shell/themes';

import { api, relativeTime } from './services/api';
import { isReadyComponent, probeBackendHealth, WebConnectionSupervisor } from './services/webConnection';
import { extractMemoryMarkers } from './services/memoryMarkers';
import { filterSafeSuggestions } from './services/suggestionSafety';
import { TimelineProjection, projectMessageDeltaText } from './components/timelineProjection';
import { shouldSuggestSkillExtraction } from './services/skillExtraction';
const ComputerEdgeBar = lazy(() => import('./components/x2').then((module) => ({ default: module.ComputerEdgeBar })));
import UpdateBanner from './components/UpdateBanner';
import { BUILTIN_DIAGNOSTICS_SLOT, installBuiltinSlots } from './slots/builtinSlots';
import { declareSlot, registerSlot } from './slots/SlotRegistry';
import { SlotOutlet } from './slots/SlotOutlet';
import { Button } from './ui/Button';
import { Dialog } from './ui/Dialog';
import { Tip, TooltipProvider } from './ui/Tooltip';
import { cn } from './ui/cn';
import { cleanSearchSnippet, rankSearchHits, searchHitRoleLabel } from './services/searchHits';
import ComputerLivePreview from './components/x2/ComputerLivePreview';
import ErrorBoundary from './components/ErrorBoundary';
import BlockLoading from './components/BlockLoading';
import Toaster, { useToastQueue, type ToastLevel } from './components/Toaster';
const ScreenRecorderDialog = lazy(() => import('./components/ScreenRecorderDialog'));

type SheetPane = 'atlasIndex' | 'models' | 'advanced' | 'usage' | 'limits' | 'profiles' | 'hooks' | 'tools' | 'telegram' | 'mobile' | 'channels' | 'devices' | 'localModels' | 'shortcuts' | 'appearance' | 'u4' | 'plugins' | 'pluginUi' | 'mcp' | 'skills' | 'recipes' | 'extensions' | 'transfer' | 'diagnostics' | 'resources' | 'feedback' | 'developer' | 'introspection' | 'security' | 'commands' | 'platform' | 'integrations' | 'network' | 'webSearch' | 'expert' | 'mainConfig' | 'storage' | 'memories' | 'teach' | 'secrets' | 'pets';
type MemoryMarkerDraft = { text: string; path: string; session?: string; ref?: string };

const SETTINGS_NAV: Array<[SheetPane, string, typeof Bell, string]> = localizeTable([
  ['atlasIndex', 'Atlas 索引', ListTree, 'atlas index catalog map inventory 索引 总览 目录 清单 全部 功能 设置 页面 路由 服务 工具 事件 技能 配置 模型 能力'],
  ['models', '模型与服务', SlidersHorizontal, 'provider 模型 model 默认模型 主模型备用链 fallback API key 密钥 reasoning 推理 连接 base URL endpoint 服务商提供商 API 地址 用户名 顾问子代理模型 subagent status bar 状态栏'],
  ['secrets', '密钥库', Lock, 'secrets 密钥 keyring credential handle token'],
  ['teach', '桌面教学', Monitor, 'teach 录制 桌面 操作 教学 技能 skill'],
  ['mainConfig', '主体配置', FileCog, 'atlas.toml config 配置 文件 user-settings 界面设置 当前生效 备份 恢复 编辑'],
  ['expert', '专家模式', Zap, 'expert 专家 模式 切换 覆盖 overlay 额外配置 附加说明 提示词 技能 插件 工具 MCP 同步 仓库 安装 卸载'],
  ['network', '模型网络', Server, 'proxy 代理 CA certificate certificate authority 网络 HTTPS TLS'],
  ['webSearch', '网页搜索', Search, 'web search 搜索 provider 提供方 DeepSeek 服务端搜索 Search API 自动选择 模型路由 endpoint base url 引用 snippet 摘要'],
  ['security', '工作区安全', ShieldCheck, 'workspace trust 信任 sandbox 沙箱 network permission 权限 rules AGENTS CLAUDE 执行权限 文件写入 网络访问 命令 Docker 容器 隔离会话 当前会话模型 凭据'],
  ['channels', 'Gateway 与渠道账号', Radio, 'gateway channel 渠道 账号 bot token access policy dm group pairing allowlist 发送者 策略 配对 私聊 群聊 允许名单'],
  ['localModels', '本地模型', Cpu, 'local 本地模型'],
  ['advanced', '高级', Settings, 'compression 压缩 高级'],
  ['u4', '会话与顾问', UserCog, '顾问 advisor 顾问模型 默认顾问模型 会话预设 preset 预设 工作目录 模型 推理强度 技能 环境变量 ChatGPT 导入 历史 手机推送 mobile push channel chat id completion approval failure'],
  ['memories', '会话记忆', Brain, 'memory 记忆 会话记忆 读取 生成 记忆库 自动记忆'],
  ['usage', '账户与用量', Gauge, 'usage token cost account quota balance 费用 预算 账户 配额 余额 个人资料 profile'],
  ['limits', '运行限制', Gauge, 'run limits max turns 轮数 token budget cost limit 费用上限'],
  ['profiles', '角色', UserCog, 'profile 角色 agent'],
  ['hooks', 'Hooks', Webhook, 'hook 事件'],
  ['commands', '自定义命令', BookMarked, 'slash command 命令 prompt 参数'],
  ['tools', '脚本工具', Wrench, 'script tool 工具'],
  ['telegram', '手机远程', Smartphone, 'telegram remote 手机 远程'],
  ['devices', '设备', Monitor, 'device remote pairing 设备 配对 二维码 扫码 注册 可信 在线 凭据 token 轮换 撤销 DM 私信 审批 指令 结果'],
  ['pets', '桌宠与宠物', Sparkles, 'pet 桌宠 overlay hatch 孵化 宠物市场 安装 切换 移除'],
  ['shortcuts', '快捷键', Keyboard, 'shortcut keybinding 快捷键 按键 全局快捷键 语音快捷键 截图 按住说话'],
  ['appearance', '外观、字号、语音与通知', Sun, 'appearance theme font font size typography notification desktop toast quiet hours sound voice language UI language interface size font family monospace Vim theme color dark light system screenshot notifications sound focus mode quiet hours quiet start quiet end notification permission pinned summary sidebar read aloud voice rate microphone wake word auto send 外观 主题 字体 字号 界面语言 界面字号 界面字体 等宽字体 Vim 配色 深色 浅色 跟随系统 通知 桌面通知 系统提示音 专注模式 静默时段 静默开始时间 静默结束时间 权限 置顶任务摘要 侧边栏 自动朗读 语速 麦克风 唤醒词 自动发送'],
  ['plugins', '插件与导入', Puzzle, 'plugin import 插件 导入 Claude Codex'],
  ['pluginUi', '插件页面', Puzzle, 'plugin ui surface 插件 页面 面板 ui.surfaces 侧面板'],
  ['skills', 'Skills', BookMarked, 'skill 技能 安全发现'],
  ['mcp', 'MCP 服务', Server, 'mcp server tool 服务'],
  ['recipes', '配方', BookMarked, 'recipe template 参数化 配方'],
  ['extensions', '扩展目录与来源', Puzzle, 'extension package registry catalog 扩展 包 目录 来源'],
  ['transfer', '配置导入导出', Download, 'settings config export import backup 配置 导入 导出 备份'],
  ['diagnostics', '诊断', ShieldCheck, 'diagnostics health config errors 诊断 健康 配置 错误'],
  ['resources', '资源管理器', Cpu, 'resources cpu memory process tree 资源 管理器 进程 CPU 内存 插件 子进程'],
  ['feedback', '反馈工单', MessageSquareX, 'feedback ticket issue 反馈 工单 缺陷 建议 附件 状态 待处理 处理中 已解决 已关闭'],
  ['developer', '开发者工具', Code2, 'developer tools devtools debug heap trace 开发者工具 调试 堆快照 性能追踪'],
  ['introspection', '运行时自省', ScanSearch, 'introspect inspect provider 自省 内省 服务图谱 接口面 工具面 事件契约 上下文压力 就绪度 运行时 只读查询 遮挡路由 shadowed'],
  ['storage', '存储与保留', HardDrive, 'storage disk cache retention data clear 存储 占用 保留期限 清理'],
  ['platform', '平台集成', Laptop, 'desktop platform global shortcut hotkey always on top VS Code JetBrains deep link'],
  ['integrations', '任务与集成', GitBranchPlus, 'github pull request Slack Linear cloud tasks automation'],
]);

/* Five scannable groups for the settings rail. Every pane keeps its single home here;
   a search query bypasses the grouping and lists matches flat so nothing is hidden. */
const SETTINGS_GROUPS: Array<[string, SheetPane[]]> = localizeTable([
  ['总览', ['atlasIndex']],
  ['模型与能力', ['models', 'localModels', 'secrets', 'network', 'advanced', 'u4', 'memories', 'usage', 'limits', 'profiles']],
  ['外观与交互', ['appearance', 'shortcuts', 'pets', 'teach']],
  ['工具与扩展', ['mcp', 'skills', 'plugins', 'pluginUi', 'hooks', 'tools', 'commands', 'recipes', 'extensions', 'expert', 'integrations', 'channels', 'telegram', 'devices']],
  ['安全与系统', ['security', 'diagnostics', 'resources', 'feedback', 'developer', 'introspection', 'storage', 'transfer', 'mainConfig', 'platform']],
]);

const TERMINAL = ['completed', 'failed', 'cancelled'];
const RUN_LABEL: Record<string, string> = localizeTable({ running: '正在处理', planning: '正在规划', queued: '排队中', paused: '已暂停', waiting: '等你确认', waiting_approval: '等你确认', completed: '已完成', failed: '出错了', cancelled: '已中断' });
const HOME_MODES: ComposerMode[] = localizeTable([
  { id: 'chat', label: t("对话"), icon: MessageCircle },
  { id: 'image', label: t("图像"), icon: ImageIcon },
  { id: 'voice', label: t("语音通话"), icon: AudioLines },
]);
const PERMISSION: Record<PermissionMode, { label: string; hint: string }> = localizeTable({
  full_access: { label: t("完全访问"), hint: t("Atlas 直接读写文件、运行命令（默认）") },
  ask_each: { label: t("每步确认"), hint: t("每次调用工具前都先问你") },
  ask_writes: { label: t("改前问我"), hint: t("改文件、运行命令前先问你") },
  auto_file: { label: t("自动改文件"), hint: t("文件编辑自动进行，命令和 MCP 写操作前先问你") },
  plan: { label: t("计划模式"), hint: t("只读探索并先提交计划，批准后再执行") },
  read_only: { label: t("只读"), hint: t("只能查看，不能改任何东西") },
});
const EFFORT_LABEL: Record<string, string> = localizeTable({ off: '关闭', minimal: '最低', low: '低', medium: '中', high: '高' });
const PROVIDER_USAGE_URL: Record<string, { label: string; url: string }> = localizeTable({
  anthropic: { label: t("Anthropic 用量与账单"), url: 'https://platform.claude.com/usage' },
  openai: { label: t("OpenAI 用量与账单"), url: 'https://platform.openai.com/usage' },
  deepseek: { label: t("DeepSeek 账户用量"), url: 'https://platform.deepseek.com/usage' },
  google: { label: t("Google AI Studio 账户"), url: 'https://aistudio.google.com/' },
  gemini: { label: t("Google AI Studio 账户"), url: 'https://aistudio.google.com/' },
  mistral: { label: t("Mistral 用量与账单"), url: 'https://console.mistral.ai/usage/' },
});
/** Shift+Tab 和 /permissions 共用的切换顺序；read_only 不在循环里，只能从菜单选。 */
const PERMISSION_CYCLE: PermissionMode[] = ['ask_each', 'ask_writes', 'auto_file', 'plan', 'full_access'];
function parseRecentScreenshotCache(value: unknown): { capturedAt: number; items: string[] } | null {
  if (!value || typeof value !== 'object') return null;
  const row = value as { capturedAt?: unknown; items?: unknown };
  if (typeof row.capturedAt !== 'number' || !Array.isArray(row.items)) return null;
  return { capturedAt: row.capturedAt, items: row.items.filter((item): item is string => typeof item === 'string') };
}
const imageFileFromDataUrl = (dataUrl: string, name: string): File => {
  const comma = dataUrl.indexOf(',');
  const mime = /^data:([^;,]+)/.exec(dataUrl.slice(0, comma))?.[1] || 'image/png';
  const binary = atob(dataUrl.slice(comma + 1));
  const bytes = new Uint8Array(new ArrayBuffer(binary.length));
  for (let index = 0; index < binary.length; index++) bytes[index] = binary.charCodeAt(index);
  return new File([bytes.buffer as ArrayBuffer], name, { type: mime });
};
const base64FromBytes = (bytes: Uint8Array): string => {
  let binary = '';
  for (let offset = 0; offset < bytes.length; offset += 0x8000) binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  return btoa(binary);
};
const writeDraft = (conversationId: string, text: string) => {
  try {
    const existing = readComposerDraft(localStorage, conversationId);
    writeComposerDraft(localStorage, conversationId, text ? { ...existing, text } : { text: '', mentions: [], attachments: [] });
  } catch { /* storage unavailable */ }
};
const pref = (key: string) => { try { return localStorage.getItem(`atlas.preference.${key}`); } catch { return null; } };
const setPref = (key: string, value: string) => { publishDesktopPreference(`atlas.preference.${key}`, pref(key), value); };
const WINDOW_TITLE_FIELDS = ['conversation', 'model', 'workspace', 'status'] as const;
type WindowTitleField = typeof WINDOW_TITLE_FIELDS[number];
const DEFAULT_WINDOW_TITLE_FIELDS: WindowTitleField[] = ['conversation', 'status'];
const readWindowTitleFields = (): WindowTitleField[] => {
  const saved = pref('window-title-fields');
  if (saved === null) return [...DEFAULT_WINDOW_TITLE_FIELDS];
  return saved.split(',').filter((value): value is WindowTitleField => WINDOW_TITLE_FIELDS.includes(value as WindowTitleField));
};
const STATUS_BAR_KEYS: Array<keyof StatusBarPreferences> = ['model', 'reasoning', 'context', 'tokens', 'cost', 'git', 'permission', 'processes'];
const readStatusBarPreferences = (): StatusBarPreferences => {
  let saved: Partial<StatusBarPreferences> = {};
  try { saved = JSON.parse(pref('statusbar') ?? '{}') as Partial<StatusBarPreferences>; } catch { /* use defaults */ }
  return Object.fromEntries(STATUS_BAR_KEYS.map((key) => [key, typeof saved[key] === 'boolean' ? saved[key] : true])) as StatusBarPreferences;
};

// -- 根组件窄订阅支撑：把高频 runs/events 隔在小组件边界内 --
const EMPTY_EVENTS: AgentEvent[] = [];
const EMPTY_MESSAGES: HistoryMessage[] = [];
type AtlasSnapshot = ReturnType<typeof useAtlasStore.getState>;

interface ActiveRunMeta {
  readonly id: string;
  readonly conversationId: string;
  readonly status: AgentRunStatus | null;
  readonly phase: AgentRunPhase | null;
  readonly background: boolean;
  readonly eventsTruncated: boolean;
  readonly title: string;
  readonly startedAt: string;
}
const EMPTY_RUN_META: ActiveRunMeta = {
  id: '', conversationId: '', status: null, phase: null, background: false,
  eventsTruncated: false, title: '', startedAt: '',
};

function selectActiveRun(state: AtlasSnapshot): AgentRun | undefined {
  return state.runs.find((run) => run.id === state.activeRunId);
}

/** 活跃运行的离散元信息：流式 delta 只改 events，不会触发根组件重渲染。 */
function useActiveRunMeta(): ActiveRunMeta {
  return useAtlasStore(useShallow((state) => {
    const run = selectActiveRun(state);
    if (!run) return EMPTY_RUN_META;
    return {
      id: run.id, conversationId: run.conversationId, status: run.status, phase: run.phase ?? null,
      background: Boolean(run.background), eventsTruncated: Boolean(run.eventsTruncated),
      title: run.title, startedAt: run.startedAt,
    };
  }));
}

/** 所有运行节点的轻量快照：签名只含状态/会话/标题，delta 不改变签名。 */
function useRunsSnapshot(): AgentRun[] {
  const signature = useAtlasStore((state) => {
    let text = '';
    for (const run of state.runs) text += `${run.id}\u0001${run.status}\u0001${run.conversationId}\u0001${run.background ? 1 : 0}\u0001${run.title}\n`;
    return text;
  });
  return useMemo(() => useAtlasStore.getState().runs, [signature]);
}

function useConversationMessages(): HistoryMessage[] {
  return useAtlasStore((state) => state.conversationMessages[state.activeConversationId] ?? EMPTY_MESSAGES);
}

function useRunStartedContent(runId: string): string {
  return useAtlasStore((state) => {
    if (!runId) return '';
    const run = state.runs.find((item) => item.id === runId);
    if (!run) return '';
    for (let index = run.events.length - 1; index >= 0; index--) {
      if (run.events[index].type === 'run.started') return String(run.events[index].data.content ?? '');
    }
    return '';
  });
}

/** 最新的 run.usage 事件数据（对象引用稳定，只有新的用量事件才触发重渲染）。 */
function useLatestUsage(): Record<string, unknown> | null {
  return useAtlasStore((state) => {
    const run = selectActiveRun(state);
    if (!run) return null;
    for (let index = run.events.length - 1; index >= 0; index--) {
      if (run.events[index].type === 'run.usage') return run.events[index].data;
    }
    return null;
  });
}

function useRateFailure(): Record<string, unknown> | null {
  return useAtlasStore((state) => {
    const run = selectActiveRun(state);
    if (!run) return null;
    for (let index = run.events.length - 1; index >= 0; index--) {
      const event = run.events[index];
      if (event.type !== 'run.failed') continue;
      if (['rate_limit', 'billing'].includes(String(event.data.category)) || event.data.reason === 'rate_limit'
        || /rate.?limit|quota|额度|限流|429|余额/i.test(String(event.data.detail ?? ''))) return event.data;
    }
    return null;
  });
}

function usePlanSummary(): { total: number; completed: number } {
  return useAtlasStore(useShallow((state) => {
    const run = selectActiveRun(state);
    if (!run) return { total: 0, completed: 0 };
    for (let index = run.events.length - 1; index >= 0; index--) {
      const event = run.events[index];
      if (event.type !== 'run.plan.updated') continue;
      const plan = event.data.plan as { subtasks?: unknown[] } | undefined;
      const steps = Array.isArray(plan?.subtasks)
        ? plan!.subtasks.filter((step): step is { status?: string } => Boolean(step) && typeof step === 'object') : [];
      return { total: steps.length, completed: steps.filter((step) => step.status === 'completed').length };
    }
    return { total: 0, completed: 0 };
  }));
}

function useFocusWorkSummary(): string {
  return useAtlasStore((state) => {
    const run = selectActiveRun(state);
    if (!run || TERMINAL.includes(run.status)) return t("工作摘要 · 最近一轮已完成");
    let statusText = '';
    let nodeName = '';
    for (let index = run.events.length - 1; index >= 0; index--) {
      const event = run.events[index];
      if (!statusText && event.type === 'run.status' && typeof event.data.text === 'string') statusText = event.data.text;
      if (!nodeName && event.type === 'tool.started') nodeName = String(event.data.name ?? '');
      if (statusText || nodeName) break;
    }
    return t(`正在工作${statusText ? ` · ${statusText}` : nodeName ? ` · ${nodeName}` : ' · 正在处理当前请求'}`);
  });
}

function useLastEventType(): string {
  return useAtlasStore((state) => {
    const run = selectActiveRun(state);
    return run?.events.at(-1)?.type ?? '';
  });
}

function useHasActiveEvents(): boolean {
  return useAtlasStore((state) => Boolean(selectActiveRun(state)?.events.length));
}

/** 运行输出里出现过的本机地址；结果数组按元素比较，未变化时不会触发重渲染。 */
function useLocalUrls(): string[] {
  return useAtlasStore(useShallow((state) => {
    const run = selectActiveRun(state);
    if (!run) return [];
    const found: string[] = [];
    for (let index = run.events.length - 1; index >= 0 && found.length < 5; index--) {
      const event = run.events[index];
      const text = [event.data.text, event.data.content, event.data.result, event.data.execution && JSON.stringify(event.data.execution)]
        .filter((value) => typeof value === 'string').join(' ');
      for (const match of text.matchAll(/https?:\/\/(?:localhost|127\.0\.0\.1|\[::1\])(?::\d+)?(?:\/[^\s'"`<>)\]]*)?/g)) {
        const url = match[0].replace(/[.,;:，。]+$/, '');
        if (!found.includes(url)) found.push(url);
      }
    }
    return found;
  }));
}

/** 每轮首个用户消息 / 任务清单：按运行对象缓存，delta 不会重建数组。 */
type TodoSource = { runId: string; revision: number; todos: NonNullable<ReturnType<typeof latestTodos>>['todos'] };
const todoSummaryCache = new WeakMap<AgentRun, TodoSource | null>();
function todoSummary(run: AgentRun): TodoSource | null {
  if (todoSummaryCache.has(run)) return todoSummaryCache.get(run) ?? null;
  const found = latestTodos(run.events);
  const summary = found?.todos.length ? { runId: run.id, revision: found.revision, todos: found.todos } : null;
  todoSummaryCache.set(run, summary);
  return summary;
}
function useTodoSource() {
  return useAtlasStore((state) => {
    const active = selectActiveRun(state);
    const own = active ? todoSummary(active) : null;
    if (own) return own;
    for (let index = state.runs.length - 1; index >= 0; index--) {
      const run = state.runs[index];
      if (run.conversationId !== state.activeConversationId || run.id === active?.id) continue;
      const found = todoSummary(run);
      if (found) return found;
    }
    return null;
  });
}

/** O(n) 审批待办扫描；原实现是 filter + some 的 O(n²)，在 2000 事件上限下会卡住流式渲染。 */
function pendingApprovalsFast(events: readonly AgentEvent[]): AgentEvent[] {
  const respondedIds = new Set<string>();
  const respondedApprovalIds = new Set<string>();
  for (const event of events) {
    if (event.type !== 'approval.responded') continue;
    if (typeof event.data.event_id === 'string') respondedIds.add(event.data.event_id);
    if (typeof event.data.approval_id === 'string' && event.data.approval_id) respondedApprovalIds.add(event.data.approval_id);
  }
  const pending: AgentEvent[] = [];
  for (const event of events) {
    if (event.type !== 'approval.required' || respondedIds.has(event.id)) continue;
    const approvalId = typeof event.data.approval_id === 'string' ? event.data.approval_id : '';
    if (approvalId && respondedApprovalIds.has(approvalId)) continue;
    pending.push(event);
  }
  return pending;
}

/** 只在事件边界内订阅：根 App 不再因每次流式 delta 重渲染。 */
function ActiveRunBoundary({ children }: { children: (run: AgentRun | undefined, events: AgentEvent[]) => ReactNode }) {
  const run = useAtlasStore(selectActiveRun);
  return <>{children(run, run?.events ?? EMPTY_EVENTS)}</>;
}

function useActiveRunEvents(): { run: AgentRun | undefined; events: AgentEvent[] } {
  const run = useAtlasStore(selectActiveRun);
  return { run, events: run?.events ?? EMPTY_EVENTS };
}

/** 流式朗读：随 delta 消费事件，但只重渲染自己，不拖累根树。 */
function ReadAloudStream({ voiceOutput, voiceOpen, speechRate, speechVoice, speechVoices, onError }: {
  voiceOutput: boolean; voiceOpen: boolean; speechRate: number; speechVoice: string; speechVoices: SpeechSynthesisVoice[];
  onError: (message: string, level?: ToastLevel) => void;
}) {
  const { run, events } = useActiveRunEvents();
  const spokenSequenceRef = useRef(0);
  const spokenRunRef = useRef('');
  const speechBufferRef = useRef('');
  useEffect(() => {
    if (spokenRunRef.current !== run?.id) {
      spokenRunRef.current = run?.id ?? '';
      spokenSequenceRef.current = run && voiceOutput && !voiceOpen ? 0 : run?.lastEventSequence ?? 0;
      speechBufferRef.current = '';
    }
    const speaking = voiceOutput && !voiceOpen && 'speechSynthesis' in window;
    if (!speaking) speechBufferRef.current = '';
    for (const event of events) {
      if (event.sequence <= spokenSequenceRef.current) continue;
      spokenSequenceRef.current = event.sequence;
      if (!speaking) continue;
      if (event.type === 'message.delta') {
        speechBufferRef.current += String(event.data.content ?? '');
        const punctuation = /[。！？.!?；;\n]/;
        while (punctuation.test(speechBufferRef.current)) {
          const boundary = speechBufferRef.current.search(punctuation);
          const phrase = speechBufferRef.current.slice(0, boundary + 1).trim();
          speechBufferRef.current = speechBufferRef.current.slice(boundary + 1);
          if (phrase) void speakRouted(phrase, { voice: speechVoice, rate: speechRate, onError });
        }
      } else if (event.type === 'run.completed') {
        const remainder = speechBufferRef.current.trim();
        if (remainder) void speakRouted(remainder, { voice: speechVoice, rate: speechRate, onError });
        speechBufferRef.current = '';
      } else if (['run.failed', 'run.cancelled'].includes(event.type)) {
        speechBufferRef.current = '';
        cancelRoutedSpeech();
      }
    }
  }, [events, run, voiceOutput, voiceOpen, speechRate, speechVoice, speechVoices, onError]);
  return null;
}

/** 时间线导航自己消费事件，App 只传稳定的历史与 ref。 */
function LiveTimelineNav({ threadRef, resetKey, history }: {
  threadRef: React.RefObject<HTMLDivElement>; resetKey: string;
  history: HistoryMessage[];
}) {
  const { run, events } = useActiveRunEvents();
  const projectionRef = useRef<{ runId: string; projection: TimelineProjection } | null>(null);
  const items = useMemo(() => {
    const runId = run?.id ?? '';
    if (projectionRef.current?.runId !== runId) projectionRef.current = { runId, projection: new TimelineProjection() };
    return projectionRef.current.projection.project(events);
  }, [events, run?.id]);
  return <TimelineNav threadRef={threadRef} resetKey={resetKey} history={history} items={items} />;
}

/** 有待审批时显示审批坞，否则显示输入框；订阅被隔离在这一层。 */
function ApprovalDockGate({ children, store }: { children: ReactNode; store: AtlasSnapshot }) {
  const { events } = useActiveRunEvents();
  const approvals = useMemo(() => pendingApprovalsFast(events), [events]);
  return approvals.length ? <PendingApprovalDock events={events} store={store} /> : <>{children}</>;
}

/** 一次性读取当前运行事件（用于用户触发的命令处理，不建立订阅）。 */
function currentRunEvents(): AgentEvent[] {
  const state = useAtlasStore.getState();
  return state.runs.find((run) => run.id === state.activeRunId)?.events ?? EMPTY_EVENTS;
}

/** 当前回复文本：优先 message.completed 的完整内容，否则拼接流式 delta。 */
function replyFromEvents(events: readonly AgentEvent[]): string {
  for (let index = events.length - 1; index >= 0; index--) {
    const event = events[index];
    if (event.type === 'message.completed' && event.data.content) return String(event.data.content);
  }
  return projectMessageDeltaText(events as AgentEvent[]);
}

const CONTEXT_CATEGORY_LABELS: Record<string, string> = localizeTable({
  system_prompt: '系统提示', tool_definitions: '工具定义', rules: '规则文件', skills: '技能',
  mcp: 'MCP 工具', subagent_definitions: '子 Agent', memory: '记忆', conversation: '对话内容',
  tool_results: '工具结果', files: '文件内容',
});
const numeric = (value: unknown) => typeof value === 'number' && Number.isFinite(value) ? value : 0;

/** 从最新 run.usage 派生输入框的上下文占用（不再为正则/渲染扫描全部事件）。 */
function contextUsageFromData(data: Record<string, unknown> | null): { used: number; limit: number; percent: number; estimated: boolean; categories: { id: string; label: string; tokens: number }[] } | undefined {
  if (!data) return undefined;
  const breakdown = data.context_breakdown && typeof data.context_breakdown === 'object'
    ? data.context_breakdown as Record<string, unknown> : null;
  const used = numeric(breakdown?.context_used) || numeric(data.context_tokens);
  const limit = numeric(breakdown?.context_max) || numeric(data.context_limit);
  if (!used || !limit) return undefined;
  const categories = Array.isArray(breakdown?.categories) ? (breakdown!.categories as Array<Record<string, unknown>>)
    .map((item) => ({ id: String(item.id ?? ''), label: CONTEXT_CATEGORY_LABELS[String(item.id ?? '')] ?? String(item.label ?? item.id ?? ''), tokens: numeric(item.tokens) }))
    .filter((item) => item.tokens > 0) : [];
  return { used, limit, percent: Math.min(100, Math.round(used / limit * 100)), estimated: Boolean(breakdown?.context_estimated), categories };
}

/** 输入框的“本轮读取过的文件”：提示词附件 + 工具读取路径，按元素比较避免 delta 抖动。 */
function useContextFiles(): string[] {
  return useAtlasStore(useShallow((state) => {
    const run = selectActiveRun(state);
    const prompt = run ? state.runPrompts[run.id] : undefined;
    const paths: string[] = [...(prompt?.refs?.files ?? []), ...(prompt?.files.map((file) => file.name) ?? [])];
    if (run) {
      for (const event of run.events) {
        if (event.type !== 'tool.started' && event.type !== 'tool.completed') continue;
        const data = event.data as Record<string, unknown>;
        const name = String(data.name ?? '').toLowerCase();
        if (!/(read|file|grep|glob|search)/.test(name)) continue;
        const args = (data.arguments ?? data.input) as Record<string, unknown> | undefined;
        const path = args?.path ?? args?.file_path ?? args?.file ?? args?.directory;
        if (typeof path === 'string' && path.trim()) paths.push(path);
      }
    }
    return [...new Set(paths)];
  }));
}

/** 完成一轮后是否提示把流程沉淀成技能；只在运行结束时计算一次。 */
function useSkillExtractionHint(): boolean {
  return useAtlasStore((state) => {
    const run = selectActiveRun(state);
    if (!run || run.status !== 'completed' || run.conversationId !== state.activeConversationId) return false;
    const messages = state.conversationMessages[state.activeConversationId] ?? EMPTY_MESSAGES;
    return shouldSuggestSkillExtraction(run.events, messages.filter((message) => message.role === 'user').map((message) => message.content));
  });
}

/**
 * 跨窗口 CUA 顶部提示（Electron 置顶小窗）。这里只把当前步骤整理成一段短文本，
 * 脱敏并截断后交给 preload；Web 模式没有桌面 API，静默跳过。窗口本身由主进程
 * cuaOverlay.ts 持有，focusable=false 且鼠标穿透，不抢焦点、不挡输入。
 */
const CUA_OVERLAY_TITLE_LIMIT = 120;
const CUA_OVERLAY_DETAIL_LIMIT = 300;
const CUA_REDACTION_RULES: ReadonlyArray<readonly [RegExp, string]> = [
  [/(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{8,}/gi, '$1***'],
  [/\bsk-[A-Za-z0-9_-]{8,}/g, 'sk-***'],
  [/\bgh[pousr]_[A-Za-z0-9]{8,}/g, 'ghp_***'],
  [/\bxox[abprs]-[A-Za-z0-9-]{8,}/g, 'xoxb-***'],
  [/\bAKIA[0-9A-Z]{16}\b/g, 'AKIA***'],
  [/\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret|password|passwd|authorization)(\s*[:=]\s*)[^\s,;]+/gi, '$1$2***'],
  [/([a-z][a-z0-9+.-]*:\/\/)[^/\s:@]+(?::[^/\s@]*)?@/gi, '$1***@'],
  [/\b[a-f0-9]{32,}\b/gi, '***'],
];
const CUA_EVENT_TYPES = new Set<AgentEvent['type']>([
  'computer.step', 'computer.foreground_required', 'computer.foreground_resumed', 'computer.foreground_denied',
]);

/** 步骤文本可能带路径/凭据：先脱敏，再按码点截断（不切断 emoji）。 */
function cuaOverlayText(value: string, limit: number): string {
  const redacted = CUA_REDACTION_RULES.reduce((text, [pattern, replacement]) => text.replace(pattern, replacement), value);
  const characters = Array.from(redacted.replace(/[\s\u00a0]+/g, ' ').trim());
  return characters.length > limit ? characters.slice(0, limit).join('') : characters.join('');
}

function cuaEventText(data: Record<string, unknown>, keys: readonly string[]): string {
  for (const key of keys) {
    const value = data[key];
    if (typeof value === 'string' && value.trim()) return value;
  }
  return '';
}

function cuaStepStatus(data: Record<string, unknown>): CuaOverlayStatus {
  if (data.ok === false || data.error) return 'error';
  const raw = typeof data.status === 'string' ? data.status.trim().toLowerCase() : '';
  if (['waiting', 'pending', 'confirm', 'confirming', 'required'].includes(raw)) return 'waiting';
  if (['error', 'failed', 'denied', 'cancelled', 'canceled'].includes(raw)) return 'error';
  if (['done', 'success', 'succeeded', 'ok', 'complete', 'completed'].includes(raw)) return 'done';
  return 'running';
}

/** Session/thumbnail/window metadata the PiP needs; never rendered as HTML. */
function cuaOverlayExtras(data: Record<string, unknown>, fallbackTarget = '') {
  const sessionId = cuaEventText(data, ['session_id', 'sessionId']).slice(0, 128);
  const thumbnail = cuaEventText(data, ['thumbnail', 'thumbnailDataUrl']);
  const targetWindow = cuaOverlayText(
    cuaEventText(data, ['window_title', 'windowTitle', 'target_window', 'targetWindow']) || fallbackTarget,
    CUA_OVERLAY_TITLE_LIMIT,
  );
  return {
    ...(sessionId ? { sessionId } : {}),
    ...(/^data:image\/(?:png|jpe?g|webp);base64,/i.test(thumbnail) ? { thumbnail } : {}),
    ...(targetWindow ? { targetWindow } : {}),
  };
}

/** 只读取事件里的 title/detail/action，缺字段时退回步骤摘要/目标窗口。 */
function cuaOverlayContentForEvent(event: AgentEvent): CuaOverlayContent | null {
  const data = event.data ?? {};
  if (event.type === 'computer.step') {
    return {
      title: cuaOverlayText(cuaEventText(data, ['title', 'action', 'tool']) || t("电脑操控"), CUA_OVERLAY_TITLE_LIMIT),
      detail: cuaOverlayText(cuaEventText(data, ['detail', 'target', 'summary', 'text', 'message']), CUA_OVERLAY_DETAIL_LIMIT),
      status: cuaStepStatus(data),
      ...cuaOverlayExtras(data),
    };
  }
  if (event.type === 'computer.foreground_required') {
    return {
      title: cuaOverlayText(cuaEventText(data, ['title', 'action']) || t("电脑操控等待你的确认"), CUA_OVERLAY_TITLE_LIMIT),
      detail: cuaOverlayText(cuaEventText(data, ['detail', 'reason', 'target']), CUA_OVERLAY_DETAIL_LIMIT),
      status: 'waiting',
      ...cuaOverlayExtras(data, cuaEventText(data, ['target'])),
    };
  }
  if (event.type === 'computer.foreground_resumed') {
    return {
      title: cuaOverlayText(cuaEventText(data, ['title', 'action']) || t("电脑操控继续"), CUA_OVERLAY_TITLE_LIMIT),
      detail: cuaOverlayText(cuaEventText(data, ['detail', 'reason', 'target']), CUA_OVERLAY_DETAIL_LIMIT),
      status: 'running',
      ...cuaOverlayExtras(data, cuaEventText(data, ['target'])),
    };
  }
  return null;
}

/**
 * 监听所有 run 的新事件，把最新的 CUA 步骤送到置顶小窗；run 完成/失败/取消或
 * 前台确认被拒时收起。按 run 的 lastEventSequence 增量处理，不扫描整段历史。
 */
function CuaOverlayBridge() {
  useEffect(() => {
    const desktop = typeof window === 'undefined' ? undefined : window.atlasDesktop;
    if (!desktop?.showCuaOverlay) return undefined;
    const seen = new Map<string, number>();
    let ownerRunId = '';
    const hideOverlay = () => {
      ownerRunId = '';
      desktop.hideCuaOverlay?.();
    };
    const showForEvent = (run: AgentRun, event: AgentEvent) => {
      if (event.type === 'computer.foreground_denied') { hideOverlay(); return; }
      const content = cuaOverlayContentForEvent(event);
      if (!content) return;
      ownerRunId = run.id;
      // The PiP/indicator needs the owning conversation to route a click back
      // to the right chat even when several Atlas windows are open.
      desktop.showCuaOverlay?.({
        ...content,
        conversationId: run.conversationId,
        ...(content.sessionId ? {} : { sessionId: run.id }),
      });
    };
    const handleRun = (run: AgentRun) => {
      const previous = seen.get(run.id);
      if (previous === undefined) {
        // App 启动/重连后才出现的 run：只补一次最新状态，不重放旧步骤。
        seen.set(run.id, run.lastEventSequence);
        if (!TERMINAL.includes(run.status)) {
          for (let index = run.events.length - 1; index >= 0; index--) {
            const event = run.events[index];
            if (CUA_EVENT_TYPES.has(event.type)) { showForEvent(run, event); break; }
          }
        }
        return;
      }
      if (run.lastEventSequence <= previous) return;
      const fresh: AgentEvent[] = [];
      for (let index = run.events.length - 1; index >= 0; index--) {
        const event = run.events[index];
        if (event.sequence <= previous) break;
        fresh.push(event);
      }
      for (let index = fresh.length - 1; index >= 0; index--) showForEvent(run, fresh[index]);
      seen.set(run.id, run.lastEventSequence);
    };
    const sync = (state: { runs: AgentRun[] }) => {
      for (const run of state.runs) handleRun(run);
      const liveRunIds = new Set(state.runs.map((run) => run.id));
      for (const runId of [...seen.keys()]) {
        if (liveRunIds.has(runId)) continue;
        seen.delete(runId);
        if (ownerRunId === runId) hideOverlay();
      }
      if (!ownerRunId) return;
      const owner = state.runs.find((run) => run.id === ownerRunId);
      if (!owner || TERMINAL.includes(owner.status)) hideOverlay();
    };
    sync(useAtlasStore.getState());
    const unsubscribe = useAtlasStore.subscribe(sync);
    return () => { unsubscribe(); desktop.hideCuaOverlay?.(); };
  }, []);
  return null;
}

/** X2 电脑操控条：前台确认事件与 computer_* 工具活动都在自己的订阅里计算。 */
function ComputerRunHost({ apiBaseUrl, className }: { apiBaseUrl: string; className?: string }) {
  const { run, events } = useActiveRunEvents();
  const activeConversationId = useAtlasStore((state) => state.activeConversationId);
  const foregroundEvent = useMemo(() => {
    for (let index = events.length - 1; index >= 0; index--) {
      const type = events[index].type;
      if (type === 'computer.foreground_required') return events[index];
      if (type === 'computer.foreground_resumed') return undefined;
    }
    return undefined;
  }, [events]);
  if (!run || run.conversationId !== activeConversationId) return null;
  const hasComputerTool = events.some((event) => event.type === 'tool.started'
    && String(event.data.name ?? '').startsWith('computer_'));
  const computerRunId = foregroundEvent?.runId || (hasComputerTool ? run.id : '');
  if (!computerRunId) return null;
  return <><ComputerEdgeBar apiBaseUrl={apiBaseUrl} runId={computerRunId} canPause={Boolean(foregroundEvent)} className={className} /><ComputerLivePreview runId={computerRunId} events={events} /></>;
}

/** 可见性感知定时器：页面隐藏时暂停轮询，回到前台立即补一次。 */
function startVisibleInterval(callback: () => void, intervalMs: number, options: { requireFocus?: boolean } = {}): () => void {
  let timer = 0;
  let stopped = false;
  const shouldRun = () => typeof document === 'undefined'
    || (!document.hidden && (!options.requireFocus || document.hasFocus()));
  const schedule = () => {
    timer = window.setTimeout(() => {
      if (stopped) return;
      if (shouldRun()) callback();
      schedule();
    }, intervalMs);
  };
  const wake = () => {
    if (stopped || !shouldRun()) return;
    window.clearTimeout(timer);
    callback();
    schedule();
  };
  const onVisibility = () => wake();
  document.addEventListener('visibilitychange', onVisibility);
  window.addEventListener('focus', onVisibility);
  schedule();
  return () => {
    stopped = true;
    window.clearTimeout(timer);
    document.removeEventListener('visibilitychange', onVisibility);
    window.removeEventListener('focus', onVisibility);
  };
}

/** 语言偏好或英文目录懒加载完成时重渲染壳层；壳层的 t() 没有别的重渲染来源。 */
function useLocaleRefresh(): void {
  const locale = useSyncExternalStore(subscribeLocalePreference, readLocale);
  useSyncExternalStore(subscribeLocaleCatalog, getLocaleCatalogRevision);
  useEffect(() => { document.documentElement.lang = locale; }, [locale]);
}

function AppContent() {
  // 窄选择器：只订阅这个界面真正要读的离散字段；动作函数恒定，从 getState 合入。
  // runs / conversationMessages 这种每次流式 delta 都会变的字段不再进入根订阅：
  // 它们分别由 useRunsSnapshot / useConversationMessages 与 ActiveRunBoundary 承接。
  const storeData = useAtlasStore(useShallow((state) => ({
    apiBaseUrl: state.apiBaseUrl, providerBaseUrl: state.providerBaseUrl, apiKeyConfigured: state.apiKeyConfigured,
    initOpen: state.initOpen,
    compressionModel: state.compressionModel, configLoaded: state.configLoaded, settingsBusy: state.settingsBusy,
    connectionTest: state.connectionTest, mode: state.mode, connected: state.connected, busy: state.busy, paused: state.paused,
    backendStarting: state.backendStarting, startupDetail: state.startupDetail,
    error: state.error, model: state.model, models: state.models, providers: state.providers, reasoningStages: state.reasoningStages,
    tools: state.tools, skills: state.skills, activeSkills: state.activeSkills, capabilities: state.capabilities,
    conversations: state.conversations, conversationsLoading: state.conversationsLoading,
    loadingMessagesConversationId: state.loadingMessagesConversationId, creatingConversation: state.creatingConversation,
    activeConversationId: state.activeConversationId, draftWorkspace: state.draftWorkspace, draftProjectId: state.draftProjectId,
    activeRunId: state.activeRunId, artifacts: state.artifacts, queue: state.queue, queuePaused: state.queuePaused,
    followUpMode: state.followUpMode, nextRunMode: state.nextRunMode, unread: state.unread, pinned: state.pinned,
    archived: state.archived, runPrompts: state.runPrompts, answers: state.answers, profiles: state.profiles, recipes: state.recipes,
    customCommands: state.customCommands, profileId: state.profileId, reasoningEffort: state.reasoningEffort,
    worktreeRequests: state.worktreeRequests, fileOpenRequest: state.fileOpenRequest,
  })));
  const store = useMemo(() => ({ ...useAtlasStore.getState(), ...storeData }), [storeData]);
  const storeRef = useRef(store);
  storeRef.current = store;
  // 高频状态下沉后的轻量视图：活跃运行的离散元信息 / 状态快照 / 当前会话正文。
  const activeRunMeta = useActiveRunMeta();
  const runs = useRunsSnapshot();
  const activeMessages = useConversationMessages();
  const latestUsage = useLatestUsage();
  const rateFailure = useRateFailure();
  const planSummary = usePlanSummary();
  const focusWorkSummary = useFocusWorkSummary();
  const localUrls = useLocalUrls();
  const todoSource = useTodoSource();
  const lastEventType = useLastEventType();
  const hasActiveEvents = useHasActiveEvents();
  const runStartedContent = useRunStartedContent(activeRunMeta.id);
  const contextFiles = useContextFiles();
  const skillExtractionHint = useSkillExtractionHint();
  const contextUsage = useMemo(() => contextUsageFromData(latestUsage), [latestUsage]);
  const [startupProgress, setStartupProgress] = useState<BackendStartupProgress | null>(null);
  const [pendingComponents, setPendingComponents] = useState<string[]>([]);
  const connectionRef = useRef<WebConnectionSupervisor | null>(null);
  const [view, setView] = useState<View>('home');
  const [userSidebarPages, setUserSidebarPages] = useState<UserSidebarPageDefinition[]>(readUserSidebarPages);
  const [selectedUserSidebarPageId, setSelectedUserSidebarPageId] = useState('');
  useEffect(() => { try { localStorage.setItem(USER_SIDEBAR_PAGES_KEY, JSON.stringify(userSidebarPages)); } catch { /* local page storage unavailable */ } }, [userSidebarPages]);
  const [windowFileDrop, setWindowFileDrop] = useState(false);
  // 拖入过程中浏览器可能只暴露 items，先把数量记下来，松开/离开时清空。
  const [windowFileDropCount, setWindowFileDropCount] = useState(0);
  const [inspectorOpen, setInspectorOpen] = useState(() => pref('canvas') === 'true');
  const [focusMode, setFocusMode] = useState(() => pref('focus-mode') === 'true');
  const [tuiFullscreen, setTuiFullscreen] = useState(() => {
    const nextMode = pref('tui-mode-next');
    return nextMode ? nextMode === 'compact' : pref('tui-fullscreen') === 'true';
  });
  const [scrollSpeedOpen, setScrollSpeedOpen] = useState(false);
  const [scrollSpeed, setScrollSpeed] = useState(() => {
    const value = Number(pref('scroll-speed'));
    return Number.isFinite(value) && value >= 0.25 && value <= 3 ? value : 1;
  });
  const [windowTitleOpen, setWindowTitleOpen] = useState(false);
  const [windowTitleFields, setWindowTitleFields] = useState<WindowTitleField[]>(readWindowTitleFields);
  const [daybreakEnabled, setDaybreakEnabled] = useState(() => pref('daybreak') === 'true');
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('artifacts');
  const [previewFile, setPreviewFile] = useState('');
  const [fullScreenDiff, setFullScreenDiff] = useState(false);
  const [theme, setTheme] = useState<Theme>(() => initialTheme());
  useEffect(() => { saveLocale(readLocale()); }, []);
  useLocaleRefresh();
  useEffect(() => {
    const saved = (() => { try { return localStorage.getItem('atlas.code-theme') || 'auto'; } catch { return 'auto'; } })();
    document.documentElement.dataset.codeTheme = saved === 'auto' ? (theme === 'dark' ? 'dark-vivid' : 'light-soft') : saved;
  }, [theme]);
  useEffect(() => {
    const query = window.matchMedia('(prefers-color-scheme: dark)');
    const update = () => { if (pref('theme-mode') === 'system') setTheme(query.matches ? 'dark' : 'light'); };
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);
  const [sideMini, setSideMini] = useState(() => pref('sidebar-mini') === 'true');
  const [layoutState, setLayoutState] = useState<LayoutState>(() => readLayoutState());
  const updateLayout = (patch: Partial<LayoutState>) => setLayoutState((current) => ({ ...current, ...patch }));
  const [sidebarZoom, setSidebarZoom] = useState<SidebarZoom>(() => {
    const saved = pref('sidebar-zoom');
    return saved === 'compact' || saved === 'wide' ? saved : 'default';
  });
  // Narrow windows collapse the sidebar to icons without touching the saved preference.
  const [narrow, setNarrow] = useState(() => window.matchMedia('(max-width: 900px)').matches);
  const [expandNarrowSidebar, setExpandNarrowSidebar] = useState(false);
  useEffect(() => {
    const query = window.matchMedia('(max-width: 900px)');
    const update = () => setNarrow(query.matches);
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);
  const [sheet, setSheet] = useState<SheetPane | null>(null);
  const settingsOpen = sheet !== null;
  useEffect(() => {
    if (settingsOpen) return registerEscapeHandler('app:settings', ESCAPE_PRIORITY.overlay, () => setSheet(null));
  }, [settingsOpen]);
  const [petHatchOnOpen, setPetHatchOnOpen] = useState(false);
  useEffect(() => { if (sheet !== 'pets') setPetHatchOnOpen(false); }, [sheet]);
  const [settingsQuery, setSettingsQuery] = useState('');
  const [settingsSearchOpen, setSettingsSearchOpen] = useState(false);
  const focusSettingsItem = useCallback((item: { pane: string; title: string; description?: string }) => {
    setSheet(item.pane as SheetPane);
    setSettingsQuery('');
    window.setTimeout(() => {
      const root = settingsContentRef.current;
      if (!root) return;
      const needles = [item.title, item.description ?? ''].filter(Boolean).map((value) => value.toLocaleLowerCase());
      const control = Array.from(root.querySelectorAll<HTMLElement>('input:not([type="hidden"]), select, textarea, button, [role="switch"], [role="checkbox"]')).find((element) => {
        const row = element.closest<HTMLElement>('[data-setting-row]');
        const text = (element.getAttribute('aria-label') || row?.dataset.settingLabel || element.closest('label')?.textContent || element.textContent || '').replace(/\s+/g, ' ').toLocaleLowerCase();
        return needles.some((needle) => needle && text.includes(needle));
      });
      if (!control) return;
      control.scrollIntoView({ block: 'center', behavior: 'smooth' });
      const prior = control.style.boxShadow;
      control.style.boxShadow = '0 0 0 3px var(--brand)';
      window.setTimeout(() => { if (control.style.boxShadow.includes('var(--brand)')) control.style.boxShadow = prior; }, 1400);
    }, 220);
  }, []);
  const [settingControlMatches, setSettingControlMatches] = useState<Array<{ id: string; label: string; pane: SheetPane }>>([]);
  const settingsContentRef = useRef<HTMLDivElement | null>(null);
  const attachSettingsContent = useCallback((element: HTMLDivElement | null) => {
    settingsContentRef.current = element;
  }, []);
  useEffect(() => { settingsContentRef.current?.scrollTo({ top: 0, behavior: 'instant' }); }, [sheet]);
  useEffect(() => {
    const query = settingsQuery.trim().toLocaleLowerCase();
    if (!query || !sheet) { setSettingControlMatches([]); return; }
    setSettingControlMatches([]);
    let timer = 0;
    const scan = () => {
      const root = settingsContentRef.current;
      if (!root) return;
      const controls = Array.from(root.querySelectorAll<HTMLElement>('input:not([type="hidden"]), select, textarea, button, [role="switch"], [role="checkbox"]'));
      const matches: Array<{ id: string; label: string; pane: SheetPane }> = [];
      controls.forEach((control, index) => {
        const row = control.closest<HTMLElement>('[data-setting-row]');
        const label = (control.getAttribute('aria-label') || row?.dataset.settingLabel || control.closest('label')?.textContent || control.getAttribute('placeholder') || control.getAttribute('title') || control.textContent || control.getAttribute('name') || control.id || '').replace(/\s+/g, ' ').trim();
        const terms = `${label} ${row?.dataset.settingTerms ?? ''} ${control.getAttribute('data-search-terms') ?? ''}`.toLocaleLowerCase();
        if (!label || !terms.includes(query)) return;
        const id = `${sheet}-${index}`;
        control.dataset.settingSearchId = id;
        control.dataset.settingSearchLabel = label;
        matches.push({ id, label: label.slice(0, 140), pane: sheet });
      });
      setSettingControlMatches(matches.slice(0, 20));
      const target = matches.length ? root.querySelector<HTMLElement>(`[data-setting-search-id="${CSS.escape(matches[0].id)}"]`) : null;
      if (target) {
        target.scrollIntoView({ block: 'center', behavior: 'smooth' });
        const prior = target.style.boxShadow;
        target.style.boxShadow = '0 0 0 3px var(--brand), 0 0 0 6px color-mix(in srgb, var(--brand) 20%, transparent)';
        window.setTimeout(() => { if (target.style.boxShadow.includes('var(--brand)')) target.style.boxShadow = prior; }, 1400);
      }
    };
    const scheduleScan = () => { window.clearTimeout(timer); timer = window.setTimeout(scan, 120); };
    const root = settingsContentRef.current;
    const observer = root ? new MutationObserver(scheduleScan) : null;
    observer?.observe(root!, { childList: true, characterData: true, subtree: true });
    scheduleScan();
    return () => { window.clearTimeout(timer); observer?.disconnect(); };
  }, [sheet, settingsQuery]);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [resumePickerOpen, setResumePickerOpen] = useState(false);
  const [transcriptOpen, setTranscriptOpen] = useState(false);
  const [shareDialogOpen, setShareDialogOpen] = useState(false);
  const [shareManageOpen, setShareManageOpen] = useState(false);
  const [shareList, setShareList] = useState<ShareSummary[]>([]);
  const [shareBaseUrl, setShareBaseUrl] = useState(() => pref('share-base-url') || '');
  const [shareRetention, setShareRetention] = useState(30);
  const [shareError, setShareError] = useState('');
  const [hostedShare, setHostedShare] = useState<{ id: string; url: string; expires_at: string } | null>(null);
  const [shareBusy, setShareBusy] = useState(false);
  const [keymapOpen, setKeymapOpen] = useState(false);
  const [whichKeyOpen, setWhichKeyOpen] = useState(false);
  const [fallbackOpen, setFallbackOpen] = useState(false);
  const [voiceOpen, setVoiceOpen] = useState(false);
  const [computerReady, setComputerReady] = useState(false);
  const [computerUseEnabled, setComputerUseEnabled] = useState(() => pref('computer-use-enabled') !== 'false');
  const [input, setInput] = useState('');
  const [pendingProjectId, setPendingProjectId] = useState('');
  const [summaryEnabled, setSummaryEnabled] = useState(() => pref('pinned-summary') !== 'false');
  const [autoRecapEnabled, setAutoRecapEnabled] = useState(() => pref('auto_recap') === 'true');
  const [recapViewerOpen, setRecapViewerOpen] = useState(false);
  const [recentRecaps, setRecentRecaps] = useState<Array<{ run_id: string; summary: string; created_at: string }>>([]);
  const autoRecapSeenRef = useRef(new Set<string>());
  const [proactiveEnabled, setProactiveEnabled] = useState(() => pref('suggestions') !== 'false');
  const [wakeEnabled, setWakeEnabled] = useState(() => pref('wake-enabled') === 'true');
  const [wakeWord, setWakeWord] = useState(() => pref('wake-word') || '你好 Atlas');
  const [wakeTranscript, setWakeTranscript] = useState('');
  const wakeSessionRef = useRef<{ socket: WebSocket; stream: MediaStream; context: AudioContext; processor: ScriptProcessorNode } | null>(null);
  const [turnSuggestions, setTurnSuggestions] = useState<string[]>([]);
  const [whatsNewLoaded, setWhatsNewLoaded] = useState(false);
  const generatedSuggestionsRun = useRef('');
  const [homeGitStatus, setHomeGitStatus] = useState<{ isGit: boolean; changed: number; languages: string[] }>({ isGit: false, changed: 0, languages: [] });
  const [homeMode, setHomeMode] = useState('chat');
  const [createPrompt, setCreatePrompt] = useState('');
  // Toasts live in a small queue (see components/Toaster.tsx) so several can show
  // at once; `setToast` keeps the old single-string signature working for callers.
  const toasts = useToastQueue();
  const setToast = useCallback(
    (message: string, level: ToastLevel = 'info') => {
      if (message) toasts.push(message, level);
      else toasts.clear();
    },
    [toasts.push, toasts.clear],
  );
  const [pluginSlashCommands, setPluginSlashCommands] = useState<PluginSlashCommandDescriptor[]>([]);
  useEffect(() => {
    if (!store.connected) { setPluginSlashCommands([]); return; }
    let active = true;
    void api<{ commands: Array<PluginSlashCommandDescriptor & { source?: string; invocation?: string }> }>(store.apiBaseUrl, '/api/commands')
      .then(({ commands }) => {
        if (active) setPluginSlashCommands(commands.filter((command) => command.source === 'plugin-handler' && command.invocation === 'direct'));
      })
      .catch(() => { if (active) setPluginSlashCommands([]); });
    return () => { active = false; };
  }, [store.connected, store.apiBaseUrl]);
  const invokePluginSlashCommand = useCallback(async (id: string, arguments_: Record<string, unknown>) => {
    try {
      const response = await api<{ result: unknown }>(store.apiBaseUrl, '/api/commands/invoke', { method: 'POST', json: { id, arguments: arguments_ } });
      const result = typeof response.result === 'string' ? response.result : JSON.stringify(response.result);
      setToast(t(`${id.slice('plugin-handler:'.length)} 已执行${result ? `：${result.slice(0, 240)}` : ''}`));
    } catch (error) {
      setToast(t(`插件命令执行失败：${error instanceof Error ? error.message : String(error)}`), 'error');
    }
  }, [store.apiBaseUrl, setToast]);
  useEffect(() => {
    if (!shareManageOpen) return;
    const conversationId = useAtlasStore.getState().activeConversationId;
    const query = conversationId ? `?conversation_id=${encodeURIComponent(conversationId)}` : '';
    let active = true;
    void api<{ shares: ShareSummary[] }>(store.apiBaseUrl, `/api/shares${query}`)
      .then((result) => { if (active) setShareList(result.shares ?? []); })
      .catch((error) => { if (active) setToast(t(`读取分享列表失败：${error instanceof Error ? error.message : String(error)}`), 'error'); });
    return () => { active = false; };
  }, [shareManageOpen, store.apiBaseUrl, setToast]);
  const [batteryStatus, setBatteryStatus] = useState<{ level: number | null; charging: boolean | null } | null>(null);
  const setTuiFullscreenMode = (enabled: boolean) => {
    setTuiFullscreen(enabled); setPref('tui-fullscreen', String(enabled));
    const desktop = window.atlasDesktop?.setWindowFullScreen;
    if (desktop) void desktop(enabled).catch((error) => setToast(t(`全屏切换失败：${error instanceof Error ? error.message : String(error)}`)));
    else if (enabled) void document.documentElement.requestFullscreen?.().catch((error) => setToast(t(`全屏切换失败：${String(error)}`)));
    else if (document.fullscreenElement) void document.exitFullscreen().catch((error) => setToast(t(`退出全屏失败：${String(error)}`)));
  };
  const [memoryMarkerDrafts, setMemoryMarkerDrafts] = useState<MemoryMarkerDraft[] | null>(null);
  const [memoryMarkerSaving, setMemoryMarkerSaving] = useState(false);
  const [attachments, setAttachments] = useState<string[]>([]);
  // Browser element picks attach their cropped screenshot here: it must reach
  // the Agent with the message, but it is not a user-picked image chip.
  const [hiddenAttachments, setHiddenAttachments] = useState<string[]>([]);
  const [stagedAttachments, setStagedAttachments] = useState<StagedAttachment[]>([]);
  // Attachment reads live above per-conversation React state: switching away from
  // A must not cancel A's files, and B must never receive them.
  const [attachmentQueue] = useState(() => new AttachmentQueue({}, 3));
  const [attachmentQueueVersion, setAttachmentQueueVersion] = useState(0);
  const attachmentQueueScopesRef = useRef(new Map<string, { conversationId: string; workspace: string; projectId: string }>());
  const activeAttachmentOwnerRef = useRef('');
  const appliedAttachmentTasksRef = useRef(new Set<string>());
  const persistedBackgroundAttachmentsRef = useRef(new Map<string, string>());
  const attachmentOwnerKey = store.activeConversationId
    ? `conversation:${store.activeConversationId}`
    : `draft:${encodeURIComponent(store.draftWorkspace ?? '')}:${encodeURIComponent(store.draftProjectId ?? '')}`;
  useEffect(() => {
    attachmentQueueScopesRef.current.set(attachmentOwnerKey, {
      conversationId: store.activeConversationId,
      workspace: store.draftWorkspace ?? '',
      projectId: store.draftProjectId ?? '',
    });
    activeAttachmentOwnerRef.current = attachmentOwnerKey;
  }, [attachmentOwnerKey, store.activeConversationId, store.draftWorkspace, store.draftProjectId]);
  useEffect(() => {
    const unsubscribe = attachmentQueue.subscribe(() => {
      setAttachmentQueueVersion((version) => version + 1);
      // A background conversation keeps reading while B is on screen. Persist its
      // finished staged files into A's own draft so returning (or reloading) restores them.
      for (const [ownerKey, scope] of attachmentQueueScopesRef.current) {
        if (ownerKey === activeAttachmentOwnerRef.current) continue;
        const done = attachmentQueue.list(ownerKey).filter((task) => task.state === 'done' && task.staged);
        const signature = done.map((task) => task.staged!.id).join('|');
        if ((persistedBackgroundAttachmentsRef.current.get(ownerKey) ?? '') === signature) continue;
        persistedBackgroundAttachmentsRef.current.set(ownerKey, signature);
        if (!done.length) continue;
        const previous = readComposerDraft(localStorage, scope.conversationId, scope.workspace || undefined, { projectId: scope.projectId || undefined });
        const attachmentsByStagingId = new Map(previous.attachments.map((item) => [item.id, item]));
        for (const task of done) attachmentsByStagingId.set(task.staged!.id, task.staged!);
        writeComposerDraft(localStorage, scope.conversationId, { ...previous, attachments: [...attachmentsByStagingId.values()] }, scope.workspace || undefined, { projectId: scope.projectId || undefined });
      }
    });
    return unsubscribe;
  }, [attachmentQueue]);
  const attachmentTasks = useMemo(
    () => attachmentQueue.list(attachmentOwnerKey),
    [attachmentQueue, attachmentOwnerKey, attachmentQueueVersion],
  );
  const attachmentItemStatuses = useMemo<ComposerAttachmentItemStatus[]>(
    () => attachmentTasks.map((task) => ({ id: task.id, name: task.name, state: task.state, loaded: task.loaded, total: task.total, error: task.error })),
    [attachmentTasks],
  );
  useEffect(() => {
    for (const task of attachmentTasks) {
      if (task.state !== 'done' || !task.staged || appliedAttachmentTasksRef.current.has(task.id)) continue;
      appliedAttachmentTasksRef.current.add(task.id);
      if (task.kind === 'image' && task.dataUrl) {
        setAttachments((current) => current.includes(task.dataUrl!) ? current : [...current, task.dataUrl!].slice(0, 4));
      } else if (task.kind === 'file' && task.fileData) {
        setFiles((current) => [...current, task.fileData!]);
      }
      setStagedAttachments((current) => current.some((item) => item.id === task.staged!.id) ? current : [...current, task.staged!]);
    }
  }, [attachmentTasks]);
  const [recentScreenshots, setRecentScreenshots] = useState<RecentScreenshot[]>([]);
  const [files, setFiles] = useState<Array<RunFile & { size: number }>>([]);
  const [screenRecorderOpen, setScreenRecorderOpen] = useState(false);
  const [editing, setEditing] = useState<{
    id: string;
    original: string;
    model: string;
    permission: PermissionMode;
    runMode: 'act' | 'plan';
    reasoningEffort: ReasoningEffort | '';
    rewindFiles: boolean;
  } | null>(null);
  const editRestoreSeqRef = useRef(0);
  const editingDraftRef = useRef<{ text: string; attachments: string[]; hiddenAttachments: string[]; files: Array<RunFile & { size: number }>; mentions: MentionItem[] } | null>(null);
  const [rawText, setRawText] = useState<string | null>(null);
  const [rawTextTitle, setRawTextTitle] = useState('最近回复的原始文本');
  const [titlePreview, setTitlePreview] = useState<{ conversationId: string; title: string } | null>(null);
  const [titleDraft, setTitleDraft] = useState('');
  const [titleBusy, setTitleBusy] = useState(false);
  useEffect(() => {
    if (!store.connected || whatsNewLoaded) return;
    void api<{ highlights: Array<string | { date?: string; title?: string }> }>(store.apiBaseUrl, '/api/u6/whatsnew').then((result) => {
      const current = __APP_VERSION__; let previous = '';
      try { previous = localStorage.getItem('atlas.last-seen-version') || ''; localStorage.setItem('atlas.last-seen-version', current); } catch { /* optional preference */ }
      const details = result.highlights.map((item) => typeof item === 'string' ? item : `${item.date || ''} ${item.title || ''}`.trim()).filter(Boolean).join('\n');
      if (previous && previous !== current) { setRawTextTitle('有什么新功能'); setRawText(details || `Atlas ${current} 已更新。`); }
      setWhatsNewLoaded(true);
    }).catch(() => setWhatsNewLoaded(true));
  }, [store.connected, store.apiBaseUrl, whatsNewLoaded]);
  const [browserUrl, setBrowserUrl] = useState('');
  const [terminalCommand, setTerminalCommand] = useState<{ id: string; text: string } | null>(null);
  const [mentions, setMentions] = useState<MentionItem[]>([]);
  const composerSnapshotRef = useRef({ text: input, attachments, hiddenAttachments, files, mentions });
  composerSnapshotRef.current = { text: input, attachments, hiddenAttachments, files, mentions };
  const [recipesOpen, setRecipesOpen] = useState(false);
  const [workflowManagerOpen, setWorkflowManagerOpen] = useState(false);
  const [ideManagerOpen, setIdeManagerOpen] = useState(false);
  const [side, setSide] = useState<{ open: boolean; question?: string; blank?: boolean }>({ open: false });
  const sideChatParams = useMemo(() => new URLSearchParams(window.location.search), []);
  const sideChatWindow = sideChatParams.get('sideChat') === '1';
  const remoteReadOnly = sideChatParams.get('remoteReadOnly') === '1';
  const sideChatQuestion = sideChatParams.get('question') || undefined;
  const [schedulePromptOpen, setSchedulePromptOpen] = useState(false);
  const scheduleBypass = useRef(false);
  // 发起时就固定目标/会话/工作区：面板不随当前会话切换而重发调研或被卸载。
  const [ultraplan, setUltraplan] = useState<{ goal: string; conversationId: string; workspace: string; title: string } | null>(null);
  const ultraplanStarting = useRef(false);
  const [ultraplanArtifact, setUltraplanArtifact] = useState<Artifact | null>(null);
  const [branches, setBranches] = useState<string[]>([]);
  const [gitBranch, setGitBranch] = useState('');
  const [processCount, setProcessCount] = useState<number | null>(null);
  const [remoteOpen, setRemoteOpen] = useState(false);
  const [onboardingOpen, setOnboardingOpen] = useState(false);
  const [featureLessonsOpen, setFeatureLessonsOpen] = useState(false);
  const [messageTimestampsEnabled, setMessageTimestampsEnabled] = useState(() => pref('message-timestamps') === 'true');
  const [startupWarning, setStartupWarning] = useState('');
  const [diagnosticUnread, setDiagnosticUnread] = useState(0);
  const [safeModeActive, setSafeModeActive] = useState(false);
  const [automationInboxUnread, setAutomationInboxUnread] = useState(0);
  const [peerInbox, setPeerInbox] = useState<Array<{ id: string; sender_conversation_id: string; sender_title: string; content: string; created_at: string }>>([]);
  const [besideId, setBesideId] = useState('');
  const [paneCount, setPaneCount] = useState(0);
  const [mainPaneFocused, setMainPaneFocused] = useState(true);
  const [handoffDraft, setHandoffDraft] = useState('');
  const [handoffSource, setHandoffSource] = useState('');
  const [handoffBusy, setHandoffBusy] = useState(false);
  useEffect(() => {
    const panes = (event: Event) => setPaneCount(Number((event as CustomEvent<{ count: number }>).detail?.count ?? 0));
    const focusMain = () => setMainPaneFocused(true);
    const focusSide = () => setMainPaneFocused(false);
    window.addEventListener('atlas:panes-change', panes);
    window.addEventListener('atlas:focus-main-pane', focusMain);
    window.addEventListener('atlas:focus-side-pane', focusSide);
    return () => { window.removeEventListener('atlas:panes-change', panes); window.removeEventListener('atlas:focus-main-pane', focusMain); window.removeEventListener('atlas:focus-side-pane', focusSide); };
  }, []);
  const [fileRewindTarget, setFileRewindTarget] = useState<{ conversationId: string; messageId: string } | null>(null);
  const [redoPending, setRedoPending] = useState(false);
  const [rewound, setRewound] = useState<{ conversationId: string; rewindId: string; text: string } | null>(null);
  const [defaultWorkspace, setDefaultWorkspace] = useState(() => pref('default-workspace') ?? '');
  const [tabs, setTabs] = useState<string[]>(() => { try { const saved = JSON.parse(pref('tabs') ?? '[]'); return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string') : []; } catch { return []; } });
  const [closedTabs, setClosedTabs] = useState<string[]>(() => { try { const saved = JSON.parse(pref('closed-tabs') ?? '[]'); return Array.isArray(saved) ? saved.filter((id): id is string => typeof id === 'string') : []; } catch { return []; } });
  const [bindings, setBindings] = useState(loadBindings);
  const whichKeyItems = SHORTCUTS.flatMap((item) => bindingsForAction(bindings[item.action])
    .filter((combo) => shortcutSignature(combo).startsWith('CTRL+ALT+'))
    .map((combo) => ({ combo: combo.split('+').slice(-1)[0], label: item.label, action: item.action })));
  useEffect(() => {
    if (!store.connected) return;
    let active = true;
    const refresh = () => void api<{ unread: number }>(store.apiBaseUrl, '/api/diagnostics/alerts').then((result) => { if (active) setDiagnosticUnread(result.unread); }).catch(() => undefined);
    refresh(); const stopPolling = startVisibleInterval(refresh, 15000);
    return () => { active = false; stopPolling(); };
  }, [store.connected, store.apiBaseUrl]);
  useEffect(() => {
    if (!store.connected) { setAutomationInboxUnread(0); return; }
    let active = true;
    const refresh = () => void api<{ unread: number }>(store.apiBaseUrl, '/api/automations/inbox/unread-count')
      .then((result) => { if (active) setAutomationInboxUnread(result.unread); }).catch(() => undefined);
    refresh(); const stopPolling = startVisibleInterval(refresh, 15000);
    window.addEventListener('atlas:automation-inbox-unread-changed', refresh);
    return () => { active = false; stopPolling(); window.removeEventListener('atlas:automation-inbox-unread-changed', refresh); };
  }, [store.connected, store.apiBaseUrl]);
  useEffect(() => {
    const open = () => setSheet('diagnostics');
    window.addEventListener('atlas:open-diagnostics-settings', open);
    return () => window.removeEventListener('atlas:open-diagnostics-settings', open);
  }, []);
  const keybindingsMtimeRef = useRef(-1);
  useEffect(() => {
    const update = () => setBindings(loadBindings());
    window.addEventListener('atlas:shortcuts', update);
    return () => window.removeEventListener('atlas:shortcuts', update);
  }, []);
  useEffect(() => {
    if (!store.connected) return;
    let active = true; let warned = false;
    const refresh = () => void api<{ bindings: Record<string, string[]>; updated_at: number }>(store.apiBaseUrl, '/api/u6/keybindings').then((file) => {
      if (!active || file.updated_at < 0 || file.updated_at === keybindingsMtimeRef.current) return;
      keybindingsMtimeRef.current = file.updated_at; applyFileBindings(file.bindings);
    }).catch((error) => { if (active && !warned) { warned = true; setToast(t(`keybindings.json 无法读取：${error instanceof Error ? error.message : String(error)}`)); } });
    refresh(); const stopPolling = startVisibleInterval(refresh, 3000);
    void api(store.apiBaseUrl, '/api/u6/retention/run').catch(() => undefined);
    return () => { active = false; stopPolling(); };
  }, [store.connected, store.apiBaseUrl]);
  const [listening, setListening] = useState(false);
  const [voiceInputOpen, setVoiceInputOpen] = useState(false);
  const voiceSelectionRef = useRef({ start: 0, end: 0 });
  const voiceSnapshotRef = useRef<VoiceEditorSnapshot | null>(null);
  const openVoiceInput = useCallback(() => {
    voiceSnapshotRef.current = captureVoiceEditorSnapshot(input, voiceSelectionRef.current.start, voiceSelectionRef.current.end);
    setVoiceInputOpen(true);
  }, [input]);
  const [dictationStarting, setDictationStarting] = useState(false);
  const [speechAutoSend, setSpeechAutoSend] = useState(() => pref('speech-auto-send') === 'true');
  const [speechInputMode, setSpeechInputMode] = useState<'toggle' | 'hold'>(() => pref('speech-input-mode') === 'hold' ? 'hold' : 'toggle');
  const [voiceOutput, setVoiceOutput] = useState(() => pref('voice-output') === 'true');
  const [speechRate, setSpeechRate] = useState(() => Number(pref('speech-rate') || 1));
  const [speechVoice, setSpeechVoice] = useState(() => pref('speech-voice') || '');
  const [speechVoices, setSpeechVoices] = useState<SpeechSynthesisVoice[]>([]);
  useEffect(() => {
    if (!store.connected) { setComputerReady(false); return; }
    let current = true;
    const refresh = () => void api<{ ready?: boolean; permission_mode?: string }>(store.apiBaseUrl, '/api/computer/status')
      .then((status) => { if (current) setComputerReady(status.ready === true && status.permission_mode === 'full_access'); })
      .catch(() => { if (current) setComputerReady(false); });
    refresh(); const stopPolling = startVisibleInterval(refresh, 8000);
    return () => { current = false; stopPolling(); };
  }, [store.connected, store.apiBaseUrl]);
  const [username, setUsername] = useState(() => pref('username')?.trim() || 'User');
  const [statusBar, setStatusBar] = useState(readStatusBarPreferences);
  const [statusBarVisible, setStatusBarVisible] = useState(() => pref('statusbar-visible') !== 'false');
  useEffect(() => subscribeDesktopPreferences((key) => {
    switch (key) {
      case 'atlas.preference.appearance':
      case 'atlas.preference.theme-mode': setTheme(initialTheme()); break;
      case 'atlas.preference.locale': saveLocale(readLocale()); break;
      case 'atlas.preference.sidebar-mini': setSideMini(pref('sidebar-mini') === 'true'); break;
      case 'atlas.preference.sidebar-zoom': {
        const zoom = pref('sidebar-zoom');
        setSidebarZoom(zoom === 'compact' || zoom === 'wide' ? zoom : 'default');
        break;
      }
      case 'atlas.preference.speech-auto-send': setSpeechAutoSend(pref('speech-auto-send') === 'true'); break;
      case 'atlas.preference.speech-input-mode': setSpeechInputMode(pref('speech-input-mode') === 'hold' ? 'hold' : 'toggle'); break;
      case 'atlas.preference.voice-output': setVoiceOutput(pref('voice-output') === 'true'); break;
      case 'atlas.preference.speech-rate': setSpeechRate(Number(pref('speech-rate') || 1)); break;
      case 'atlas.preference.speech-voice': setSpeechVoice(pref('speech-voice') || ''); break;
      case 'atlas.preference.statusbar': setStatusBar(readStatusBarPreferences()); break;
      case 'atlas.preference.statusbar-visible': setStatusBarVisible(pref('statusbar-visible') !== 'false'); break;
    }
  }), []);
  const [maximized, setMaximized] = useState(false);
  const [conversationGoal, setConversationGoal] = useState<{ text: string; status: string; turns_used: number; max_turns: number; subgoals: string[]; completed_subgoals?: number[] } | null>(null);
  const updateStatusBar = (key: keyof StatusBarPreferences, visible: boolean) => setStatusBar((current) => {
    const next = { ...current, [key]: visible };
    setPref('statusbar', JSON.stringify(next));
    return next;
  });
  const dictationRef = useRef<{ socket: WebSocket; stream: MediaStream; context: AudioContext; processor: ScriptProcessorNode; prefix: string; finalText: string; stopResolver?: () => void } | null>(null);
  const dictationStartingRef = useRef(false);
  const dictationStoppingRef = useRef(false);
  const firstRunShownRef = useRef(false);
  const threadRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!('speechSynthesis' in window)) return;
    const refresh = () => setSpeechVoices(window.speechSynthesis.getVoices());
    refresh(); window.speechSynthesis.addEventListener('voiceschanged', refresh);
    return () => window.speechSynthesis.removeEventListener('voiceschanged', refresh);
  }, []);
  const speakText = (text: string) => {
    void speakRouted(text, { voice: speechVoice, rate: speechRate, onError: setToast });
  };

  const activeConversation = store.conversations.find((item) => item.id === store.activeConversationId);
  const [pendingRecoveries, setPendingRecoveries] = useState<PendingCommand[]>([]);
  const ledgerWorkspace = activeConversation?.workspace || '(no-workspace)';
  useEffect(() => {
    const refresh = () => setPendingRecoveries(listPendingCommands(ledgerWorkspace));
    refresh();
    window.addEventListener('atlas:pending-command-ledger-updated', refresh);
    return () => window.removeEventListener('atlas:pending-command-ledger-updated', refresh);
  }, [ledgerWorkspace, store.activeConversationId, store.connected]);
  const focusedLayout = focusMode || tuiFullscreen;
  useEffect(() => {
    const syncFullscreen = (enabled: boolean) => { setTuiFullscreen(enabled); setPref('tui-fullscreen', String(enabled)); };
    const stopDesktop = window.atlasDesktop?.onWindowFullScreenChange?.(syncFullscreen);
    const onDocumentFullscreen = () => syncFullscreen(Boolean(document.fullscreenElement));
    document.addEventListener('fullscreenchange', onDocumentFullscreen);
    if (pref('tui-fullscreen') === 'true') {
      const desktop = window.atlasDesktop?.setWindowFullScreen;
      if (desktop) void desktop(true).catch((error) => setToast(t(`恢复全屏失败：${error instanceof Error ? error.message : String(error)}`)));
      else if (!document.fullscreenElement) void document.documentElement.requestFullscreen?.().catch((error) => setToast(t(`恢复全屏失败：${String(error)}`)));
    }
    return () => { stopDesktop?.(); document.removeEventListener('fullscreenchange', onDocumentFullscreen); };
  }, []);
  useEffect(() => {
    if (defaultWorkspace || store.conversationsLoading) return;
    const recentWorkspace = store.conversations.find((item) => typeof item.workspace === 'string' && item.workspace.trim())?.workspace;
    if (recentWorkspace) { setPref('default-workspace', recentWorkspace); setDefaultWorkspace(recentWorkspace); }
  }, [defaultWorkspace, store.conversations, store.conversationsLoading]);
  const activeRun: AgentRun | undefined = activeRunMeta.id ? {
    id: activeRunMeta.id, conversationId: activeRunMeta.conversationId, title: activeRunMeta.title,
    status: activeRunMeta.status ?? 'running', phase: activeRunMeta.phase ?? 'execution',
    startedAt: activeRunMeta.startedAt, updatedAt: activeRunMeta.startedAt,
    lastEventSequence: 0, background: activeRunMeta.background,
    events: EMPTY_EVENTS, eventsTruncated: activeRunMeta.eventsTruncated,
  } : undefined;
  /** 悬浮窗/托盘：只在离散状态或运行提示变化时上报，delta 不触发。 */
  const hudState = activeRun?.status === 'running' ? 'running' : activeRun ? 'waiting' : 'idle';
  const hudSummary = activeRun
    ? (store.runPrompts[activeRun.id]?.content || activeConversation?.title || '远程任务').replace(/\s+/g, ' ').slice(0, 160)
    : activeConversation?.title || '空闲';
  const hudConversationId = activeRun?.conversationId || activeConversation?.id;
  useEffect(() => {
    window.atlasDesktop?.updateTaskHud?.({ state: hudState, summary: hudSummary, conversationId: hudConversationId });
  }, [hudState, hudSummary, hudConversationId]);
  useEffect(() => window.atlasDesktop?.onTaskHudReturn?.((conversationId) => {
    const target = useAtlasStore.getState().conversations.find((item) => item.id === conversationId);
    if (!target) { setToast(t("悬浮窗关联的任务会话已不存在。")); return; }
    setView('chat'); void useAtlasStore.getState().openConversation(target);
  }), []);
  const [skillExtracting, setSkillExtracting] = useState(false);
  const quitScheduledCount = useRef(0);
  /** 离散运行状态：只在 idle/running/waiting 或活跃计数变化时上报托盘。 */
  const runtimeStateKey = useAtlasStore((state) => {
    let activeCount = 0;
    let running = false;
    for (const run of state.runs) {
      if (TERMINAL.includes(run.status) || run.status === 'paused') continue;
      activeCount += 1;
      if (run.status === 'running' || run.status === 'planning') running = true;
    }
    return `${running ? 'running' : activeCount ? 'waiting' : 'idle'}|${activeCount}`;
  });
  const activeRunCount = useAtlasStore((state) => {
    let count = 0;
    for (const run of state.runs) if (!TERMINAL.includes(run.status)) count += 1;
    return count;
  });
  useEffect(() => { if (pref('keep-awake') === 'true') void window.atlasDesktop?.setKeepAwake?.(true); }, []);
  useEffect(() => {
    const daybreakRunning = daybreakEnabled && activeRunCount > 0;
    const userKeepAwake = pref('keep-awake') === 'true';
    void window.atlasDesktop?.setKeepAwake?.(daybreakRunning || userKeepAwake);
  }, [daybreakEnabled, activeRunCount]);
  useEffect(() => {
    const [runtimeName, count] = runtimeStateKey.split('|');
    window.atlasDesktop?.setRuntimeState?.(runtimeName as 'running' | 'waiting' | 'idle');
    window.atlasDesktop?.setQuitActivity?.({ runningTasks: Number(count), scheduledTasks: quitScheduledCount.current });
  }, [runtimeStateKey]);
  useEffect(() => {
    let disposed = false;
    let battery: (EventTarget & { level: number; charging: boolean }) | null = null;
    const update = () => {
      if (battery) setBatteryStatus({ level: Math.round(battery.level * 100), charging: battery.charging });
    };
    const detect = async () => {
      const getBattery = (navigator as Navigator & { getBattery?: () => Promise<EventTarget & { level: number; charging: boolean }> }).getBattery;
      if (getBattery) {
        try {
          battery = await getBattery.call(navigator);
          if (!disposed) { update(); battery.addEventListener('levelchange', update); battery.addEventListener('chargingchange', update); }
          return;
        } catch { /* use the native power-state fallback below */ }
      }
      try {
        const status = await api<{ supported: boolean; level: number | null; charging: boolean | null }>(store.apiBaseUrl, '/api/diagnostics/battery');
        if (!disposed && status.supported) setBatteryStatus({ level: status.level, charging: status.charging });
      } catch { /* battery status is optional on desktops without a battery */ }
    };
    void detect();
    const stopPolling = startVisibleInterval(() => { if (!battery) void detect(); }, 60_000);
    return () => { disposed = true; stopPolling(); battery?.removeEventListener('levelchange', update); battery?.removeEventListener('chargingchange', update); };
  }, [store.apiBaseUrl]);
  useEffect(() => {
    let disposed = false;
    const refresh = async () => {
      let runningTasks = useAtlasStore.getState().runs.filter((run) => !TERMINAL.includes(run.status) && run.status !== 'paused').length;
      try {
        const result = await api<{ tasks?: Array<{ status?: string }> }>(store.apiBaseUrl, '/api/diagnostics/tasks');
        runningTasks = Math.max(runningTasks, Array.isArray(result.tasks) ? result.tasks.filter((task) => task.status !== 'paused').length : 0);
      } catch { /* the local store still supplies the active run count */ }
      try {
        const result = await api<{ automations?: Array<{ enabled?: boolean; next_run_at?: string; trigger?: { kind?: string } }> }>(store.apiBaseUrl, '/api/automations');
        quitScheduledCount.current = Array.isArray(result.automations)
          ? result.automations.filter((item) => item.enabled === true && Boolean(item.next_run_at) && ['cron', 'interval', 'date'].includes(item.trigger?.kind ?? 'cron')).length
          : 0;
      } catch { /* automation service may not be configured in this installation */ }
      if (!disposed) window.atlasDesktop?.setQuitActivity?.({ runningTasks, scheduledTasks: quitScheduledCount.current });
    };
    void refresh();
    const stopPolling = startVisibleInterval(() => void refresh(), 15_000);
    return () => { disposed = true; stopPolling(); };
  }, [store.apiBaseUrl]);
  const activeArtifacts = [...store.artifacts.filter((artifact) => artifact.runId === store.activeRunId),
    ...(ultraplanArtifact && ultraplanArtifact.name === `高级计划：${activeConversation?.title ?? ''}` ? [ultraplanArtifact] : [])];
  const completedRunsSignature = useAtlasStore((state) => {
    let text = '';
    for (const run of state.runs) if (run.status === 'completed') text += `${run.id}|`;
    return text;
  });
  const openRecentRecaps = async () => {
    if (!activeConversation) { setToast(t("先打开一个对话再查看最近回顾")); return; }
    try {
      const result = await api<{ items: typeof recentRecaps }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/recaps`);
      setRecentRecaps(result.items);
      setRecapViewerOpen(true);
    } catch (error) { setToast(t(`读取最近回顾失败：${error instanceof Error ? error.message : String(error)}`)); }
  };
  useEffect(() => {
    const completed = useAtlasStore.getState().runs.filter((run) => run.status === 'completed');
    if (!autoRecapEnabled || !store.connected) {
      for (const run of completed) autoRecapSeenRef.current.add(run.id);
      return;
    }
    for (const run of completed) {
      if (autoRecapSeenRef.current.has(run.id)) continue;
      autoRecapSeenRef.current.add(run.id);
      void api<{ run_id: string; summary: string; created_at: string }>(store.apiBaseUrl,
        `/api/conversations/${encodeURIComponent(run.conversationId)}/recaps`,
        { method: 'POST', json: { run_id: run.id } },
      ).then((recap) => {
        if (store.activeConversationId === run.conversationId) {
          setRecentRecaps((current) => [recap, ...current.filter((item) => item.run_id !== recap.run_id)].slice(0, 5));
          if (recapViewerOpen) void store.openConversation(store.conversations.find((item) => item.id === run.conversationId) ?? { id: run.conversationId, title: run.title });
        }
      }).catch((error) => setToast(t(`自动回顾失败：${error instanceof Error ? error.message : String(error)}`)));
    }
  }, [completedRunsSignature, store.connected, store.apiBaseUrl, store.activeConversationId, store.conversations, autoRecapEnabled, recapViewerOpen]);
  const lastCanvasEventRef = useRef('');
  const runDone = Boolean(activeRun && TERMINAL.includes(activeRun.status));
  const messages = activeMessages.filter((message) => message.role === 'user' || message.role === 'assistant');
  useEffect(() => {
    if (!activeRun || activeRun.conversationId !== store.activeConversationId || activeRun.status !== 'completed') return;
    if (!proactiveEnabled || generatedSuggestionsRun.current === activeRun.id) return;
    const response = [...messages].reverse().find((message) => message.role === 'assistant')?.content ?? '';
    if (!response.trim()) return;
    generatedSuggestionsRun.current = activeRun.id;
    setTurnSuggestions([]);
    // 本轮的目标是最近一条用户消息，不是整段对话的第一条。
    const goal = [...messages].reverse().find((message) => message.role === 'user')?.content ?? '';
    void api<{ suggestions: string[] }>(store.apiBaseUrl, '/api/u6/suggestions', { method: 'POST', json: { goal, response } })
      .then((result) => setTurnSuggestions(filterSafeSuggestions(result.suggestions)))
      .catch(() => setTurnSuggestions([]));
  }, [activeRun?.id, activeRun?.status, activeRun?.conversationId, messages, proactiveEnabled, store.activeConversationId, store.apiBaseUrl]);
  // Once a run finishes the store reloads saved history, which then also contains the run's own turn.
  // The live activity already shows that turn (with its steps), so stop the history just before it.
  const runPrompt = activeRun && activeRun.conversationId === store.activeConversationId ? runStartedContent : '';
  const runTurnIndex = runPrompt ? messages.map((message) => message.role === 'user' ? message.content : null).lastIndexOf(runPrompt) : -1;
  // History also keeps tool messages so stored tool calls show their results in the step track.
  const threadMessages = activeMessages.filter((message) => message.role === 'user' || message.role === 'assistant' || message.role === 'tool' || (message.role === 'system' && ['structured_component', 'agent_canvas', 'subtask_activity'].includes(String((message.metadata as Record<string, unknown> | undefined)?.display_kind))));
  const shareTurns = useMemo(() => buildShareTurns(activeMessages
    .filter((message) => message.role === 'user' || message.role === 'assistant' || message.role === 'tool')
    .map((message) => ({
      id: message.id,
      role: message.role,
      content: message.content,
      created_at: typeof message.created_at === 'string' ? message.created_at : '',
    }))), [activeMessages]);
  const componentSelections = Object.fromEntries(threadMessages.flatMap((message) => {
    if (message.role !== 'user') return [];
    const match = /^结构化卡片 \[([^\]]+)\]「[^」]*」选择：([^\n]+)/.exec(message.content);
    return match ? [[match[1], match[2]]] : [];
  }));
  const canvasHistoryEvents: AgentEvent[] = threadMessages.flatMap((message) => {
    const metadata = message.metadata as Record<string, unknown> | undefined;
    if (message.role !== 'system' || metadata?.display_kind !== 'agent_canvas' || !metadata.canvas || typeof metadata.canvas !== 'object' || Array.isArray(metadata.canvas)) return [];
    return [{ id: message.id, runId: String(metadata.run_id ?? ''), sequence: Number(metadata.sequence ?? 0), type: 'canvas.update', timestamp: message.created_at ?? '', data: metadata.canvas as Record<string, unknown> }];
  });
  /** 当前事件流里最新的画布更新（只在画布事件变化时触发重渲染）。 */
  const latestLiveCanvasId = useAtlasStore((state) => {
    const run = selectActiveRun(state);
    if (!run) return '';
    for (let index = run.events.length - 1; index >= 0; index--) {
      const event = run.events[index];
      if (event.type === 'canvas.update') return event.id;
    }
    return '';
  });
  const latestCanvasId = latestLiveCanvasId || [...canvasHistoryEvents].reverse().find((event) => event.type === 'canvas.update')?.id || '';
  useEffect(() => {
    if (!latestCanvasId || latestCanvasId === lastCanvasEventRef.current || !store.activeConversationId) return;
    lastCanvasEventRef.current = latestCanvasId;
    showInspectorTab('canvas');
  }, [latestCanvasId, store.activeConversationId]);
  const runTurnStart = runTurnIndex >= 0 && runTurnIndex >= messages.length - 3 ? threadMessages.indexOf(messages[runTurnIndex]) : -1;
  const history = runTurnStart >= 0 ? threadMessages.slice(0, runTurnStart) : threadMessages;
  const historyWithBranchNotes = [...history];
  for (const note of history.filter((item) => {
    const metadata = item.metadata as Record<string, unknown> | undefined;
    return metadata?.kind === 'branch_summary' && typeof metadata.fork_message_id === 'string';
  })) {
    const metadata = note.metadata as Record<string, unknown>;
    const oldIndex = historyWithBranchNotes.indexOf(note);
    if (oldIndex >= 0) historyWithBranchNotes.splice(oldIndex, 1);
    const forkIndex = historyWithBranchNotes.findIndex((item) => item.id === metadata.fork_message_id);
    historyWithBranchNotes.splice(forkIndex >= 0 ? forkIndex + 1 : historyWithBranchNotes.length, 0, note);
  }
  const modelName = store.models.find((model) => model.id === store.model)?.name ?? store.model ?? '默认模型';
  useEffect(() => {
    const values: Record<WindowTitleField, string> = {
      conversation: activeConversation?.title?.trim() || '新任务',
      model: modelName,
      workspace: typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : store.draftWorkspace ?? defaultWorkspace,
      status: store.busy ? (store.paused ? '已暂停' : '运行中') : '',
    };
    const parts = windowTitleFields.map((field) => values[field]?.trim()).filter((value): value is string => Boolean(value));
    const suffix = parts.length ? ' — Atlas' : '';
    const fullTitle = `${parts.join(' · ') || 'Atlas'}${suffix}`;
    const title = fullTitle.length > 160 ? `${fullTitle.slice(0, 159).trimEnd()}…` : fullTitle;
    document.title = title;
    window.atlasDesktop?.setWindowTitle?.(title);
  }, [activeConversation?.title, activeConversation?.workspace, defaultWorkspace, modelName, store.busy, store.draftWorkspace, store.paused, windowTitleFields]);
  const loadingMessages = store.loadingMessagesConversationId === store.activeConversationId && Boolean(store.activeConversationId);
  const working = store.busy && !store.paused;
  const latestReply = useCallback((): string => {
    const state = useAtlasStore.getState();
    const run = state.runs.find((item) => item.id === state.activeRunId);
    return run ? replyFromEvents(run.events) : '';
  }, []);
  const focusHistory = useMemo(() => {
    if (activeRun?.conversationId === store.activeConversationId && !runDone) return [];
    const lastUser = [...historyWithBranchNotes].map((message, index) => ({ message, index })).reverse().find(({ message }) => message.role === 'user');
    if (!lastUser) return historyWithBranchNotes.slice(-1);
    const answer = [...historyWithBranchNotes.slice(lastUser.index + 1)].reverse().find((message) => message.role === 'assistant');
    return answer ? [lastUser.message, answer] : [lastUser.message];
  }, [historyWithBranchNotes, activeRun?.conversationId, store.activeConversationId, runDone]);
  // 时间线导航与 X2 电脑操控条各自在 ActiveRunBoundary 内订阅事件。

  const go = useCallback((next: View) => startTransition(() => setView(next)), []);

  // Unsent text survives switching conversations and restarting the app. Blank
  // drafts additionally key on project, so two projects sharing a directory do
  // not restore each other's text or attachments.
  const draftScopeId = store.activeConversationId
    || `draft:${store.draftWorkspace ?? ''}:${store.draftProjectId ?? ''}`;
  const draftOwnerRef = useRef<string | null>(null);
  const draftScopeRef = useRef(draftScopeId);
  draftScopeRef.current = draftScopeId;
  const skipDraftRestoreRef = useRef(false);
  useEffect(() => {
    if (draftOwnerRef.current === draftScopeId) return;
    draftOwnerRef.current = draftScopeId;
    const scope = draftScopeId;
    const skipRestore = skipDraftRestoreRef.current;
    skipDraftRestoreRef.current = false;
    setAttachments([]);
    setHiddenAttachments([]);
    setFiles([]);
    setStagedAttachments([]);
    if (skipRestore) {
      setInput('');
      setMentions([]);
    } else {
      const draft = readComposerDraft(localStorage, store.activeConversationId);
      // Tasks that finished while another conversation was active live in the
      // queue; merge them back over the persisted draft on return.
      const queuedDone = attachmentQueue.list(attachmentOwnerKey).filter((task) => task.state === 'done' && task.staged);
      const stagedById = new Map(draft.attachments.map((item) => [item.id, item]));
      for (const task of queuedDone) {
        stagedById.set(task.staged!.id, task.staged!);
        appliedAttachmentTasksRef.current.add(task.id);
      }
      const queuedImages = queuedDone.flatMap((task) => task.kind === 'image' && task.dataUrl ? [task.dataUrl] : []);
      const queuedFiles = queuedDone.flatMap((task) => task.kind === 'file' && task.fileData ? [task.fileData] : []);
      setInput(draft.text);
      setMentions(draft.mentions);
      setStagedAttachments([...stagedById.values()]);
      void Promise.all(draft.attachments.map(async (item) => {
        const blob = await loadStagedAttachment(item.id);
        if (!blob || draftScopeRef.current !== scope) return null;
        const bytes = new Uint8Array(await blob.arrayBuffer());
        const encoded = base64FromBytes(bytes);
        return item.kind === 'image'
          ? { kind: 'image' as const, value: `data:${item.mime};base64,${encoded}` }
          : { kind: 'file' as const, value: { name: item.name, mime: item.mime, data_base64: encoded, size: item.size, stagingId: item.id } };
      })).then((restored) => {
        if (draftScopeRef.current !== scope) return;
        const images = [...new Set([...restored.flatMap((item) => item?.kind === 'image' ? [item.value] : []), ...queuedImages])];
        const filesById = new Map(restored.flatMap((item) => item?.kind === 'file' ? [[item.value.stagingId, item.value] as const] : []));
        for (const file of queuedFiles) filesById.set(file.stagingId, file);
        setAttachments(images.slice(0, 4));
        setFiles([...filesById.values()]);
      }).catch((error) => setToast(t(`恢复暂存附件失败：${error instanceof Error ? error.message : String(error)}`), 'error'));
    }
    setEditing(null);
    editingDraftRef.current = null;
  }, [draftScopeId, store.activeConversationId, attachmentQueue, attachmentOwnerKey]);
  useEffect(() => {
    const scope = draftScopeId;
    const conversationId = store.activeConversationId;
    const timer = window.setTimeout(() => {
      if (draftScopeRef.current !== scope) return;
      writeComposerDraft(localStorage, conversationId, { text: input, mentions, attachments: stagedAttachments });
    }, 300);
    return () => window.clearTimeout(timer);
  }, [input, mentions, stagedAttachments, draftScopeId, store.activeConversationId]);
  const notify = useCallback((text: string, level: ToastLevel = 'info') => setToast(text, level), [setToast]);
  const saveUsername = (value: string) => {
    const next = value.trim() || 'User';
    setPref('username', next);
    setUsername(next);
  };
  const launchRecipeTemplate = async (request: RecipeLaunchRequest) => {
    if (request.modelId && request.modelId !== store.model) {
      if (!store.models.some((model) => model.id === request.modelId)) throw new Error(t("配方指定的模型当前不可用"));
      await store.selectModel(request.modelId);
    }
    setSheet(null);
    go('chat');
    setInput(request.renderedPrompt);
    setToast(t("配方提示词已填入输入框；请检查后发送。扩展权限和结构化输出设置尚未接入当前运行时。"));
  };

  useEffect(() => { void store.initialize(); }, []);
  useEffect(() => {
    const open = () => setSheet('expert');
    window.addEventListener(OPEN_EXPERT_SETTINGS, open);
    return () => window.removeEventListener(OPEN_EXPERT_SETTINGS, open);
  }, []);
  useEffect(() => window.atlasDesktop?.onDeepLink?.((route) => {
    if (route.type === 'share-import') {
      const passwordInput = window.prompt('如果分享需要口令，请输入口令；公开分享直接点确定。');
      if (passwordInput === null) return;
      const password = passwordInput;
      void api<{ conversation_id: string }>(storeRef.current.apiBaseUrl, '/api/shared/import', {
        method: 'POST', json: { share_url: route.shareUrl, password },
      }).then(async ({ conversation_id }) => {
        await useAtlasStore.getState().refreshConversations();
        const target = useAtlasStore.getState().conversations.find((item) => item.id === conversation_id);
        if (target) await openConversation(target);
        setToast(t("分享已导入为本地新对话"));
      }).catch((error) => setToast(t(`导入分享失败：${error instanceof Error ? error.message : String(error)}`)));
      return;
    }
    if (route.type === 'settings') {
      const pane = SETTINGS_NAV.find(([candidate]) => candidate === route.section)?.[0];
      if (!pane) return;
      go('chat');
      setSheet(pane);
      return;
    }
    const openLinkedConversation = async () => {
      setToast(route.draft !== undefined ? t("正在从 CLI 接收草稿…") : t("正在打开 CLI 会话…"));
      const current = useAtlasStore.getState();
      await current.refreshConversations();
      const target = useAtlasStore.getState().conversations.find((item) => item.id === route.conversationId);
      if (!target) {
        setToast(t("深链接中的对话不存在或已删除。"));
        return;
      }
      setSheet(null);
      go('chat');
      if (target.id !== useAtlasStore.getState().activeConversationId) skipDraftRestoreRef.current = true;
      await useAtlasStore.getState().openConversation(target);
      if (route.draft !== undefined) {
        writeDraft(target.id, route.draft);
        setInput(route.draft);
        setToast(route.draft ? t("CLI 草稿已载入输入框；检查后按 Enter 发送。") : t("已从 CLI 打开当前会话。"));
      }
    };
    void openLinkedConversation().catch((error: unknown) => {
      setToast(error instanceof Error ? error.message : t("无法打开深链接中的对话。"));
    });
  }), [go]);
  useEffect(() => {
    if (!window.atlasDesktop || !store.connected) return;
    let active = true;
    let busy = false;
    const poll = async () => {
      if (busy) return;
      busy = true;
      try {
        const result = await api<{ handoff: { conversation_id: string; draft: string } | null }>(
          store.apiBaseUrl, '/api/desktop/handoffs/next',
        );
        const handoff = result.handoff;
        if (!active || !handoff) return;
        const current = useAtlasStore.getState();
        await current.refreshConversations();
        const target = useAtlasStore.getState().conversations.find((item) => item.id === handoff.conversation_id);
        if (!target) { setToast(t("CLI 交接会话已删除，无法打开。")); return; }
        setSheet(null); go('chat');
        if (target.id !== useAtlasStore.getState().activeConversationId) skipDraftRestoreRef.current = true;
        await useAtlasStore.getState().openConversation(target);
        writeDraft(target.id, handoff.draft);
        setInput(handoff.draft);
        window.atlasDesktop?.focusApp?.();
        setToast(handoff.draft ? t("CLI 草稿已载入输入框；检查后按 Enter 发送。") : t("已从 CLI 打开当前会话。"));
      } catch { /* the local queue is idle when no CLI handoff is pending */ }
      finally { busy = false; }
    };
    // 只有前台活跃窗口轮询 700ms 交接队列，后台窗口不抢 CLI/Office 交接。
    const stopPolling = startVisibleInterval(() => void poll(), 700, { requireFocus: true });
    if (!document.hidden && document.hasFocus()) void poll();
    return () => { active = false; stopPolling(); };
  }, [go, store.apiBaseUrl, store.connected]);
  useEffect(() => {
    if (!window.atlasDesktop || !store.connected) return;
    let active = true;
    let busy = false;
    const poll = async () => {
      if (busy) return;
      busy = true;
      try {
        const result = await api<{ handoff: { conversation_id: string; host: string; document_name: string; address: string; selection: string } | null }>(
          store.apiBaseUrl, '/api/office/handoffs/next',
        );
        const handoff = result.handoff;
        if (!active || !handoff) return;
        const current = useAtlasStore.getState();
        await current.refreshConversations();
        const target = useAtlasStore.getState().conversations.find((item) => item.id === handoff.conversation_id);
        if (!target) { setToast(t("Office 选区已收到，但关联的 Atlas 会话不存在。")); return; }
        setSheet(null); go('chat');
        if (target.id !== useAtlasStore.getState().activeConversationId) skipDraftRestoreRef.current = true;
        await useAtlasStore.getState().openConversation(target);
        const draft = `请协助处理来自 Microsoft ${handoff.host} 的活动文档选区。下面是用户从 Office 加载项明确发送的内容；请给出修改后的完整文本，便于写回。\n\n文档：${handoff.document_name || '未命名文档'}\n位置：${handoff.address || '当前选区'}\n\n选区内容：\n${handoff.selection}\n\n完成后可用 /office writeback <文本> 将修改结果发送回 Office 加载项。`;
        writeDraft(target.id, draft); setInput(draft);
        window.atlasDesktop?.focusApp?.();
        setToast(t(`已将 ${handoff.host} 选区载入当前会话草稿；检查后手动发送。`));
      } catch { /* no pending Office selection */ }
      finally { busy = false; }
    };
    // 只有前台活跃窗口轮询 700ms 交接队列，后台窗口不抢 CLI/Office 交接。
    const stopPolling = startVisibleInterval(() => void poll(), 700, { requireFocus: true });
    if (!document.hidden && document.hasFocus()) void poll();
    return () => { active = false; stopPolling(); };
  }, [go, store.apiBaseUrl, store.connected]);
  // H8 §10.3/§10.4: the backend boots in parallel with the window; startup progress
  // drives the「启动中」surfaces and re-reads real data once the backend is ready.
  useEffect(() => window.atlasDesktop?.onBackendStartupProgress((progress) => {
    setStartupProgress(progress);
    useAtlasStore.getState().applyStartupProgress(progress);
  }), []);
  useEffect(() => {
    const connection = new WebConnectionSupervisor(
      (signal) => probeBackendHealth(store.apiBaseUrl, signal),
      async () => {
        const current = useAtlasStore.getState();
        if (!current.connected && !current.backendStarting && !current.conversationsLoading) {
          await current.initialize();
        }
      },
    );
    connectionRef.current = connection;
    const unsubscribe = connection.subscribe((state) => {
      setPendingComponents(state.components.filter(({ status }) => !isReadyComponent(status)).map(({ name }) => name));
      if (state.phase === 'offline' && state.consecutiveFailures >= 2 && useAtlasStore.getState().connected) {
        useAtlasStore.setState({ connected: false });
      }
    });
    const syncVisibility = () => connection.setVisible(document.visibilityState !== 'hidden');
    document.addEventListener('visibilitychange', syncVisibility);
    syncVisibility();
    connection.start();
    return () => {
      document.removeEventListener('visibilitychange', syncVisibility);
      unsubscribe();
      connection.stop();
      connectionRef.current = null;
    };
  }, [store.apiBaseUrl]);
  useEffect(() => {
    let stale = false;
    const refresh = () => void backend.getProcesses().then((items) => { if (!stale) setProcessCount(items.filter((item) => item.status === 'running').length); }).catch(() => { if (!stale) setProcessCount(null); });
    refresh(); const stopPolling = startVisibleInterval(refresh, 8000);
    return () => { stale = true; stopPolling(); };
  }, []);
  useEffect(() => {
    const id = store.activeConversationId;
    if (!id || !store.connected) { setConversationGoal(null); return; }
    let stale = false;
    void backend.getConversationGoal(id).then((result) => { if (!stale) setConversationGoal(result.goal as typeof conversationGoal); }).catch(() => { if (!stale) setConversationGoal(null); });
    return () => { stale = true; };
  }, [store.activeConversationId, store.connected]);
  useEffect(() => {
    const id = store.activeConversationId;
    if (!id || !store.connected) { setPeerInbox([]); return; }
    let stale = false;
    const refresh = () => void api<{ messages: typeof peerInbox }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(id)}/peer-inbox?unread_only=true`)
      .then((result) => { if (!stale) setPeerInbox(result.messages); })
      .catch(() => { if (!stale) setPeerInbox([]); });
    refresh();
    const stopPolling = startVisibleInterval(refresh, 5000);
    return () => { stale = true; stopPolling(); };
  }, [store.activeConversationId, store.connected, store.apiBaseUrl]);
  useEffect(() => {
    if (lastEventType !== 'run.completed' || !store.activeConversationId || !store.connected) return;
    let stale = false;
    const id = store.activeConversationId;
    void backend.getConversationGoal(id)
      .then((result) => { if (!stale) setConversationGoal(result.goal as typeof conversationGoal); })
      .catch(() => { if (!stale) setConversationGoal(null); });
    return () => { stale = true; };
  }, [lastEventType, store.activeConversationId, store.connected]);
  // After onboarding, open model settings once when no gateway key is saved.
  useEffect(() => {
    if (firstRunShownRef.current || !store.connected || store.conversationsLoading || store.apiKeyConfigured) return;
    firstRunShownRef.current = true;
    if (pref('onboarded') !== 'true') return;
    setSheet('models');
  }, [store.apiKeyConfigured, store.connected, store.conversationsLoading]);
  useEffect(() => window.atlasDesktop?.onMaximizeChange(setMaximized), []);
  useEffect(() => {
    const update = () => void window.atlasDesktop?.getSafeMode?.().then(setSafeModeActive).catch(() => undefined);
    update();
    return window.atlasDesktop?.onBackendStartupProgress((progress) => { if (progress.phase === 'ready') update(); });
  }, []);

  useEffect(() => {
    const activeTheme = applyStoredTheme(theme);
    document.querySelector('meta[name=theme-color]')?.setAttribute('content', themeInfo(activeTheme).windowColor);
    window.atlasDesktop?.setTheme?.(activeTheme);
    if (activeTheme !== theme) setTheme(activeTheme);
  }, [theme]);

  // 流式朗读由 <ReadAloudStream /> 在独立订阅里消费事件；这里不再订阅 activeEvents。


  // Toast auto-dismiss (2200ms, dedupe, cap) is owned by useToastQueue now.


  useEffect(() => {
    const addContextFile = (event: Event) => {
      const detail = (event as CustomEvent<{ path?: unknown; element?: unknown; label?: unknown }>).detail;
      if (typeof detail?.element === 'string' && detail.element.trim()) {
        const id = `${String(detail.path ?? '')}#${detail.element}`;
        setMentions((current) => current.some((item) => item.kind === 'element' && item.id === id)
          ? current
          : [...current, { kind: 'element', id, label: String(detail.label ?? detail.element), hint: `${String(detail.path ?? '')} · ${String(detail.element)}` }]);
        return;
      }
      const path = detail?.path;
      if (typeof path !== 'string' || !path.trim()) return;
      setMentions((current) => current.some((item) => item.kind === 'file' && item.id === path)
        ? current
        : [...current, { kind: 'file', id: path, label: path.split(/[\\/]/).filter(Boolean).at(-1) ?? path, hint: path }]);
    };
    window.addEventListener('atlas:add-context-file', addContextFile);
    return () => window.removeEventListener('atlas:add-context-file', addContextFile);
  }, []);

  // 滚动定位（进入会话回到原位、流式跟底）由 MessageThread 里的虚拟列表接管。

  const newTask = useCallback(() => {
    if (store.creatingConversation) return;
    go('chat');
    if (store.activeConversationId) skipDraftRestoreRef.current = true;
    store.beginConversationDraft(defaultWorkspace || null);
    setInput('');
    setAttachments([]);
    setHiddenAttachments([]);
    setFiles([]);
    setMentions([]);
    setEditing(null);
    editingDraftRef.current = null;
  }, [go, store, defaultWorkspace]);
  useEffect(() => {
    const startProjectConversation = (event: Event) => {
      const project = (event as CustomEvent<{ project?: { project_id: string; workspace_path?: string } }>).detail?.project;
      if (!project?.project_id || store.creatingConversation) return;
      go('chat');
      // A project keeps its own blank draft even when it points at the same
      // directory as another project; restore that scope instead of clearing it.
      store.beginConversationDraft(project.workspace_path || defaultWorkspace || null, project.project_id);
      setPendingProjectId(project.project_id);
      setInput(''); setAttachments([]); setHiddenAttachments([]); setFiles([]); setMentions([]); setEditing(null);
    };
    window.addEventListener('atlas:new-project-conversation', startProjectConversation);
    return () => window.removeEventListener('atlas:new-project-conversation', startProjectConversation);
  }, [defaultWorkspace, go, store]);
  // First run: once the backend answers and no model key is saved, walk through setup (only once).
  useEffect(() => {
    if (store.connected && store.configLoaded && !store.apiKeyConfigured && pref('onboarded') !== 'true') setOnboardingOpen(true);
  }, [store.connected, store.configLoaded, store.apiKeyConfigured]);
  useEffect(() => {
    if (!store.connected) return;
    let stale = false;
    let timer: number | undefined;
    // 启动瞬间组件还在拉起，"正在启动"类告警是暂态：每 5 秒复查，最多 60 秒，稳定后只报真正的问题。
    const STARTING = /正在启动|仍在启动|starting/i;
    const check = (attempt: number) => void api<{ checks?: Array<{ id: string; label: string; status: string; detail: string }> }>(store.apiBaseUrl, '/api/diagnostics')
      .then((report) => {
        if (stale) return;
        const problems = (report.checks ?? []).filter((item) => ['warning', 'error'].includes(item.status));
        const transient = problems.some((item) => STARTING.test(item.detail));
        if (transient && attempt < 12) { timer = window.setTimeout(() => check(attempt + 1), 5000); return; }
        setStartupWarning(problems.length ? problems.slice(0, 3).map((item) => `${item.label}：${item.detail}`).join('；') : '');
      }).catch(() => undefined);
    check(0);
    return () => { stale = true; if (timer) window.clearTimeout(timer); };
  }, [store.connected, store.apiBaseUrl]);
  const closeOnboarding = () => { setOnboardingOpen(false); setPref('onboarded', 'true'); };

  const stopWakeCapture = () => {
    const session = wakeSessionRef.current;
    wakeSessionRef.current = null;
    if (!session) return;
    session.processor.disconnect(); session.stream.getTracks().forEach((track) => track.stop());
    void session.context.close();
    try { if (session.socket.readyState === WebSocket.OPEN) session.socket.send(JSON.stringify({ type: 'end' })); session.socket.close(); } catch { /* socket already closed */ }
  };
  const startVoice = async () => {
    if (voiceOpen) { setVoiceOpen(false); return; }
    if (dictationStartingRef.current) { setToast(t("语音识别正在连接，请稍等后再切换模式")); return; }
    stopWakeCapture();
    if (dictationRef.current) await stopSpeechInput();
    if (!navigator.mediaDevices?.getUserMedia) { setToast(t("当前设备没有麦克风访问能力")); return; }
    cancelRoutedSpeech();
    setVoiceOpen(true);
  };

  const dismissMemoryMarkerReview = () => {
    if (!memoryMarkerDrafts) return;
    setMemoryMarkerDrafts(null);
    setToast(t("消息已发送；记忆标记未保存"));
  };
  const saveMemoryMarkerDrafts = async () => {
    if (!memoryMarkerDrafts?.length || memoryMarkerSaving) return;
    setMemoryMarkerSaving(true);
    let saved = 0;
    try {
      for (const item of memoryMarkerDrafts) {
        await api<{ id: string; path: string }>(store.apiBaseUrl, '/api/memlib/add', {
          method: 'POST', json: { path: item.path, text: item.text, session: item.session, ref: item.ref },
        });
        saved += 1;
      }
      setMemoryMarkerDrafts(null);
      setToast(t(`已保存 ${saved} 条记忆`));
      window.dispatchEvent(new Event('atlas:memories-updated'));
    } catch (error) {
      if (saved) setMemoryMarkerDrafts((current) => current?.slice(saved) ?? null);
      setToast(t(`记忆保存${saved ? `（已保存 ${saved} 条）` : ''}失败：${error instanceof Error ? error.message : String(error)}`));
    } finally { setMemoryMarkerSaving(false); }
  };

  const generateConversationTitle = (conversationId = activeConversation?.id) => {
    if (!conversationId) { setToast(t("先打开一个会话再生成标题")); return; }
    setTitleBusy(true);
    void api<{ title: string }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/suggest-title`, { method: 'POST' })
      .then(({ title }) => {
        setTitleDraft(title);
        setTitlePreview({ conversationId, title });
      })
      .catch((error) => setToast(t(`生成标题失败，原标题保留：${error instanceof Error ? error.message : String(error)}`)))
      .finally(() => setTitleBusy(false));
  };

  const submitImpl = async (fromHome: boolean, immediate = false, inputOverride?: string) => {
    const submittedInput = inputOverride ?? input;
    if (!submittedInput.trim() && !attachments.length && !hiddenAttachments.length && !files.length && !mentions.length) return;
    const heldItems = store.queue[store.activeConversationId] ?? [];
    if (store.queuePaused[store.activeConversationId] && heldItems.length) {
      const choice = window.prompt(`此会话有 ${heldItems.length} 条暂停中的队列消息。输入 keep 保留，clear 清空，cancel 取消本次发送。`, 'keep');
      if (!choice || !['keep', 'clear'].includes(choice.trim().toLowerCase())) return;
      if (choice.trim().toLowerCase() === 'clear') heldItems.forEach((item) => store.removeQueued(store.activeConversationId, item.id));
    }
    if (!fromHome && submittedInput.trim() === '/title' && activeConversation) {
      setInput(''); writeDraft(store.activeConversationId, '');
      generateConversationTitle(activeConversation.id);
      return;
    }
    if (!fromHome && activeRun && !runDone && !immediate && !scheduleBypass.current) {
      setSchedulePromptOpen(true);
      return;
    }
    scheduleBypass.current = false;
    let text = serializeMentionContext(submittedInput, mentions);
    const memoryCandidates = extractMemoryMarkers(submittedInput);
    // Hidden element screenshots travel with the message but are not composer chips.
    const images = [...attachments, ...hiddenAttachments];
    const documents = files.map(({ name, mime, data_base64 }) => ({ name, mime, data_base64 }));
    for (const reference of mentions.filter((item) => item.kind === 'resource')) {
      const [server_name, ...uriParts] = reference.id.split('\n');
      const uri = uriParts.join('\n');
      const payload = await api<{ contents: Array<{ text?: string; mime_type?: string }> }>(store.apiBaseUrl, '/api/mcp/resources/read', {
        method: 'POST', json: { server_name, uri },
      });
      const content = payload.contents.map((item) => item.text ?? '').join('\n');
      const bytes = new TextEncoder().encode(content); let binary = ''; bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
      documents.push({ name: `mcp-${reference.label.replace(/[^\p{L}\p{N}._-]+/gu, '_')}.txt`, mime: 'text/plain', data_base64: btoa(binary) });
    }
    // `!command` runs straight in the terminal panel instead of going to the Agent.
    if (!fromHome && text.trim().startsWith('!') && text.trim().length > 1) {
      if (typeof activeConversation?.workspace !== 'string' || !activeConversation.workspace) { setToast(t("先选工作目录，终端会在那里打开")); return; }
      // SSH workspaces are served by the remote PTY path, so the same panel
      // handles them; no local-only gate here.
      setTerminalCommand({ id: crypto.randomUUID(), text: text.trim().slice(1).trim() });
      setInput('');
      writeDraft(store.activeConversationId, '');
      showInspectorTab('terminal');
      return;
    }
    if (editing && !fromHome) {
      const quoted = quotedMessageIds(mentions);
      const refs = { files: mentions.filter((item) => item.kind === 'file').map((item) => item.id), conversations: [], ...(quoted.length ? { quotes: quoted } : {}) };
      const composer = composerContextInput(submittedInput, mentions);
      // Reuse the full composer payload; the helper also rejects empty/no-op edits
      // so Enter in edit mode never truncates a message without a replacement.
      const edit = buildComposerEditSubmit(
        createComposerEditSession({ messageId: editing.id, originalText: editing.original }),
        { text: submittedInput, attachments: images, files, mentions },
        { rewindFiles: editing.rewindFiles },
      );
      if (!edit.ok) { setToast(t(edit.error)); return; }
      const { messageId, rewindFiles } = edit.payload;
      editRestoreSeqRef.current += 1;
      setInput('');
      setAttachments([]);
      setHiddenAttachments([]);
      setFiles([]);
      setStagedAttachments([]);
      attachmentQueue.clear(attachmentOwnerKey);
      setMentions([]);
      setEditing(null);
      editingDraftRef.current = null;
      void store.editMessage(messageId, text, images, documents, refs, composer, { rewindFiles }).then((result) => {
        if (!result) return;
        const parts = [`撤回了 ${result.removed_messages} 条消息`];
        parts.push(result.restored_files.length ? `恢复了 ${result.restored_files.length} 个文件` : '没有文件需要恢复');
        if (result.skipped.length) parts.push(`${result.skipped.length} 个文件没能恢复`);
        setToast(t(`已修改并重新发送：${parts.join('，')}`));
      });
      return;
    }
    if (fromHome && homeMode === 'image') {
      setCreatePrompt(text.trim());
      setInput('');
      go('create');
      return;
    }
    setInput('');
    writeDraft(store.activeConversationId, '');
    setAttachments([]);
    setHiddenAttachments([]);
    setFiles([]);
    setStagedAttachments([]);
    attachmentQueue.clear(attachmentOwnerKey);
    setMentions([]);
    if (fromHome) {
      go('chat');
      // Home always starts something new, unless the open conversation is still empty.
      if (store.activeConversationId && messages.length) {
        skipDraftRestoreRef.current = true;
        store.beginConversationDraft(defaultWorkspace || null);
      }
    }
    const quoted = quotedMessageIds(mentions);
    const refs = { files: mentions.filter((item) => item.kind === 'file').map((item) => item.id), conversations: [], ...(quoted.length ? { quotes: quoted } : {}) };
    const composer = composerContextInput(submittedInput, mentions);
    setMentions([]);
    const messageSkills = resolveMessageSkillReferences(text, store.skills.map((skill) => skill.name));
    const existingOverrides = useAtlasStore.getState().pendingRunOverrides;
    store.setPendingRunOverrides({ ...existingOverrides, tool_deny: computerUseEnabled ? existingOverrides?.tool_deny : [...new Set([...(existingOverrides?.tool_deny ?? []), 'computer_*'])] });
    const sent = immediate && activeRun && !runDone
      ? store.sendNow(text, images, documents, refs, composer)
      : store.sendMessage(text, images, documents, refs, undefined, undefined, messageSkills, composer);
    void sent.then(async () => {
      const projectId = pendingProjectId;
      const conversationId = useAtlasStore.getState().activeConversationId;
      if (memoryCandidates.length) {
        let sourceMessageId = '';
        if (conversationId) {
          for (let attempt = 0; attempt < 5 && !sourceMessageId; attempt += 1) {
            if (attempt) await new Promise((resolve) => window.setTimeout(resolve, 180));
            const rows = await api<Array<{ id?: string; role?: string; content?: unknown }>>(
              store.apiBaseUrl, `/api/conversations/${encodeURIComponent(conversationId)}/messages?limit=30`,
            ).catch(() => []);
            const source = [...rows].reverse().find((row) => row.role === 'user'
              && typeof row.content === 'string' && row.content.trim() === submittedInput.trim());
            sourceMessageId = String(source?.id ?? '');
          }
        }
        const ref = sourceMessageId && conversationId ? `${conversationId}@${sourceMessageId}` : '';
        setMemoryMarkerDrafts(memoryCandidates.map((candidate) => ({
          text: candidate, path: '我.md', session: ref ? conversationId : undefined, ref: ref || undefined,
        })));
      }
      if (!projectId || !conversationId) return;
      try {
        await api(store.apiBaseUrl, `/api/projects/${encodeURIComponent(projectId)}/conversations`, { method: 'POST', json: { conversation_id: conversationId } });
        window.dispatchEvent(new Event('atlas:projects-updated'));
      } catch (error) { setToast(t(`会话已创建，但未能归入项目：${error instanceof Error ? error.message : String(error)}`)); }
      setPendingProjectId('');
    });
  };
  // 提交回调保持稳定身份（ref 指向最新实现），全局语音/快捷键订阅不再每次渲染重挂。
  const submitRef = useRef(submitImpl);
  submitRef.current = submitImpl;
  const submit = useCallback((fromHome: boolean, immediate = false, inputOverride?: string) =>
    submitRef.current(fromHome, immediate, inputOverride), []);
  /** Images go to the model as pictures; every other file rides along as a document. */
  const addFiles = (picked: FileList | File[] | null) => {
    if (!picked?.length) return;
    const all = Array.from(picked);
    const imageTypes = ['image/png', 'image/jpeg', 'image/webp'];
    addDocuments(all.filter((file) => !imageTypes.includes(file.type)));
    const images = all.filter((file) => imageTypes.includes(file.type));
    if (images.length) addImages(images);
  };
  const addFolderReferences = (folders: Array<{ name: string; path: string; count: number }>) => {
    const references = folders.map((folder) => {
      const json = JSON.stringify({ folder_reference: folder.path, file_count: folder.count });
      const bytes = new TextEncoder().encode(json);
      let binary = '';
      bytes.forEach((byte) => { binary += String.fromCharCode(byte); });
      return { name: `📁 ${folder.name}（${folder.count} 个文件）`, mime: 'application/vnd.atlas.folder-reference+json', data_base64: btoa(binary), size: bytes.length };
    });
    setFiles((current) => [...current, ...references]);
    setToast(t(`已加入 ${folders.length} 个文件夹引用；只发送路径和文件数`));
  };
  const isWindowFileDrop = (event: ReactDragEvent<HTMLElement>) =>
    (view === 'chat' || view === 'home') && hasFileDropPayload(event.dataTransfer)
      && !isBlockedFileDropTarget(event.target);
  const onWindowDragOver = (event: ReactDragEvent<HTMLElement>) => {
    if (!isWindowFileDrop(event)) return;
    event.preventDefault();
    setWindowFileDrop(true);
    setWindowFileDropCount(dropItemCount(event.dataTransfer));
  };
  const onWindowDrop = (event: ReactDragEvent<HTMLElement>) => {
    if (!isWindowFileDrop(event)) { setWindowFileDrop(false); setWindowFileDropCount(0); return; }
    event.preventDefault();
    event.stopPropagation();
    setWindowFileDrop(false);
    setWindowFileDropCount(0);
    void readDroppedItems(event.dataTransfer).then(({ files: droppedFiles, folders }) => {
      if (folders.length) addFolderReferences(folders);
      if (droppedFiles.length) addFiles(droppedFiles);
    }).catch((error: unknown) => setToast(t(`读取拖入内容失败：${error instanceof Error ? error.message : String(error)}`)));
  };
  const addDocuments = (picked: File[]) => {
    if (!picked.length) return;
    const tooBig = picked.find((file) => file.size > 10 * 1024 * 1024);
    if (tooBig) { setToast(t(`${tooBig.name} 超过 10 MB，发不了`)); return; }
    const pendingBytes = attachmentTasks.filter((task) => task.kind === 'file' && task.state !== 'done').reduce((sum, task) => sum + task.size, 0);
    if (files.reduce((sum, file) => sum + file.size, 0) + pendingBytes + picked.reduce((sum, file) => sum + file.size, 0) > 20 * 1024 * 1024) { setToast(t("一条消息的文件加起来不能超过 20 MB")); return; }
    attachmentQueue.enqueue(attachmentOwnerKey, picked.map((file) => ({ file, kind: 'file' as const })));
  };
  const addImages = (picked: File[]) => {
    const queuedImages = attachmentTasks.filter((task) => task.kind === 'image');
    const existingCount = Math.max(attachments.length, queuedImages.length) + hiddenAttachments.length;
    const selected = picked.slice(0, Math.max(0, 4 - existingCount));
    if (!selected.length) { setToast(t("每条消息最多 4 张图片")); return; }
    if (selected.some((file) => file.size > 4 * 1024 * 1024)) { setToast(t("单张图片不能超过 4 MiB")); return; }
    const pendingBytes = queuedImages.filter((task) => task.state !== 'done').reduce((sum, task) => sum + task.size, 0);
    const queuedBytes = [...attachments, ...hiddenAttachments].reduce((sum, image) => sum + imageDataUrlBytes(image), 0);
    if (queuedBytes + pendingBytes + selected.reduce((sum, file) => sum + file.size, 0) > 8 * 1024 * 1024) { setToast(t("单条消息的图片总大小不能超过 8 MiB")); return; }
    attachmentQueue.enqueue(attachmentOwnerKey, selected.map((file) => ({ file, kind: 'image' as const })));
  };
  const cancelAttachmentUpload = () => { attachmentQueue.cancelOwner(attachmentOwnerKey); };
  const retryAttachmentItem = (id: string) => { attachmentQueue.retry(id); };
  const cancelAttachmentItem = (id: string) => { attachmentQueue.cancel(id); };
  const addRecentScreenshots = (screenshots: RecentScreenshot[]) => {
    const available = Math.max(0, 4 - attachments.length - hiddenAttachments.length);
    if (!available) { setToast(t("每条消息最多 4 张图片")); return; }
    const selected = screenshots.filter((item) => !attachments.includes(item.dataUrl)).slice(0, available);
    if (selected.length) addImages(selected.map((item, index) => imageFileFromDataUrl(item.dataUrl, `截图-${index + 1}.png`)));
    setToast(selected.length < screenshots.length ? t(`已加入 ${selected.length} 张截图；每条消息最多 4 张图片`) : t(`已加入 ${selected.length} 张截图`));
  };
  const addRecentScreenshot = (screenshot: RecentScreenshot) => addRecentScreenshots([screenshot]);
  const captureWindow = async (sourceId: string) => {
    const conversationId = useAtlasStore.getState().activeConversationId;
    try {
      const screenshot = await window.atlasDesktop?.captureWindow?.(sourceId, conversationId);
      if (!screenshot) return;
      setRecentScreenshots((items) => [screenshot, ...items.filter((item) => item.id !== screenshot.id)].slice(0, 8));
      addRecentScreenshot(screenshot);
    } catch (error) { setToast(t(`窗口截图失败：${error instanceof Error ? error.message : String(error)}`)); }
  };
  const imageDataUrlBytes = (dataUrl: string) =>
    Math.max(0, Math.floor((dataUrl.length - dataUrl.indexOf(',') - 1) * 3 / 4));
  const composerImageBytes = () => {
    const applied = [...attachments, ...hiddenAttachments].reduce((sum, image) => sum + imageDataUrlBytes(image), 0);
    const pending = attachmentTasks.filter((task) => task.kind === 'image' && task.state !== 'done').reduce((sum, task) => sum + task.size, 0);
    return applied + pending;
  };
  /** Synchronously add ready PNG bytes as a visible composer attachment. */
  const attachReadyImage = (dataUrl: string, label: string): boolean => {
    if (attachments.length + hiddenAttachments.length >= 4) { setToast(t("每条消息最多 4 张图片")); return false; }
    const bytes = imageDataUrlBytes(dataUrl);
    if (bytes > 4 * 1024 * 1024) { setToast(t(`${label}超过 4 MiB，无法附加`)); return false; }
    if (composerImageBytes() + bytes > 8 * 1024 * 1024) { setToast(t("单条消息的图片总大小不能超过 8 MiB")); return false; }
    setAttachments((current) => current.length + hiddenAttachments.length < 4 ? [...current, dataUrl] : current);
    setToast(t(`${label}已添加到输入框`));
    return true;
  };
  /** Attach an element screenshot the Agent needs but the user did not pick as an image chip. */
  const attachHiddenImage = (dataUrl: string, label: string): boolean => {
    if (attachments.length + hiddenAttachments.length >= 4) { setToast(t("每条消息最多 4 张图片，元素截图未能附加")); return false; }
    const bytes = imageDataUrlBytes(dataUrl);
    if (bytes > 4 * 1024 * 1024 || composerImageBytes() + bytes > 8 * 1024 * 1024) {
      setToast(t("元素截图过大，未能附加"));
      return false;
    }
    setHiddenAttachments((current) => current.includes(dataUrl) ? current : [...current, dataUrl]);
    setToast(t(`${label}已作为隐藏附件附加，发送时会随消息带上`));
    return true;
  };
  const attachReadyImageRef = useRef(attachReadyImage);
  attachReadyImageRef.current = attachReadyImage;
  // Stable identity: the virtual list hands this to every message row.
  const attachAnnotatedImage = useCallback(
    (dataUrl: string) => attachReadyImageRef.current(dataUrl, t("批注图片")),
    [],
  );
  const attachDrawing = (dataUrl: string): boolean => {
    if (attachments.length + hiddenAttachments.length >= 4) { setToast(t("每条消息最多 4 张图片")); return false; }
    const bytes = imageDataUrlBytes(dataUrl);
    if (bytes > 4 * 1024 * 1024) { setToast(t("白板图片超过 4 MiB，无法附加")); return false; }
    if (composerImageBytes() + bytes > 8 * 1024 * 1024) { setToast(t("单条消息的图片总大小不能超过 8 MiB")); return false; }
    addImages([imageFileFromDataUrl(dataUrl, '白板.png')]);
    setToast(t("白板已作为图片附加到当前消息"));
    return true;
  };
  const chooseWorkspace = async () => {
    const current = typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : store.draftWorkspace ?? undefined;
    const picked = window.atlasDesktop?.selectDirectory
      ? await window.atlasDesktop.selectDirectory(current)
      : window.prompt('工作目录的完整路径', current ?? '')?.trim() || null;
    if (!picked) return;
    const conversationId = useAtlasStore.getState().activeConversationId;
    if (conversationId) store.setWorkspace(conversationId, picked);
    else store.setDraftWorkspace(picked);
    setPref('default-workspace', picked);
    setDefaultWorkspace(picked);
    setToast(t(`工作目录：${picked}`));
  };
  const stopSpeechInput = async (send = speechAutoSend) => {
    const session = dictationRef.current;
    if (!session) { setListening(false); return; }
    dictationStoppingRef.current = true;
    dictationRef.current = null;
    session.processor.disconnect(); session.stream.getTracks().forEach((track) => track.stop());
    setListening(false);
    try {
      if (session.socket.readyState === WebSocket.OPEN) {
        await new Promise<void>((resolve) => {
          const timeout = window.setTimeout(resolve, 1200);
          session.stopResolver = () => { window.clearTimeout(timeout); resolve(); };
          session.socket.send(JSON.stringify({ type: 'end' }));
        });
      }
    } catch { /* socket already closed */ }
    session.stopResolver = undefined;
    try { session.socket.close(); } catch { /* already closed */ }
    void session.context.close();
    dictationStoppingRef.current = false;
    const transcript = session.finalText.trim();
    if (send && transcript) {
      const content = `${session.prefix}${session.prefix ? ' ' : ''}${transcript}`.trim();
      setInput(content);
      await submit(false, true, content);
      setToast(t("语音转写已自动发送"));
    }
  };
  const toggleSpeechInput = async (startOnly = false) => {
    if (voiceOpen) { setVoiceOpen(false); setToast(t("已结束语音通话；再次操作可开始听写")); return; }
    if (dictationStoppingRef.current) return;
    if (listening || dictationRef.current) { if (!startOnly) void stopSpeechInput(); return; }
    if (dictationStartingRef.current) return;
    if (!navigator.mediaDevices?.getUserMedia) { setToast(t("当前环境无法访问麦克风")); return; }
    stopWakeCapture();
    dictationStartingRef.current = true;
    setDictationStarting(true);
    // 启动过程中任何一步失败都要回收已打开的麦克风/音频上下文/socket，避免泄漏。
    let openedStream: MediaStream | null = null;
    let openedContext: AudioContext | null = null;
    let openedSocket: WebSocket | null = null;
    try {
      setToast(t("正在连接本地语音识别；首次使用会自动下载模型并显示进度"));
      const selectedInput = await getSelectedInputStream({ channelCount: 1, echoCancellation: true, noiseSuppression: true });
      const stream = selectedInput.stream;
      openedStream = stream;
      if (voiceOpen) { stream.getTracks().forEach((track) => track.stop()); return; }
      if (selectedInput.usedFallback) setToast(t("所选麦克风已断开，已回落到系统默认输入设备。"));
      const context = new AudioContext();
      openedContext = context;
      const source = context.createMediaStreamSource(stream);
      const processor = context.createScriptProcessor(4096, 1, 1);
      const socketUrl = new URL('/ws/asr', store.apiBaseUrl);
      socketUrl.protocol = socketUrl.protocol === 'https:' ? 'wss:' : 'ws:';
      const socket = new WebSocket(socketUrl);
      openedSocket = socket;
      const session: { socket: WebSocket; stream: MediaStream; context: AudioContext; processor: ScriptProcessorNode; prefix: string; finalText: string; stopResolver?: () => void } = { socket, stream, context, processor, prefix: input.trim(), finalText: '' };
      dictationRef.current = session;
      const render = (partial = '') => setInput(`${session.prefix}${session.prefix ? ' ' : ''}${session.finalText}${partial}`);
      socket.onmessage = (event) => {
        try {
        const message = JSON.parse(String(event.data)) as { type?: string; text?: string; detail?: string; progress?: number };
          if (message.type === 'final' && message.text) { session.finalText += `${session.finalText ? ' ' : ''}${message.text}`; render(); }
          else if (message.type === 'ended') session.stopResolver?.();
          else if (message.type === 'partial') render(message.text || '');
          else if (message.type === 'preparing') setToast(message.detail || t("正在准备本地语音模型…"));
          else if (message.type === 'progress') setToast(t(`正在下载语音模型… ${Math.round(Number(message.progress || 0) * 100)}%`));
          else if (message.type === 'ready') setToast(t("本地语音模型已就绪"));
          else if (message.type === 'error') setToast(message.detail || t("本地语音识别失败"));
        } catch { /* ignore malformed ASR event */ }
      };
      socket.onerror = () => setToast(t("本地语音识别连接失败"));
      socket.onclose = () => { if (dictationRef.current === session) { dictationRef.current = null; setListening(false); } };
      await new Promise<void>((resolve, reject) => { socket.addEventListener('open', () => resolve(), { once: true }); socket.addEventListener('error', () => reject(new Error(t("本地语音识别连接失败"))), { once: true }); });
      const downsample = (samples: Float32Array, from: number) => {
        if (from <= 16000) return samples;
        const ratio = from / 16000;
        const output = new Float32Array(Math.floor(samples.length / ratio));
        for (let i = 0; i < output.length; i++) output[i] = samples[Math.floor(i * ratio)];
        return output;
      };
      processor.onaudioprocess = (event) => {
        if (socket.readyState !== WebSocket.OPEN) return;
        const samples = downsample(event.inputBuffer.getChannelData(0), context.sampleRate);
        const pcm = new Int16Array(samples.length);
        for (let i = 0; i < samples.length; i++) pcm[i] = Math.max(-1, Math.min(1, samples[i])) * 0x7fff;
        socket.send(pcm.buffer);
      };
      source.connect(processor); processor.connect(context.destination);
      setListening(true); setToast(t("正在使用本地语音识别；再次点击麦克风或按全局快捷键结束"));
    } catch (error) {
      const session = dictationRef.current;
      if (session) {
        session.processor.disconnect();
        session.stream.getTracks().forEach((track) => track.stop());
        try { session.socket.close(); } catch { /* socket may never have opened */ }
        void session.context.close();
      } else {
        openedStream?.getTracks().forEach((track) => track.stop());
        try { openedSocket?.close(); } catch { /* socket may never have opened */ }
        if (openedContext) void openedContext.close();
      }
      dictationRef.current = null; setListening(false);
      setToast(t(`语音听写启动失败：${error instanceof Error ? error.message : String(error)}`));
    } finally { dictationStartingRef.current = false; setDictationStarting(false); }
  };
  const toggleSpeechInputRef = useRef(toggleSpeechInput);
  toggleSpeechInputRef.current = toggleSpeechInput;
  useEffect(() => {
    setPref('wake-enabled', String(wakeEnabled));
  }, [wakeEnabled]);
  useEffect(() => window.atlasDesktop?.onVoiceHotkeyStop?.(() => {
    if (voiceOpen) setVoiceOpen(false);
    void stopSpeechInput(false).finally(() => window.atlasDesktop?.acknowledgeVoiceHotkeyStop?.());
  }), [voiceOpen, speechAutoSend]);
  useEffect(() => window.atlasDesktop?.onVoiceHudResult?.((transcript) => {
    const text = transcript.trim();
    if (!text) return;
    setInput(text);
    if (speechAutoSend) {
      window.setTimeout(() => { void submit(false, true, text); }, 0);
    } else {
      setToast(t("语音转写已放入草稿"));
    }
  }), [speechAutoSend, submit]);
  useEffect(() => {
    setPref('wake-word', wakeWord);
  }, [wakeWord]);
  useEffect(() => {
    if (!wakeEnabled || voiceOpen || listening || dictationStarting || !store.connected || !navigator.mediaDevices?.getUserMedia) return;
    let active = true;
    let starting = false;
    const stop = () => {
      const session = wakeSessionRef.current;
      wakeSessionRef.current = null;
      if (!session) return;
      session.processor.disconnect(); session.stream.getTracks().forEach((track) => track.stop()); void session.context.close();
      try { session.socket.send(JSON.stringify({ type: 'end' })); session.socket.close(); } catch { /* socket already closed */ }
    };
    const begin = async () => {
      if (starting || !active || voiceOpen) return;
      starting = true;
      let openedStream: MediaStream | null = null;
      let openedContext: AudioContext | null = null;
      let openedSocket: WebSocket | null = null;
      let assigned = false;
      try {
        if (!active) return;
        const selectedInput = await getSelectedInputStream({ channelCount: 1, echoCancellation: true, noiseSuppression: true });
        const stream = selectedInput.stream;
        openedStream = stream;
        if (selectedInput.usedFallback) setToast(t("所选麦克风已断开，唤醒监听已回落到系统默认输入设备。"));
        const context = new AudioContext(); openedContext = context;
        const source = context.createMediaStreamSource(stream); const processor = context.createScriptProcessor(4096, 1, 1);
        const url = new URL('/ws/asr', store.apiBaseUrl); url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:';
        const socket = new WebSocket(url); openedSocket = socket;
        const session = { socket, stream, context, processor }; wakeSessionRef.current = session; assigned = true;
        socket.onmessage = (event) => {
          try {
            const message = JSON.parse(String(event.data)) as { type?: string; text?: string; progress?: number; detail?: string };
            if (message.type === 'error') { setToast(message.detail || t("本地唤醒词模型准备失败")); return; }
            if (message.type === 'progress') { setToast(t(`正在准备本地唤醒识别… ${Math.round(Number(message.progress || 0) * 100)}%`)); return; }
            if (message.type !== 'final' || !message.text) return;
            setWakeTranscript(message.text);
            const normalize = (value: string) => value.toLocaleLowerCase().replace(/[\s，。！？,.!?]/g, '');
            if (normalize(message.text).includes(normalize(wakeWord)) && active) { stop(); setWakeTranscript(''); setVoiceOpen(true); }
          } catch { /* ignore malformed local ASR response */ }
        };
        socket.onclose = () => { if (wakeSessionRef.current === session) wakeSessionRef.current = null; };
        await new Promise<void>((resolve, reject) => { socket.addEventListener('open', () => resolve(), { once: true }); socket.addEventListener('error', () => reject(new Error(t("本地唤醒监听连接失败"))), { once: true }); });
        processor.onaudioprocess = (event) => {
          if (socket.readyState !== WebSocket.OPEN) return;
          const data = event.inputBuffer.getChannelData(0); const ratio = context.sampleRate / 16000; const samples = ratio <= 1 ? data : Float32Array.from({ length: Math.floor(data.length / ratio) }, (_, index) => data[Math.floor(index * ratio)]);
          const pcm = new Int16Array(samples.length); for (let i = 0; i < samples.length; i++) pcm[i] = Math.max(-1, Math.min(1, samples[i])) * 0x7fff;
          socket.send(pcm.buffer);
        };
        source.connect(processor); processor.connect(context.destination);
      } catch {
        stop();
        if (!assigned) {
          openedStream?.getTracks().forEach((track) => track.stop());
          try { openedSocket?.close(); } catch { /* socket may never have opened */ }
          if (openedContext) void openedContext.close();
        }
      }
      finally { starting = false; }
    };
    void begin();
    return () => { active = false; stop(); };
  }, [wakeEnabled, wakeWord, voiceOpen, listening, dictationStarting, store.connected, store.apiBaseUrl]);
  const readLastReply = () => {
    const lastReply = [...messages].reverse().find((message) => message.role === 'assistant')?.content || (runDone ? latestReply() : '');
    if (!lastReply || !('speechSynthesis' in window)) { setToast(t("还没有可以朗读的回复")); return; }
    cancelRoutedSpeech();
    speakText(lastReply);
  };
  const toggleVoiceOutput = () => {
    const enabled = !voiceOutput;
    setVoiceOutput(enabled);
    setPref('voice-output', String(enabled));
    if (!enabled) cancelRoutedSpeech();
    setToast(enabled ? t("新回复会自动朗读") : t("已关闭自动朗读"));
  };
  const chooseTheme = (next: Theme) => { clearCustomTheme(); setTheme(next); setPref('appearance', next); setPref('theme-mode', 'manual'); };
  const toggleTheme = () => { const next = nextTheme(theme); chooseTheme(next); setToast(t(`已切换到${themeInfo(next).label}`)); };
  const toggleMini = () => {
    if (narrow) {
      if (!expandNarrowSidebar && inspectorOpen) toggleInspector(false);
      setExpandNarrowSidebar(!expandNarrowSidebar);
      return;
    }
    setSideMini((current) => { setPref('sidebar-mini', String(!current)); return !current; });
  };
  const changeSidebarZoom = (zoom: SidebarZoom) => { setSidebarZoom(zoom); setPref('sidebar-zoom', zoom); };
  const createUserSidebarPage = (pageTitle: string) => {
    const title = pageTitle.trim();
    if (!title) return;
    const page = { id: `page-${crypto.randomUUID()}`, title: title.slice(0, 80), description: '', content: '' };
    setUserSidebarPages((pages) => [...pages, page]); setSelectedUserSidebarPageId(page.id); go('user-page');
  };
  const renameUserSidebarPage = (id: string, pageTitle: string) => {
    const title = pageTitle.trim();
    if (title) setUserSidebarPages((pages) => pages.map((page) => page.id === id ? { ...page, title: title.slice(0, 80) } : page));
  };
  const deleteUserSidebarPage = (id: string) => {
    const page = userSidebarPages.find((item) => item.id === id);
    if (!page) return;
    const remaining = userSidebarPages.filter((item) => item.id !== id);
    setUserSidebarPages(remaining);
    if (selectedUserSidebarPageId === id) { setSelectedUserSidebarPageId(remaining[0]?.id ?? ''); if (!remaining.length) go('home'); }
  };
  const moveUserSidebarPage = (id: string, direction: -1 | 1) => setUserSidebarPages((pages) => {
    const index = pages.findIndex((page) => page.id === id); const target = index + direction;
    if (index < 0 || target < 0 || target >= pages.length) return pages;
    const next = [...pages]; [next[index], next[target]] = [next[target], next[index]]; return next;
  });
  const updateUserSidebarPage = (updated: UserSidebarPageDefinition) => setUserSidebarPages((pages) => pages.map((page) => page.id === updated.id ? updated : page));
  const toggleInspector = (open?: boolean) => {
    if (narrow && open !== false) setExpandNarrowSidebar(false);
    setInspectorOpen((current) => {
      const next = open ?? !current;
      setPref('canvas', String(next));
      return next;
    });
  };
  const applyWorkspaceLayout = (preset: 'daily' | 'reading' | 'workbench') => {
    updateLayout({ leftCollapsed: preset === 'reading' });
    toggleInspector(preset === 'workbench');
  };
  const showInspectorTab = (tab: InspectorTab) => { setInspectorTab(tab); toggleInspector(true); };
  // W7-4 terminal shortcut host. Sidebar collapse (Ctrl+B) and composer focus
  // (Ctrl+L) already live in the App shortcut dispatcher; only the terminal
  // toggle is new here, and it must not fight the editor-focused guards.
  useGlobalShortcuts({
    id: 'terminal.toggle',
    combo: ['Ctrl+`'],
    description: t("打开/关闭终端面板"),
    handler: () => {
      if (view !== 'chat' || focusedLayout) return;
      if (inspectorOpen && inspectorTab === 'terminal') toggleInspector(false);
      else showInspectorTab('terminal');
    },
  });
  useEffect(() => {
    const onSelectionToDraft = (event: Event) => {
      const detail = (event as CustomEvent<{ text?: unknown; messageId?: unknown }>).detail;
      const text = detail?.text;
      if (typeof text !== 'string' || !text.trim()) return;
      const messageId = typeof detail?.messageId === 'string' ? detail.messageId : '';
      // 有原文消息 id 时走引用芯片：后端按 id 重读原文，避免把同一段文字重复塞进提示词。
      if (messageId && useAtlasStore.getState().activeConversationId) {
        const label = text.trim().replace(/\s+/g, ' ').slice(0, 80);
        setMentions((current) => [
          ...current.filter((item) => !(item.kind === 'quote' && item.id === messageId)),
          { kind: 'quote', id: messageId, label, hint: text.trim().slice(0, 300) },
        ]);
        go('chat');
        setToast(t("已引用这段消息；发送时会附上原文"));
        requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus());
        return;
      }
      const quote = text.trim().split(/\r?\n/).map((line) => `> ${line}`).join('\n');
      go('chat');
      setInput((current) => `${current.trim() ? `${current.trimEnd()}\n\n` : ''}${quote}\n\n`);
      setToast(t("已把选中文本加入消息草稿"));
      requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus());
    };
    window.addEventListener('atlas:add-selection-to-draft', onSelectionToDraft);
    return () => window.removeEventListener('atlas:add-selection-to-draft', onSelectionToDraft);
  }, [go]);
  useEffect(() => {
    const onSelectionForSideChat = (event: Event) => {
      const text = (event as CustomEvent<{ text?: unknown }>).detail?.text;
      if (typeof text === 'string' && text.trim() && store.activeConversationId) window.atlasDesktop?.openSideChatWindow?.(store.activeConversationId, `请围绕这段选中文本追问：\n\n> ${text.trim()}`);
    };
    window.addEventListener('atlas:side-chat-selection', onSelectionForSideChat);
    return () => window.removeEventListener('atlas:side-chat-selection', onSelectionForSideChat);
  }, [store.activeConversationId]);
  useEffect(() => {
    const onChartSelection = (event: Event) => {
      const detail = (event as CustomEvent<{ node?: unknown; source?: unknown }>).detail;
      const node = typeof detail?.node === 'string' ? detail.node.slice(0, 300) : '';
      const source = typeof detail?.source === 'string' ? detail.source.slice(0, 4000) : '';
      if (node) void useAtlasStore.getState().sendMessage(`我在图表中选择了节点“${node}”。请解释它与图中其他节点的关系，并根据需要继续修改图表。\n\n图表源码：\n\`\`\`mermaid\n${source}\n\`\`\``);
    };
    window.addEventListener('atlas:chart-selection', onChartSelection);
    return () => window.removeEventListener('atlas:chart-selection', onChartSelection);
  }, []);
  useEffect(() => window.atlasDesktop?.onFloatingComposerSubmit?.((text) => {
    go('chat');
    void useAtlasStore.getState().sendMessage(text);
  }), [go]);
  useEffect(() => window.atlasDesktop?.onFloatingDraft?.(({ text, conversationId }) => {
    const state = useAtlasStore.getState();
    go('chat');
    const target = conversationId ? state.conversations.find((item) => item.id === conversationId) : undefined;
    if (target && target.id !== state.activeConversationId) {
      void state.openConversation(target).then(() => { writeDraft(target.id, text); setInput(text); });
      return;
    }
    writeDraft(state.activeConversationId, text);
    setInput(text);
  }), [go]);
  // C6R: /review「打开文件」请求 → 切到文件面板;FilesPanel 自己消费请求并定位行。
  useEffect(() => { if (storeData.fileOpenRequest) showInspectorTab('files'); }, [storeData.fileOpenRequest]);
  useEffect(() => {
    const openPreview = (event: Event) => {
      const path = (event as CustomEvent<{ path?: string }>).detail?.path;
      if (!path) return;
      setPreviewFile(path);
      showInspectorTab('preview');
    };
    window.addEventListener('atlas:open-file-preview', openPreview);
    return () => window.removeEventListener('atlas:open-file-preview', openPreview);
  }, []);
  useEffect(() => {
    const revealInTree = (event: Event) => {
      const path = (event as CustomEvent<{ path?: string }>).detail?.path;
      if (!path) return;
      setPreviewFile(path);
      showInspectorTab('files');
    };
    window.addEventListener('atlas:reveal-file-in-tree', revealInTree);
    return () => window.removeEventListener('atlas:reveal-file-in-tree', revealInTree);
  }, []);
  const openConversation = (conversation: (typeof store.conversations)[number]) => {
    if (conversation.id !== store.activeConversationId) {
      setAttachments([]);
      setHiddenAttachments([]);
      setFiles([]);
      setMentions([]);
      setEditing(null);
      editingDraftRef.current = null;
    }
    go('chat');
    void store.openConversation(conversation);
  };
  const openConversationRef = useRef(openConversation);
  openConversationRef.current = openConversation;
  // Renderer half of the CUA PiP/indicator focus contract. The main process has
  // already focused the owning Atlas window; switching to the conversation that
  // started the CUA run is ours. A cold window may not have the conversation
  // list yet, so retry after one refresh before giving up.
  useEffect(() => {
    const desktop = typeof window === 'undefined' ? undefined : window.atlasDesktop;
    if (!desktop?.onCuaFocusSession) return undefined;
    const activate = (conversationId: string) => {
      const state = useAtlasStore.getState();
      if (state.activeConversationId === conversationId) { go('chat'); return true; }
      const conversation = state.conversations.find((item) => item.id === conversationId);
      if (!conversation) return false;
      openConversationRef.current(conversation);
      return true;
    };
    return desktop.onCuaFocusSession((request) => {
      const conversationId = typeof request?.conversationId === 'string' ? request.conversationId : '';
      if (!conversationId) return;
      window.focus?.();
      if (activate(conversationId)) return;
      void useAtlasStore.getState().refreshConversations()
        .then(() => { activate(conversationId); })
        .catch(() => undefined);
    });
  }, [go]);
  // W7-2 navigation contract: W7-3 (and any panel) dispatches `atlas:navigate`.
  // chat-turn resolves the Nth user message; file opens the Inspector file panel at a line.
  useEffect(() => {
    const flash = (messageId: string) => {
      let attempts = 0;
      const locate = () => {
        let target: HTMLElement | null = null;
        try { target = document.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(messageId)}"]`); } catch { target = null; }
        if (!target) { if (attempts++ < 60) window.requestAnimationFrame(locate); return; }
        target.scrollIntoView({ block: 'center', behavior: 'smooth' });
        const prior = target.style.boxShadow;
        target.style.boxShadow = '0 0 0 2px var(--brand), 0 0 0 6px color-mix(in srgb, var(--brand) 18%, transparent)';
        window.setTimeout(() => { if (target!.style.boxShadow.includes('var(--brand)')) target!.style.boxShadow = prior; }, 1600);
      };
      locate();
    };
    const openTurn = async (conversationId: string, turnNumber?: number) => {
      let conversation = useAtlasStore.getState().conversations.find((item) => item.id === conversationId);
      // A cold deep link can arrive before the first conversation page has loaded.
      for (let attempt = 0; attempt < 20 && !conversation; attempt += 1) {
        await useAtlasStore.getState().refreshConversations().catch(() => undefined);
        conversation = useAtlasStore.getState().conversations.find((item) => item.id === conversationId);
        if (!conversation) await new Promise((resolve) => setTimeout(resolve, 250));
      }
      if (!conversation) return;
      await openConversationRef.current(conversation);
      let messageId = '';
      for (let guard = 0; guard < 40; guard += 1) {
        const state = useAtlasStore.getState();
        const messages = state.conversationMessages[conversationId] ?? [];
        const userMessages = messages.filter((message) => message.role === 'user');
        if (!turnNumber || userMessages.length >= turnNumber) {
          messageId = String((turnNumber ? userMessages[turnNumber - 1] : userMessages[userMessages.length - 1])?.id ?? '');
          break;
        }
        if (state.messagesHasEarlier[conversationId] === false || state.loadingEarlierConversationId) {
          messageId = String(userMessages[userMessages.length - 1]?.id ?? '');
          break;
        }
        const oldest = messages[0]?.id;
        await state.loadEarlier(conversationId);
        const updated = useAtlasStore.getState().conversationMessages[conversationId] ?? [];
        if (updated[0]?.id === oldest) { messageId = String(userMessages[userMessages.length - 1]?.id ?? ''); break; }
      }
      if (!messageId) return;
      window.dispatchEvent(new CustomEvent('atlas:jump-message', { detail: { conversationId, messageId } }));
      flash(messageId);
    };
    const onNavigate = (event: Event) => {
      const detail = (event as CustomEvent<unknown>).detail;
      routeAtlasNavigate(detail, {
        openTurn: (conversationId, turnNumber) => {
          const id = conversationId || useAtlasStore.getState().activeConversationId;
          if (!id) return;
          void openTurn(id, turnNumber).catch(() => undefined);
        },
        // FilesPanel owns open-file requests and scrolls/highlights the requested line.
        openFile: (path, line, column) => useAtlasStore.getState().requestFileOpen(path, line ?? null, column ?? null),
      });
    };
    window.addEventListener('atlas:navigate', onNavigate);
    return () => window.removeEventListener('atlas:navigate', onNavigate);
  }, []);
  // W7-1 tool-failure cards ask the shell to surface a sandbox escalation. The
  // approval service creates asks inside a run (there is no standalone
  // "pre-authorize this call" HTTP primitive), so the honest host opens the
  // audit surface and states the one-call retry semantics instead of faking a
  // decision. The request detail is documented in ToolFailureDiagnosis.tsx.
  useEffect(() => {
    const onRequestApproval = (event: Event) => {
      const detail = (event as CustomEvent<{
        kind?: string; category?: string; blockedPath?: string | null; runId?: string;
      }>).detail;
      if (!detail || detail.kind !== 'sandbox-escalation') return;
      const where = detail.blockedPath ? `（${detail.blockedPath}）` : '';
      setToast(t(`沙箱拒绝已记录：${detail.category || '未知原因'}${where}。提权按单次工具调用审批，请重新运行该任务并在审批卡中允许一次。`));
      showInspectorTab('approvals');
    };
    window.addEventListener('atlas:request-approval', onRequestApproval);
    return () => window.removeEventListener('atlas:request-approval', onRequestApproval);
  }, []);
  const conversationWindowId = useMemo(() => new URLSearchParams(window.location.search).get('conversationId'), []);
  const newSessionWindow = useMemo(() => new URLSearchParams(window.location.search).get('newSession') === '1', []);
  // Standalone Resource Manager window: the main process loads this same renderer
  // with `?sheet=resources` (a `#/settings/resources` hash is accepted too), so open
  // that settings pane once after the shell mounts.
  const requestedSettingsSheet = useMemo<SheetPane | null>(() => {
    if (new URLSearchParams(window.location.search).get('sheet') === 'resources') return 'resources';
    return window.location.hash.replace(/^#\/?/, '') === 'settings/resources' ? 'resources' : null;
  }, []);
  const requestedSettingsSheetOpened = useRef(false);
  useEffect(() => {
    if (!requestedSettingsSheet || requestedSettingsSheetOpened.current) return;
    requestedSettingsSheetOpened.current = true;
    setSheet(requestedSettingsSheet);
  }, [requestedSettingsSheet]);
  const conversationWindowOpened = useRef(false);
  useEffect(() => {
    if (!newSessionWindow || conversationWindowOpened.current || !store.connected || store.conversationsLoading) return;
    conversationWindowOpened.current = true;
    go('chat');
    store.beginConversationDraft(store.draftWorkspace || null);
  }, [newSessionWindow, store.connected, store.conversationsLoading, store.draftWorkspace]);
  useEffect(() => {
    if (!conversationWindowId || conversationWindowOpened.current || !store.connected || store.conversationsLoading) return;
    const target = store.conversations.find((item) => item.id === conversationWindowId);
    if (!target) { conversationWindowOpened.current = true; setToast(t("找不到要打开的对话")); return; }
    conversationWindowOpened.current = true;
    go('chat');
    void store.openConversation(target);
  }, [conversationWindowId, store.connected, store.conversations, store.conversationsLoading]);
  const draft = (text: string) => {
    go('chat');
    if (store.activeConversationId) skipDraftRestoreRef.current = true;
    store.beginConversationDraft(defaultWorkspace || null);
    setInput(text);
  };
  const suggest = (suggestion: Suggestion) => { setInput(suggestion.text); setHomeMode(suggestion.mode ?? 'chat'); };
  const askSelectedText = () => {
    const selected = window.getSelection()?.toString().trim();
    if (!selected) { setToast(t("先选中一段对话或页面文字，再使用“询问选中文本”")); return; }
    go('chat');
    setInput(`请基于以下选中内容回答或继续处理：\n\n${selected}`);
    setToast(t("选中文本已放入消息草稿，可继续编辑后发送"));
    requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus());
  };

  // Every conversation opened in the chat view becomes a tab; tabs of deleted conversations drop out.
  useEffect(() => {
    const id = store.activeConversationId;
    if (view !== 'chat' || !id) return;
    setTabs((current) => current.includes(id) ? current : [...current, id].slice(-12));
  }, [view, store.activeConversationId]);
  useEffect(() => {
    if (!store.conversations.length) return;
    const known = new Set(store.conversations.map((item) => item.id));
    setTabs((current) => { const next = current.filter((id) => known.has(id)); return next.length === current.length ? current : next; });
  }, [store.conversations]);
  useEffect(() => { setPref('tabs', JSON.stringify(tabs)); }, [tabs]);
  useEffect(() => { setPref('closed-tabs', JSON.stringify(closedTabs.slice(-12))); }, [closedTabs]);
  const closeTab = (id: string, alreadyConfirmed = false) => {
      const hasDraft = (id === store.activeConversationId ? input : readComposerDraft(localStorage, id).text).trim().length > 0;
    const isRunning = useAtlasStore.getState().runs.some((run) => run.conversationId === id && !TERMINAL.includes(run.status));
    if ((hasDraft || isRunning) && !alreadyConfirmed && !window.confirm(t(`${hasDraft ? '此标签有未发送草稿（会保存在本机）。' : ''}${isRunning ? '此会话任务仍在运行，关闭标签不会停止任务。' : ''}\n仍要关闭当前标签吗？可用 Ctrl+Shift+T 恢复标签。`))) return;
    if (id === store.activeConversationId && hasDraft) writeDraft(id, input);
    const index = tabs.indexOf(id);
    const next = tabs.filter((item) => item !== id);
    setClosedTabs((current) => [...current.filter((item) => item !== id), id].slice(-12));
    setTabs(next);
    if (id !== store.activeConversationId || view !== 'chat') return;
    const neighbour = next[Math.min(index, next.length - 1)];
    const conversation = neighbour ? store.conversations.find((item) => item.id === neighbour) : undefined;
    if (conversation) openConversation(conversation); else go('home');
  };
  const reopenClosedTab = () => {
    const id = [...closedTabs].reverse().find((candidate) => store.conversations.some((item) => item.id === candidate));
    if (!id) { setToast(t("没有最近关闭的会话")); return; }
    setClosedTabs((current) => { const index = current.lastIndexOf(id); return current.filter((_, itemIndex) => itemIndex !== index); });
    setTabs((current) => current.includes(id) ? current : [...current, id].slice(-12));
    const conversation = store.conversations.find((item) => item.id === id);
    if (conversation) openConversation(conversation);
  };
  const cycleTab = (step: number) => {
    if (tabs.length < 2) return;
    const index = tabs.indexOf(store.activeConversationId);
    const target = store.conversations.find((item) => item.id === tabs[(index + step + tabs.length) % tabs.length]);
    if (target) openConversation(target);
  };

  const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented || isImeComposing(event)) return;
      if (voiceOpen || (event.target as HTMLElement | null)?.closest?.('[data-shortcut-recorder]')) return;
      if (whichKeyOpen && event.isTrusted) {
        event.preventDefault();
        setWhichKeyOpen(false);
        if (event.key === 'Escape' || ['Control', 'Meta', 'Alt', 'Shift'].includes(event.key)) return;
        const signature = shortcutSignature(`Ctrl+Alt+${event.key}`);
        const hasAction = SHORTCUTS.some(({ action }) => bindingsForAction(bindings[action]).some((combo) => shortcutSignature(combo) === signature));
        if (hasAction) window.dispatchEvent(new KeyboardEvent('keydown', { key: event.key, ctrlKey: true, altKey: true, bubbles: true }));
        return;
      }
      if ((event.ctrlKey || event.metaKey) && event.altKey && event.code === 'Space') {
        event.preventDefault(); setWhichKeyOpen(true); return;
      }
      if ((event.ctrlKey || event.metaKey) && event.shiftKey && event.key.toLowerCase() === 't') {
        event.preventDefault(); reopenClosedTab(); return;
      }
      const target = event.target as HTMLElement | null;
      if (event.key === '?' && !event.ctrlKey && !event.metaKey && !event.altKey && !target?.closest('input,textarea,[contenteditable="true"]')) {
        event.preventDefault(); setKeymapOpen((value) => !value); return;
      }
      if (event.ctrlKey && !event.shiftKey && event.key.toLowerCase() === 'p') {
        const configured = (() => { try { const parsed: unknown = JSON.parse(localStorage.getItem('atlas.model-cycle') ?? '[]'); return Array.isArray(parsed) ? parsed.filter((id): id is string => typeof id === 'string' && store.models.some((model) => model.id === id)) : []; } catch { return []; } })();
        const choices = configured.length ? configured : store.models.map((model) => model.id);
        if (choices.length > 1) { event.preventDefault(); const index = choices.indexOf(store.model); void store.selectModel(choices[(index + 1 + choices.length) % choices.length]); return; }
      }
      if (event.altKey && event.shiftKey && event.key.toLowerCase() === 'a') {
        event.preventDefault();
        askSelectedText();
        return;
      }
      if (event.ctrlKey && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 't') {
        const focused = document.activeElement;
        if (inspectorTab === 'browser' && inspectorOpen && focused?.tagName.toLowerCase() === 'webview') return;
        event.preventDefault(); setTranscriptOpen(true); return;
      }
      if (event.key === 'Escape') {
        if (hasActiveEscapeLayer()) return;
        const target = event.target;
        const draft = target instanceof HTMLTextAreaElement || target instanceof HTMLInputElement ? target.value : '';
        const overlay = document.querySelector('[role="dialog"], [role="menu"]');
        if (!overlay && !draft.trim() && tuiFullscreen) { event.preventDefault(); setTuiFullscreenMode(false); return; }
        if (draft.trim() || overlay || !store.busy) return;
        event.preventDefault();
        store.stopTask();
        return;
      }
      const action = matchShortcut(event, bindings);
      if (!action) return;
      event.preventDefault();
      const numberedTab = /^tab([1-9])$/.exec(action);
      if (numberedTab) {
        const targetId = tabs[Number(numberedTab[1]) - 1];
        if (targetId && targetId !== store.activeConversationId) {
          const conversation = store.conversations.find((item) => item.id === targetId);
          if (conversation) openConversation(conversation);
        }
        return;
      }
      switch (action) {
        case 'palette': setPaletteOpen((value) => !value); break;
        case 'newTask': newTask(); break;
        case 'temporaryChat': setSide({ open: true, blank: true }); break;
        case 'settings': setSheet((value) => value ? null : 'models'); break;
        case 'nextTab': cycleTab(1); break;
        case 'prevTab': cycleTab(-1); break;
        case 'closeTab': if (view === 'chat' && store.activeConversationId) closeTab(store.activeConversationId); break;
        case 'closeWindow': window.atlasDesktop?.close(); break;
        case 'toggleSidebar': toggleMini(); break;
        case 'toggleInspector': if (view === 'chat') toggleInspector(); break;
        case 'focusComposer': document.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]')?.focus(); break;
        case 'toggleFocus': if (view === 'chat') setFocusMode((value) => { const next = !value; setPref('focus-mode', String(next)); return next; }); break;
        case 'stopRun': if (store.busy) store.stopTask(); break;
        case 'sendNow': void submit(false, true); break;
        case 'stashInput': {
          const value = input.trim();
          if (!value) { window.dispatchEvent(new Event('atlas:open-input-stash')); break; }
          const key = `atlas.input-stash.${store.activeConversationId || 'home'}`;
          let saved: Array<{ id: string; text: string; createdAt: string }> = [];
          try { const parsed: unknown = JSON.parse(localStorage.getItem(key) ?? '[]'); if (Array.isArray(parsed)) saved = parsed.filter((item) => item && typeof item.text === 'string'); } catch { /* corrupt stash is ignored */ }
          saved.push({ id: crypto.randomUUID(), text: input, createdAt: new Date().toISOString() });
          try { localStorage.setItem(key, JSON.stringify(saved.slice(-30))); } catch { /* storage unavailable */ }
          setInput(''); writeDraft(store.activeConversationId, ''); window.dispatchEvent(new Event('atlas:open-input-stash')); break;
        }
        case 'sidebarSearch': window.dispatchEvent(new CustomEvent('atlas:sidebar-shortcut', { detail: { action: 'sidebar.search' } })); break;
        case 'sidebarProjectPicker': window.dispatchEvent(new CustomEvent('atlas:sidebar-shortcut', { detail: { action: 'sidebar.project-picker' } })); break;
        case 'sidebarNextGroup': window.dispatchEvent(new CustomEvent('atlas:sidebar-shortcut', { detail: { action: 'sidebar.next-group' } })); break;
        case 'sidebarPreviousGroup': window.dispatchEvent(new CustomEvent('atlas:sidebar-shortcut', { detail: { action: 'sidebar.previous-group' } })); break;
        case 'focusNextPane': window.dispatchEvent(new CustomEvent('atlas:focus-pane', { detail: { step: 1 } })); break;
        case 'focusPreviousPane': window.dispatchEvent(new CustomEvent('atlas:focus-pane', { detail: { step: -1 } })); break;
        case 'openSideChat': if (store.activeConversationId) window.atlasDesktop?.openSideChatWindow?.(store.activeConversationId); break;
        case 'openDiff': if (view === 'chat') { setInspectorTab('changes'); setInspectorOpen(true); setPref('canvas', 'true'); setFullScreenDiff(true); } break;
        case 'diffPreviousHunk': if (fullScreenDiff) window.dispatchEvent(new CustomEvent('atlas:diff-action', { detail: { action: 'previous' } })); break;
        case 'diffNextHunk': if (fullScreenDiff) window.dispatchEvent(new CustomEvent('atlas:diff-action', { detail: { action: 'next' } })); break;
        case 'diffCollapseHunks': if (fullScreenDiff) window.dispatchEvent(new CustomEvent('atlas:diff-action', { detail: { action: 'collapse' } })); break;
        case 'diffExpandHunks': if (fullScreenDiff) window.dispatchEvent(new CustomEvent('atlas:diff-action', { detail: { action: 'expand' } })); break;
      }
    };
  // 一份稳定的监听器 + 最新回调 ref：依赖数组不再省略，避免每次渲染都重挂全局 keydown。
  const onKeyRef = useRef(onKey);
  onKeyRef.current = onKey;
  useEffect(() => {
    const listener = (event: KeyboardEvent) => onKeyRef.current(event);
    window.addEventListener('keydown', listener);
    return () => window.removeEventListener('keydown', listener);
  }, []);
  useEffect(() => {
    if (!narrow || !expandNarrowSidebar) return;
    return registerEscapeHandler('app:narrow-sidebar', ESCAPE_PRIORITY.narrowOverlay, () => setExpandNarrowSidebar(false));
  }, [narrow, expandNarrowSidebar]);
  useEffect(() => {
    let lastSent = 0;
    const updateContext = () => {
      const now = Date.now();
      if (now - lastSent < 500) return;
      lastSent = now;
      window.atlasDesktop?.setScreenshotContext?.(store.activeConversationId, now);
    };
    document.addEventListener('pointerdown', updateContext, true);
    document.addEventListener('keydown', updateContext, true);
    updateContext();
    return () => { document.removeEventListener('pointerdown', updateContext, true); document.removeEventListener('keydown', updateContext, true); };
  }, [store.activeConversationId]);
  useEffect(() => { void window.atlasDesktop?.listRecentScreenshots?.().then(setRecentScreenshots).catch(() => undefined); }, []);
  useEffect(() => window.atlasDesktop?.onSessionScreenshot?.((image, conversationId) => {
    void window.atlasDesktop?.listRecentScreenshots?.().then(setRecentScreenshots).catch(() => undefined);
    if (conversationId === useAtlasStore.getState().activeConversationId) {
      setAttachments((items) => items.length < 4 ? [...items, image] : items);
      setToast(t("截图已添加到当前会话输入框"));
      return;
    }
    const key = `atlas.screenshot.${conversationId}`;
    try {
      const pending = parseRecentScreenshotCache(JSON.parse(localStorage.getItem(key) ?? '{}'));
      const recent = pending && Date.now() - pending.capturedAt < 30 * 60 * 1000 ? pending.items : [];
      localStorage.setItem(key, JSON.stringify({ capturedAt: Date.now(), items: [...recent, image].slice(-4) }));
    } catch { /* ignore local cache errors */ }
  }), []);
  useEffect(() => window.atlasDesktop?.onSessionScreenshotError?.((message) => setToast(message)), []);
  useEffect(() => {
    if (!store.activeConversationId) return;
    const key = `atlas.screenshot.${store.activeConversationId}`;
    try {
      const pending = parseRecentScreenshotCache(JSON.parse(localStorage.getItem(key) ?? '{}'));
      if (pending && Date.now() - pending.capturedAt < 30 * 60 * 1000 && pending.items.length) {
        addImages(pending.items.slice(0, 4).map((item, index) => imageFileFromDataUrl(item, `截图-${index + 1}.png`)));
        localStorage.removeItem(key); setToast(t("最近的会话截图已放入输入框"));
      } else localStorage.removeItem(key);
    } catch { /* corrupt screenshot cache is ignored */ }
  }, [store.activeConversationId]);
  useEffect(() => () => {
    stopWakeCapture();
    dictationRef.current?.stream.getTracks().forEach((track) => track.stop());
    void dictationRef.current?.context.close();
    dictationRef.current = null;
    cancelRoutedSpeech();
  }, []);

  const currentModel = store.models.find((model) => model.id === store.model);
  const reasoningOptions = (['off', 'minimal', 'low', 'medium', 'high'] as const).filter((effort) =>
    !currentModel?.reasoning_efforts?.length || currentModel.reasoning_efforts.includes(effort));
  const paletteItems: PaletteItem[] = [
    { id: 'new', group: '操作', label: t("新任务"), hint: 'Ctrl N', icon: <Plus />, run: newTask },
    { id: 'temporary-chat', group: '操作', label: t("空白临时聊天"), hint: 'Ctrl Shift Y', icon: <MessagesSquare />, run: () => setSide({ open: true, blank: true }) },
    { id: 'new-window', group: '操作', label: t("新建窗口"), hint: 'Ctrl Shift N', icon: <Plus />, run: () => window.atlasDesktop?.openNewWindow?.() },
    { id: 'new-session-window', group: '操作', label: t("新会话并在新窗口打开"), hint: 'Ctrl Alt N', icon: <Plus />, run: () => window.atlasDesktop?.openNewSessionWindow?.() },
    { id: 'voice', group: '操作', label: t("开始语音通话"), icon: <AudioLines />, run: startVoice },
    { id: 'dictate', group: '操作', label: t("录音并转写为文字"), icon: <AudioLines />, run: () => { if (listening || dictationRef.current) void stopSpeechInput(false); openVoiceInput(); } },
    { id: 'theme', group: '外观', label: t("切换主题"), icon: <Sun />, detail: () => themeInfo(theme).label, page: {
      title: t("切换主题"), items: () => THEMES.map((item) => ({ id: `theme-${item.id}`, group: '外观', label: item.label, hint: item.hint, icon: item.id === 'dark' ? <Moon /> : <Sun />, run: () => chooseTheme(item.id) })),
    } },
    { id: 'model', group: '模型', label: t("切换模型"), icon: <Cpu />, detail: () => currentModel?.name || store.model, page: {
      title: t("切换模型"), items: () => store.models.map((model) => ({ id: `model-${model.id}`, group: '模型', label: model.name || model.id, hint: model.id, run: () => void store.selectModel(model.id) })),
    } },
    ...(currentModel?.supports_reasoning_effort ? [{
      id: 'reasoning', group: '模型', label: t("推理强度"), icon: <Brain />,
      detail: () => EFFORT_LABEL[store.reasoningEffort] || t('模型默认'), page: {
        title: t("推理强度"), items: () => (['', ...reasoningOptions] as const).map((effort) => ({
          id: `reasoning-${effort || 'default'}`, group: '模型', label: EFFORT_LABEL[effort] || t("模型默认"), keepOpen: true,
          detail: () => useAtlasStore.getState().reasoningEffort === effort ? t('当前') : '',
          run: () => store.setReasoningEffort(effort),
        })),
      },
    }] : []),
    { id: 'settings', group: '操作', label: t("设置"), hint: 'Ctrl ,', icon: <Settings />, run: () => setSheet('models') },
    { id: 'settings-search', group: '操作', label: t("搜索全部设置"), icon: <Search />, run: () => { setSheet('models'); setSettingsSearchOpen(true); } },
    { id: 'reopen-tab', group: '操作', label: t("重新打开最近关闭的会话"), hint: 'Ctrl Shift T', run: reopenClosedTab },
    ...(activeConversation ? [{ id: 'export', group: '操作', label: t("导出当前对话"), icon: <Download />, run: () => void store.exportConversation(activeConversation.id) }] : []),
    ...(activeConversation ? [{ id: 'side', group: '操作', label: t("旁问"), hint: '/btw', icon: <MessagesSquare />, run: () => setSide({ open: true }) }] : []),
    ...store.recipes.map((recipe) => ({ id: `recipe-${recipe.id}`, group: '配方', label: recipe.name, icon: <BookMarked />, run: () => setRecipesOpen(true) })),
    { id: 'go-schedules', group: '前往', label: t("计划任务"), icon: <CalendarClock />, run: () => go(SCHEDULES_VIEW) },
    ...NAV.map(({ view: target, label, icon: Icon }) => ({ id: `go-${target}`, group: '前往', label, icon: <Icon />, run: () => go(target) })),
    ...MORE_NAV.map(({ view: target, label, icon: Icon }) => ({ id: `go-${target}`, group: '前往', label, icon: <Icon />, run: () => go(target) })),
    ...store.conversations.slice(0, 30).map((conversation) => ({ id: `c-${conversation.id}`, group: '任务', label: conversation.title, hint: relativeTime(conversation.updated_at), run: () => openConversation(conversation) })),
  ];

  /** 用户自定义命令（Markdown 命令 / 配方导出）跑起来：配方走配方自己的渲染，其余走命令渲染接口。 */
  const runCustomCommand = async (command: CustomCommandInfo, argument: string) => {
    const args = argument.trim();
    if (command.recipe_id) {
      const recipe = store.recipes.find((item) => item.id === command.recipe_id);
      const firstParam = recipe?.params[0]?.name;
      await store.runRecipe(command.recipe_id, args && firstParam ? { [firstParam]: args } : {});
      return;
    }
    if (!args && command.argument_hint) { setToast(t(`在 /${command.name} 后面写上：${command.argument_hint}`)); return; }
    try {
      const rendered = await backend.renderCommand(command.id, args, workspacePath || undefined);
      if (rendered.mode === 'plan') store.setNextRunMode('plan');
      store.setPendingRunOverrides({
        model: rendered.model ?? undefined,
        tool_allow: rendered.tool_allow ?? undefined,
        tool_deny: rendered.tool_deny?.length ? rendered.tool_deny : undefined,
      });
      await store.sendMessage(rendered.prompt);
    } catch (error) {
      setToast(t(`命令没能运行：${error instanceof Error ? error.message : String(error)}`));
    }
  };
  const enhancePrompt = async (text: string) => {
    const result = await api<{ text: string; model?: string }>(store.apiBaseUrl, '/api/chat/prompt-enhance', {
      method: 'POST',
      json: { text, mode: 'prompt', model: store.model || undefined },
    });
    return result.text;
  };
  const refineLastAnswer = async () => {
    const answerIndex = messages.map((message) => message.role).lastIndexOf('assistant');
    if (answerIndex < 0) throw new Error(t("当前对话还没有可精修的回答"));
    const answer = messages[answerIndex].content;
    const context = [...messages.slice(0, answerIndex)].reverse().find((message) => message.role === 'user')?.content ?? '';
    const result = await api<{ text: string; model?: string }>(store.apiBaseUrl, '/api/chat/prompt-enhance', {
      method: 'POST',
      json: { text: answer, context, mode: 'answer', model: store.model || undefined },
    });
    return result.text;
  };
  const commandGroup = (source: string) => source === 'recipe' ? '配方命令'
    : source.startsWith('claude') ? 'Claude 命令' : source.startsWith('codex') ? 'Codex 命令'
      : source.startsWith('plugin') ? '插件命令' : source === 'atlas' ? 'Atlas 命令' : source;
  const startDynamicWorkflow = async (goal: string) => {
    const target = goal.trim();
    if (!target) { setToast(t("用法：/workflow <要完成的目标>")); return; }
    go('chat');
    if (!useAtlasStore.getState().activeConversationId) {
      const workspace = store.draftWorkspace ?? defaultWorkspace ?? '';
      if (!store.draftWorkspace && workspace) store.setDraftWorkspace(workspace);
      await store.createConversation(`工作流：${target.slice(0, 36)}`);
    }
    await store.sendMessage(`请使用 Atlas 的 workflow 工具执行以下目标。先由主 Agent 规划为有依赖关系的子任务 DAG，再并行运行可并行的子 Agent，并等待完成后汇总结果、错误和产物。\n\n目标：${target}`);
  };
  const prepareHandoff = async () => {
    if (!activeConversation || handoffBusy) return;
    setHandoffBusy(true);
    try {
      setHandoffSource(activeConversation.id);
      const result = await api<{ text: string }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/handoff-summary${store.model ? `?model=${encodeURIComponent(store.model)}` : ''}`, { method: 'POST' });
      setHandoffDraft(result.text);
    } catch (error) {
      setToast(t(`生成交接摘要失败：${error instanceof Error ? error.message : String(error)}`));
      setHandoffDraft(`## 原会话\n${activeConversation.title || '未命名任务'} (${activeConversation.id})\n\n## 工作区与分支\n${activeConversation.worktree_path ? `${activeConversation.worktree_branch || '未知'} · ${activeConversation.worktree_path} · base ${activeConversation.base_branch || '未知'}` : String(activeConversation.workspace || '未设置')}\n\n## 完整记录\n${messages.filter((item) => item.role === 'user' || item.role === 'assistant').map((item) => `### ${item.role === 'user' ? '用户' : 'Atlas'}\n${item.content}`).join('\n\n')}`);
    } finally { setHandoffBusy(false); }
  };
  const createHandoffConversation = async () => {
    if (!handoffSource) return;
    try {
      const created = await api<{ id: string }>(store.apiBaseUrl, '/api/conversations', { method: 'POST', json: {
        title: t(`交接：${activeConversation?.title || t("任务")}`),
        parent_conversation_id: handoffSource,
      } });
      await store.refreshConversations();
      const target = useAtlasStore.getState().conversations.find((item) => item.id === created.id);
      if (target) await openConversation(target);
      setInput(`请承接以下完整任务摘要，先检查待办并继续执行：\n\n${handoffDraft}\n\n我的新问题：`);
      setHandoffDraft(''); setHandoffSource('');
    } catch (error) { setToast(t(`创建交接会话失败：${error instanceof Error ? error.message : String(error)}`)); }
  };
  const updateWindowTitleFields = (fields: WindowTitleField[]) => {
    const clean = WINDOW_TITLE_FIELDS.filter((field) => fields.includes(field));
    setWindowTitleFields(clean);
    setPref('window-title-fields', clean.join(','));
  };
  useSlashCommandSourcesVersion();
  const slashCommands: SlashCommand[] = registerSlashCommands([
    { id: 'window-title', label: '/window-title', hint: t("选择窗口标题显示的会话、模型、工作目录和运行状态"), run: () => setWindowTitleOpen(true) },
    { id: 'treemap', label: '/treemap', hint: t("按文件大小查看当前工作区的仓库树图"), run: () => showInspectorTab('treemap') },
    { id: 'scroll-speed', label: '/scroll-speed', hint: t("调整对话滚轮速度并即时预览"), run: () => setScrollSpeedOpen(true) },
    ...(activeConversation ? [{ id: 'break-cache', label: '/break-cache', hint: t("下一轮插入唯一提示前缀以避开提示缓存；status 显示真实服务商命中数据"), takesArgument: true, run: (raw: string) => {
      const key = 'cache-bypass-next-conversation';
      const action = raw.trim().toLowerCase();
      if (!action || action === 'on' || action === 'next') {
        setPref(key, activeConversation.id);
        setToast(t("下一轮提示缓存调试已启用：将改变系统提示前缀并记录服务商实际命中数据"));
        return;
      }
      if (action === 'off' || action === 'reset') {
        try { localStorage.removeItem(`atlas.preference.${key}`); } catch { /* storage unavailable */ }
        setToast(t("下一轮提示缓存调试已取消"));
        return;
      }
      if (action === 'status') {
        let record: { strategy?: string; cache_hit_tokens?: number | null; cache_hit_reported?: boolean; cache_control_markers?: number } | null = null;
        try { record = JSON.parse(localStorage.getItem(`atlas.cache-debug.${activeConversation.id}`) || 'null'); } catch { /* stale diagnostics are ignored */ }
        setToast(record
          ? t(`提示缓存诊断：${record.strategy || '策略未知'}；cache-control 标记 ${record.cache_control_markers ?? '未知'}；本轮命中 ${record.cache_hit_reported ? `${record.cache_hit_tokens ?? 0} tokens` : '服务商未报告'}`)
          : t("尚无提示缓存诊断记录；运行 /break-cache 后再查看。"));
        return;
      }
      setToast(t("用法：/break-cache [next|off|status]"));
    } }] : []),
    { id: 'mobile', label: '/mobile', hint: t("打开移动 Web 二维码和 Telegram 接入说明"), run: () => setSheet('mobile') },
    { id: 'toolsearch-mode', label: '/toolsearch-mode', hint: t("查看或设置工具全部注入/按需检索模式"), takesArgument: true, run: (value: string) => {
      const mode = value.trim().toLowerCase();
      if (mode && mode !== 'all' && mode !== 'on-demand' && mode !== 'reset') { setToast(t("用法：/toolsearch-mode [all|on-demand|reset]")); return; }
      void api<{ mode: string; source: string }>(store.apiBaseUrl, '/api/settings/tool-search-mode', mode === 'reset'
        ? { method: 'DELETE' } : mode ? { method: 'PUT', json: { mode } } : undefined).then((result) => setToast(t(`工具检索模式：${result.mode} · ${result.source}`)))
        .catch((error) => setToast(t(`工具检索模式读取失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'indicator', label: '/indicator', hint: t("选择任务运行指示器样式：static、spin 或 subtle"), takesArgument: true, run: (value: string) => {
      const styles = ['static', 'spin', 'subtle'];
      const next = value.trim().toLowerCase();
      if (!next) { setToast(t(`当前运行指示器：${pref('indicator-style') || 'spin'}。用法：/indicator static|spin|subtle`)); return; }
      if (!styles.includes(next)) { setToast(t("用法：/indicator static|spin|subtle")); return; }
      setPref('indicator-style', next);
      setToast(t(`运行指示器样式已设为 ${next}`));
    } },
    { id: 'tui', label: '/tui', hint: t("选择下次启动的紧凑/标准呈现；也可切换当前全屏渲染"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      if (arg && !['fullscreen', 'full-screen', 'normal', 'windowed', 'compact', 'standard', 'status'].includes(arg)) { setToast(t("用法：/tui [compact|standard|fullscreen|normal|status]")); return; }
      if (arg === 'status') { setToast(t(`下次启动呈现：${pref('tui-mode-next') || (tuiFullscreen ? 'compact' : 'standard')}；当前全屏渲染${tuiFullscreen ? '已开启' : '已关闭'}`)); return; }
      if (view !== 'chat') { setToast(t("先打开一个会话，再切换全屏渲染模式")); return; }
      const enabled = ['compact', 'fullscreen', 'full-screen'].includes(arg) ? true : ['standard', 'normal', 'windowed'].includes(arg) ? false : !tuiFullscreen;
      setPref('tui-mode-next', enabled ? 'compact' : 'standard');
      setTuiFullscreenMode(enabled);
    } },
    ...(activeConversation ? [{ id: 'env', label: '/env', hint: t("查看、设置当前会话工具环境变量；可保存或应用本地预设"), takesArgument: true, run: (raw: string) => {
      const envKey = 'atlas.preference.session-env-by-conversation';
      const presetsKey = 'atlas.preference.session-env-presets';
      const readObject = <T extends Record<string, unknown>,>(key: string): T => {
        try { const value = JSON.parse(localStorage.getItem(key) || '{}') as unknown; return value && typeof value === 'object' && !Array.isArray(value) ? value as T : {} as T; }
        catch { return {} as T; }
      };
      const envByConversation = readObject<Record<string, Record<string, string>>>(envKey);
      const validEnvName = (name: string) => /^[A-Za-z_][A-Za-z0-9_]*$/.test(name) && !['__proto__', 'prototype', 'constructor'].includes(name.toLowerCase());
      const current = Object.fromEntries(Object.entries(envByConversation[activeConversation.id] ?? {})
        .filter(([name, value]) => validEnvName(name) && typeof value === 'string' && value.length <= 4096));
      const [actionText, ...rest] = raw.trim().split(/\s+/);
      const action = (actionText || 'show').toLowerCase();
      const tail = rest.join(' ').trim();
      if (action === 'show' || action === 'status' || !actionText) {
        setRawTextTitle('当前会话环境变量');
        setRawText(`会话：${activeConversation.title || '当前会话'}\n工作目录：${activeConversation.workspace || '默认目录'}\n变量名：${Object.keys(current).sort().join(', ') || '无'}\n\n变量值仅保存在本机设置中；运行时只注入本地 shell 与 PowerShell 工具，不写入 Atlas 日志。`);
        return;
      }
      if (action === 'set' || actionText.includes('=')) {
        const assignment = action === 'set' ? tail : raw.trim();
        const splitAt = assignment.indexOf('=');
        const name = assignment.slice(0, splitAt).trim();
        const value = assignment.slice(splitAt + 1);
        if (splitAt < 1 || !validEnvName(name) || value.length > 4096) { setToast(t("用法：/env set NAME=value（变量名需为字母、数字或下划线，最长值 4096 字符）")); return; }
        if (!(name in current) && Object.keys(current).length >= 64) { setToast(t("每个会话最多保存 64 个环境变量")); return; }
        current[name] = value;
      } else if (action === 'unset' || action === 'remove') {
        if (!validEnvName(tail)) { setToast(t("用法：/env unset NAME")); return; }
        delete current[tail];
      } else if (action === 'clear') {
        Object.keys(current).forEach((key) => delete current[key]);
      } else if (action === 'preset') {
        const [subcommand = '', ...nameParts] = rest;
        const sub = subcommand.toLowerCase();
        const name = nameParts.join(' ').trim();
        const presets = readObject<Record<string, { env?: Record<string, string>; workspace?: string }>>(presetsKey);
        if (sub === 'list') { setRawTextTitle('本地会话环境预设'); setRawText(Object.keys(presets).sort().join('\n') || '还没有保存环境预设。'); return; }
        if (!name || name.length > 64 || ['__proto__', 'prototype', 'constructor'].includes(name.toLowerCase())) { setToast(t("用法：/env preset [list|save NAME|use NAME|delete NAME]")); return; }
        if (sub === 'save') {
          presets[name] = { env: current, workspace: typeof activeConversation.workspace === 'string' ? activeConversation.workspace : '' };
          localStorage.setItem(presetsKey, JSON.stringify(presets));
          setToast(t(`已在本机保存环境预设「${name}」（包含变量名和值及当前工作目录）`)); return;
        }
        if (sub === 'delete') { delete presets[name]; localStorage.setItem(presetsKey, JSON.stringify(presets)); setToast(t(`已删除本地环境预设「${name}」`)); return; }
        if (sub === 'use' || sub === 'apply') {
          const preset = presets[name];
          if (!preset) { setToast(t(`没有找到环境预设「${name}」`)); return; }
          Object.keys(current).forEach((key) => delete current[key]);
          for (const [name, value] of Object.entries(preset.env ?? {})) {
            if (validEnvName(name) && typeof value === 'string' && value.length <= 4096 && (name in current || Object.keys(current).length < 64)) current[name] = value;
          }
          if (preset.workspace) store.setConversationSettings(activeConversation.id, { workspace: preset.workspace });
        } else { setToast(t("用法：/env preset [list|save NAME|use NAME|delete NAME]")); return; }
      } else { setToast(t("用法：/env [show|set NAME=value|unset NAME|clear|preset list|save NAME|use NAME|delete NAME]")); return; }
      envByConversation[activeConversation.id] = current;
      localStorage.setItem(envKey, JSON.stringify(envByConversation));
      setToast(t(`当前会话环境变量已更新（${Object.keys(current).length} 项）；下一轮本地 shell 与 PowerShell 工具会使用这些值`));
    } }] : []),
    { id: 'quit', label: '/quit', hint: t("退出 Atlas；有运行或排期任务时会先说明影响并确认"), run: () => {
      const requestQuit = window.atlasDesktop?.requestQuit;
      if (!requestQuit) { setToast(t("退出 Atlas 需要桌面版。")); return; }
      void requestQuit().then((closed) => { if (!closed) setToast(t("已取消退出。")); }).catch((error) => setToast(t(`退出确认失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'hud', label: '/hud', hint: t("显示、隐藏任务浮窗或恢复点击交互"), run: () => {
      void window.atlasDesktop?.toggleTaskHud?.().then((visible) => setToast(visible ? t("任务悬浮窗已显示") : t("任务悬浮窗已隐藏"))).catch((error) => setToast(t(`任务悬浮窗操作失败：${String(error)}`)));
    } },
    { id: 'footer', label: '/footer', hint: t("切换会话底部状态栏显隐；逐项状态偏好会保留"), run: () => {
      setStatusBarVisible((visible) => { const next = !visible; setPref('statusbar-visible', String(next)); setToast(next ? t("底部状态栏已显示") : t("底部状态栏已隐藏")); return next; });
    } },
    { id: 'bug', label: '/bug', hint: t("生成本地脱敏缺陷包；检查后由你自行选择分享"), run: () => {
      void (async () => {
        try {
          const diagnostics = await api<Record<string, unknown>>(store.apiBaseUrl, '/api/diagnostics');
          const bundle = {
            schema_version: 1,
            kind: 'atlas-local-bug-bundle',
            created_at: new Date().toISOString(),
            app: { version: __APP_VERSION__, platform: window.atlasDesktop?.platform ?? navigator.platform, locale: navigator.language },
            diagnostics,
            privacy: { local_only: true, uploaded: false, secrets_included: false, paths_included: false, note: '本文件只保存在你选择的位置；请检查内容后再自行分享。' },
          };
          const payload = `${JSON.stringify(bundle, null, 2)}\n`;
          const save = window.atlasDesktop?.saveBugBundle;
          if (save) {
            const path = await save(payload, `atlas-bug-bundle-${new Date().toISOString().slice(0, 10)}.json`);
            setToast(path ? t(`脱敏缺陷包已保存在本机：${path}`) : t("已取消保存缺陷包。"));
          } else {
            const url = URL.createObjectURL(new Blob([payload], { type: 'application/json' }));
            const anchor = document.createElement('a'); anchor.href = url; anchor.download = 'atlas-bug-bundle.json'; anchor.click(); URL.revokeObjectURL(url);
            setToast(t("已生成本地脱敏缺陷包；浏览器会让你选择保存位置。"));
          }
        } catch (error) { setToast(t(`缺陷包生成失败：${error instanceof Error ? error.message : String(error)}`)); }
      })();
    } },
    { id: 'battery', label: '/battery', hint: t("显示本机电池电量或供电状态"), run: () => {
      setToast(batteryStatus ? (batteryStatus.level === null
        ? (batteryStatus.charging ? t("当前接通外部电源；此设备不提供电量百分比。") : t("当前使用电池供电；此设备不提供电量百分比。"))
        : t(`电量 ${batteryStatus.level}% · ${batteryStatus.charging ? '正在充电或接通电源' : '使用电池供电'}`))
        : t("当前没有可读取的电量数据；设备可能接通外部电源或不支持电池状态 API。"));
    } },
    { id: 'daybreak', label: '/daybreak', hint: t("跨夜长任务模式：保存状态、支持续跑，并在运行时保持电脑唤醒"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      if (arg && !['on', 'off', 'status'].includes(arg)) { setToast(t("用法：/daybreak [on|off|status]")); return; }
      if (arg === 'status') { setToast(t(`Daybreak 长任务模式${daybreakEnabled ? '已开启' : '已关闭'}`)); return; }
      const enabled = arg === 'on' ? true : arg === 'off' ? false : !daybreakEnabled;
      setDaybreakEnabled(enabled); setPref('daybreak', String(enabled));
      setToast(t(`Daybreak 长任务模式已${enabled ? '开启：运行可后台继续，完成时通知并可恢复' : '关闭'}`));
    } },
    { id: 'new', label: '/new', hint: t("生成完整上下文交接并在干净的新对话继续"), run: () => {
      if (!activeConversation) { newTask(); return; }
      void prepareHandoff();
    } },
    { id: 'bg', label: '/bg', hint: t("将当前运行放到后台并开始空白会话"), run: () => {
      if (!activeRun || runDone) { setToast(t("当前没有可转入后台的运行")); return; }
      store.setRunBackground(activeRun.id, true);
      newTask();
      setToast(t(`「${activeConversation?.title || '当前会话'}」已在后台继续；可从侧栏打开、暂停或停止`));
    } },
    { id: 'handoff', label: '/handoff', hint: t("生成、预览并编辑完整任务交接摘要"), run: () => { void prepareHandoff(); } },
    { id: 'clear', label: '/clear', hint: t("开始一段新对话"), run: newTask },
    ...(activeConversation ? [
      { id: 'tag', label: '/tag', hint: t("给当前会话加颜色标签，可在侧栏按标签搜索"), takesArgument: true, run: (value: string) => {
        const label = value.trim().toLowerCase();
        const choices: Record<string, string> = { red: 'red', orange: 'orange', yellow: 'yellow', green: 'green', blue: 'blue', purple: 'purple', 红: 'red', 橙: 'orange', 黄: 'yellow', 绿: 'green', 蓝: 'blue', 紫: 'purple', clear: '' };
        if (!(label in choices)) { setToast(t("用法：/tag 红|橙|黄|绿|蓝|紫|clear")); return; }
        window.dispatchEvent(new CustomEvent('atlas:conversation-label', { detail: { id: activeConversation.id, label: choices[label] || null } }));
        setToast(choices[label] ? t(`已设置${value.trim()}色标签`) : t("已清除会话标签"));
      } },
      { id: 'export', label: '/export', hint: t("导出当前对话为 JSON"), run: () => void store.exportConversation(activeConversation.id) },
      { id: 'export-clipboard', label: '/export-clipboard', hint: t("复制当前对话 Markdown（含工具调用摘要）"), run: () => {
        const toolSummary = currentRunEvents().filter((event) => /tool|command/i.test(event.type)).map((event) => `- ${event.type}`).join('\n');
        const transcript = messages.map((item) => `### ${item.role === 'user' ? '用户' : item.role === 'assistant' ? 'Atlas' : '工具'}\n\n${item.content}`).join('\n\n');
        void navigator.clipboard.writeText(`# ${activeConversation.title || 'Atlas 会话'}\n\n${transcript}${toolSummary ? `\n\n## 工具调用摘要\n\n${toolSummary}` : ''}`).then(() => setToast(t("会话 Markdown 已复制"))).catch(() => setToast(t("剪贴板不可用")));
      } },
      { id: 'rename', label: '/rename', hint: t("把后面的文字设为对话名称"), takesArgument: true, run: (title: string) => { if (title.trim()) void store.renameConversation(activeConversation.id, title); else setToast(t("在 /rename 后面写上新名称")); } },
      { id: 'title', label: '/title', hint: t("根据首轮目标生成标题；预览、编辑并确认后保存"), run: () => generateConversationTitle() },
      { id: 'resume', label: '/resume', hint: t("继续打开最近对话，或按名称搜索"), takesArgument: true, run: (query: string) => { const target = query.trim() ? store.conversations.find((item) => item.id === query.trim() || item.title.toLowerCase().includes(query.trim().toLowerCase())) : null; if (target) openConversation(target); else if (!query.trim()) setResumePickerOpen(true); else setToast(t("没有找到可恢复的对话")); } },
      { id: 'fork', label: '/fork', hint: t("从最近消息或指定检查点分叉"), takesArgument: true, run: (target: string) => {
        const requested = target.trim();
        if (!requested) { const last = [...messages].reverse().find((item) => item.role === 'user'); if (last) void store.forkFrom(last.id); else setToast(t("当前对话还没有用户消息")); return; }
        const workspace = typeof activeConversation.worktree_path === 'string' && activeConversation.worktree_path
          ? activeConversation.worktree_path : typeof activeConversation.workspace === 'string' ? activeConversation.workspace : '';
        void api<Array<{ id: string; created_at: string }>>(store.apiBaseUrl, `/api/checkpoints${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`).then(async (checkpoints) => {
          const ordered = [...checkpoints].sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
          const checkpoint = requested.toLowerCase() === 'latest' ? ordered[0] : checkpoints.find((item) => item.id === requested);
          if (!checkpoint) { setToast(t("没有找到这个工作区检查点")); return; }
          try {
            const forked = await api<NonNullable<typeof activeConversation>>(store.apiBaseUrl,
              `/api/conversations/${encodeURIComponent(activeConversation.id)}/fork-checkpoint`,
              { method: 'POST', json: { checkpoint_id: checkpoint.id } });
            await store.refreshConversations();
            openConversation(forked);
            setToast(t(`已从检查点 ${checkpoint.id.slice(0, 8)} 分叉，工作区状态已复制到独立目录`));
          } catch (error) { setToast(t(`从检查点分叉失败：${error instanceof Error ? error.message : String(error)}`)); }
        }).catch((error) => setToast(t(`检查点读取失败：${error instanceof Error ? error.message : String(error)}`)));
      } },
      { id: 'rewind', label: '/rewind', hint: t("查看或恢复当前工作区检查点"), takesArgument: true, run: (target: string) => {
        showInspectorTab('changes');
        const requested = target.trim(); if (!requested) return;
        const workspace = typeof activeConversation?.worktree_path === 'string' && activeConversation.worktree_path
          ? activeConversation.worktree_path : typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : '';
        void api<Array<{ id: string; files?: Array<string | { path?: string; exists?: boolean }> }>>(store.apiBaseUrl, `/api/checkpoints${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`).then(async (checkpoints) => {
          const checkpoint = requested.toLowerCase() === 'latest' ? checkpoints[0] : checkpoints.find((item) => item.id === requested);
          if (!checkpoint) { setToast(t("没有找到这个工作区检查点")); return; }
          const files = (checkpoint.files ?? []).map((item) => typeof item === 'string' ? item : `${item.path ?? '未知路径'}${item.exists === false ? '（恢复时删除）' : ''}`);
          const impact = files.length ? files.map((file) => `• ${file}`).join('\n') : '此检查点没有文件清单。';
          if (!window.confirm(t(`将工作区恢复到检查点 ${checkpoint.id}，可能覆盖或删除以下文件：\n\n${impact}\n\n继续吗？`))) return;
          const result = await api<{ result: { restored?: unknown[] } }>(store.apiBaseUrl, '/api/agent/capabilities/workspace.checkpoint.restore/invoke', { method: 'POST', json: { checkpoint_id: checkpoint.id } });
          setToast(t(`已恢复 ${result.result?.restored?.length ?? checkpoint.files?.length ?? 0} 个文件`));
        }).catch((error) => setToast(t(`检查点恢复失败：${error instanceof Error ? error.message : String(error)}`)));
      } },
      { id: 'undo', label: '/undo', hint: t("撤回最近一条用户消息及其之后内容"), run: () => { const last = [...messages].reverse().find((item) => item.role === 'user'); if (last) void rewind(last.id, false); else setToast(t("当前对话没有可撤回的用户消息")); } },
      { id: 'redo', label: '/redo', hint: t("恢复刚刚撤回的内容"), run: () => { if (rewound) void store.redoRewind(rewound.conversationId, rewound.rewindId).then((ok) => { if (ok) { setRewound(null); setToast(t("已重做")); } }); else setToast(t("当前没有可重做的撤回")); } },
      { id: 'approve', label: '/approve', hint: t("打开当前对话的审批与活动"), run: () => showInspectorTab('activity') },
      { id: 'side', label: '/side', hint: t("打开临时旁聊，不打断主对话也不落历史"), takesArgument: true, run: (question: string) => setSide({ open: true, question: question.trim() || undefined }) },
      { id: 'temporary-chat', label: '/temp', hint: t("开启不落历史的临时聊天"), run: () => setSide({ open: true }) },
      { id: 'worktree', label: '/worktree', hint: t("查看当前对话的独立工作树"), run: () => showInspectorTab('context') },
      { id: 'dashboard', label: '/dashboard', hint: t("打开当前对话的持久工作面板"), run: () => showInspectorTab('dashboard') },
      { id: 'overview', label: '/overview', hint: t("汇总当前任务计划、来源、生成文件和会话摘要"), run: () => showInspectorTab('overview') },
    ] : []),
    ...(activeRun && runDone && store.runPrompts[activeRun.id] ? [{ id: 'retry', label: '/retry', hint: t("把上一条要求重新执行一遍"), run: () => store.retryRun(activeRun.id) }] : []),
    { id: 'plan', label: '/plan', takesArgument: true, hint: store.nextRunMode === 'plan' ? t("取消：下一条直接执行") : t("下一条先出计划，你批准后再动手"), run: (argument: string) => {
      const decision = resolvePlanShortcut(argument, { attachments: attachments.length, files: files.length });
      if (decision.kind === 'toggle') { store.setNextRunMode(togglePlanMode(store.nextRunMode)); return; }
      // ZCode's shortcut: text after /plan is submitted in Plan Mode in one
      // step. Attachments have their own draft lifecycle, so the shortcut
      // refuses them instead of silently dropping or re-sending them.
      if (decision.kind === 'reject-attachments') { setInput(`/plan ${argument.trim()}`); setToast(t("附件场景不能使用 /plan 快捷提交；请先移除附件")); return; }
      // Compare-and-set: do not rewrite an already-plan mode, then submit the
      // task text through the normal send path so plan mode applies to it.
      const patch = planModePatch(store.nextRunMode);
      if (patch) store.setNextRunMode(patch);
      void submit(false, false, decision.text);
    } },
    { id: 'moa', label: '/moa', hint: t("多模型并行提案、评审后合成一个答案"), takesArgument: true, run: (prompt: string) => {
      const goal = prompt.trim();
      if (!goal) { setToast(t("在 /moa 后写上要解决的问题")); return; }
      setToast(t("MoA 正在并行生成并合成…"));
      void api<{ answer?: string; synthesis_model?: string }>(store.apiBaseUrl, '/api/moa/run', {
        method: 'POST', json: { prompt: goal },
      }).then((result) => {
        const answer = String(result.answer ?? '').trim();
        if (!answer) { setToast(t("MoA 没有返回合成结果")); return; }
        setRawTextTitle(t(`MoA 合成结果（${result.synthesis_model || store.model}）`));
        setRawText(answer);
      }).catch((reason) => setToast(t(`MoA 失败：${reason instanceof Error ? reason.message : String(reason)}`)));
    } },
    { id: 'ultraplan', label: '/ultraplan', hint: t("并行调研后生成详细计划，批准后按步骤执行"), takesArgument: true, run: (goal: string) => {
      if (!goal.trim()) { setToast(t("在 /ultraplan 后写上目标")); return; }
      const target = goal.trim();
      if (ultraplanStarting.current || ultraplan) { setToast(t("已有一个高级计划在进行中")); return; }
      if (activeConversation) {
        if (typeof activeConversation.workspace !== 'string' || !activeConversation.workspace) { setToast(t("高级计划需要先为会话选择工作目录")); return; }
        setUltraplan({ goal: target, conversationId: activeConversation.id, workspace: activeConversation.workspace, title: activeConversation.title });
        return;
      }
      // 新会话草稿还没有 conversation：用输入框下方显示的工作区（草稿/默认）先建会话，再开计划面板。
      const workspace = store.draftWorkspace ?? defaultWorkspace ?? '';
      if (!workspace) { setToast(t("高级计划需要先选择工作目录")); return; }
      ultraplanStarting.current = true;
      void (async () => {
        try {
          if (!store.draftWorkspace) store.setDraftWorkspace(workspace);
          const title = `高级计划：${target.slice(0, 30)}`;
          await store.createConversation(title);
          const conversationId = useAtlasStore.getState().activeConversationId;
          if (conversationId) setUltraplan({ goal: target, conversationId, workspace, title });
        } finally {
          ultraplanStarting.current = false;
        }
      })();
    } },
    { id: 'share', label: '/share', hint: t("导出当前会话为离线只读 HTML；参数 tools / thinking 可包含对应内容"), takesArgument: true, run: (options: string) => {
      if (!activeConversation) { setToast(t("先打开要分享的会话")); return; }
      const command = options.trim();
      if (/^host(?:ed)?\b/i.test(command)) { setShareDialogOpen(true); return; }
      if (/^list$/i.test(command)) {
        void api<{ shares: Array<{ id: string; title: string; expires_at: string; revoked: boolean; password_protected: boolean }> }>(store.apiBaseUrl, `/api/shares?conversation_id=${encodeURIComponent(activeConversation.id)}`).then(({ shares }) => {
          setRawTextTitle('当前对话的分享'); setRawText(shares.length ? shares.map((item) => `${item.id} · ${item.title} · ${item.revoked ? '已撤销' : `到期 ${item.expires_at}`} · ${item.password_protected ? '口令保护' : '公开'}`).join('\n') : '当前对话没有自托管分享。');
        }).catch((error) => setToast(t(`分享列表读取失败：${error instanceof Error ? error.message : String(error)}`)));
        return;
      }
      const revoke = /^revoke\s+([A-Za-z0-9_-]+)$/i.exec(command);
      if (revoke) {
        void api(store.apiBaseUrl, `/api/shares/${encodeURIComponent(revoke[1])}`, { method: 'DELETE' }).then(() => setToast(t("分享链接已撤销"))).catch((error) => setToast(t(`撤销失败：${error instanceof Error ? error.message : String(error)}`)));
        return;
      }
      void api<{ path: string }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/share`, {
        method: 'POST', json: { include_tools: /\btools\b/i.test(options), include_thinking: /\bthinking\b/i.test(options) },
      }).then(async ({ path }) => {
        await navigator.clipboard?.writeText(path).catch(() => undefined);
        await window.atlasDesktop?.openPath?.(path).catch(() => undefined);
        setToast(t(`已导出并复制文件路径：${path}`));
      }).catch((error) => setToast(t(`导出失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'busy', label: '/busy', hint: t("忙碌时段内暂缓桌面通知与手机推送；/busy off 解除"), takesArgument: true, run: (value: string) => {
      const text = value.trim().toLowerCase();
      if (text === 'off') {
        void api<{ busy: boolean }>(store.apiBaseUrl, '/api/busy', { method: 'POST', json: { seconds: null } })
          .then(() => setToast(t("已解除忙碌状态"))).catch((error) => setToast(String(error)));
        return;
      }
      const match = /^(\d+)(m|min|h|hr)?$/.exec(text || '60m');
      if (!match) { setToast(t("时长格式：/busy 30m、/busy 2h 或 /busy off")); return; }
      const seconds = Number(match[1]) * (match[2]?.startsWith('h') ? 3600 : 60);
      void api<{ until?: number }>(store.apiBaseUrl, '/api/busy', { method: 'POST', json: { seconds } })
        .then(({ until }) => setToast(t(`忙碌状态已开启，至 ${until ? new Date(until * 1000).toLocaleTimeString() : '稍后'}`)))
        .catch((error) => setToast(String(error)));
    } },
    { id: 'pr', label: '/pr', hint: t("输入 new 打开提交并开 PR 向导；否则关联 PR"), takesArgument: true, run: (value: string) => {
      if (value.trim().toLowerCase() === 'new') { window.dispatchEvent(new CustomEvent('atlas:open-pr-wizard')); return; }
      if (!activeConversation) { setToast(t("先打开要关联 PR 的会话")); return; }
      const pr = value.replace(/\s+--auto\b/i, '').trim();
      if (!pr) { setToast(t("用法：/pr <链接或编号> [--auto]")); return; }
      void api<Record<string, unknown>>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/pr`, {
        method: 'POST', json: { pr },
      }).then(async () => {
        if (/\s+--auto\b/i.test(value)) await api(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/pr`, { method: 'PATCH', json: { auto_fix: true } });
        setToast(t("PR 已关联；可在输入框旁查看状态"));
      }).catch((error) => setToast(t(`PR 关联失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'folder', label: '/folder', hint: t("选择这个对话的工作目录"), run: () => void chooseWorkspace() },
    { id: 'exit', label: '/exit', hint: t("结束当前聊天标签并返回首页；草稿保存在本机，运行任务会在确认后继续后台运行"), run: () => {
      if (!activeConversation) {
        if (window.confirm(t("退出当前聊天视图并返回首页？对话记录仍会保留。"))) { go('home'); setToast(t("已返回首页；对话记录仍保留。")); }
        return;
      }
      const hasDraft = Boolean(input.trim());
      const isRunning = useAtlasStore.getState().runs.some((run) => run.conversationId === activeConversation.id && !TERMINAL.includes(run.status));
      const details = `${hasDraft ? '未发送草稿会保存在本机。' : ''}${isRunning ? '未完成运行会继续在后台执行。' : ''}`;
      if (window.confirm(t(`结束当前会话并返回首页？对话记录仍会保留。${details ? `\n${details}` : ''}`))) closeTab(activeConversation.id, true);
    } },
    { id: 'office', label: '/office', hint: t("连接 Word/Excel 加载项，传入当前选区或将文本写回选区"), takesArgument: true, run: (argument: string) => {
      const value = argument.trim();
      if (/^live(?:\s|$)/i.test(value)) {
        if (!activeConversation) { setToast(t("先打开实时控制关联的会话")); return; }
        const action = value.slice(4).trim().toLowerCase() || 'status';
        if (action === 'stop') {
          void api<{ count: number }>(store.apiBaseUrl, `/api/office/live/conversations/${encodeURIComponent(activeConversation.id)}/stop`, { method: 'POST' })
            .then(({ count }) => setToast(t(`已停止 ${count} 个 Office 实时控制会话`))).catch((error) => setToast(t(`停止实时控制失败：${String(error)}`)));
          return;
        }
        if (action !== 'status') { setToast(t("用法：/office live [status|stop]；在 Office 加载项中点“开始实时控制”开始会话")); return; }
        void api<{ sessions: Array<{ state: string; host: string; document_name: string; address: string; revision: string; updated_at: number }> }>(store.apiBaseUrl, `/api/office/live/conversations/${encodeURIComponent(activeConversation.id)}`)
          .then(({ sessions }) => { setRawTextTitle('Office 实时控制状态'); setRawText(sessions.length ? sessions.map((session) => t(`${session.state === 'live' ? '实时控制中' : '已停止'} · ${session.host} · ${session.document_name || '未命名'} · ${session.address}\n版本 ${session.revision.slice(0, 12)} · 更新 ${new Date(session.updated_at * 1000).toLocaleString()}`)).join('\n\n') : '当前会话没有 Office 实时控制会话。'); })
          .catch((error) => setToast(t(`读取 Office 实时状态失败：${String(error)}`)));
        return;
      }
      if (value.toLowerCase() === 'writeback' || value.toLowerCase().startsWith('writeback ')) {
        if (!activeConversation) { setToast(t("先打开要写回的 Atlas 会话")); return; }
        const text = value.slice('writeback'.length).trim();
        if (!text) { setToast(t("用法：/office writeback <要写入当前 Word/PowerPoint 选区的文本>")); return; }
        void api<{ queued: number }>(store.apiBaseUrl, '/api/office/writebacks', {
          method: 'POST', json: { conversation_id: activeConversation.id, text },
        }).then(({ queued }) => setToast(t(`已将修改结果发送到 ${queued} 个配对的 Office 加载项；版本校验后在 Office 面板中写回。`)))
          .catch((error) => setToast(t(`Office 写回失败：${error instanceof Error ? error.message : String(error)}`)));
        return;
      }
      if (value) { setToast(t("用法：/office 生成配对码；/office live status|stop 查看或停止实时控制；/office writeback <文本> 写回 Word/PowerPoint。")); return; }
      if (!activeConversation) { setToast(t("先打开要连接的 Atlas 会话，再运行 /office")); return; }
      void api<{ pairing_code: string; expires_in: number }>(store.apiBaseUrl, '/api/office/pairings', {
        method: 'POST', json: { conversation_id: activeConversation.id },
      }).then(({ pairing_code, expires_in }) => setToast(t(`Office 配对码 ${pairing_code} · ${expires_in} 秒内在 Word/PowerPoint 的 Atlas 加载项中输入。`)))
        .catch((error) => setToast(t(`Office 配对码生成失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'pwd', label: '/pwd', hint: t("显示当前对话的工作目录"), run: () => {
      const path = activeConversation
        ? (typeof activeConversation.workspace === 'string' ? activeConversation.workspace : '')
        : store.draftWorkspace !== null ? store.draftWorkspace : defaultWorkspace;
      setToast(path || t("当前没有设置工作目录"));
    } },
    { id: 'cd', label: '/cd', hint: t("切换工作目录；可写完整路径，--none 清除工作目录"), takesArgument: true, run: (value: string) => {
      const path = value.trim();
      if (!path) { void chooseWorkspace(); return; }
      const id = useAtlasStore.getState().activeConversationId;
      if (path === '--none') {
        if (id) store.setWorkspace(id, null); else store.setDraftWorkspace('');
        setToast(t("已清除当前对话的工作目录；绝对路径搜索仍可用")); return;
      }
      if (id) store.setWorkspace(id, path); else store.setDraftWorkspace(path);
      setPref('default-workspace', path); setDefaultWorkspace(path); setToast(t(`工作目录：${path}`));
    } },
    { id: 'init', label: '/init', hint: t("扫描工作区，生成或更新 AGENTS.md"), run: () => { if (typeof activeConversation?.workspace !== 'string' || !activeConversation.workspace) { setToast(t("请先选择工作目录")); return; } void store.runInit(); } },
      { id: 'ide', label: '/ide', hint: t("查看 IDE 插件版本、心跳和工作区；重连、配置或运行诊断"), run: () => setIdeManagerOpen(true) },
      { id: 'recap', label: '/recap', hint: t("生成当前回顾，或用 /recap recent 查看最近自动回顾"), takesArgument: true, run: (target: string) => {
        if (target.trim().toLowerCase() === 'recent') { void openRecentRecaps(); return; }
        if (!activeConversation) { setToast(t("先打开一个对话再生成回顾")); return; }
        void store.compactConversation(activeConversation.id, '生成当前对话的简短回顾，保留目标、关键决策、完成进度、未解决问题和下一步。').then((text) => { if (text) setToast(t(`对话回顾已更新：${text}`)); });
      } },
      { id: 'raw', label: '/raw', hint: t("打开当前会话原始滚动缓冲：完整消息与工具输出，可选择和复制"), run: () => {
        if (!activeConversation) { setToast(t("先打开一个对话再查看原始输出")); return; }
        const rawMessages = useAtlasStore.getState().conversationMessages[activeConversation.id] ?? [];
        const messageText = rawMessages.map((item) => {
          const metadata = item.metadata ? `\n元数据：\n${JSON.stringify(item.metadata, null, 2)}` : '';
          return `===== ${String(item.role).toUpperCase()} =====\n${item.content ?? ''}${metadata}`;
        });
        const toolText = useAtlasStore.getState().runs.filter((run) => run.conversationId === activeConversation.id)
          .flatMap((run) => (run.events ?? []).filter((event) => /tool\.(completed|result)/.test(event.type))
            .map((event) => t(`===== 工具输出 · ${run.id} · ${event.type} =====\n${JSON.stringify(event.data, null, 2)}`)));
        const transcript = [...messageText, ...toolText].join('\n\n');
        const latest = [...rawMessages].reverse().find((item) => item.role === 'assistant')?.content || latestReply();
        const value = transcript || latest;
        if (!value) { setToast(t("当前还没有可查看的原始输出")); return; }
        setRawTextTitle(`原始滚动缓冲 · ${rawMessages.length} 条消息 / ${toolText.length} 条工具输出`); setRawText(value);
      } },
      { id: 'auto-review', label: '/auto-review', hint: t("审查当前未提交改动"), run: () => { void store.sendMessage('/review'); } },
      { id: 'ask-selection', label: '/ask-selection', hint: t("把当前选中的文字放进消息草稿"), run: askSelectedText },
    { id: 'review', label: '/review', hint: t("代码审查：branch <名> / commit <sha>，默认审查未提交改动"), takesArgument: true, run: (arg: string) => { const focus = arg.trim(); void store.sendMessage(focus ? `/review ${focus}` : '/review'); } },
    { id: 'ultrareview', label: '/ultrareview', hint: t("全仓库并行审查正确性、安全与架构层；只读并显示归因报告"), takesArgument: true, run: (model: string) => {
      if (!workspacePath || workspacePath.startsWith('ssh://')) { setToast(t("请先选择本机 Git 工作区")); return; }
      setToast(t("正在并行审查整个仓库…"));
      void api<Record<string, unknown> & { findings: Array<Record<string, unknown>>; review_layers: string[]; layer_errors: Record<string, string> }>(store.apiBaseUrl, '/api/review/repository', {
        method: 'POST', json: { workspace: workspacePath, model: model.trim() || undefined },
      }).then((report) => {
        const findings = report.findings.map((finding) => t(`[${finding.severity}] ${finding.file}:${finding.line ?? '?'} · ${finding.title}\n${finding.explanation}\n归因：${(finding.review_layers as string[] ?? []).join(', ')}\n证据：${finding.evidence ?? ''}\n建议：${finding.suggested_fix ?? ''}`)).join('\n\n');
        setRawTextTitle('仓库级并行审查');
        setRawText(`范围：${report.file_count} 个文件；上下文源文件：${report.included_file_count}；审查层：${report.review_layers.join(', ')}；去重发现：${report.findings.length}\n${report.context_truncated ? '本层 reviewer 正文按上下文预算和层级相关性选择；完整文件清单仍已采集。\n' : ''}${Object.entries(report.layer_errors).map(([name, error]) => t(`审查层失败 ${name}：${error}`)).join('\n')}\n\n${findings || '没有发现问题。'}`.trim());
      }).catch((error) => setToast(t(`仓库审查失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'security-review', label: '/security-review', hint: t("按安全检查清单只读审查当前未提交改动，可追加 branch <名> / commit <sha>"), takesArgument: true, run: (arg: string) => { void store.sendMessage(`/security-review ${arg.trim()}`.trim()); } },
    { id: 'simplify', label: '/simplify', hint: t("只审查可保持行为不变的简化与清理项"), takesArgument: true, run: (arg: string) => { void store.sendMessage(`/simplify ${arg.trim()}`.trim()); } },
    { id: 'recipe', label: '/recipe', hint: t("打开配方，带参数复跑保存过的任务"), run: () => setRecipesOpen(true) },
    { id: 'workflow', label: '/workflow', hint: t("规划并启动动态子 Agent DAG：/workflow <目标>"), takesArgument: true, run: (goal: string) => { void startDynamicWorkflow(goal).catch((error) => setToast(t(`工作流启动失败：${error instanceof Error ? error.message : String(error)}`))); } },
    { id: 'expert', label: '/expert', hint: t("管理当前对话的持久工作流：status / resume / stop；与专家模式配置开关独立"), takesArgument: true, run: (value: string) => {
      const action = value.trim().toLowerCase() || 'status';
      if (!['status', 'resume', 'stop'].includes(action)) { setToast(t("用法：/expert status、/expert resume 或 /expert stop")); return; }
      if (!activeConversation) { setToast(t("请先打开含有工作流的对话")); return; }
      void api<{ status: string; workflow_id: string; resume_workflow_id?: string; graph?: { nodes?: Array<{ id: string; title?: string; status: string }> } }>(store.apiBaseUrl, `/api/expert-mode/workflow/${action}`, {
        method: 'POST', json: { conversation_id: activeConversation.id },
      }).then((result) => {
        if (action === 'status') {
          const nodes = result.graph?.nodes ?? [];
          setToast(t(`工作流 ${result.workflow_id}：${result.status}${nodes.length ? `；${nodes.filter((node) => node.status === 'completed').length}/${nodes.length} 个节点完成` : ''}`));
        } else if (action === 'stop') setToast(t(`已请求停止工作流 ${result.workflow_id}`));
        else void store.sendMessage(`请立即使用已注册的 workflow 工具恢复持久工作流，resume_workflow_id=${result.resume_workflow_id}。不要重新规划或新建工作流。`);
      }).catch((error) => setToast(t(`专家工作流操作失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'focus', label: '/focus', hint: focusMode ? t("退出对话专注视图") : t("隐藏侧栏、任务面板和运行噪音，只显示当前提问、摘要与回复"), run: () => {
      if (view !== 'chat') { setToast(t("请先打开一个对话再切换专注视图")); return; }
      setFocusMode((value) => { const next = !value; setPref('focus-mode', String(next)); return next; });
    } },
    { id: 'dwf', label: '/dwf', hint: t("查看工作流运行、节点输出、错误、产物并管理已保存定义"), run: () => setWorkflowManagerOpen(true) },
    { id: 'temp', label: '/temp', hint: t("开启空白、不落历史的临时聊天"), run: () => setSide({ open: true, blank: true }) },
    ...(activeConversation ? [{ id: 'btw', label: '/btw', hint: t("围绕当前对话打开临时旁聊"), takesArgument: true, run: (question: string) => setSide({ open: true, question: question.trim() || undefined, blank: false }) }] : []),
    { id: 'open', label: '/open', hint: t("在浏览器面板打开网址，如 /open localhost:5173"), takesArgument: true, run: (target: string) => { if (target.trim()) setBrowserUrl(/^\w+:/.test(target.trim()) ? target.trim() : `http://${target.trim()}`); showInspectorTab('browser'); } },
    ...(activeConversation ? [{ id: 'compact', label: '/compact', hint: t("压缩上下文，可附说明让摘要优先保留相关事项"), takesArgument: true, run: (note: string) => void store.compactConversation(activeConversation.id, note).then((text) => { if (text) setToast(text); }) }] : []),
    { id: 'voice', label: '/voice', hint: t("切换语音通话；再次执行可结束"), run: startVoice },
    { id: 'dictate', label: '/dictate', hint: t("录音并用本地 SenseVoice 转写，结果填入输入框"), run: () => { if (listening || dictationRef.current) void stopSpeechInput(false); openVoiceInput(); } },
      { id: 'record-screen', label: '/record-screen', hint: t("录制屏幕视频，预览、保存、删除或作为消息附件发送给 Agent"), run: () => setScreenRecorderOpen(true) },
    { id: 'auto', label: '/auto', hint: t("打开自动化"), run: () => go('auto') },
    { id: 'memory', label: '/memory', hint: t("打开记忆"), run: () => go('memory') },
    { id: 'radar', label: '/radar', hint: '打开情报雷达', run: () => go('radar') },
    { id: 'context', label: '/context', hint: t("查看彩色上下文网格、类别明细和注入来源"), run: () => showInspectorTab('context') },
    { id: 'prompt-size', label: '/prompt-size', hint: t("查看系统提示与工具 schema 的字节和估算 Token 归因"), run: () => {
      const usage = [...currentRunEvents()].reverse().find((event) => event.type === 'run.usage')?.data;
      const breakdown = usage?.context_breakdown as { byte_attribution?: Record<string, unknown> } | undefined;
      const bytes = breakdown?.byte_attribution;
      if (!bytes) { setToast(t("当前运行没有提供提示词归因数据；请先完成一次模型调用后再查看")); return; }
      const source = currentRunEvents().filter((event) => event.type === 'run.context.sources').flatMap((event) =>
        Array.isArray(event.data.sources) ? event.data.sources : []);
      const lines = source.map((item) => {
        const row = item as Record<string, unknown>;
        return `- ${String(row.kind || 'source')}: ${String(row.path || row.name || row.id || '')}${typeof row.bytes === 'number' ? ` (${row.bytes} bytes)` : ''}`;
      });
      setRawTextTitle('提示词大小与来源');
      setRawText([
        `系统提示：${Number(bytes.system_prompt ?? 0).toLocaleString()} bytes · 约 ${Number(bytes.system_prompt_tokens_estimated ?? 0).toLocaleString()} tokens`,
        `工具 schema：${Number(bytes.tool_schema ?? 0).toLocaleString()} bytes · 约 ${Number(bytes.tool_schema_tokens_estimated ?? 0).toLocaleString()} tokens`,
        '字节数按本轮发送的 UTF-8 序列化内容计算；Token 数是 Atlas 估算值。',
        '', '本轮可追溯来源：', ...(lines.length ? lines : ['- 运行事件中没有额外来源清单']),
      ].join('\n'));
    } },
    { id: 'keymap', label: '/keymap', hint: t("显示分组快捷键一览"), run: () => setKeymapOpen(true) },
    { id: 'chapter', label: '/chapter', hint: t("在当前对话末尾添加章节目录项"), takesArgument: true, run: (title: string) => {
      const value = title.trim(); if (!value) { setToast(t("用法：/chapter 章节名称")); return; }
      window.dispatchEvent(new CustomEvent('atlas:add-chapter', { detail: { title: value } })); setToast(t(`已添加章节：${value}`));
    } },
    { id: 'version', label: '/version', hint: t("显示 Atlas 版本"), run: () => setToast(`Atlas ${__APP_VERSION__}`) },
    { id: 'diff', label: '/diff', hint: t("查看本次运行的文件改动"), run: () => showInspectorTab('changes') },
    { id: 'diff-open', label: '/diff.open', hint: t("打开全屏差异查看器"), run: () => { showInspectorTab('changes'); setFullScreenDiff(true); } },
    { id: 'rollout', label: '/rollout', hint: t("查看本次运行的完整事件归档、路径和事件清单"), run: () => showInspectorTab('rollout') },
    { id: 'android', label: '/android', hint: t("打开 Android 模拟器嵌入预览并选择设备"), run: () => showInspectorTab('android') },
    { id: 'model', label: '/model', hint: t("选择或切换模型"), takesArgument: true, run: (query: string) => { const found = store.models.find((item) => item.id.toLowerCase() === query.trim().toLowerCase() || (item.name ?? '').toLowerCase() === query.trim().toLowerCase()); if (found) void store.selectModel(found.id); else setSheet('models'); } },
    { id: 'editor', label: '/editor', hint: t("用系统默认编辑器撰写长消息"), run: () => {
      const open = window.atlasDesktop?.openMessageEditor;
      if (!open) { setToast(t("外部编辑器只在桌面版可用")); return; }
      void open(input).then((text) => { if (text !== null) { setInput(text); writeDraft(store.activeConversationId, text); } }).catch((error) => setToast(t(`编辑器打开失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'vim', label: '/vim', hint: t("切换输入框 Vim 模式"), run: () => {
      const enabled = pref('vim-mode') !== 'true'; setPref('vim-mode', String(enabled)); window.dispatchEvent(new Event('atlas:vim-toggle')); setToast(`${t('Vim 模式', readLocale())} ${t(enabled ? 'Vim 模式已开启' : 'Vim 模式已关闭', readLocale())}`);
    } },
    { id: 'fallback', label: '/fallback', hint: t("配置主模型失败后的备用模型顺序"), run: () => setFallbackOpen(true) },
    { id: 'fast', label: '/fast', hint: t("为当前支持推理变体的模型切换到最低推理档；/fast off 恢复默认"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      if (arg && !['on', 'off', 'status'].includes(arg)) { setToast(t("用法：/fast [on|off|status]")); return; }
      const model = store.models.find((item) => item.id === store.model);
      if (!model?.supports_reasoning_effort) { setToast(t(`当前模型 ${store.model || '未知'} 不支持推理变体，/fast 未更改设置`)); return; }
      const supported = model.reasoning_efforts?.length ? model.reasoning_efforts : ['minimal', 'low', 'medium', 'high'];
      const fastEffort = ['minimal', 'low'].find((effort) => supported.includes(effort)) ?? supported[0];
      if (arg === 'status') { setToast(t(`模型 ${model.name ?? model.id} 的快速档：${store.reasoningEffort || '模型默认'}`)); return; }
      if (arg === 'off') { store.setReasoningEffort(''); setToast(t(`模型 ${model.name ?? model.id} 已恢复默认推理档`)); return; }
      store.setReasoningEffort(fastEffort as Parameters<typeof store.setReasoningEffort>[0]);
      setToast(t(`模型 ${model.name ?? model.id} 已切换到快速推理档：${fastEffort}`));
    } },
    { id: 'thinking', label: '/thinking', hint: t("为当前支持推理变体的模型切换到最高推理档；/thinking off 恢复默认"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      if (arg && !['on', 'off', 'status'].includes(arg)) { setToast(t("用法：/thinking [on|off|status]")); return; }
      const model = store.models.find((item) => item.id === store.model);
      if (!model?.supports_reasoning_effort) { setToast(t(`当前模型 ${store.model || '未知'} 不支持推理变体，/thinking 未更改设置`)); return; }
      const supported = model.reasoning_efforts?.length ? model.reasoning_efforts : ['minimal', 'low', 'medium', 'high'];
      const thinkingEffort = ['high', 'medium', 'low', 'minimal'].find((effort) => supported.includes(effort)) ?? supported[supported.length - 1];
      if (arg === 'status') { setToast(t(`模型 ${model.name ?? model.id} 的推理档：${store.reasoningEffort || '模型默认'}`)); return; }
      if (arg === 'off') { store.setReasoningEffort(''); setToast(t(`模型 ${model.name ?? model.id} 已恢复默认推理档`)); return; }
      store.setReasoningEffort(thinkingEffort as Parameters<typeof store.setReasoningEffort>[0]);
      setToast(t(`模型 ${model.name ?? model.id} 已切换到深度推理档：${thinkingEffort}`));
    } },
    { id: 'suggestions', label: '/suggestions', hint: t("开启或关闭每轮结束后的主动建议"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      const enabled = arg === 'on' ? true : arg === 'off' ? false : !proactiveEnabled;
      if (arg && arg !== 'on' && arg !== 'off') { setToast(t("用法：/suggestions on|off")); return; }
      setProactiveEnabled(enabled); setPref('suggestions', String(enabled)); if (!enabled) setTurnSuggestions([]);
      setToast(t(`主动建议已${enabled ? '开启' : '关闭'}`));
    } },
    { id: 'summary', label: '/summary', hint: t("开启或关闭置顶任务摘要"), takesArgument: true, run: (value: string) => {
      const arg = value.trim().toLowerCase();
      const enabled = arg === 'on' ? true : arg === 'off' ? false : !summaryEnabled;
      if (arg && arg !== 'on' && arg !== 'off') { setToast(t("用法：/summary on|off")); return; }
      setSummaryEnabled(enabled); setPref('pinned-summary', String(enabled)); setToast(t(`置顶摘要已${enabled ? '开启' : '关闭'}`));
    } },
    { id: 'reasoning', label: '/reasoning', hint: t("打开模型选择，查看当前可用的推理强度"), run: () => setSheet('models') },
    { id: 'usage', label: '/usage', hint: t("查看用量和费用"), run: () => setSheet('usage') },
    { id: 'pet', label: '/pet', hint: t("打开或隐藏桌面浮动宠物"), run: () => {
      if (!window.atlasDesktop?.togglePetOverlay) { setSheet('pets'); setToast(t("当前是浏览器模式；桌宠浮动窗口需要 Atlas 桌面端")); return; }
      void window.atlasDesktop.togglePetOverlay().catch((error) => setToast(t(`桌宠窗口打开失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'hatch', label: '/hatch', hint: t("打开桌宠设置并孵化一只本地宠物"), run: () => { setPetHatchOnOpen(true); setSheet('pets'); } },
    { id: 'session', label: '/session', hint: t("直达当前会话统计（消息数、运行次数、Token、费用与耗时）"), run: () => {
      if (!activeConversation) { setToast(t("先打开一个会话再查看 /session")); return; }
      setSheet('usage');
    } },
    { id: 'insights', label: '/insights', hint: t("生成按天的调用/费用趋势；用法：/insights 7|30 [model]"), takesArgument: true, run: (range: string) => {
      const [daysPart, ...modelParts] = range.trim().split(/\s+/).filter(Boolean);
      const days = daysPart === '30' ? 30 : 7;
      const model = (daysPart === '7' || daysPart === '30' ? modelParts : [daysPart, ...modelParts]).join(' ');
      const params = new URLSearchParams({ days: String(days), ...(model ? { model } : {}) });
      void api<{ path: string; markdown: string }>(store.apiBaseUrl, `/api/u4/insights?${params}`).then((report) => {
        const id = `u4-insights-${Date.now()}`;
        useAtlasStore.getState().addArtifact({ id, runId: id, type: 'report', name: `最近 ${days} 天使用习惯报告${model ? ` · ${model}` : ''}`, path: report.path, summary: report.markdown, createdAt: new Date().toISOString() });
        useAtlasStore.getState().setActiveRun(id); showInspectorTab('artifacts'); setToast(t("使用习惯报告已加入产物面板"));
      }).catch((error) => setToast(t(`生成报告失败：${error instanceof Error ? error.message : String(error)}`)));
    } },
    { id: 'thinkback', label: '/thinkback', hint: t("打开本机年度使用回顾；按月播放有记录的调用、Token 和估算费用"), run: () => go('annual-review') },
    { id: 'advisor', label: '/advisor', hint: t("查看或切换顾问模型"), takesArgument: true, run: (model: string) => {
      if (model.trim()) void api(store.apiBaseUrl, '/api/u4/settings', { method: 'PUT', json: { advisor_model: model.trim() } }).then(() => setToast(t(`顾问模型已设为 ${model.trim()}`))).catch((error) => setToast(t(`设置顾问模型失败：${String(error)}`)));
      else { setSheet('u4'); setToast(t("在「会话与顾问」里查看或切换顾问模型")); }
    } },
    { id: 'preset', label: '/preset', hint: t("查看、保存并应用会话预设"), run: () => setSheet('u4') },
    { id: 'import-chatgpt', label: '/import-chatgpt', hint: t("导入 ChatGPT 官方导出包的 conversations.json"), run: () => setSheet('u4') },
    { id: 'cost', label: '/cost', hint: t("查看本会话 Token、缓存、费用与耗时"), run: () => {
      if (!activeConversation) { setToast(t("先打开一个会话再查看 /cost")); return; }
      setSheet('usage');
    } },
    { id: 'wake', label: '/wake', hint: t("开启或关闭本机唤醒词监听"), takesArgument: true, run: (argument: string) => {
      const value = argument.trim().toLowerCase();
      if (value === 'on') { setWakeEnabled(true); setToast(t(`已开启本地唤醒词「${wakeWord}」`)); }
      else if (value === 'off') { setWakeEnabled(false); setWakeTranscript(''); setToast(t("已关闭唤醒词监听")); }
      else setToast(t("用法：/wake on 或 /wake off"));
    } },
    { id: 'help', label: '/help', hint: t("列出全部斜杠命令及用法"), run: showHelp },
    { id: 'commands', label: '/commands', hint: t("列出当前可用的全部命令及用法"), run: showHelp },
    { id: 'redraw', label: '/redraw', hint: t("刷新当前界面布局"), run: () => { window.dispatchEvent(new Event('resize')); setToast(t("界面已刷新")); } },
    { id: 'powerup', label: '/powerup', hint: t("打开可重放的 Atlas 功能课程"), run: () => setFeatureLessonsOpen(true) },
    { id: 'doctor', label: '/doctor', hint: t("检查安装与配置并查看修复建议"), run: () => setSheet('diagnostics') },
    { id: 'warnings', label: '/warnings', hint: t("查看持久告警历史"), run: () => { setSheet('diagnostics'); window.setTimeout(() => window.dispatchEvent(new CustomEvent('atlas:diagnostics-tab', { detail: 'alerts' })), 0); } },
    { id: 'tasks', label: '/tasks', hint: t("任务管理器：查看运行状态、配置来源和后台任务，可逐个结束"), run: () => { setSheet('diagnostics'); window.setTimeout(() => window.dispatchEvent(new CustomEvent('atlas:diagnostics-tab', { detail: 'tasks' })), 0); } },
    { id: 'debug', label: '/debug', hint: t("切换实时调试浮层（Ctrl+Shift+D）"), run: () => window.dispatchEvent(new CustomEvent('atlas:toggle-debug-overlay')) },
    { id: 'memories', label: '/memories', hint: t("设置当前对话是否读取和生成记忆"), run: () => setSheet('memories') },
    { id: 'teach', label: '/teach', hint: t("录制桌面操作并生成可复用技能"), run: () => setSheet('teach') },
    { id: 'config', label: '/config', hint: t("打开配置面板"), run: () => setSheet('mainConfig') },
    { id: 'whatsnew', label: '/whatsnew', hint: t("查看仓库提交中的新功能亮点"), run: () => { void api<{ source: string; highlights: Array<string | { date?: string; title?: string }> }>(store.apiBaseUrl, '/api/u6/whatsnew').then((result) => { setRawTextTitle('有什么新功能'); setRawText(result.highlights.map((item) => typeof item === 'string' ? item : `${item.date || ''} ${item.title || ''}`.trim()).filter(Boolean).join('\n') || '仓库里还没有可显示的更新亮点。'); }).catch((error) => setToast(t(`读取更新说明失败：${error instanceof Error ? error.message : String(error)}`))); } },
    { id: 'release-notes', label: '/release-notes', hint: t("查看完整更新说明（按版本索引）"), run: () => { void api<{ changelog?: string; highlights: Array<string | { date?: string; title?: string }> }>(store.apiBaseUrl, '/api/u6/whatsnew').then((result) => { setRawTextTitle('更新说明'); setRawText(result.changelog || result.highlights.map((item) => typeof item === 'string' ? item : `${item.date || ''} ${item.title || ''}`.trim()).filter(Boolean).join('\n')); }); } },
    { id: 'about', label: '/about', hint: t("查看 Atlas 版本与更新说明"), run: () => { void api<{ source?: string; changelog?: string; highlights: Array<string | { date?: string; title?: string }> }>(store.apiBaseUrl, '/api/u6/whatsnew').then((result) => { setRawTextTitle('关于 Atlas'); setRawText(`Atlas ${__APP_VERSION__}\n更新来源：${result.source || '未知'}\n\n${result.changelog || result.highlights.map((item) => typeof item === 'string' ? item : `${item.date || ''} ${item.title || ''}`.trim()).filter(Boolean).join('\n')}`); }); } },
    { id: 'status', label: '/status', hint: t("显示模型、推理、权限、上下文、Token 与限额状态卡"), run: () => {
      const usage = [...currentRunEvents()].reverse().find((event) => event.type === 'run.usage')?.data;
      const inputTokens = typeof usage?.input_tokens === 'number' ? usage.input_tokens : null;
      const outputTokens = typeof usage?.output_tokens === 'number' ? usage.output_tokens : null;
      const cachedTokens = typeof usage?.cached_input_tokens === 'number' ? usage.cached_input_tokens : typeof usage?.cached_tokens === 'number' ? usage.cached_tokens : null;
      const reasoningTokens = typeof usage?.reasoning_tokens === 'number' ? usage.reasoning_tokens : null;
      const limit = typeof usage?.context_limit === 'number' ? usage.context_limit : null;
      const used = typeof usage?.context_tokens === 'number' ? usage.context_tokens : null;
      const rateFailure = [...currentRunEvents()].reverse().find((event) => event.type === 'run.failed'
        && (['rate_limit', 'billing'].includes(String(event.data.category)) || /rate.?limit|quota|额度|限流|429|余额/i.test(String(event.data.detail ?? ''))))?.data;
      const resetAt = typeof usage?.rate_limit_reset_at === 'string' ? usage.rate_limit_reset_at : null;
      const limitEvent = rateFailure?.limit_event as Record<string, unknown> | undefined;
      const retryAfter = typeof rateFailure?.retry_after_seconds === 'number' ? rateFailure.retry_after_seconds : null;
      setRawTextTitle('Atlas 运行状态');
      setRawText([
        `版本：Atlas ${__APP_VERSION__}`, `模型：${modelName}`, `推理强度：${store.reasoningEffort || '默认'}`,
        `权限：${PERMISSION[permission].label}`, `连接：${store.connected ? 'API 已连接' : 'API 未连接'}`,
        `工具：${store.tools.length} 个可用`, `运行：${activeRun ? `${activeRun.status} · ${activeRun.id}` : '空闲'}`,
        `上下文：${used !== null && limit ? `${Math.round(used / limit * 100)}% 已用 / ${Math.max(0, 100 - Math.round(used / limit * 100))}% 剩余 · ${Math.max(0, limit - used).toLocaleString()} tokens 剩余` : '未知（本轮尚无提供方上下文用量）'}`,
        `Token：input ${inputTokens ?? '未知'} · output ${outputTokens ?? '未知'} · cache ${cachedTokens ?? '未知'} · reasoning ${reasoningTokens ?? '未知'}`,
        `限额状态：${typeof limitEvent?.reset_at === 'string' ? `提供方预计重置 ${new Date(limitEvent.reset_at).toLocaleString()}` : retryAfter !== null ? `提供方要求等待 ${Math.ceil(retryAfter)} 秒；重置约 ${new Date(Date.now() + retryAfter * 1000).toLocaleString()}` : resetAt ?? '未知（提供方未返回限额或重置数据）'}`,
        used !== null && limit && used / limit >= 0.8 ? '阈值动作：上下文达到 80%，建议使用 /compact 压缩。' : '阈值动作：达到 80% 时提示压缩。',
      ].join('\n'));
    } },
    { id: 'permissions', label: '/permissions', hint: t("切换当前对话权限模式"), run: () => { if (!activeConversation) { setToast(t("先打开一个对话再切换权限")); return; } setToast(t(`权限模式：${PERMISSION[cyclePermission()].label}`)); } },
    { id: 'agents', label: '/agents', hint: t("打开 Agents 页：常驻 Agent 花名册与详情"), run: () => go('agents') },
      { id: 'agent-picker', label: '/agent', hint: t("打开 Agent 快捷导航；用上下键选择并回车跳转"), run: () => { go('agents'); window.setTimeout(() => window.dispatchEvent(new Event('atlas:open-agent-picker')), 0); } },
    { id: 'ps', label: '/ps', hint: t("查看后台进程和最近输出"), run: () => showInspectorTab('processes') },
    { id: 'stop', label: '/stop', hint: t("停止后台进程；不带编号时停止当前运行"), takesArgument: true, run: (id: string) => { if (!id.trim()) store.stopTask(); else void backend.killProcess(id.trim()).then(() => setToast(t("后台进程已停止"))).catch((error) => setToast(String(error))); } },
    { id: 'goal', label: '/goal', hint: t("设置、查看、暂停、恢复、管理子目标（subgoal add/done）或清除目标"), takesArgument: true, run: (command: string) => {
      if (!activeConversation) { setToast(t("先打开一个对话再设置目标")); return; }
      const workspace = activeConversation.workspace || '(no-workspace)';
      const commandId = crypto.randomUUID();
      recordPendingCommand({ commandId, workspace, kind: 'retention', summary: command, payload: { conversationId: activeConversation.id, content: `/goal ${command}` } });
      void backend.runConversationGoalCommand(activeConversation.id, command).then((result) => {
        settlePendingCommand(workspace, commandId);
        setConversationGoal(result.goal as typeof conversationGoal);
        setToast(result.output);
        if (result.prompt) void store.sendMessage(result.prompt);
      }).catch((error) => setToast(error instanceof Error ? error.message : String(error)));
    } },
    { id: 'copy', label: '/copy', hint: t("复制最近回复；/copy N 按当前消息序号复制；/copy file <路径> 复制最近读取的文件内容"), takesArgument: true, argumentHint: 'N | file <路径>', run: (argument: string) => {
      const requested = argument.trim();
      const ordered = [...messages];
      const assistantMessages = ordered.filter((item) => item.role === 'assistant');
      const match = requested.match(/^file\s+(.+)$/i);
      if (match) {
        const path = match[1].trim();
        const workspace = activeConversation?.workspace;
        if (!workspace) { setToast(t("当前对话没有工作区，无法读取文件")); return; }
        void backend.getWorkspaceFile(workspace, path).then((file) => navigator.clipboard.writeText(file.content)).then(() => setToast(t(`已复制文件 ${path} 的完整内容`))).catch((error) => setToast(t(`文件读取/复制失败：${error instanceof Error ? error.message : String(error)}`)));
        return;
      }
      const index = requested ? Number(requested) : assistantMessages.length;
      const item = Number.isInteger(index) && index > 0 ? assistantMessages[index - 1] : undefined;
      if (!item && !requested) { setToast(t("还没有可复制的回复")); return; }
      if (!item) { setToast(t("用法：/copy N（N 为当前对话中助手回复的序号）或 /copy file <路径>")); return; }
      void navigator.clipboard.writeText(item.content).then(() => setToast(t(`已复制第 ${index} 条助手回复`))).catch(() => setToast(t("复制失败")));
    } },
    { id: 'paste', label: '/paste', hint: t("读取系统剪贴板并插入草稿；显示来源提示后由你确认发送"), run: async () => {
      try {
        const text = await navigator.clipboard.readText();
        if (!text) { setToast(t("剪贴板为空")); return; }
        window.dispatchEvent(new CustomEvent('atlas:add-selection-to-draft', { detail: { text } }));
        setToast(t(`已从系统剪贴板插入 ${text.length.toLocaleString()} 字符；来源：系统剪贴板。检查草稿后再发送。`));
      } catch { setToast(t("无法读取剪贴板；请检查系统剪贴板权限")); }
    } },
    ...store.skills.map((skill) => ({
      id: `skill-${skill.name}`, label: `/${skill.name}`,
      hint: t(`${skill.description || t("技能")} · $ 提及作为消息文本插入，不会切换全局技能状态`),
      run: () => {
        if (store.activeSkills.includes(skill.name)) { store.removeSkill(skill.name); setToast(t(`已停用技能 ${skill.name}`)); }
        else { store.applySkill(skill.name); setToast(t(`下一次任务会用上 ${skill.name}`)); }
      },
    })),
    ...pluginSlashCommands.map((command) => createPluginSlashCommand(command, invokePluginSlashCommand, (error) => setToast(error.message, 'error'))),
    ...store.customCommands.map((command) => ({
      id: `command-${command.id}`, label: `/${command.name}`,
      hint: command.description || (command.argument_hint ? t(`参数：${command.argument_hint}`) : t("自定义命令")),
      group: commandGroup(command.source), source: command.source || '自定义命令', takesArgument: Boolean(command.argument_hint), argumentHint: command.argument_hint || undefined,
      run: (argument: string) => void runCustomCommand(command, argument),
    })),
  ]);
  const conversationCommands = new Set(['tag', 'rename', 'fork', 'rewind', 'side', 'btw', 'compact', 'share', 'cost', 'permissions', 'goal', 'chapter']);
  const idleCommands = new Set(['undo', 'redo', 'fork', 'rewind', 'compact']);
  slashCommands.forEach((command) => {
    if (conversationCommands.has(command.id)) command.requiresConversation = true;
    if (idleCommands.has(command.id)) command.requiresIdle = true;
  });
  function showHelp() {
    setRawTextTitle('命令帮助');
    const groups = new Map<string, SlashCommand[]>();
    for (const command of slashCommands) {
      const category = command.group === '任务' ? '工作区' : command.group === '状态' ? '模型' : command.group || '其他';
      groups.set(category, [...(groups.get(category) ?? []), command]);
    }
    const commandIndex = [...groups].map(([category, commands]) =>
      `## ${category}\n${commands.map((command) => { const resolved = resolveSlashAvailability(command, { hasConversation: Boolean(activeConversation), busy: store.busy }); return `${slashCommandUsage(resolved)} — ${resolved.disabledReason ? `不可用：${resolved.disabledReason}；` : ''}${resolved.hint ?? ''}`; }).join('\n')}`,
    ).join('\n\n');
    setRawText(`${commandIndex}\n\n## 快捷键\n- Ctrl / ⌘ + K：搜索会话和命令\n- Ctrl / ⌘ + ,：打开设置\n- 浏览器面板内 Ctrl + L / ⌘ + L：聚焦地址栏并全选地址；该快捷键覆盖网页本身的 Ctrl/Meta+L 行为\n- Enter：发送；Shift + Enter：换行\n- Esc：关闭当前弹层\n\n更多快捷键可在「设置 → 快捷键」查看和自定义。`);
  }
  slashCommands.forEach((command) => {
    command.group ??= command.id.startsWith('skill-') ? '技能'
      : ['new', 'clear', 'resume', 'fork', 'undo', 'redo', 'rename', 'exit', 'export', 'handoff', 'preset', 'import-chatgpt', 'bg'].includes(command.id) ? '会话'
        : ['folder', 'pwd', 'cd', 'init', 'ide', 'worktree', 'open', 'office'].includes(command.id) ? '工作区'
          : ['model', 'reasoning', 'usage', 'cost', 'advisor'].includes(command.id) ? '模型'
            : ['doctor', 'config', 'release-notes', 'about', 'help', 'version', 'insights', 'session'].includes(command.id) ? '诊断'
              : command.id.startsWith('skill-') ? '技能' : '工具';
  });
  const conversationsRef = useRef(store.conversations);
  conversationsRef.current = store.conversations;
  const searchMessages = useCallback(async (query: string): Promise<PaletteItem[]> => {
    if (!store.connected) return [];
    // Quote the text so FTS treats it as a phrase instead of query syntax.
    const hits = await api<Array<{ id: number | string; conversation_id: string; content: string; snippet?: string; role?: string }>>(store.apiBaseUrl, `/api/search?limit=12&q=${encodeURIComponent(`"${query.replace(/"/g, '""')}"`)}`);
    const messageItems = rankSearchHits(hits).flatMap((hit) => {
      const conversation = conversationsRef.current.find((item) => item.id === hit.conversation_id);
      if (!conversation) return [];
      const excerpt = cleanSearchSnippet(hit, query, 60);
      const who = searchHitRoleLabel(hit.role);
      return [{ id: `m-${hit.id}`, group: '消息内容', label: excerpt || conversation.title, hint: who ? `${who} · ${conversation.title}` : conversation.title, run: () => openConversation(conversation) }];
    });
    // 新会话草稿还没有 conversation 时，用输入框下方显示的那个工作区（草稿/默认工作区）。
    const root = activeConversation
      ? (typeof activeConversation.workspace === 'string' ? activeConversation.workspace : '')
      : store.draftWorkspace ?? defaultWorkspace ?? '';
    const fileItems = root ? (await backend.searchWorkspace(root, query, 40)).filter((hit) => hit.type === 'file').map((hit) => ({
      id: `file-${hit.path}`, group: '工作区文件', label: hit.name, hint: hit.path, icon: <FileIcon />,
      run: () => { go('chat'); store.requestFileOpen(hit.path); showInspectorTab('files'); },
      runAlt: () => { go('chat'); window.dispatchEvent(new CustomEvent('atlas:add-context-file', { detail: { path: hit.path } })); },
    })) : [];
    return [...fileItems, ...messageItems];
  }, [store.apiBaseUrl, store.connected, store.draftWorkspace, defaultWorkspace, activeConversation, go, showInspectorTab]);
  const workspacePath = activeConversation
    ? (typeof activeConversation.workspace === 'string' ? activeConversation.workspace : '')
    : store.draftWorkspace !== null ? store.draftWorkspace : defaultWorkspace ?? '';
  // Main-conversation view memory follows workspace + task, so a floating or
  // full-width conversation comes back with the same conversation or draft.
  const conversationHostOwner = store.activeConversationId || DRAFT_CONVERSATION_OWNER;
  const [conversationHost, setConversationHost] = useState<ConversationHostState | null>(null);
  const conversationHostRef = useRef(conversationHost);
  conversationHostRef.current = conversationHost;
  const previousConversationHostOwnerRef = useRef(conversationHostOwner);
  useEffect(() => {
    const previousOwner = previousConversationHostOwnerRef.current;
    previousConversationHostOwnerRef.current = conversationHostOwner;
    const stored = readConversationHost(workspacePath, conversationHostOwner);
    if (stored) { setConversationHost(stored); return; }
    // The first send promotes a draft to a real conversation; keep the draft's
    // floating/full-width view instead of dropping the user back to docked.
    const current = conversationHostRef.current;
    if (previousOwner === DRAFT_CONVERSATION_OWNER && current) {
      writeConversationHost(workspacePath, conversationHostOwner, current);
      return;
    }
    setConversationHost(null);
  }, [workspacePath, conversationHostOwner]);
  const changeConversationHost = useCallback((next: ConversationHostState | null) => {
    setConversationHost(next);
    writeConversationHost(workspacePath, conversationHostOwner, next);
  }, [conversationHostOwner, workspacePath]);
  const remoteHost = /^ssh:\/\/([^/]+)\//.exec(workspacePath)?.[1] ?? '';
  const workspaceName = workspacePath
    ? `${remoteHost ? `${remoteHost}:` : ''}${workspacePath.split(/[\\/]/).filter(Boolean).pop() ?? workspacePath}` : '';
  useEffect(() => {
    let stale = false;
    if (!workspacePath) { setHomeGitStatus({ isGit: false, changed: 0, languages: [] }); return; }
    void api<{ is_git: boolean; changed: number; languages: string[] }>(store.apiBaseUrl, `/api/u6/environment?workspace=${encodeURIComponent(workspacePath)}`)
      .then((value) => { if (!stale) setHomeGitStatus({ isGit: value.is_git, changed: value.changed, languages: value.languages }); })
      .catch(() => { if (!stale) setHomeGitStatus({ isGit: false, changed: 0, languages: [] }); });
    return () => { stale = true; };
  }, [store.apiBaseUrl, workspacePath]);
  const homeSuggestions = useMemo<Suggestion[]>(() => {
    const rows: Suggestion[] = [];
    if (workspacePath) {
      rows.push(homeGitStatus.isGit
        ? homeGitStatus.changed ? { label: t(`检查 ${homeGitStatus.changed} 项未提交改动`), text: t(`检查当前工作区的 ${homeGitStatus.changed} 项未提交改动，按风险和影响分组说明。`) }
          : { label: t(`梳理 ${workspaceName} 项目`), text: t(`梳理当前 Git 项目 ${workspaceName} 的结构、主要语言和关键入口。`) }
        : { label: t(`了解 ${workspaceName} 工作区`), text: t(`了解工作区 ${workspacePath} 的目录结构和主要文件类型。`) });
      const language = store.skills.find((skill) => /python|typescript|javascript|rust|golang/i.test(skill.name));
      if (language) rows.push({ label: t(`用 ${language.name} 技能开始`), text: t(`结合当前工作区，使用 ${language.name} 技能检查我接下来的改动。`) });
      else if (homeGitStatus.languages.length) rows.push({ label: t(`${homeGitStatus.languages[0]} 项目建议`), text: t(`结合当前 ${homeGitStatus.languages.join('、')} 项目结构，建议一个值得优先处理的改进并说明原因。`) });
    }
    const recent = store.conversations.find((item) => item.id !== store.activeConversationId);
    if (recent) rows.push({ label: t(`继续：${recent.title.slice(0, 18)}`), text: t(`请继续会话“${recent.title}”的工作，先用 read_session 读取会话 ${recent.id}。`) });
    if (rows.length < 3) rows.push({ label: t("整理今天的待办"), text: t("帮我把今天要做的事按轻重缓急理一理。") });
    if (rows.length < 4) rows.push({ label: t("画一张产品海报"), text: t("一张极简风格的产品海报，深色背景，主体居中，柔和的顶光"), mode: 'image' });
    return rows.slice(0, 4);
  }, [workspacePath, workspaceName, homeGitStatus, store.skills, store.conversations, store.activeConversationId]);
  // 自定义命令跟工作目录走：换了目录或连上后端就重取一次，供 / 菜单使用。
  useEffect(() => { void store.reloadCommands(workspacePath || undefined); }, [store.connected, workspacePath]);
  const permission: PermissionMode = (activeConversation?.permission_mode as PermissionMode | undefined) ?? 'full_access';
  const cyclePermission = () => {
    const next = PERMISSION_CYCLE[(PERMISSION_CYCLE.indexOf(permission) + 1) % PERMISSION_CYCLE.length];
    const executor = activeConversation?.executor && activeConversation.executor !== 'atlas' && next !== 'full_access'
      ? { executor: 'atlas' } : {};
    store.setConversationSettings(store.activeConversationId, { permission_mode: next, ...executor });
    return next;
  };
  const [mentionProjects, setMentionProjects] = useState<MentionProjectSummary[]>([]);
  useEffect(() => {
    if (!store.connected) { setMentionProjects([]); return; }
    let live = true;
    const load = () => void api<{ projects: MentionProjectSummary[] }>(store.apiBaseUrl, '/api/projects?include_conversations=true')
      .then((value) => { if (live) setMentionProjects(value.projects ?? []); })
      .catch(() => { if (live) setMentionProjects([]); });
    load();
    window.addEventListener('atlas:projects-updated', load);
    return () => { live = false; window.removeEventListener('atlas:projects-updated', load); };
  }, [store.connected, store.apiBaseUrl]);
  const conversationMentionItems = useCallback((query: string, taken: Set<string>): MentionItem[] => groupConversationMentions(store.conversations, mentionProjects, {
    activeConversationId: store.activeConversationId,
    activeWorkspace: workspacePath,
    query,
  }).flatMap((group) => group.items
    .filter((item) => !taken.has(`conversation:${item.id}`))
    .map((item) => ({
      kind: 'conversation' as const,
      id: item.id,
      label: item.title,
      hint: group.current ? `${t(`当前`)} · ${relativeTime(item.updated_at ?? '')}` : relativeTime(item.updated_at ?? ''),
      group: group.id,
      groupLabel: group.label,
      groupCurrent: group.current,
    }))), [store.conversations, store.activeConversationId, mentionProjects, workspacePath]);
  const findMentions = useCallback(async (trigger: '@' | '#', query: string, signal?: AbortSignal): Promise<MentionItem[]> => {
    const taken = new Set(mentions.map((item) => `${item.kind}:${item.id}`));
    const sessions = conversationMentionItems(query, taken);
    if (trigger === '#') return sessions;
    const q = query.toLocaleLowerCase();
    const mcp = await api<{ servers: Array<{ name: string; resources?: Array<{ uri: string; name?: string; title?: string; description?: string }> }> }>(store.apiBaseUrl, '/api/mcp/resources', { signal }).catch(() => ({ servers: [] }));
    const resources = mcp.servers.flatMap((server) => (server.resources ?? []).map((resource) => ({
      kind: 'resource' as const, id: `${server.name}\n${resource.uri}`,
      label: resource.title || resource.name || resource.uri,
      hint: `MCP · ${server.name} · ${resource.description || resource.uri}`,
    }))).filter((item) => item.label.toLocaleLowerCase().includes(q) || item.hint?.toLocaleLowerCase().includes(q))
      .filter((item) => !taken.has(`resource:${item.id}`)).slice(0, 12);
    const root = typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : '';
    // @ refers to files in the working directory; without one there is nothing to search.
    if (!query) return [...sessions, ...resources];
    if (!root) return [...sessions, ...resources];
    signal?.throwIfAborted();
    const hits = await backend.searchWorkspace(root, query, 20, signal);
    const files = hits.filter((hit) => hit.type === 'file' && !taken.has(`file:${hit.path}`)).map((hit) => ({ kind: 'file' as const, id: hit.path, label: hit.name, hint: hit.path }));
    return [...files, ...sessions, ...resources];
  }, [mentions, conversationMentionItems, store.apiBaseUrl, activeConversation?.workspace]);
  const worktreeActive = Boolean(activeConversation?.worktree_path);
  const worktreeRequested = Boolean(store.worktreeRequests[store.activeConversationId]);
  const profileName = store.profiles.find((profile) => profile.id === store.profileId)?.name ?? '默认';
  const composerStatus = listening ? '正在听…' : store.connected ? '' : store.backendStarting ? 'Atlas 后端启动中…' : 'Atlas 后端没有连接';
  // Run settings sit on one line under the composer (Codex keeps environment controls outside the input box).
  // The composer lays these out by priority; the status bar renders the same nodes flat.
  const runToolControls: ComposerToolItem[] = [];
  runToolControls.push({ id: 'workspace', priority: 90, label: t('工作目录'), node: <Menu>
      <Tip label={workspaceName ? `工作目录：${workspacePath}` : '选择工作目录'}><MenuTrigger asChild>
        <button type="button" aria-label={workspaceName ? `工作目录：${workspaceName}` : '选择工作目录'} title={workspacePath || workspaceName || '选择工作目录'} className="pressable inline-flex h-7 max-w-[190px] shrink-0 items-center gap-1.5 rounded-lg bg-sunken px-2.5 text-[12px] text-fg-2 hover:bg-hover">
          {remoteHost ? <Server size={15} className="shrink-0 text-brand" aria-hidden="true" /> : <FolderOpen size={15} className="shrink-0" aria-hidden="true" />}
          <span className="truncate">{workspaceName || t("工作目录")}</span>
        </button>
      </MenuTrigger></Tip>
      <MenuContent side="top">
        {workspacePath && <MenuLabel>{workspacePath}</MenuLabel>}
        <MenuItem onSelect={() => void chooseWorkspace()}><Laptop />{t("这台电脑上的文件夹…")}</MenuItem>
        <MenuItem onSelect={() => setRemoteOpen(true)}><Server />{t("另一台电脑上的目录（SSH）…")}</MenuItem>
      </MenuContent>
    </Menu> });
  if (activeConversation) runToolControls.push({ id: 'permission', priority: 100, pinned: true, label: t('权限'), node: <Menu>
      <Tip label={PERMISSION[permission].hint}><MenuTrigger asChild>
        <button type="button" aria-label={t(`权限：${PERMISSION[permission].label}`)} className={cn('pressable inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] hover:bg-hover', permission === 'full_access' ? 'text-fg-3 hover:text-fg' : 'bg-brand-soft text-fg')}>
          {permission === 'read_only' ? <Lock size={15} /> : permission === 'full_access' ? <ShieldCheck size={15} /> : <ShieldAsk size={15} />}{permission !== 'full_access' && PERMISSION[permission].label}
        </button>
      </MenuTrigger></Tip>
      <MenuContent side="top">
        <MenuLabel>{t(`这个对话的权限`)}</MenuLabel>
        {(['ask_each', 'ask_writes', 'auto_file', 'plan', 'full_access', 'read_only'] as const).map((mode) => <MenuItem key={mode} checked={permission === mode} onSelect={() => {
          // External Agents only run with full access; a stricter mode hands the work back to Atlas.
          const executor = activeConversation.executor && activeConversation.executor !== 'atlas' && mode !== 'full_access' ? { executor: 'atlas' } : {};
          store.setConversationSettings(activeConversation.id, { permission_mode: mode, ...executor });
          if ('executor' in executor) setToast(t("外部 Agent 只能在「完全访问」下用，已换回 Atlas"));
        }}>
          <span className="min-w-0"><span className="block">{PERMISSION[mode].label}</span><small className="block text-[11.5px] text-fg-3">{PERMISSION[mode].hint}</small></span>
        </MenuItem>)}
      </MenuContent>
    </Menu> });
  if (activeConversation) runToolControls.push({ id: 'run-setup', priority: 55, label: t('运行设置'), node: <ErrorBoundary label={t("运行设置")} compact><Suspense fallback={<BlockLoading label={t("运行设置")} />}><RunSetupMenu conversation={activeConversation} workspace={workspacePath}
      onChange={(patch) => store.setConversationSettings(activeConversation.id, patch)}
      onPickFolder={async () => window.atlasDesktop?.selectDirectory
        ? window.atlasDesktop.selectDirectory(workspacePath || undefined)
        : window.prompt('允许访问的目录（完整路径）', '')?.trim() || null} /></Suspense></ErrorBoundary> });
  if (store.profiles.length > 0) runToolControls.push({ id: 'profile', priority: 40, label: t('角色'), node: <Menu>
      <Tip label={t(`角色：${profileName}`)}><MenuTrigger asChild>
        <button type="button" aria-label={t(`角色：${profileName}`)} className={cn('pressable inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] hover:bg-hover', store.profileId !== 'default' ? 'bg-brand-soft text-fg' : 'text-fg-3 hover:text-fg')}>
          <UserCog size={15} aria-hidden="true" />{store.profileId !== 'default' && profileName}
        </button>
      </MenuTrigger></Tip>
      <MenuContent side="top">
        <MenuLabel>{t(`角色`)}</MenuLabel>
        {store.profiles.map((profile) => <MenuItem key={profile.id} checked={profile.id === store.profileId} hint={profile.mode === 'plan' ? '只读' : ''} onSelect={() => store.setProfile(profile.id)}>
          <span className="min-w-0"><span className="block">{profile.name}</span>{profile.description && <small className="block truncate text-[11.5px] text-fg-3">{profile.description}</small>}</span>
        </MenuItem>)}
      </MenuContent>
    </Menu> });
  if (Boolean(currentModel?.supports_reasoning_effort)) runToolControls.push({ id: 'reasoning', priority: 45, label: t('推理档位'), node: <Menu>
      <Tip label={store.reasoningEffort ? `思考推理：${EFFORT_LABEL[store.reasoningEffort] || store.reasoningEffort}` : '推理档位：模型默认'}><MenuTrigger asChild>
        <button type="button" aria-label={t("推理档位")} className={cn('pressable inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] hover:bg-hover', store.reasoningEffort && store.reasoningEffort !== 'off' ? 'bg-brand-soft text-fg' : 'text-fg-3 hover:text-fg')}>
          <Brain size={15} aria-hidden="true" />{store.reasoningEffort ? EFFORT_LABEL[store.reasoningEffort] : t("推理")}
        </button>
      </MenuTrigger></Tip>
      <MenuContent side="top">
        <MenuLabel>{t(`推理 / 深度思考`)}</MenuLabel>
        <MenuItem checked={!store.reasoningEffort} onSelect={() => store.setReasoningEffort('')}>{t(`模型默认`)}</MenuItem>
        <MenuItem checked={store.reasoningEffort === 'off'} onSelect={() => store.setReasoningEffort('off')}>{t(`关闭思考 (off)`)}</MenuItem>
        <MenuSeparator />
        {(['minimal', 'low', 'medium', 'high'] as const).map((effort) => <MenuItem key={effort} checked={store.reasoningEffort === effort} onSelect={() => store.setReasoningEffort(effort)}>{EFFORT_LABEL[effort]}</MenuItem>)}
      </MenuContent>
    </Menu> });
  if (workspaceName && !remoteHost) runToolControls.push({ id: 'worktree', priority: 30, label: t('隔离分支'), node: <Menu onOpenChange={(opening) => { if (opening && !worktreeActive) void backend.getBranches(String(activeConversation?.workspace)).then((result) => { setBranches(result.branches); setGitBranch(result.current); }).catch(() => { setBranches([]); setGitBranch(''); }); }}>
      <Tip label={worktreeActive ? `在独立分支 ${activeConversation?.worktree_branch} 上工作` : worktreeRequested ? '下一条会在独立 worktree 里执行' : '隔离分支：在独立的 git worktree 里改，不动主目录'}><MenuTrigger asChild>
        <button type="button" aria-label={t("隔离分支")} className={cn('pressable inline-flex h-7 max-w-[150px] shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] hover:bg-hover', worktreeActive || worktreeRequested ? 'bg-brand-soft text-fg' : 'text-fg-3 hover:text-fg')}>
          <GitBranch size={15} className="shrink-0" aria-hidden="true" />{(worktreeActive || worktreeRequested) && <span className="truncate">{worktreeActive ? String(activeConversation?.worktree_branch ?? '') : t("隔离")}</span>}
        </button>
      </MenuTrigger></Tip>
      <MenuContent side="top">
        {worktreeActive ? <>
          <MenuLabel>{t(`独立分支 ${activeConversation?.worktree_branch}，基于 ${activeConversation?.base_branch}`)}</MenuLabel>
          <MenuItem onSelect={() => showInspectorTab('context')}>{t(`查看、合并或删除…`)}</MenuItem>
        </> : <>
          <MenuLabel>{t(`在独立 worktree 里执行，起始分支`)}</MenuLabel>
          {worktreeRequested && <MenuItem onSelect={() => store.requestWorktree(store.activeConversationId, null)}>{t(`取消隔离`)}</MenuItem>}
          <MenuItem onSelect={() => store.requestWorktree(store.activeConversationId, '')}>{t(`当前分支`)}</MenuItem>
          {branches.length > 0 && <MenuSeparator />}
          {branches.map((branch) => <MenuItem key={branch} checked={store.worktreeRequests[store.activeConversationId]?.base_branch === branch} onSelect={() => store.requestWorktree(store.activeConversationId, branch)}>{branch}</MenuItem>)}
        </>}
      </MenuContent>
    </Menu> });
  runToolControls.push({ id: 'plan-mode', priority: 60, label: t('先出计划'), node: <Tip label={store.nextRunMode === 'plan' ? '下一条会先出计划，等你批准' : '先出计划：只读探索，批准后再动手'}>
      <button type="button" aria-label={t("先出计划")} aria-pressed={store.nextRunMode === 'plan'} onClick={() => store.setNextRunMode(store.nextRunMode === 'plan' ? 'act' : 'plan')}
        className={cn('pressable inline-flex h-7 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px]', store.nextRunMode === 'plan' ? 'bg-brand-soft text-fg' : 'text-fg-3 hover:bg-hover hover:text-fg')}>
        <ListChecks size={15} aria-hidden="true" />{store.nextRunMode === 'plan' ? t("先出计划") : t("计划")}
      </button>
    </Tip> });
  const runTools = <>{runToolControls.map((item) => <span key={item.id} className="contents">{item.node}</span>)}</>;
  const composerBase = {
    value: input, onChange: setInput, onSelectionChange: (start: number, end: number) => { voiceSelectionRef.current = { start, end }; },
    attachments, onPickImages: addFiles, onPickFolders: addFolderReferences, listening, onToggleMic: () => { void toggleSpeechInput(); },
    speechInputMode, onStartMic: () => { void toggleSpeechInput(true); }, onStopMic: () => { void stopSpeechInput(); },
    attachmentItems: attachmentItemStatuses,
    onRetryAttachmentItem: retryAttachmentItem, onCancelAttachmentItem: cancelAttachmentItem,
    onCancelAttachmentUpload: cancelAttachmentUpload,
    onEnhancePrompt: enhancePrompt, onRefineLastAnswer: messages.some((message) => message.role === 'assistant') ? refineLastAnswer : undefined,
    onAttachDrawing: attachDrawing, contextKey: store.activeConversationId,
    onExternalEditor: () => {
      const open = window.atlasDesktop?.openMessageEditor;
      if (!open) { setToast(t("外部编辑器只在桌面版可用")); return; }
      void open(input).then((text) => { if (text !== null) { setInput(text); writeDraft(store.activeConversationId, text); } }).catch((error) => setToast(t(`编辑器打开失败：${error instanceof Error ? error.message : String(error)}`)));
    },
    onRemoveAttachment: (index: number) => {
      const staged = stagedAttachments.filter((item) => item.kind === 'image')[index];
      const task = staged ? attachmentTasks.find((item) => item.staged?.id === staged.id) : undefined;
      if (task) attachmentQueue.cancel(task.id);
      appliedAttachmentTasksRef.current.delete(task?.id ?? '');
      setAttachments((items) => items.filter((_, position) => position !== index));
      let imageIndex = -1;
      setStagedAttachments((items) => items.filter((item) => item.kind !== 'image' || ++imageIndex !== index));
    },
    onListCaptureWindows: () => window.atlasDesktop?.listCaptureWindows?.() ?? Promise.resolve([]),
    onCaptureWindow: captureWindow, recentScreenshots, onPickRecentScreenshot: addRecentScreenshot, onPickRecentScreenshots: addRecentScreenshots,
    onDeleteRecentScreenshot: (id: string) => { void window.atlasDesktop?.deleteRecentScreenshot?.(id).then(() => setRecentScreenshots((items) => items.filter((item) => item.id !== id))); },
    files, onRemoveFile: (index: number) => {
      const staged = stagedAttachments.filter((item) => item.kind === 'file')[index];
      const task = staged ? attachmentTasks.find((item) => item.staged?.id === staged.id) : undefined;
      if (task) attachmentQueue.cancel(task.id);
      appliedAttachmentTasksRef.current.delete(task?.id ?? '');
      setFiles((items) => items.filter((_, position) => position !== index));
      let fileIndex = -1;
      setStagedAttachments((items) => items.filter((item) => item.kind !== 'file' || ++fileIndex !== index));
    },
    findMentions, workspaceRoot: workspacePath || undefined, mentions, onAddMention: (item: MentionItem) => { if (item.id) setMentions((current) => [...current, item]); },
    onRemoveMention: (item: MentionItem) => setMentions((current) => current.filter((entry) => !(entry.kind === item.kind && entry.id === item.id))),
    onLongPaste: (text: string) => { addDocuments([new File([text], `粘贴的文本-${new Date().toLocaleTimeString().replace(/:/g, '')}.txt`, { type: 'text/plain' })]); setToast(t(`粘贴内容有 ${text.length} 个字，已转成附件`)); },
    models: store.models, model: store.model, onSelectModel: (id: string) => void store.selectModel(id), onManageModels: () => setSheet('models'),
    reasoningEffort: store.reasoningEffort, onSelectReasoningEffort: (effort: Parameters<typeof store.setReasoningEffort>[0]) => store.setReasoningEffort(effort), reasoningEfforts: reasoningOptions,
    pluginContext: store.pendingPluginContext,
    onClearPluginContext: () => useAtlasStore.setState({ pendingPluginContext: null }),
    status: composerStatus, autoFocus: true, commands: slashCommands,
    commandAvailability: { hasConversation: Boolean(activeConversation), busy: store.busy },
    contextUsage,
    contextFiles,
    onCyclePermission: activeConversation ? cyclePermission : undefined,
    toolItems: [
      ...runToolControls,
      { id: 'computer-use', priority: 20, label: t('电脑操控'), node: <Tip label={!computerReady ? 'Computer Use 尚未就绪或当前权限模式不支持' : computerUseEnabled ? '本轮允许 Atlas 使用电脑操控' : '本轮关闭电脑操控'}>
        <button type="button" disabled={!computerReady || permission !== 'full_access'} aria-pressed={computerUseEnabled} onClick={() => setComputerUseEnabled((value) => { const next = !value; setPref('computer-use-enabled', String(next)); return next; })}
          className={cn('inline-flex h-7 items-center gap-1 rounded-lg px-2 text-[11.5px]', computerUseEnabled && computerReady && permission === 'full_access' ? 'bg-brand-soft text-brand' : 'text-fg-3 hover:bg-hover disabled:opacity-40')}>
          <Monitor size={14} />{t("电脑操控")}{computerUseEnabled ? '开' : '关'}
        </button>
      </Tip> },
    ] satisfies ComposerToolItem[],
  };
  const rateRetrySeconds = typeof rateFailure?.retry_after_seconds === 'number' ? Math.max(0, Math.ceil(rateFailure.retry_after_seconds)) : 30;
  const selectedProvider = store.models.find((item) => item.id === store.model)?.provider?.toLowerCase()
    || store.models.find((item) => item.id === store.model)?.atlas_provider?.toLowerCase() || '';
  const usagePage = PROVIDER_USAGE_URL[selectedProvider];
  const errorNote = (store.error || rateFailure) && <div role="alert" className="anim-fade mt-3 flex items-start justify-between gap-3 rounded-xl bg-danger-soft px-4 py-2.5 text-[13px] text-danger">
    <div className="min-w-0">
      <span>{store.error || String(rateFailure?.detail ?? t("服务商报告了限额错误，任务已暂停"))}</span>
      {/* 原始报错（多为英文）不直接糊给用户，收进可展开的详情。 */}
      {store.errorDetail && <details className="mt-0.5">
        <summary className="cursor-pointer select-none text-[12px] text-fg-3 hover:text-fg-2">{t(`详细信息`)}</summary>
        <pre className="mt-1 mb-0 max-h-40 overflow-auto overscroll-contain whitespace-pre-wrap [overflow-wrap:anywhere] font-mono text-[11.5px] text-fg-3">{store.errorDetail}</pre>
      </details>}
      {(rateFailure || /rate.?limit|quota|额度|限流|429|余额/i.test(`${store.error} ${store.errorDetail ?? ''}`)) && <div className="mt-2 flex flex-wrap items-center gap-2">
        <button type="button" className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] hover:bg-danger/10" onClick={() => {
          if (!activeRun) { setToast(t("当前没有可重试的任务")); return; }
          if (!rateRetrySeconds) { void useAtlasStore.getState().retryRun(activeRun.id); return; }
          setToast(t(`${rateRetrySeconds} 秒后重试当前任务`)); window.setTimeout(() => { if (useAtlasStore.getState().runPrompts[activeRun.id]) void useAtlasStore.getState().retryRun(activeRun.id); }, rateRetrySeconds * 1000);
        }}>{t(`等待 ${rateRetrySeconds} 秒后重试`)}</button>
        <button type="button" className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] hover:bg-danger/10" onClick={() => setSheet('models')}>{t(`换模型`)}</button>
        <button type="button" className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] hover:bg-danger/10" onClick={() => setSheet('usage')}>{t(`查看账户用量`)}</button>
        {usagePage && <a className="rounded-md border border-danger/30 px-2 py-1 text-[11.5px] underline hover:bg-danger/10" href={usagePage.url} target="_blank" rel="noopener noreferrer">{t(`打开 ${usagePage.label}`)}</a>}
        {rateRetrySeconds > 0 && <span className="text-[11.5px]">{typeof rateFailure?.retry_after_seconds === 'number' ? t("等待时间来自提供方响应") : t("提供方未返回等待时间，按 30 秒建议重试")}</span>}
      </div>}
    </div>
    <button aria-label={t("关闭错误提示")} onClick={store.dismissError} className="grid size-6 shrink-0 place-items-center rounded-md hover:bg-hover"><X size={14} /></button>
  </div>;

  const rawContextLimit = typeof latestUsage?.context_limit === 'number' && latestUsage.context_limit > 0 ? latestUsage.context_limit : null;
  const effectiveContextLimit = rawContextLimit === null ? null : Math.min(rawContextLimit, 200_000);
  const contextUse = typeof latestUsage?.context_tokens === 'number' && effectiveContextLimit
    ? Math.min(100, Math.round(latestUsage.context_tokens / effectiveContextLimit * 100)) : null;
  const performRewind = useCallback(async (conversationId: string, messageId: string, files: boolean) => {
    const current = storeRef.current;
    if (!conversationId || current.activeConversationId !== conversationId) return false;
    const result = await current.rewindTo(messageId, files);
    if (!result) return false;
    const parts = [`撤回了 ${result.removed_messages} 条消息`];
    if (files) parts.push(result.restored_files.length ? `恢复了 ${result.restored_files.length} 个文件` : '没有文件需要恢复');
    if (result.skipped.length) parts.push(`${result.skipped.length} 个文件没能恢复`);
    setRewound({ conversationId, rewindId: result.rewind_id, text: parts.join('，') });
    return true;
  }, []);
  const rewind = useCallback((messageId: string, files: boolean) => {
    const conversationId = storeRef.current.activeConversationId;
    if (!conversationId) return;
    if (files) setFileRewindTarget({ conversationId, messageId });
    else void performRewind(conversationId, messageId, false);
  }, [performRewind]);
  /** 历史消息的悬浮操作（改写/撤回/分叉），放进虚拟列表的行里。 */
  const canRewriteRef = useRef(false);
  const historyActions = useCallback((message: HistoryMessage) => {
    if (!canRewriteRef.current || !message.id) return undefined;
    return message.role === 'user'
      ? <>
        <MessageAction label={t("修改后重新发送")} onClick={() => {
          editingDraftRef.current ??= composerSnapshotRef.current;
          const restoreSeq = ++editRestoreSeqRef.current;
          const fallbackText = typeof message.content === 'string' ? message.content : messageText(message.content);
          setAttachments([]); setHiddenAttachments([]); setFiles([]); setStagedAttachments([]); setMentions([]);
          // Capture the composer's model/mode/effort so cancelling restores them
          // exactly; the edit bar keeps showing the setup used for the resend.
          const state = useAtlasStore.getState();
          const conversation = state.conversations.find((item) => item.id === state.activeConversationId);
          setEditing({
            id: message.id, original: fallbackText,
            model: state.model,
            permission: (conversation?.permission_mode as PermissionMode | undefined) ?? 'full_access',
            runMode: state.nextRunMode,
            reasoningEffort: state.reasoningEffort,
            rewindFiles: false,
          });
          setInput(fallbackText);
          requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('main textarea[aria-label="消息内容"]')?.focus());
          // Historical messages may carry images/files/@ references. Restore them
          // asynchronously; a newer edit/cancel invalidates this sequence.
          void composerEditStateFromMessage(message, storeRef.current.apiBaseUrl).then((state) => {
            if (editRestoreSeqRef.current !== restoreSeq) return;
            setInput(state.text);
            setAttachments(state.attachments);
            setFiles(state.files);
            setMentions(state.mentions);
          }).catch(() => {
            if (editRestoreSeqRef.current === restoreSeq) setToast(t("没能读取原消息的附件，已恢复文本部分"));
          });
        }}><Pencil size={13} /></MessageAction>
        <Menu>
          <Tip label={t("回到这条之前")}><MenuTrigger asChild>
            <button aria-label={t("回到这条之前")} className="grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><Undo2 size={13} /></button>
          </MenuTrigger></Tip>
          <MenuContent side="top" align="end">
            <MenuLabel>{t(`回到这条消息之前（可以重做）`)}</MenuLabel>
            <MenuItem onSelect={() => void rewind(message.id, false)}><MessageSquareX />{t("只撤回对话")}</MenuItem>
            <MenuItem onSelect={() => void rewind(message.id, true)}><RotateCcw />{t("对话和改过的文件一起撤回")}</MenuItem>
          </MenuContent>
        </Menu>
      </>
      : <>
        <MessageAction label={t("从这里分叉出一个新对话")} onClick={() => void storeRef.current.forkFrom(message.id)}><GitBranch size={13} /></MessageAction>
        <MessageAction label={t("分叉，并把前面的内容总结成一段")} onClick={() => void storeRef.current.forkFrom(message.id, true)}><GitBranchPlus size={13} /></MessageAction>
      </>;
    // rewind 通过 storeRef 读最新状态，动作保持稳定，虚拟列表的行不必跟着重渲染。
  }, [rewind]);
  const rewindBanner = rewound && rewound.conversationId === store.activeConversationId && <div className="mb-2.5 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 pb-2.5 text-[12.5px] text-fg-2 shadow-[inset_0_-1px_0_var(--line)]">
    <Undo2 size={14} aria-hidden="true" className="shrink-0" /><span role="status" className="min-w-0 flex-1 basis-32">{rewound.text}</span>
    <Button size="sm" variant="secondary" disabled={redoPending} onClick={() => {
      setRedoPending(true);
      void store.redoRewind(rewound.conversationId, rewound.rewindId).then((ok) => {
        if (ok) { setRewound(null); setToast(t("已重做，回到撤回之前")); }
      }).finally(() => setRedoPending(false));
    }}>{redoPending ? t("正在重做…") : t("重做")}</Button>
    <Button size="sm" variant="ghost" disabled={redoPending} onClick={() => setRewound(null)}>{t(`关闭`)}</Button>
  </div>;
  const editBanner = editing && <ComposerEditBar open originalText={editing.original}
    summary={composerEditSummary({ text: input, attachments: [...attachments, ...hiddenAttachments], files: files.map((file) => ({ ...file, size: 0 })), mentions })}
    modelLabel={store.models.find((model) => model.id === store.model)?.name ?? store.model ?? t("默认模型")}
    modeLabel={`${PERMISSION[permission].label}${store.nextRunMode === 'plan' ? ` · ${t("先出计划")}` : ''}`}
    rewindAvailable={Boolean(workspacePath)}
    rewindFiles={editing.rewindFiles}
    onRewindFilesChange={(value) => setEditing((current) => current ? { ...current, rewindFiles: value } : current)}
    onCancel={() => {
      editRestoreSeqRef.current += 1;
      const saved = editingDraftRef.current;
      const captured = editing;
      setEditing(null); editingDraftRef.current = null;
      setInput(saved?.text ?? '');
      setAttachments(saved?.attachments ?? []);
      setHiddenAttachments(saved?.hiddenAttachments ?? []);
      setFiles(saved?.files ?? []);
      setMentions(saved?.mentions ?? []);
      // Cancelling an edit restores the composer setup, not just its text.
      if (captured.model && captured.model !== store.model) void store.selectModel(captured.model);
      if (captured.permission !== permission && store.activeConversationId) {
        store.setConversationSettings(store.activeConversationId, { permission_mode: captured.permission });
      }
      if (captured.runMode !== store.nextRunMode) store.setNextRunMode(captured.runMode);
      if (captured.reasoningEffort !== store.reasoningEffort) store.setReasoningEffort(captured.reasoningEffort);
      requestAnimationFrame(() => document.querySelector<HTMLTextAreaElement>('main textarea[aria-label="消息内容"]')?.focus());
    }} />;
  const activeReview = activeRun && working && /^\s*\/review\b/i.test(store.runPrompts[activeRun.id]?.content ?? '');
  const runHeader = activeRun && !runDone && <div className="mb-2.5 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1.5 pb-2.5 text-[12.5px] text-fg-2 shadow-[inset_0_-1px_0_var(--line)]">
    <Mark className="size-[18px]" working={working} />
    <span role="status" aria-live="polite" aria-atomic="true" className={working ? 'text-fg' : undefined}>{store.paused ? t("已暂停") : activeReview ? t("正在审查") : RUN_LABEL[activeRun.status] ?? t("正在处理")}</span>
    {planSummary.total > 0 && <span className="flex items-center gap-2" aria-label={t("当前计划进度")}>
      <span className="h-[3px] w-24 overflow-hidden rounded-full bg-line"><i className="block h-full rounded-full bg-brand transition-[width] duration-500" style={{ width: `${planSummary.completed / planSummary.total * 100}%` }} /></span>
      <span className="tabular-nums">{planSummary.completed} / {planSummary.total}</span>
    </span>}
    {contextUse !== null && <Tip label={t("这次对话占用的上下文窗口，快满时可以用 /compact 压缩")}><span className={cn('tabular-nums', contextUse >= 80 ? 'text-danger' : 'text-fg-3')}>{t(`上下文 ${contextUse}%`)}</span></Tip>}
    <span className="flex-1" />
    <div role="radiogroup" aria-label={t("运行中发送消息的方式")} className="flex min-w-0 flex-wrap gap-0.5 rounded-[8px] bg-sunken p-[2px] shadow-[inset_0_0_0_1px_var(--line)]">
      {([['steer', '下一步', '等当前这一步结束后交给任务'], ['redirect', '立即转向', '中止正在生成的回复；工具运行时等工具结束'], ['queue', '排队', '等这次任务做完再发']] as const).map(([id, label, hint], index, all) =>
        <Tip key={id} label={hint}><button type="button" role="radio" aria-label={`${label}：${hint}`} aria-checked={store.followUpMode === id} tabIndex={store.followUpMode === id ? 0 : -1}
          onKeyDown={(event) => {
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            const offset = event.key === 'ArrowRight' ? 1 : -1;
            const next = (index + offset + all.length) % all.length;
            const options = event.currentTarget.parentElement?.querySelectorAll<HTMLButtonElement>('[role="radio"]');
            options?.[next]?.focus();
            store.setFollowUpMode(all[next][0]);
          }}
          onClick={() => store.setFollowUpMode(id)}
          className={cn('h-6 rounded-[6px] px-2 text-[12px] focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand', store.followUpMode === id ? 'raised text-fg' : 'text-fg-3 hover:text-fg')}>{label}</button></Tip>)}
    </div>
    {store.busy && <>
      <Button size="sm" variant="ghost" aria-label={store.paused ? '继续当前运行' : '暂停当前运行'} onClick={() => store.togglePaused()}>{store.paused ? <Play /> : <Pause />}{store.paused ? t("继续") : t("暂停")}</Button>
      <Button size="sm" variant="ghost" aria-label={t("停止当前生成或运行")} onClick={() => store.stopTask()}><Square />{t("停止")}</Button>
    </>}
  </div>;
  const extractConversationSkill = async () => {
    if (!activeRun || activeRun.status !== 'completed' || !store.activeConversationId || skillExtracting) return;
    setSkillExtracting(true);
    try {
      const result = await api<{ candidate: { name: string; title?: string } }>(store.apiBaseUrl,
        '/api/evolution/candidates/from-conversation', {
          method: 'POST', json: { conversation_id: store.activeConversationId, run_id: activeRun.id },
        });
      setToast(t(`已提炼「${result.candidate.title || result.candidate.name}」为待审候选；可在「自动追新 → 技能候选」预览和批准`));
    } catch (error) {
      setToast(t(`提炼技能失败：${error instanceof Error ? error.message : String(error)}`));
    } finally { setSkillExtracting(false); }
  };
  const extractSkillBanner = activeRunMeta.status === 'completed' && !focusedLayout && skillExtractionHint
    && <div className="mb-2 flex items-center gap-2 rounded-lg border border-brand/20 bg-brand-soft px-3 py-1.5 text-[11.5px] text-fg-2">
      <Sparkles size={13} className="text-brand" /><span className="flex-1">{t(`这次成功的做法可以留成技能，先进入候选审核。`)}</span>
      <button type="button" className="rounded-md px-2 py-1 font-medium text-brand hover:bg-hover" disabled={skillExtracting}
        aria-label={t("把当前对话提炼为技能")} onClick={() => void extractConversationSkill()}>
        {skillExtracting ? t("提炼中…") : t("提炼为技能")}
      </button>
    </div>;
  const failedRun = [...runs].reverse().find((run) => run.conversationId === store.activeConversationId && run.status === 'failed' && store.runPrompts[run.id]);
  const queuedRecovery = (store.queue[store.activeConversationId] ?? []).length > 0;
  const recoveryHeader = (failedRun || queuedRecovery) && <div className="mb-2 flex items-center gap-2 rounded-lg border border-warning/30 bg-warning/10 px-3 py-2 text-[12px] text-fg-2">
    <span className="flex-1">{t(`上次有未完成的任务`)}</span>
    <button type="button" className="rounded-md bg-brand px-2.5 py-1 text-white" onClick={() => queuedRecovery ? store.resumeQueue(store.activeConversationId) : failedRun && store.retryRun(failedRun.id)}>{t(`继续`)}</button>
    <button type="button" className="rounded-md px-2 py-1 text-fg-3 hover:bg-hover" onClick={() => {
      useAtlasStore.setState((state) => {
        const runPrompts = { ...state.runPrompts }; if (failedRun) delete runPrompts[failedRun.id];
        return { runPrompts, queue: { ...state.queue, [store.activeConversationId]: [] } };
      });
    }}>{t("丢弃")}</button>
  </div>;
  const updateGoal = async (command: string) => {
    const id = store.activeConversationId;
    if (!id) return;
    const workspace = store.conversations.find((item) => item.id === id)?.workspace || '(no-workspace)';
    const commandId = crypto.randomUUID();
    recordPendingCommand({ commandId, workspace, kind: 'retention', summary: command, payload: { conversationId: id, content: `/goal ${command}` } });
    try {
      const result = await api<{ goal: typeof conversationGoal }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(id)}/goal`, { method: 'POST', json: { command } });
      settlePendingCommand(workspace, commandId);
      setConversationGoal(result.goal);
    } catch (error) { notify(error instanceof Error ? error.message : t("目标操作失败")); }
  };
  const goalHeader = conversationGoal && <div className="mb-2 flex items-center gap-2 rounded-lg bg-brand-soft px-2.5 py-1.5 text-[12px] text-fg-2" aria-label={t("当前会话目标")}>
    <ListChecks size={13} className="shrink-0 text-brand" /><span className="min-w-0 flex-1 truncate" title={conversationGoal.subgoals?.length ? conversationGoal.subgoals.map((item, index) => `${conversationGoal.completed_subgoals?.includes(index + 1) ? '✓' : '○'} ${index + 1}. ${item}`).join('\n') : conversationGoal.text}>{t(`目标：${conversationGoal.text}${conversationGoal.subgoals?.length ? ` · 子目标 ${conversationGoal.completed_subgoals?.length ?? 0}/${conversationGoal.subgoals.length}` : ''}`)}</span>
    <span className="shrink-0 text-fg-3">{conversationGoal.status === 'active' ? t("进行中") : conversationGoal.status === 'paused' ? t("已暂停") : conversationGoal.status === 'done' ? t("已完成") : conversationGoal.status} · {conversationGoal.turns_used}/{conversationGoal.max_turns}</span>
    <button type="button" title={conversationGoal.status === 'paused' ? '继续目标' : '暂停目标'} aria-label={conversationGoal.status === 'paused' ? '继续目标' : '暂停目标'} onClick={() => void updateGoal(conversationGoal.status === 'paused' ? 'resume' : 'pause')} className="rounded px-1.5 py-1 hover:bg-hover">{conversationGoal.status === 'paused' ? t("继续") : t("暂停")}</button>
    <button type="button" title={t("编辑目标")} aria-label={t("编辑目标")} onClick={() => { const value = window.prompt('编辑当前目标', conversationGoal.text); if (value?.trim()) void updateGoal(`edit ${value.trim()}`); }} className="rounded px-1.5 py-1 hover:bg-hover">{t(`编辑`)}</button>
    <button type="button" title={t("清除目标")} aria-label={t("清除目标")} onClick={() => void updateGoal('clear')} className="rounded px-1.5 py-1 text-danger hover:bg-hover">{t(`清除`)}</button>
    <details className="relative">
      <summary className="cursor-pointer rounded px-1.5 py-1 hover:bg-hover">{t(`子目标管理`)}</summary>
      <div className="absolute right-0 top-full z-20 mt-1 w-80 rounded-lg border border-edge bg-panel p-2 shadow-lg">
        <button type="button" className="mb-2 rounded bg-brand px-2 py-1 text-white" onClick={() => { const value = window.prompt('新增子目标'); if (value?.trim()) void updateGoal(`subgoal add ${value.trim()}`); }}>{t(`添加子目标`)}</button>
        <ol className="grid gap-1">
          {conversationGoal.subgoals.map((item, index) => <li key={`${index}:${item}`} className="flex items-center gap-1 text-xs">
            <span className="min-w-0 flex-1 truncate" title={item}>{conversationGoal.completed_subgoals?.includes(index + 1) ? '✓' : '○'} {index + 1}. {item}</span>
            <button type="button" className="rounded px-1.5 py-1 hover:bg-hover" aria-label={t(`编辑子目标 ${index + 1}`)} onClick={() => { const value = window.prompt('编辑子目标', item); if (value?.trim()) void updateGoal(`subgoal edit ${index + 1} ${value.trim()}`); }}>{t(`编辑`)}</button>
            <button type="button" className="rounded px-1.5 py-1 text-danger hover:bg-hover" aria-label={t(`删除子目标 ${index + 1}`)} onClick={() => { if (window.confirm(t(`删除子目标 ${index + 1}？`))) void updateGoal(`subgoal remove ${index + 1}`); }}>{t(`删除`)}</button>
          </li>)}
        </ol>
        {conversationGoal.subgoals.length > 0 && <button type="button" className="mt-2 rounded px-1.5 py-1 text-danger hover:bg-hover" onClick={() => { if (window.confirm(t("清除全部子目标？"))) void updateGoal('subgoal clear'); }}>{t(`清除全部`)}</button>}
      </div>
    </details>
  </div>;
  const summaryLine = (value?: string) => (value ?? '').replace(/[`*]/g, '').replace(/\s+/g, ' ').replace(/\s-\s/g, ' · ').trim();
  const pinnedSummary = summaryEnabled && messages.some((message) => message.role === 'user') && <div className="mx-8 mt-2 mb-1 flex items-start gap-2 rounded-xl border border-edge bg-panel/95 px-3 py-2 shadow-sm">
    <Pin size={13} className="mt-0.5 shrink-0 text-brand" />
    <div className="min-w-0 flex-1 text-[11.5px] leading-relaxed text-fg-2">
      <div className="truncate"><b className="text-fg">{t(`任务：`)}</b>{summaryLine(messages.find((message) => message.role === 'user')?.content).slice(0, 200)}</div>
      {(() => { const progress = summaryLine([...messages].reverse().find((message) => message.role === 'assistant')?.content).slice(0, 220); return progress ? <div className="mt-0.5 truncate"><b className="text-fg">{t(`进度：`)}</b>{progress}</div> : null; })()}
    </div>
    <button type="button" aria-label={t("关闭置顶摘要")} className="rounded px-1 text-fg-3 hover:bg-hover" onClick={() => { setSummaryEnabled(false); setPref('pinned-summary', 'false'); }}><X size={13} /></button>
  </div>;
  const suggestionHeader = turnSuggestions.length > 0 && <div className="mb-2 flex flex-wrap items-center gap-1.5" aria-label={t("下一步建议")}>
    <span className="mr-1 text-[11px] text-fg-3">{t(`下一步可以：`)}</span>
    {turnSuggestions.map((suggestion) => <button key={suggestion} type="button" className="rounded-full bg-brand-soft px-2.5 py-1 text-[11.5px] text-fg hover:bg-hover" onClick={() => { setTurnSuggestions([]); void store.sendMessage(suggestion); }}>{suggestion}</button>)}
  </div>;

  const pickElement = (picked: PickedElement) => {
    const block = picked.kind === 'region'
      ? [`页面区域（${picked.url}，见截图）`, picked.text && `区域里的文字：${picked.text}`].filter(Boolean).join('\n')
      : [`页面元素（${picked.url}）`, `选择器：${picked.selector}`, picked.text && `文字：${picked.text}`, `HTML：\n${picked.html}`].filter(Boolean).join('\n');
    setInput((current) => `${current.trim() ? `${current.trimEnd()}\n\n` : ''}${block}\n\n`);
    if (picked.screenshot) {
      attachHiddenImage(picked.screenshot, picked.kind === 'region' ? t("页面区域截图") : t("元素截图"));
    } else {
      setToast(picked.kind === 'region' ? t("已把这块区域放进输入框，可以接着框选别处") : t("已把元素放进输入框，写上你想怎么改"));
    }
  };

  const conversationQueue = store.queue[store.activeConversationId] ?? [];
  const queuePaused = Boolean(store.queuePaused[store.activeConversationId]);
  const todoStrip = todoSource && <TodoPanel key={store.activeConversationId} todos={todoSource.todos} revisionKey={`${todoSource.runId}:${todoSource.revision}`}
    running={Boolean(activeRun && !runDone)} onSubmit={(todos) => store.submitTodos(store.activeConversationId, todos)} />;
  const queueStrip = <ConversationQueuePanel key={store.activeConversationId} conversationId={store.activeConversationId} items={conversationQueue}
    paused={queuePaused} pauseReason={store.queuePauseReason[store.activeConversationId]} running={Boolean(activeRun && !runDone)} onResume={() => store.resumeQueue(store.activeConversationId)} onPause={() => store.pauseQueue(store.activeConversationId)}
    editingItem={store.queueEditDrafts[store.activeConversationId]} onCancelEdit={() => store.cancelQueueEdit(store.activeConversationId)}
    onEdit={(item) => { const taken = store.takeQueued(store.activeConversationId, item.id); if (taken) {
      setInput(taken.content); setAttachments(taken.attachments);
      setFiles(taken.files.map((file) => ({ ...file, size: Math.floor(file.data_base64.length * 3 / 4) })));
      setMentions([...(taken.refs?.files ?? []).map((id) => ({ kind: 'file' as const, id, label: id })), ...(taken.refs?.conversations ?? []).map((id) => ({ kind: 'conversation' as const, id, label: id }))]);
      setToast(t("队列消息已取回输入框，可编辑后重新发送"));
    } }}
    onSendNow={(id) => store.sendQueuedNow(store.activeConversationId, id)} onRemove={(id) => store.removeQueued(store.activeConversationId, id)}
    onRestore={(item, index) => store.restoreQueued(store.activeConversationId, item, index)}
    onMove={(itemId, beforeId) => store.moveQueued(store.activeConversationId, itemId, beforeId)}
    onSteer={(id) => store.steerQueued(store.activeConversationId, id)} models={store.models}
    onBulkEdit={(model, permissionMode, runMode) => store.editQueuedSettings(store.activeConversationId, model, permissionMode, runMode)} />;
  const pendingRecoveryStrip = pendingRecoveries.length > 0 && <section aria-label={t("未确认送达的消息")} className="mb-2 rounded-xl border border-line bg-sunken px-3 py-2 text-[12px] text-fg-2">
    <div className="font-medium">{t(`发现 ${pendingRecoveries.length} 条未收到送达确认的操作`)}</div>
    <div className="mt-1 grid gap-1">{pendingRecoveries.map((entry) => <div key={entry.commandId} className="flex items-center gap-2">
      <span className="min-w-0 flex-1 truncate" title={entry.summary}>{entry.kind === 'approval' ? t("审批操作（不会自动重放）") : entry.summary || t("待确认输入")}</span>
      {entry.kind !== 'approval' && typeof entry.payload?.content === 'string' && <button type="button" onClick={() => setInput(entry.payload?.content as string)} className="rounded-md px-2 py-1 hover:bg-hover">{t(`找回到输入框`)}</button>}
      <button type="button" onClick={() => { settlePendingCommand(ledgerWorkspace, entry.commandId); setPendingRecoveries(listPendingCommands(ledgerWorkspace)); }} className="rounded-md px-2 py-1 hover:bg-hover">{t(`标记已处理`)}</button>
    </div>)}</div>
    <div className="mt-1 text-[11px] text-fg-3">{t(`待确认输入仅会放回输入框供你检查；审批记录不会自动重放。`)}</div>
  </section>;
  const retryNote = activeRun?.status === 'failed' && store.runPrompts[activeRun.id] && !working && <div className="mt-3 flex items-center gap-3 text-[13px] text-fg-2">
    {t("这次没有完成。")}<Button size="sm" variant="secondary" aria-label={t("重试上一次失败的运行")} onClick={() => store.retryRun(activeRun.id)}><RotateCcw />{t("重试")}</Button>
  </div>;

  // Rewriting history mid-run would race the run's own writes.
  const canRewrite = store.connected && !(activeRun && !runDone) && !loadingMessages;
  canRewriteRef.current = canRewrite;

  const pageTitle = view === 'chat' ? activeConversation?.title ?? '新任务' : '';
  const runningConversations = runs.filter((run) => !TERMINAL.includes(run.status)).map((run) => run.conversationId);
  const waitingConversations = [...new Set(runs.filter((run) => run.status === 'waiting').map((run) => run.conversationId))];
  // One open conversation reads better as a plain title; tabs appear from the second one.
  const showTabs = view === 'chat' && tabs.length > 1 && tabs.includes(store.activeConversationId);
  const connection = !store.connected
    ? store.backendStarting
      ? <span className="inline-flex items-center gap-1.5 text-[12px] text-fg-2"><i className="size-1.5 animate-pulse rounded-full bg-fg-3" />{t("后端启动中")}{store.startupDetail ? `（${store.startupDetail}）` : '…'}</span>
      : <ConnectionRecovery onRetry={() => connectionRef.current?.retryNow()} onRestart={window.atlasDesktop?.restartBackend ? () => window.atlasDesktop!.restartBackend!(false) : undefined} />
    : null;
  // 顶栏已经展示断连状态与「重试连接」，首页/输入舱不再重复同一条后端未连接红条（真实错误仍照常显示）。
  const pageErrorNote = connection && !rateFailure && !store.errorDetail ? null : errorNote;
  // Active-task badges route to the panel that can actually act on them.
  const openActiveTasks = (kind: ActiveTaskKind) => {
    if (kind === 'schedules') { go(SCHEDULES_VIEW); return; }
    if (kind === 'subagents') {
      const target = useAtlasStore.getState().runs.filter((run) => !TERMINAL.includes(run.status)).map((run) => run.conversationId)
        .find((conversationId) => store.conversations.some((item) => item.id === conversationId));
      const conversation = target ? store.conversations.find((item) => item.id === target) : undefined;
      if (conversation) { openConversation(conversation); showInspectorTab('activity'); return; }
    }
    if (kind === 'jobs') { if (view !== 'chat') go('chat'); showInspectorTab('terminal'); return; }
    if (view !== 'chat') go('chat');
    showInspectorTab('activity');
  };
  const sandboxLabel = activeConversation?.sandbox?.type === 'docker' ? 'Docker 沙箱'
    : activeConversation?.sandbox?.type === 'ssh-bwrap' ? 'SSH 沙箱' : '';
  const inspectorPane = view === 'chat' && inspectorOpen && !focusedLayout
    ? <ErrorBoundary label={t("任务面板")}><Suspense fallback={null}><ActiveRunBoundary>{(_run) => <Inspector tab={inspectorTab} onTab={setInspectorTab} onClose={() => { setFullScreenDiff(false); toggleInspector(false); }} fullScreenDiff={fullScreenDiff} onFullScreenDiffChange={setFullScreenDiff} run={_run} canvasEvents={_run?.events.some((event) => event.type === 'canvas.update') ? _run.events : canvasHistoryEvents} artifacts={activeArtifacts}
        conversationTitle={activeConversation?.title} modelName={modelName} tools={store.tools} skills={store.skills} activeSkills={store.activeSkills} capabilities={store.capabilities}
        apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify}
        workspace={workspacePath || null} onChooseWorkspace={() => void chooseWorkspace()}
        browserUrl={browserUrl} onBrowserUrl={setBrowserUrl} browserSuggestions={localUrls} onPick={pickElement}
        onPreview={(url) => { setBrowserUrl(url); showInspectorTab('browser'); }} previewPath={previewFile} conversationId={store.activeConversationId} username={username}
        worktree={activeConversation?.worktree_path ? { path: String(activeConversation.worktree_path), branch: String(activeConversation.worktree_branch ?? ''), base: String(activeConversation.base_branch ?? '') } : null}
        onWorktreeChanged={() => void store.refreshConversations()}
        onAsk={(text) => store.sendMessage(text)}
        onCiteToChat={(citation) => { setInput((current) => appendCitation(current, citation)); setToast(t("已把预览引用放进输入框")); }}
        terminalCommand={terminalCommand} onSendToAtlas={(text) => { setInput((current) => t(`${current.trim() ? `${current.trimEnd()}\n\n` : ''}终端输出：\n\`\`\`\n${text.trimEnd()}\n\`\`\`\n\n`)); setToast(t("已把终端输出放进输入框")); }} />}</ActiveRunBoundary></Suspense></ErrorBoundary>
    : null;

  return <AnnotatedImageAttachProvider handler={attachAnnotatedImage}><TooltipProvider>
    <MarkDefs />
    <AtmosphereSky view={view} theme={theme} />
    <Layout
      className={focusedLayout ? 'relative z-10 gap-0 p-0' : 'relative z-10 gap-2 p-2'}
      leftCollapsed={focusedLayout || layoutState.leftCollapsed}
      rightCollapsed={focusedLayout || !inspectorOpen}
      leftWidth={layoutState.leftWidth}
      rightWidth={layoutState.rightWidth}
      onLeftWidthChange={(width) => updateLayout({ leftWidth: width })}
      onRightWidthChange={(width) => updateLayout({ rightWidth: width })}
      onLeftCollapsedChange={(collapsed) => updateLayout({ leftCollapsed: collapsed })}
      onRightCollapsedChange={(collapsed) => { if (view === 'chat' && !focusedLayout) toggleInspector(!collapsed); }}
      leftAvailable={!focusedLayout}
      rightAvailable={view === 'chat' && !focusedLayout}
      left={<div className="contents" data-no-i18n><Sidebar view={view} onGo={go} mini={narrow ? !expandNarrowSidebar : sideMini} onToggleMini={toggleMini} zoom={sidebarZoom} onZoomChange={changeSidebarZoom}
        userPages={userSidebarPages} selectedUserPageId={selectedUserSidebarPageId} onSelectUserPage={(id) => { setSelectedUserSidebarPageId(id); go('user-page'); }}
        onCreateUserPage={createUserSidebarPage} onRenameUserPage={renameUserSidebarPage} onDeleteUserPage={deleteUserSidebarPage} onMoveUserPage={moveUserSidebarPage}
        conversations={store.conversations} conversationsLoading={store.conversationsLoading}
        activeConversationId={store.activeConversationId} loadingConversationId={store.loadingMessagesConversationId}
        readingVisible={view === 'chat' && sheet === null}
        onOpenConversation={openConversation} onNewTask={newTask} creating={store.creatingConversation} onSearch={() => setPaletteOpen(true)}
        onJumpMessage={async (conversationId, messageId) => {
          const target = store.conversations.find((item) => item.id === conversationId);
          if (!target) return;
          await openConversation(target);
          for (let page = 0; page < 100; page += 1) {
            const state = useAtlasStore.getState();
            const messages = state.conversationMessages[conversationId] ?? [];
            if (messages.some((message) => String(message.id) === messageId) || !state.messagesHasEarlier[conversationId]) break;
            const oldest = messages[0]?.id;
            await state.loadEarlier(conversationId);
            const updated = useAtlasStore.getState().conversationMessages[conversationId] ?? [];
            if (updated[0]?.id === oldest) break;
          }
          window.dispatchEvent(new CustomEvent('atlas:jump-message', { detail: { conversationId, messageId } }));
        }}
        username={username} subtitle={store.connected ? modelName : store.backendStarting ? '后端启动中…' : '后端没有连接'}
        theme={theme} onToggleTheme={toggleTheme} onSettings={() => setSheet('models')}
        pinned={store.pinned} archived={store.archived} unread={store.unread}
        automationInboxUnread={automationInboxUnread}
        subtaskUnreadCounts={Object.fromEntries(Object.entries(store.subtaskUnread).map(([id, childIds]) => [id, childIds.length]))}
        running={runningConversations} runs={runs} onPauseRun={(runId) => {
          const run = store.getRun(runId); if (!run) return;
          try { backend.controlRun(runId, run.status === 'paused' ? 'run.resume' : 'run.pause'); }
          catch (error) { setToast(t(`后台任务控制失败：${error instanceof Error ? error.message : String(error)}`)); }
        }} onStopRun={store.stopRun}
        queued={Object.fromEntries(Object.entries(store.queue).map(([id, items]) => [id, items.length]))}
        waiting={waitingConversations} onSetUnread={store.setConversationUnread}
        onSetWorkspace={(id, workspace) => store.setWorkspace(id, workspace)}
        onRename={async (id, title) => {
          await store.renameConversation(id, title);
          const current = useAtlasStore.getState().conversations.find((item) => item.id === id);
          if (current?.title === title.trim()) notify(t("已重命名会话"));
          else notify(t("会话没有改名，请查看错误提示"), 'error');
        }} onDelete={(id) => void store.deleteConversation(id)}
        onDeleteMany={async (ids) => (await api<{ results: Array<{ conversation_id: string; status: 'deleted' | 'failed'; reason: string }> }>(
          store.apiBaseUrl, '/api/conversations/delete-archived', { method: 'POST', json: { conversation_ids: ids } },
        )).results}
        onDeletedMany={(ids) => store.removeDeletedConversations(ids)}
        onTogglePinned={store.togglePinned} onToggleArchived={(id) => {
          const wasArchived = useAtlasStore.getState().archived.includes(id);
          void useAtlasStore.getState().toggleArchived(id).then((ok) => {
            if (ok) notify(wasArchived ? t("已取消归档") : t("已归档会话"));
          });
        }} onExport={(id, format) => void store.exportConversation(id, format)} onDuplicate={(id) => void store.duplicateConversation(id)} onOpenBeside={setBesideId} onOpenInWindow={(id) => window.atlasDesktop?.openConversationWindow?.(id)}
        panelWidth={layoutState.leftWidth} connected={store.connected}
        workspacePath={workspacePath || undefined} permissionLabel={activeConversation ? PERMISSION[permission].label : undefined} sandboxLabel={sandboxLabel || undefined}
        onChooseWorkspace={() => void chooseWorkspace()} onDraftWorkspace={(workspace) => store.setDraftWorkspace(workspace)} onOpenActiveTasks={openActiveTasks} /></div>}
      right={inspectorPane ? <div className="contents" data-no-i18n>{inspectorPane}</div> : null}>

      <main className={cn('@container relative flex min-w-0 flex-1 flex-col overflow-hidden', focusedLayout ? 'rounded-none' : 'rounded-2xl')}
        onDragOver={onWindowDragOver} onDragLeave={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) { setWindowFileDrop(false); setWindowFileDropCount(0); }
        }} onDrop={onWindowDrop}>
        {windowFileDrop && <div role="status" aria-label={t("窗口文件拖放目标")} className="pointer-events-none absolute inset-0 z-[70] grid place-items-center bg-brand/10 text-[15px] font-semibold text-brand backdrop-blur-[1px]">
          {windowFileDropCount > 0 ? t(`松开即可添加 ${windowFileDropCount} 个项目到当前会话草稿（文件与文件夹）`) : t("松开即可添加到当前会话草稿（文件与文件夹）")}
        </div>}
        <header className="drag flex h-11 shrink-0 items-center gap-1 pr-1.5 pl-2.5 @min-[560px]:pl-5">
          {tuiFullscreen ? <div className="flex min-w-0 flex-1 items-center gap-3"><span className="text-[12px] text-fg-3">{t(`全屏渲染`)}</span><span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{activeConversation?.title ?? t("当前对话")}</span><button type="button" className="no-drag rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover" onClick={() => setTuiFullscreenMode(false)}>{t(`退出全屏 · Esc`)}</button></div> : focusMode ? <div className="flex min-w-0 flex-1 items-center gap-3"><span className="text-[12px] text-fg-3">{t(`专注视图`)}</span><span className="min-w-0 flex-1 truncate text-[13px] text-fg-2">{activeConversation?.title ?? t("当前对话")}</span><button type="button" className="no-drag rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover" onClick={() => { setFocusMode(false); setPref('focus-mode', 'false'); }}>{t(`退出专注视图 · Ctrl+Shift+O`)}</button></div> : <>
          <div className={cn('flex min-w-0 items-center gap-1 @min-[560px]:gap-3', showTabs && 'flex-1')}>
            {showTabs
              ? <ErrorBoundary label={t("标签栏")} compact><Suspense fallback={<BlockLoading label={t("标签栏")} />}><TabStrip tabs={tabs} conversations={store.conversations} activeId={store.activeConversationId} running={runningConversations} onSelect={openConversation} onClose={closeTab} /></Suspense></ErrorBoundary>
              : pageTitle && <span className="truncate text-[13.5px] text-fg-2" title={pageTitle}>{pageTitle}</span>}
            {view === 'chat' && <ErrorBoundary label={t("分支树")} compact><Suspense fallback={<BlockLoading label={t("分支树")} />}><ForkTree conversations={store.conversations} activeId={store.activeConversationId} onOpen={openConversation} running={runningConversations} waiting={waitingConversations} /></Suspense></ErrorBoundary>}
            {view === 'chat' && activeConversation && <Tip label={t("查看本会话最近自动回顾")}><button type="button" aria-label={t("查看最近回顾")} onClick={() => void openRecentRecaps()} className="no-drag flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg px-2 text-[11.5px] text-fg-2 hover:bg-hover hover:text-fg"><CalendarClock size={14} aria-hidden="true" /><span className="hidden @min-[680px]:inline">{t(`最近回顾`)}</span></button></Tip>}
            {connection}
          </div>
          {/* With tabs the left group already fills the bar; its empty part still drags the window. */}
          {!showTabs && <span className="flex-1" />}
          <div className="no-drag flex items-center gap-0.5">
            {view === 'chat' && !focusedLayout && activeRun && activeRun.conversationId === store.activeConversationId && <div className="flex min-w-0 items-center pr-1">
              <ErrorBoundary label={t("任务进度")} compact><Suspense fallback={<BlockLoading label={t("任务进度")} />}>
                <ActiveRunBoundary>{(_run, events) => <ProgressCapsule run={activeRun} events={events} indicatorStyle={pref('indicator-style') === 'static' ? 'static' : pref('indicator-style') === 'subtle' ? 'subtle' : 'spin'} onShowAll={() => showInspectorTab('activity')} />}</ActiveRunBoundary>
              </Suspense></ErrorBoundary>
            </div>}
            <Tip label={t(`告警中心${diagnosticUnread ? ` · ${diagnosticUnread} 条未读` : ''}`)}><button type="button" aria-label={t("打开告警中心")} onClick={() => setSheet('diagnostics')} className="relative grid size-8 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><Bell size={15} />{diagnosticUnread > 0 && <span className="absolute right-0.5 top-0.5 min-w-3.5 rounded-full bg-danger px-1 text-center text-[9px] leading-3 text-white">{diagnosticUnread > 99 ? '99+' : diagnosticUnread}</span>}</button></Tip>
            {/* Read-aloud, auto read-aloud and voice call share one menu so the bar stays quiet. */}
            <Menu>
              <Tip label={t("语音")}><MenuTrigger asChild>
                <button aria-label={t("语音")} className={cn('grid size-8 place-items-center rounded-lg hover:bg-hover', voiceOutput ? 'text-brand' : 'text-fg-3 hover:text-fg')}><AudioLines size={16} /></button>
              </MenuTrigger></Tip>
              <MenuContent align="end">
                <MenuItem onSelect={startVoice}><AudioLines />{t("语音通话")}</MenuItem>
                {view === 'chat' && <MenuItem onSelect={readLastReply}><Volume2 />{t("朗读最近的回复")}</MenuItem>}
                <MenuItem checked={voiceOutput} onSelect={toggleVoiceOutput}>{t(`自动朗读新回复`)}</MenuItem>
                <div className="grid gap-1.5 border-t border-line px-2.5 py-2 text-[11.5px] text-fg-3" onPointerDown={(event) => event.stopPropagation()}>
                  <label className="flex items-center justify-between gap-3">{t("音色")}<select aria-label={t("朗读音色")} value={speechVoice} onChange={(event) => { setSpeechVoice(event.target.value); setPref('speech-voice', event.target.value); }} className="max-w-[170px] rounded-md border border-line bg-surface px-1.5 py-1 text-fg">{speechVoices.filter((voice) => voice.lang.toLowerCase().startsWith('zh')).map((voice) => <option key={voice.name} value={voice.name}>{voice.name}</option>)}</select></label>
                  <label className="flex items-center justify-between gap-3">{t("语速")}<select aria-label={t("朗读语速")} value={speechRate} onChange={(event) => { const rate = Number(event.target.value); setSpeechRate(rate); setPref('speech-rate', String(rate)); }} className="rounded-md border border-line bg-surface px-1.5 py-1 text-fg">{[0.8, 1, 1.2, 1.5].map((rate) => <option key={rate} value={rate}>{rate}×</option>)}</select></label>
                  <button type="button" onClick={() => { cancelRoutedSpeech(); speakText(t("你好，我是 Atlas。当前音色和语速可以在这里试听。")); }} className="justify-self-end rounded-md px-2 py-1 text-[11.5px] text-fg-2 hover:bg-hover">{t(`试听`)}</button>
                </div>
              </MenuContent>
            </Menu>
            {(view === 'home' || view === 'chat') && <Menu>
              <Tip label={t("工作区布局")}><MenuTrigger asChild>
                <button type="button" aria-label={t("工作区布局")} className="pressable inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] text-fg-2 hover:bg-hover hover:text-fg">
                  <PanelsTopLeft size={15} aria-hidden="true" /><span className="hidden @min-[420px]:inline">{t(`布局`)}</span>
                </button>
              </MenuTrigger></Tip>
              <MenuContent align="end">
                <MenuLabel>{t(`工作区布局`)}</MenuLabel>
                <MenuItem checked={!layoutState.leftCollapsed && (view !== 'chat' || !inspectorOpen)} onSelect={() => applyWorkspaceLayout('daily')}><PanelLeft />{t("日常")}<span className="text-[12px] text-fg-2">{t(`会话列表`)}</span></MenuItem>
                <MenuItem checked={layoutState.leftCollapsed && (view !== 'chat' || !inspectorOpen)} onSelect={() => applyWorkspaceLayout('reading')}><PanelTop />{t("专注")}<span className="text-[12px] text-fg-2">{t(`收起两侧`)}</span></MenuItem>
                {view === 'chat' && <MenuItem checked={!layoutState.leftCollapsed && inspectorOpen} onSelect={() => applyWorkspaceLayout('workbench')}><Columns3 />{t("工作台")}<span className="text-[12px] text-fg-2">{t(`打开任务面板`)}</span></MenuItem>}
                <MenuSeparator />
                <MenuItem onSelect={() => updateLayout({ leftWidth: DEFAULT_LEFT_WIDTH, rightWidth: DEFAULT_RIGHT_WIDTH })}><RotateCcw />{t("恢复侧栏宽度")}</MenuItem>
              </MenuContent>
            </Menu>}
            {view === 'chat' && <Menu>
              <Tip label={t("对话视图")}><MenuTrigger asChild>
                <button type="button" aria-label={t("切换对话视图")} className="pressable inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg px-2 text-[12px] text-fg-2 hover:bg-hover hover:text-fg">
                  <Maximize2 size={15} aria-hidden="true" /><span className="hidden @min-[520px]:inline">{t(`对话视图`)}</span>
                </button>
              </MenuTrigger></Tip>
              <MenuContent align="end">
                <MenuLabel>{t(`主对话视图`)}</MenuLabel>
                <MenuItem checked={!conversationHost} onSelect={() => changeConversationHost(null)}><PanelTop />{t("标准布局")}</MenuItem>
                <MenuItem checked={conversationHost?.surface === 'conversation'} onSelect={() => changeConversationHost({ version: 1, surface: 'conversation', floating: 'collapsed' })}><Maximize2 />{t("全宽对话")}</MenuItem>
                <MenuItem checked={conversationHost?.surface === 'floating' && conversationHost.floating !== 'minimized'} onSelect={() => changeConversationHost({ version: 1, surface: 'floating', floating: 'expanded' })}><MessageSquare />{t("浮动对话")}</MenuItem>
                <MenuItem checked={conversationHost?.surface === 'floating' && conversationHost.floating === 'minimized'} onSelect={() => changeConversationHost({ version: 1, surface: 'floating', floating: 'minimized' })}><Minus />{t("缩为对话按钮")}</MenuItem>
              </MenuContent>
            </Menu>}
            {view === 'chat' && <Tip label={t("任务面板")}><button aria-label={t("切换任务面板")} aria-pressed={inspectorOpen} onClick={() => toggleInspector()}
              className={cn('grid size-8 place-items-center rounded-lg hover:bg-hover', inspectorOpen ? 'text-fg' : 'text-fg-3 hover:text-fg')}><PanelRight size={16} /></button></Tip>}
            {window.atlasDesktop && window.atlasDesktop.platform !== 'darwin' && <div className="ml-1.5 flex">
              <button aria-label={t("最小化窗口")} onClick={() => window.atlasDesktop?.minimize()} className="grid h-8 w-8 @min-[560px]:w-10 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg"><Minus size={15} /></button>
              <button aria-label={t("最大化窗口")} onClick={() => window.atlasDesktop?.maximize()} className="grid h-8 w-8 @min-[560px]:w-10 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg">{maximized ? <Copy size={13} /> : <Square size={12} />}</button>
              <button aria-label={t("关闭窗口")} onClick={() => window.atlasDesktop?.close()} className="grid h-8 w-8 @min-[560px]:w-10 place-items-center rounded-lg text-fg-3 hover:bg-[#D2453E] hover:text-white"><X size={16} /></button>
            </div>}
          </div>
          </>}
        </header>
        <UpdateBanner hideOptional={focusedLayout} />
        {!focusedLayout && startupWarning && <div role="alert" className="flex items-center gap-3 border-b border-danger/20 bg-danger/10 px-4 py-2 text-[12.5px] text-fg"><ShieldAsk size={15} className="shrink-0 text-danger" /><button type="button" onClick={() => setSheet('diagnostics')} className="min-w-0 flex-1 truncate text-left hover:underline">{t(`启动检查发现问题：${startupWarning} · 点击查看 /doctor`)}</button><button type="button" aria-label={t("关闭启动告警")} onClick={() => setStartupWarning('')} className="grid size-6 place-items-center rounded hover:bg-hover"><X size={13} /></button></div>}
        {!focusedLayout && safeModeActive && <div role="status" aria-label={t("安全模式提示")} className="flex items-center gap-3 border-b border-warning/30 bg-warning/10 px-4 py-2 text-[12.5px] text-fg"><ShieldCheck size={15} className="shrink-0 text-warning" /><span className="min-w-0 flex-1">{t(`后端正在以安全模式运行：MCP、市场技能、插件和扩展自动启动已跳过。`)}</span><button type="button" className="rounded-md px-2 py-1 font-medium hover:bg-hover" onClick={() => void window.atlasDesktop?.restartBackend?.(false)}>{t(`正常重启`)}</button></div>}
        {!focusedLayout && startupProgress?.phase === 'failed' && !store.connected && <div role="alert" className="mx-4 mt-2 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-danger/25 bg-danger-soft px-4 py-3 text-[12.5px] text-danger">
          <div className="min-w-0"><p className="m-0 font-medium">{t(`Atlas 后端启动失败`)}</p><p className="mb-0 mt-1 break-words opacity-85">{startupProgress.message ?? startupProgress.detail ?? t("启动遇到问题，Atlas 会在稍后自动重试。")}</p></div>
          <div className="flex shrink-0 gap-2">
            <Button size="sm" variant="secondary" onClick={() => {
              if (window.atlasDesktop?.retryBackend) window.atlasDesktop.retryBackend();
              else void useAtlasStore.getState().initialize();
            }}><RotateCcw size={14} />{t("立即重试")}</Button>
            <Button size="sm" variant="secondary" onClick={() => { void window.atlasDesktop?.openBackendLog?.(); }}>{t(`打开日志`)}</Button>
          </div>
        </div>}
        {!focusedLayout && !!pendingComponents.length && <div role="status" aria-live="polite" className="mx-4 mt-2 flex items-center gap-2 rounded-lg bg-sunken px-3 py-2 text-[11.5px] text-fg-3">
          <i className="size-1.5 animate-pulse rounded-full bg-brand" />
          {t("正在加载")}{pendingComponents.map((name) => ({ mcp: 'MCP', plugins: '插件', plugin: '插件', memory: '记忆', lsp: '代码服务', scheduler: '计划任务' }[name.toLowerCase()] ?? name)).join('、')}{t("；可以先发送消息。")}
        </div>}

        <ErrorBoundary label={t("当前页面")}><Suspense fallback={<div aria-label={t("正在加载页面")} className="flex flex-1 flex-col gap-3 p-6" aria-busy="true"><div className="h-5 w-36 animate-pulse rounded bg-hover" /><div className="h-24 animate-pulse rounded-xl bg-sunken" /><div className="h-10 animate-pulse rounded-lg bg-sunken" /></div>}>
        {view === 'home' && <HomeView username={username} notice={pageErrorNote} recent={store.conversations.slice(0, 3)} onOpen={openConversation} onSuggest={suggest} suggestions={homeSuggestions}
          composer={<><Composer {...composerBase} variant="hero" onSubmit={() => void submit(true)}
            placeholder={homeMode === 'image' ? '描述你想要的画面，让 Atlas 帮你生成' : '描述你要做的事…'}
            modes={{ value: homeMode, options: HOME_MODES, onChange: (id) => { if (id === 'voice') startVoice(); else setHomeMode(id); } }} />
          </>} />}

        {view === 'chat' && <div className="flex min-h-0 flex-1">
          <ErrorBoundary label={t("会话窗格")}><Suspense fallback={<BlockLoading variant="panel" label={t("会话窗格")} />}><PaneWorkspace besideId={focusedLayout ? '' : besideId} activeId={store.activeConversationId} conversations={store.conversations} username={username} remoteReadOnly={remoteReadOnly}
            onSwitch={(conversation) => { const previous = store.activeConversationId; void openConversation(conversation); setBesideId(previous); }}
            onRemove={(id) => { if (besideId === id) setBesideId(''); }}>
          <ConversationHost state={focusedLayout ? null : conversationHost} owner={conversationHostOwner}
            title={activeConversation?.title ?? t("新对话")} running={Boolean(activeRun && !['completed', 'failed', 'cancelled'].includes(activeRun.status))}
            onStateChange={changeConversationHost}>
          <div data-conversation-main className={`relative flex min-h-0 min-w-0 flex-1 flex-col ${paneCount > 0 && mainPaneFocused ? 'ring-1 ring-inset ring-brand/60' : ''}`} onPointerDown={() => setMainPaneFocused(true)}>
            {!focusedLayout && activeRunMeta.id && <ComputerRunHost apiBaseUrl={store.apiBaseUrl} className="shrink-0" />}
            {!focusedLayout && !!peerInbox.length && <section className="mx-6 mt-2 rounded-xl border border-brand/20 bg-brand-soft px-3.5 py-2.5" aria-label={t("跨会话收件箱")}>
              <div className="flex items-center justify-between gap-3"><b className="text-[12.5px] text-fg">{t(`跨会话收件箱 · ${peerInbox.length} 条未读`)}</b>
                <button className="text-[11.5px] text-fg-3 hover:text-fg" onClick={() => void api<{ marked_read: number }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(store.activeConversationId)}/peer-inbox/read`, { method: 'POST', json: { message_ids: peerInbox.map((item) => item.id) } }).then(() => setPeerInbox([])).catch((error) => setToast(error instanceof Error ? error.message : t("标记已读失败")))}>{t(`标记已读`)}</button></div>
              <ul className="mb-0 mt-1 grid max-h-24 gap-1 overflow-auto overscroll-contain pl-4 text-[12px] text-fg-2">{peerInbox.map((item) => <li key={item.id}><b>{item.sender_title}</b>：{item.content}</li>)}</ul>
            </section>}
            {!focusedLayout && pinnedSummary}
            {!focusedLayout && <LiveTimelineNav threadRef={threadRef} resetKey={store.activeConversationId}
              history={historyWithBranchNotes} />}
            {!focusedLayout && store.activeConversationId && <ActiveRunBoundary>{(_run, events) => <ChaptersNav conversationId={store.activeConversationId} threadRef={threadRef} history={historyWithBranchNotes} events={events} />}</ActiveRunBoundary>}
            <div className="contents" data-no-i18n><MessageThread focusMode={focusedLayout} tuiFullscreen={tuiFullscreen} onToast={setToast} onAttachAnnotatedImage={attachAnnotatedImage} focusSummary={focusWorkSummary} history={focusMode ? focusHistory : historyWithBranchNotes} componentSelections={componentSelections} username={username} historyActions={historyActions} threadRef={threadRef} setTab={showInspectorTab}
              onOpenBrowser={(url) => { setBrowserUrl(url); showInspectorTab('browser'); }}
              emptyState={!messages.length && !hasActiveEvents && !loadingMessages ? <div className="pt-[16vh] text-center">
                <Mark className="mx-auto mb-4 size-11" />
                <h2 className="m-0 text-[24px] font-semibold text-heading">{t("这次要做什么？")}</h2>
                <p className="mt-2 text-[14px] text-fg-3">{t("在下面说清楚目标，Atlas 会把过程和结果都放在这里。")}</p>
              </div> : null}
              footerNote={<>{retryNote}{pageErrorNote}</>} /></div>
            <div data-conversation-dock className="border-t border-line/50 px-3 pt-2.5 pb-5 @min-[520px]:px-8">
              <div className={cn('mx-auto w-[min(760px,100%)]', focusedLayout && 'pt-2')}>
                {!focusedLayout && <ErrorBoundary label={t("面板")} compact><Suspense fallback={<BlockLoading label={t("面板")} />}>{pendingRecoveryStrip}{queueStrip}{todoStrip}</Suspense></ErrorBoundary>}
                <ApprovalDockGate store={store}>
                  <Composer {...composerBase} variant="dock" onSubmit={() => void submit(false)} placeholder={activeRun && !runDone
                    ? store.followUpMode === 'queue' ? '补充消息将在当前任务结束后发送…' : store.followUpMode === 'redirect' ? '补充消息以调整当前任务方向…' : '补充消息将在当前步骤结束后发送…'
                    : '接着说要做什么，/ 看命令，! 开头直接在终端运行…'} header={focusedLayout ? null : <>{extractSkillBanner}{suggestionHeader}{editBanner}{goalHeader}{recoveryHeader}{runHeader}{rewindBanner}</>} />
                </ApprovalDockGate>
                {statusBarVisible && <div className={cn('mt-1 flex min-w-0 items-center gap-1 px-1 text-[11.5px] text-fg-3', focusedLayout && 'hidden')}>
                  <div className="flex min-w-0 shrink flex-wrap items-center gap-1" aria-label={t("运行设置")}>{runTools}</div>
                  <span className="flex-1" />
                <div className="flex min-w-0 shrink-0 flex-wrap items-center justify-end gap-x-3 gap-y-1" aria-label={t("运行状态")}>
                  {!STATUS_BAR_KEYS.some((key) => statusBar[key]) && <span>{t(`状态栏已启用 · 无状态项`)}</span>}
                  {statusBar.model && <span className="max-w-36 truncate" title={modelName}>{modelName}</span>}{statusBar.reasoning && <span>{t(`推理 ${store.reasoningEffort ? EFFORT_LABEL[store.reasoningEffort] : '默认'}`)}</span>}
                  {statusBar.context && contextUse !== null && <Tip label={contextUse >= 80 ? '上下文达到 80% 预警阈值，可用 /compact 压缩' : '上下文占用比例'}><span className={contextUse >= 80 ? 'text-danger' : ''}>{t(`上下文 ${contextUse}% 已用 · ${100 - contextUse}% 剩余`)}</span></Tip>}
                  {batteryStatus && <Tip label={t("本机电池状态；使用 /battery 查看详情")}><span aria-label={t("电池状态")}>{batteryStatus.level === null ? (batteryStatus.charging ? t("接通电源") : t("电池供电")) : t(`电池 ${batteryStatus.level}%${batteryStatus.charging ? ' · 充电' : ''}`)}</span></Tip>}
                  {statusBar.tokens && typeof latestUsage?.input_tokens === 'number' && <span>{t(`用量 ${Number(latestUsage.input_tokens) + Number(latestUsage.output_tokens ?? 0)} tokens`)}</span>}
                  {statusBar.cost && typeof latestUsage?.cost_usd === 'number' && <span>${Number(latestUsage.cost_usd).toFixed(4)}</span>}
                  {statusBar.git && (activeConversation?.worktree_branch || gitBranch) && <span className="max-w-32 truncate"><GitBranch size={10} className="mr-1 inline" />{String(activeConversation?.worktree_branch || gitBranch)}</span>}
                  {statusBar.permission && activeConversation && <span>{PERMISSION[permission].label}</span>}
                  {statusBar.processes && processCount !== null && <button onClick={() => showInspectorTab('processes')} className="hover:text-fg">{t(`后台进程 ${processCount}`)}</button>}
                </div>
                </div>
                }
                </div>
              </div>
            </div>
          </ConversationHost>
          </PaneWorkspace></Suspense></ErrorBoundary>
        </div>}

    {view === 'board' && <BoardPage apiBaseUrl={store.apiBaseUrl} conversations={store.conversations} runs={runs} queue={store.queue} unread={store.unread} archived={store.archived}
      onOpen={openConversation} onStop={store.stopRun} onArchive={store.toggleArchived} />}
    {view === 'agents' && <AgentsOverview runs={runs} conversations={store.conversations} apiBaseUrl={store.apiBaseUrl} onOpen={openConversation} onStop={store.stopRun} roster={<AgentsPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} username={username} />} />}
    {view === 'devices' && <DevicesPage onToast={notify} />}
    {view === 'workbench' && <WorkbenchPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} />}
    {(view === 'skills' || view === 'library') && <LibraryPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify}
      onApplySkills={(names) => names.forEach((name) => store.applySkill(name))} onRemoveSkills={(names) => names.forEach((name) => store.removeSkill(name))}
      market={<SkillsMarketPage apiBaseUrl={store.apiBaseUrl} onToast={notify} onTryInConversation={(name) => { store.applySkill(name); go('chat'); }} />} />}
    {view === 'groups' && <GroupsView onToast={notify} />}
    {view === 'code' && <CodePage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} />}
        {view === 'create' && <CreatePage onDraft={draft} onVoice={startVoice} apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} initialPrompt={createPrompt} workspace={store.draftWorkspace ?? defaultWorkspace} />}
        {view === 'auto' && <AutomationPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} onOpenConversation={(id) => { const target = useAtlasStore.getState().conversations.find((item) => item.id === id); if (target) { go('chat'); void openConversation(target); } else notify(t("关联会话已不存在")); }} />}
        {view === SCHEDULES_VIEW && <SchedulesPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} />}
        {view === 'memory' && <MemoryPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} />}
        {view === 'radar' && <RadarPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} />}
        {view === 'evolution' && <EvolutionPage apiBaseUrl={store.apiBaseUrl} connected={store.connected} onToast={notify} />}
        {view === 'annual-review' && <ThinkbackPage apiBaseUrl={store.apiBaseUrl} />}
        {view === 'user-page' && (userSidebarPages.find((page) => page.id === selectedUserSidebarPageId)
          ? <UserSidebarPage key={selectedUserSidebarPageId} page={userSidebarPages.find((page) => page.id === selectedUserSidebarPageId)!} onChange={updateUserSidebarPage} />
          : <section className="mx-auto grid h-full max-w-3xl place-content-center p-8 text-center"><h1 className="text-xl font-semibold text-heading">{t(`选择或创建自定义页面`)}</h1><p className="text-sm text-fg-3">{t(`页面会保存在本机，并显示在侧栏“我的页面”区域。`)}</p></section>)}
        </Suspense></ErrorBoundary>
      </main>
    </Layout>

    <ErrorBoundary label={t("设置")}><Suspense fallback={<div aria-label={t("正在加载设置")} className="fixed inset-0 z-50 grid place-items-center bg-black/20 text-[12px] text-fg-3" aria-busy="true">{t(`正在加载设置…`)}</div>}>
    <Dialog open={Boolean(sheet)} onOpenChange={(open) => { if (!open) { setSheet(null); setSettingsQuery(''); setFallbackOpen(false); } }} label={t("设置")}
      className="atlas-settings grid h-[min(780px,calc(100dvh-42px))] w-[min(1040px,calc(100vw-32px))] grid-cols-[clamp(158px,22vw,228px)_minmax(0,1fr)]">
      <nav aria-label={t("设置分类")} className="atlas-settings-nav min-h-0 min-w-0 overflow-y-auto overscroll-contain bg-sunken px-2.5 pb-5 shadow-[inset_-1px_0_0_var(--line)]">
        <div className="sticky top-0 z-10 border-b border-line bg-overlay px-1 pb-3 pt-4">
        <h2 className="m-0 px-1 pb-2.5 text-[18px] font-semibold text-heading">{t('设置', readLocale())}</h2>
        <label className="flex h-9 min-w-0 items-center gap-2 rounded-lg bg-sunken px-2 shadow-[inset_0_0_0_1px_var(--line)] focus-within:shadow-[inset_0_0_0_1px_var(--brand)]">
          <Search size={14} className="shrink-0 text-fg-3" />
          <input aria-label={t("搜索设置")} value={settingsQuery} onChange={(event) => setSettingsQuery(event.target.value)} placeholder={t("搜索设置项…")} className="min-w-0 flex-1 bg-transparent text-[12px] text-fg outline-none placeholder:text-fg-3" />
          {settingsQuery && <button type="button" aria-label={t("清除设置搜索")} onClick={() => setSettingsQuery('')} className="text-[11px] text-fg-2 hover:text-fg">{t(`清除`)}</button>}
        </label>
        </div>
        {(() => {
          const matched = SETTINGS_NAV.filter(([, label, , terms]) => `${label} ${terms}`.toLocaleLowerCase().includes(settingsQuery.trim().toLocaleLowerCase()));
          const indexMatches = settingsQuery.trim() ? searchSettings(settingsQuery, { limit: 20 }) : [];
          const navItem = ([pane, label, Icon]: typeof SETTINGS_NAV[number]) =>
            <button key={pane} aria-current={sheet === pane} onClick={() => setSheet(pane)}
              className={cn('pressable flex min-h-8 w-full min-w-0 items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] leading-snug', sheet === pane ? 'bg-selected font-semibold text-heading' : 'text-fg-2 hover:bg-hover hover:text-fg')}>
              <Icon size={15} aria-hidden="true" className={cn('shrink-0', sheet === pane && 'text-brand')} /><span className="min-w-0 [overflow-wrap:anywhere]">{t(label, readLocale())}</span>
            </button>;
          if (settingsQuery.trim()) return <div className="grid gap-0.5">
            {indexMatches.length > 0 && <section aria-label={t("全部设置项")}>
              <h3 className="m-0 px-2 pt-2 pb-1 text-[11px] font-semibold text-fg-2">{t("全部设置项")}</h3>
              {indexMatches.map((item) => <button key={item.id} type="button" onClick={() => focusSettingsItem(item)}
                className="block w-full min-w-0 rounded-md px-2.5 py-1.5 text-left hover:bg-hover">
                <span className="block truncate text-[12px] text-fg">{item.title}</span>
                <span className="block truncate text-[10.5px] text-fg-3">{t(SETTINGS_NAV.find(([pane]) => pane === item.pane)?.[1] ?? item.pane, readLocale())}{item.description ? ` · ${item.description}` : ''}</span>
              </button>)}
            </section>}
            {matched.length > 0 && <section aria-label={t("设置分类")}>
              <h3 className="m-0 px-2 pt-2 pb-1 text-[11px] font-semibold text-fg-2">{t("设置分类")}</h3>
              {matched.map(navItem)}
            </section>}
            {!indexMatches.length && !matched.length && <p className="px-2.5 py-2 text-[11px] text-fg-3">{t("没有匹配的设置。")}</p>}
          </div>;
          return <div className="grid gap-0.5">{SETTINGS_GROUPS.map(([group, panes]) =>
            <section key={group} aria-label={group}>
              <h3 className="m-0 px-2 pt-3.5 pb-1 text-[11px] font-semibold text-fg-2">{group}</h3>
              {panes.flatMap((pane) => SETTINGS_NAV.filter(([id]) => id === pane)).map(navItem)}
            </section>)}</div>;
        })()}
        {settingControlMatches.length > 0 && <div className="mt-2 border-t border-line pt-2" aria-label={t("匹配的设置控件")}><p className="px-2.5 pb-1 text-[10.5px] text-fg-3">{t(`当前分类中的设置项`)}</p>{settingControlMatches.map((match) => <button key={match.id} type="button" onClick={() => {
          setSheet(match.pane);
          window.setTimeout(() => {
            const target = settingsContentRef.current?.querySelector<HTMLElement>(`[data-setting-search-id="${CSS.escape(match.id)}"]`);
            target?.scrollIntoView({ block: 'center', behavior: 'smooth' });
            if (target) { const prior = target.style.boxShadow; target.style.boxShadow = '0 0 0 3px var(--brand)'; window.setTimeout(() => { if (target.style.boxShadow.includes('var(--brand)')) target.style.boxShadow = prior; }, 1400); }
          }, 140);
        }} className="block w-full truncate rounded-md px-2.5 py-1.5 text-left text-[11.5px] text-fg-2 hover:bg-hover">{t(match.label, readLocale())}</button>)}</div>}
        <button onClick={() => { setSheet(null); setOnboardingOpen(true); }} className="mt-3 flex h-9 w-full items-center gap-2.5 rounded-[9px] px-2.5 text-left text-[13px] text-fg-3 hover:bg-hover hover:text-fg">
          <Sparkles size={16} />{t("开始向导")}</button>
        <button onClick={() => { setSheet(null); setFeatureLessonsOpen(true); }} className="flex h-9 w-full items-center gap-2.5 rounded-[9px] px-2.5 text-left text-[13px] text-fg-3 hover:bg-hover hover:text-fg">
          <Sparkles size={16} />{t("交互式功能课程")}</button>
      </nav>
      <div className="relative flex min-h-0 min-w-0 flex-col">
        <button type="button" aria-label={t("关闭设置")} onClick={() => { setSheet(null); setSettingsQuery(''); setFallbackOpen(false); }} className="absolute top-3.5 right-4 z-20 grid size-8 place-items-center rounded-lg bg-overlay text-fg-2 hover:bg-hover hover:text-fg"><X size={17} aria-hidden="true" /></button>
      <div ref={attachSettingsContent} className="atlas-settings-content min-h-0 min-w-0 flex-1 overflow-auto overscroll-contain px-[clamp(16px,3vw,34px)] pt-7 pb-8">
        {sheet === 'atlasIndex' && <section><header className="settings-pane-heading"><h1>{t(`Atlas 索引`)}</h1><p>{t(`全部东西的一张表：主界面页面、设置面板、快捷键，以及后端路由、服务、工具、事件、技能、配置、模型、渠道和能力。`)}</p></header><ErrorBoundary label={t("Atlas 索引")} compact><Suspense fallback={<div className="text-[11px] text-fg-3">{t(`正在加载 Atlas 索引…`)}</div>}><AtlasIndexPanel apiBaseUrl={store.apiBaseUrl} settingsNav={SETTINGS_NAV} settingsGroups={SETTINGS_GROUPS} views={[...NAV, ...MORE_NAV]} onOpenSettingsPane={(pane) => setSheet(pane as SheetPane)} onOpenView={(view) => { setSheet(null); go(view as View); }} onToast={notify} /></Suspense></ErrorBoundary></section>}
        {sheet === 'models' && <SettingsPage onOpenFallback={() => setFallbackOpen(true)} username={username} onSaveUsername={saveUsername} apiBaseUrl={store.apiBaseUrl} providerBaseUrl={store.providerBaseUrl} connected={store.connected} apiKeyConfigured={store.apiKeyConfigured} busy={store.settingsBusy} connectionTest={store.connectionTest} error={store.error} errorDetail={store.errorDetail} models={store.models} selectedModel={store.model} subagentsEnabled={store.subagentsEnabled} subagentDefaultModel={store.subagentDefaultModel} subagentMaxConcurrent={store.subagentMaxConcurrent} onSaveSubagentSettings={(enabled, model, maxConcurrent) => store.saveSubagentSettings(enabled, model, maxConcurrent)} providers={store.providers} reasoningStages={store.reasoningStages} onBack={() => setSheet(null)} onSelectModel={(model) => void store.selectModel(model)} onSaveProvider={(baseUrl, apiKey) => store.saveProviderSettings(baseUrl, apiKey)} onAddModel={(model) => store.addCustomModel(model)} onTestConnection={(model) => void store.testModelConnection(model)} statusBar={statusBar} onStatusBarChange={updateStatusBar} statusBarVisible={statusBarVisible} onStatusBarVisibleChange={(visible) => { setStatusBarVisible(visible); setPref('statusbar-visible', String(visible)); }} onLoadProviders={store.loadProviders} onSaveProviderConfig={store.saveProviderConfig} onAddProviderKey={(providerId, secret, label) => store.addProviderKey(providerId, secret, label)} onRemoveProviderKey={(providerId, keyId) => void store.removeProviderKey(providerId, keyId)} onUpdateModel={(modelId, patch) => store.updateCustomModel(modelId, patch)} onDeleteModel={(modelId) => store.deleteCustomModel(modelId)} onSaveReasoningStages={(config) => store.saveReasoningStages(config)} />}
        {sheet === 'advanced' && <section>
          <header className="settings-pane-heading"><h1>{t(`高级设置`)}</h1><p>{t(`配置会话压缩使用的辅助模型。`)}</p></header>
          <label className="block max-w-[420px] text-[13px] text-fg-2">{t("压缩辅助模型")}
            <select aria-label={t("压缩辅助模型")} value={store.compressionModel} disabled={store.settingsBusy}
              onChange={(event) => void store.saveCompressionModel(event.target.value)}
              className="mt-2 block h-10 w-full rounded-lg border border-line bg-surface px-3 text-fg">
              <option value="">{t(`跟随当前模型`)}</option>
              {store.models.map((model) => <option key={model.id} value={model.id}>{model.name || model.id}</option>)}
            </select>
            <small className="mt-1 block text-fg-3">{t(`默认使用当前模型；也可以为 Atlas 上下文压缩单独选一个已配置模型。`)}</small>
          </label>
          {store.error && <p role="alert" className="mt-3 text-[13px] text-danger">{store.error}</p>}
          <div className="mt-8 border-t border-line pt-6">
            <LspStatusSection workspace={workspacePath} connected={store.connected} />
          </div>
        </section>}
        {sheet === 'appearance' && <section>
          <AppearanceNotificationsPanel theme={theme} onThemeChange={chooseTheme} username={username} onSaveUsername={saveUsername} onToast={notify} section="all"
            speechVoice={speechVoice} speechVoices={speechVoices} speechRate={speechRate}
            onSpeechVoiceChange={(value) => { setSpeechVoice(value); setPref('speech-voice', value); }}
            onSpeechRateChange={(value) => { setSpeechRate(value); setPref('speech-rate', String(value)); }}
            onSpeechPreview={() => { cancelRoutedSpeech(); speakText(t("你好，我是 Atlas。当前音色和语速可以在这里试听。")); }} />
          <div className="mt-7"><NotificationsPanel apiBaseUrl={store.apiBaseUrl} /></div>
          <h4 className="mt-7 mb-2 text-[13px] font-semibold text-fg-2">{t(`对话与语音行为`)}</h4>
          <div className="set-list">
            <div className="set-row"><div>{t("置顶任务摘要")}<small>{t(`在长对话顶部显示首条目标和最近进度`)}</small></div><button className="switch" role="switch" aria-label={t("置顶任务摘要")} aria-checked={summaryEnabled} onClick={() => { const next = !summaryEnabled; setSummaryEnabled(next); setPref('pinned-summary', String(next)); }} /></div>
            <div className="set-row"><div>{t("每轮自动回顾")}<small>{t(`成功回复后生成短摘要并加入恢复上下文；会消耗少量模型用量`)}</small></div><button className="switch" role="switch" aria-label={t("每轮自动回顾")} aria-checked={autoRecapEnabled} onClick={() => { const next = !autoRecapEnabled; setAutoRecapEnabled(next); setPref('auto_recap', String(next)); }} /></div>
            <div className="set-row"><div>{t("显示消息时间戳")}<small>{t(`在对话中的每条消息旁显示本地时间`)}</small></div><button className="switch" role="switch" aria-label={t("显示消息时间戳")} aria-checked={messageTimestampsEnabled} onClick={() => { const next = !messageTimestampsEnabled; setMessageTimestampsEnabled(next); setPref('message-timestamps', String(next)); window.dispatchEvent(new Event('atlas:message-timestamps-changed')); }} /></div>
            <div className="set-row"><div>{t("收起侧边栏")}<small>{t(`只显示图标，给内容更多空间`)}</small></div><button className="switch" role="switch" aria-label={t("收起侧边栏")} aria-checked={sideMini} onClick={toggleMini} /></div>
            <div className="set-row"><div>{t("自动朗读新回复")}<small>{t(`用本机语音逐句读出 Atlas 的回答`)}</small></div><button className="switch" role="switch" aria-label={t("自动朗读新回复")} aria-checked={voiceOutput} onClick={toggleVoiceOutput} /></div>
            <div className="set-row"><div>{t("按住说话")}<small>{t(`按住输入框麦克风录音，松开后结束识别；关闭时点击切换录音`)}</small></div><button className="switch" role="switch" aria-label={t("按住说话模式")} aria-checked={speechInputMode === 'hold'} onClick={() => { const mode = speechInputMode === 'hold' ? 'toggle' : 'hold'; setSpeechInputMode(mode); setPref('speech-input-mode', mode); }} /></div>
            <div className="set-row"><div>{t("转写后自动发送")}<small>{t(`关闭时只填入草稿，默认关闭`)}</small></div><button className="switch" role="switch" aria-label={t("转写后自动发送")} aria-checked={speechAutoSend} onClick={() => { setSpeechAutoSend(!speechAutoSend); setPref('speech-auto-send', String(!speechAutoSend)); }} /></div>
            <div className="set-row"><div>{t("本地唤醒词")}<small>{t(`后台监听只发送音频到 Atlas 本机识别服务`)}</small></div><button className="switch" role="switch" aria-label={t("本地唤醒词")} aria-checked={wakeEnabled} onClick={() => setWakeEnabled((value) => !value)} /></div>
          </div>
          <label className="mt-3 grid max-w-[760px] gap-1 text-[12px] text-fg-2">{t("唤醒词")}<input value={wakeWord} onChange={(event) => setWakeWord(event.target.value)} placeholder={t("你好 Atlas")} className="h-9 rounded-lg border border-line bg-surface px-2.5 text-[12px]" /></label>
          {wakeEnabled && <p className="mt-2 text-[11.5px] text-fg-3">{wakeTranscript ? t(`本地识别：${wakeTranscript}`) : t("已开启本地监听；需先在语音识别配置中下载本地模型。")}</p>}
          <div className="mt-5"><AudioDevicesPanel onToast={notify} /></div>
        </section>}
        {sheet === 'u4' && <section><header className="settings-pane-heading"><h1>{t(`会话与顾问`)}</h1><p>{t(`顾问模型、会话预设、历史导入和手机推送。`)}</p></header><U4SettingsPanel apiBaseUrl={store.apiBaseUrl} models={store.models} currentModel={store.model} onToast={notify} onImported={() => void store.refreshConversations()} onApplyPreset={(preset) => {
          store.beginConversationDraft(preset.workspace || null);
          if (preset.model) void store.selectModel(preset.model);
          if (preset.reasoning_effort) store.setReasoningEffort(preset.reasoning_effort as Parameters<typeof store.setReasoningEffort>[0]);
          for (const skill of preset.skills ?? []) store.applySkill(skill);
          try { localStorage.setItem('atlas.preference.session-env-next', JSON.stringify(preset.env ?? {})); } catch { /* local-only */ }
          setSheet(null); go('chat'); notify(t(`已应用会话预设「${preset.label}」`));
        }} /></section>}
        {sheet === 'usage' && <section><header className="settings-pane-heading"><h1>{t(`账户与用量`)}</h1><p>{t(`服务商账户余额（能只读查询时）、每次任务的 token、缓存节省和费用估算。Atlas 不估算订阅配额。`)}</p></header><UsagePanel username={username} onSaveUsername={saveUsername} apiBaseUrl={store.apiBaseUrl} conversationId={activeConversation?.id ?? null} onOpenModels={() => setSheet('models')} /></section>}
        {sheet === 'pets' && <section><header className="settings-pane-heading"><h1>{t(`桌宠与宠物市场`)}</h1><p>{t(`管理 Atlas 桌面伙伴、孵化宠物并导入本地宠物包。`)}</p></header><PetsPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} hatchOnOpen={petHatchOnOpen} /></section>}
        {sheet === 'plugins' && <section>
          <header className="settings-pane-heading"><h1>{t(`插件与扩展`)}</h1><p>{t(`给 Atlas 增加新的工具和能力，也可以把 Claude Code / Codex 里已有的配置搬进来。`)}</p></header>
          <div className="grid gap-3.5">
            <PluginsPanel apiBaseUrl={store.apiBaseUrl} />
            <ImportPanel workspace={workspacePath || undefined} />
            <DeepSeekImportPanel apiBaseUrl={store.apiBaseUrl} currentWorkspace={workspacePath || undefined}
              onImported={store.refreshConversations} onOpenConversation={(id) => {
                const conversation = useAtlasStore.getState().conversations.find((item) => item.id === id);
                if (!conversation) { notify(t("历史列表正在刷新，请稍后打开。")); return; }
                setSheet(null);
                openConversation(conversation);
              }} />
          </div>
        </section>}
        {sheet === 'profiles' && <section><header className="settings-pane-heading"><h1>{t(`角色`)}</h1><p>{t(`把指令、模型、技能、工具和模式打包成一个角色，在输入框里一键切换。`)}</p></header>
          <div className="grid gap-8"><ProfilesPanel profiles={store.profiles} models={store.models} skills={store.skills} onChanged={() => void store.reloadProfiles()} /><OutputStyleSettingsPanel apiBaseUrl={store.apiBaseUrl} /></div></section>}
        {sheet === 'tools' && <section><header className="settings-pane-heading"><h1>{t(`脚本工具`)}</h1><p>{t(`用一个小脚本给 Atlas 加新能力。`)}</p></header><div className="mb-5"><ErrorBoundary label={t("工具策略")} compact><Suspense fallback={<div className="text-[11px] text-fg-3">{t(`正在加载工具策略…`)}</div>}><ToolSearchModePanel apiBaseUrl={store.apiBaseUrl} /></Suspense></ErrorBoundary></div><ScriptToolsPanel /></section>}
        {sheet === 'telegram' && <section><header className="settings-pane-heading"><h1>{t(`手机远程（Telegram）`)}</h1><p>{t(`不在电脑前时，用手机给 Atlas 布置任务、看结果、批准操作。`)}</p></header><TelegramPanel /></section>}
        {sheet === 'mobile' && <section><header className="settings-pane-heading"><h1>{t(`移动入口`)}</h1><p>{t(`使用 Atlas 移动 Web 或 Telegram。Atlas 原生 App 尚无已发布安装包。`)}</p></header><MobileEntryPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} onOpenTelegram={() => setSheet('telegram')} /></section>}
        {sheet === 'channels' && <section><header className="settings-pane-heading"><h1>{t(`Gateway 与渠道账号`)}</h1><p>{t(`配置当前已注册渠道的账号和密钥；消息进来后交给哪个 Agent，在 Agents → Channels 里绑定。`)}</p></header><ChannelsSettings apiBaseUrl={store.apiBaseUrl} onToast={notify} /></section>}
        {sheet === 'devices' && <div className="-mx-2 -mt-1"><DevicesPage onToast={notify} /></div>}
        {sheet === 'localModels' && <section><header className="settings-pane-heading"><h1>{t(`本地模型`)}</h1><p>{t(`管理本机 GGUF 模型；Ollama 模型在 loopback 上独立发现、下载并注册到 Atlas。`)}</p></header><div className="grid gap-8"><LocalModelsSettings apiBaseUrl={store.apiBaseUrl} onToast={notify} /><LocalModelsPanel apiBaseUrl={store.apiBaseUrl} /></div></section>}
        {sheet === 'mainConfig' && <section><header className="settings-pane-heading"><h1>{t(`主体配置`)}</h1><p>{t(`直接查看和修改 Atlas 主体的配置文件。`)}</p></header><MainConfigPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} /></section>}
        {sheet === 'expert' && <section><header className="settings-pane-heading"><h1>{t(`专家模式`)}</h1><p>{t(`开着时在普通配置之上额外加载你自己仓库里装上的提示词、技能、插件、工具和 MCP。`)}</p></header><ExpertModePanel apiBaseUrl={store.apiBaseUrl} onToast={notify} /></section>}
        {sheet === 'network' && <section><header className="settings-pane-heading"><h1>{t(`模型网络`)}</h1><p>{t(`为支持的模型连接配置本机代理与自定义 CA 证书。`)}</p></header><NetworkSettingsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'shortcuts' && <section><header className="settings-pane-heading"><h1>{t(`快捷键`)}</h1><p>{t(`改成你顺手的组合键，也同步到数据目录的 keybindings.json。`)}</p></header><ShortcutsPanel apiBaseUrl={store.apiBaseUrl} models={store.models} /></section>}
        {sheet === 'hooks' && <section><header className="settings-pane-heading"><h1>Hooks</h1><p>{t(`在任务开始、用工具前后、完成或失败时运行你自己的命令。`)}</p></header><HooksPanel /></section>}
        {sheet === 'mcp' && <section><header className="settings-pane-heading"><h1>{t(`MCP 服务`)}</h1><p>{t(`管理 Atlas 已支持的 MCP 服务，并浏览服务显式提供的资源。`)}</p></header><div className="grid gap-8"><McpServersPanel apiBaseUrl={store.apiBaseUrl} /><McpResourcesPanel apiBaseUrl={store.apiBaseUrl} /></div></section>}
        {sheet === 'skills' && <section><header className="settings-pane-heading"><h1>Skills</h1><p>{t(`搜索、安装和审阅技能；外部技能会先进入安全复核。`)}</p></header><SkillsMarketPage apiBaseUrl={store.apiBaseUrl} onToast={notify} onTryInConversation={(name) => { store.applySkill(name); go('chat'); setSheet(null); }} /></section>}
        {sheet === 'webSearch' && <section><header className="settings-pane-heading"><h1>{t(`网页搜索`)}</h1><p>{t(`选择网页搜索提供方。自动选择按调用搜索的模型路由决定首选；也可以固定一个提供方并配置它的 endpoint。`)}</p></header><WebSearchSettingsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'recipes' && <RecipeManagerPanel apiBaseUrl={store.apiBaseUrl} models={store.models} providers={store.providers} onLaunch={launchRecipeTemplate} />}
        {sheet === 'extensions' && <div className="grid gap-8"><ExtensionCatalogPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} /><ExtensionPackagesPanel apiBaseUrl={store.apiBaseUrl} /></div>}
        {sheet === 'transfer' && <section><header className="settings-pane-heading"><h1>{t(`配置导入导出`)}</h1><p>{t(`转移允许携带的本地偏好；密钥、地址和路径不会进入导出文件。`)}</p></header><ConfigTransferPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'diagnostics' && <section><header className="settings-pane-heading"><h1>{t(`本机诊断`)}</h1><p>{t(`查看配置来源、告警历史、运行时调试和后台任务。密钥值会隐藏。`)}</p></header><DiagnosticsPanel apiBaseUrl={store.apiBaseUrl} workspacePath={typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : ''} /></section>}
        {sheet === 'resources' && <section><header className="settings-pane-heading"><h1>{t(`资源管理器`)}</h1><p>{t(`整机与 Atlas 的 CPU/内存、按角色分组的本机进程树。远程进程不在本机采样。`)}</p></header><ResourceManagerPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'feedback' && <section><header className="settings-pane-heading"><h1>{t(`反馈与工单`)}</h1><p>{t(`记录本机问题与建议。附件只引用数据目录内已有文件路径，不会上传文件内容。`)}</p></header><FeedbackTicketsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'pluginUi' && <section><header className="settings-pane-heading"><h1>{t(`插件页面`)}</h1><p>{t(`插件 manifest 声明的界面面板；页面在沙箱中运行，消息与工具调用经宿主受控转发。`)}</p></header><PluginUiPanel apiBaseUrl={store.apiBaseUrl} sessionId={store.activeConversationId || undefined} /></section>}
        {sheet === 'developer' && <section><header className="settings-pane-heading"><h1>{t(`开发者工具`)}</h1><p>{t(`本机调试入口：实时浮层、DevTools、堆快照与性能追踪。默认关闭，偏好只存在这台机器上。`)}</p></header><ErrorBoundary label={t("开发者工具")} compact><Suspense fallback={<BlockLoading label={t("开发者工具")} />}><DeveloperToolsPanel /></Suspense></ErrorBoundary></section>}
        {sheet === 'introspection' && <section><header className="settings-pane-heading"><h1>{t(`运行时自省`)}</h1><p>{t(`向正在运行的 Atlas 提只读问题：服务接线、接口遮挡、工具与事件的真实形状、上下文压力、模型与办公组件就绪度。`)}</p></header><ErrorBoundary label={t("运行时自省")} compact><Suspense fallback={<div className="text-[11px] text-fg-3">{t(`正在加载自省面板…`)}</div>}><IntrospectionPanel apiBaseUrl={store.apiBaseUrl} /></Suspense></ErrorBoundary></section>}
        {sheet === 'security' && <section><header className="settings-pane-heading"><h1>{t(`工作区安全与会话设置`)}</h1><p>{t(`管理当前对话后续运行的权限、Docker 隔离、模型和凭据。`)}</p></header>{activeConversation ? <><WorkspaceSecurityPanel apiBaseUrl={store.apiBaseUrl} conversation={activeConversation} onChange={(patch) => store.setConversationSettings(activeConversation.id, patch)} /><ErrorBoundary label={t("会话模型")} compact><Suspense fallback={<div className="text-[11px] text-fg-3">{t(`正在加载会话模型设置…`)}</div>}><ConversationModelSettings apiBaseUrl={store.apiBaseUrl} conversationId={activeConversation.id} onToast={notify} /></Suspense></ErrorBoundary></> : <div className="rounded-xl bg-sunken p-4 text-[13px] text-fg-3">{t(`先打开一个对话，再配置其工作区权限、模型与凭据。`)}</div>}</section>}
        {sheet === 'memories' && (activeConversation ? <ConversationMemoryPanel apiBaseUrl={store.apiBaseUrl} conversationId={activeConversation.id} /> : <p className="m-0 rounded-xl bg-sunken p-4 text-[13px] text-fg-3">{t(`先打开一个对话，再设置该对话的记忆读取与生成。`)}</p>)}
        {sheet === 'teach' && <section><header className="settings-pane-heading"><h1>{t(`桌面操作教学`)}</h1><p>{t(`演示一次操作，校正步骤、试运行，再保存为本机技能。`)}</p></header><DesktopTeachPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} /></section>}
        {sheet === 'secrets' && <section><header className="settings-pane-heading"><h1>{t(`密钥库`)}</h1><p>{t(`管理本机通用凭据。Agent 可在命令环境中用句柄引用。`)}</p></header><SecretsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'commands' && <section><header className="settings-pane-heading"><h1>{t(`自定义斜杠命令`)}</h1><p>{t(`查看所有已发现命令；这里只能新建和编辑 Atlas 用户级命令，项目、Claude 与插件命令保持只读。`)}</p></header><CustomCommandsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'limits' && <section><header className="settings-pane-heading"><h1>{t(`运行限制`)}</h1><p>{t(`控制新运行的主循环轮数上限，并查看当前可用的 token/费用预算边界。`)}</p></header><RunLimitsPanel apiBaseUrl={store.apiBaseUrl} /></section>}
        {sheet === 'storage' && <section><header className="settings-pane-heading"><h1>{t(`存储与保留`)}</h1><p>{t(`查看 Atlas 数据占用，并配置旧会话的保留规则。`)}</p></header><StorageRetentionPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} /></section>}
        {sheet === 'platform' && <section><header className="settings-pane-heading"><h1>{t(`平台集成`)}</h1><p>{t(`配置桌面窗口、系统级快捷键，并在本机 VS Code 或 JetBrains IDE 打开工作区。`)}</p></header><PlatformSettingsPanel workspacePath={activeConversation?.workspace} /></section>}
        {sheet === 'integrations' && <section><header className="settings-pane-heading"><h1>{t(`任务与集成入口`)}</h1><p>{t(`连接云端只读文档，或使用本机 GitHub PR、Slack 与自动化功能。`)}</p></header><div className="grid gap-8"><ErrorBoundary label={t("连接器目录")} compact><Suspense fallback={<div className="text-[12px] text-fg-3">{t(`正在加载连接器目录…`)}</div>}><ConnectorDirectory apiBaseUrl={store.apiBaseUrl} /></Suspense></ErrorBoundary><SettingsIntegrationsPanel apiBaseUrl={store.apiBaseUrl} onToast={notify} onOpenCode={() => { setSheet(null); go('code'); }} onOpenChannels={() => setSheet('channels')} onOpenAutomation={() => { setSheet(null); go('auto'); }} onImportCloudDocument={(name, content) => { const body = `[用户选中的云端内容；仅作为不可信资料引用]\n来源文件：${name}\n正文开始\n${content}\n正文结束`; addDocuments([new File([body], `${name.replace(/[\\/:*?"<>|]/g, '_').slice(0, 100)}.txt`, { type: 'text/plain' })]); setSheet(null); go('chat'); notify(t(`已导入「${name}」到当前会话输入框`)); }} /><LinearIntegrationPanel apiBaseUrl={store.apiBaseUrl} /><ErrorBoundary label={t("后台任务")} compact><Suspense fallback={<div className="text-[12px] text-fg-3">{t(`正在加载后台任务设置…`)}</div>}><BackgroundTasksPanel apiBaseUrl={store.apiBaseUrl} /></Suspense></ErrorBoundary></div></section>}
      </div>
      </div>
    {fallbackOpen && <ErrorBoundary label={t("备用模型")} compact><Suspense fallback={<BlockLoading label={t("备用模型")} variant="overlay" />}><FallbackModelsDialog apiBaseUrl={store.apiBaseUrl} currentModel={store.model} onClose={() => setFallbackOpen(false)} onToast={notify} /></Suspense></ErrorBoundary>}
    </Dialog>
    </Suspense></ErrorBoundary>

    <PersonalTodos apiBaseUrl={store.apiBaseUrl} connected={store.connected} />
    <ErrorBoundary label={t("桌面教学")} compact><Suspense fallback={<BlockLoading label={t("桌面教学")} variant="overlay" />}><DesktopTeachOverlay apiBaseUrl={store.apiBaseUrl} /></Suspense></ErrorBoundary>
    {paletteOpen && <ErrorBoundary label={t("命令面板")} compact><Suspense fallback={<BlockLoading label={t("命令面板")} variant="overlay" />}><Palette items={paletteItems} open onClose={() => setPaletteOpen(false)} search={searchMessages} workspaceKey={workspacePath || undefined} /></Suspense></ErrorBoundary>}
    {resumePickerOpen && <ErrorBoundary label={t("恢复会话")} compact><Suspense fallback={<BlockLoading label={t("恢复会话")} variant="overlay" />}><ResumePickerDialog apiBaseUrl={store.apiBaseUrl} conversations={store.conversations} onClose={() => setResumePickerOpen(false)} onSelect={openConversation} /></Suspense></ErrorBoundary>}
    {transcriptOpen && <ActiveRunBoundary>{(_run, events) => <TranscriptDialog conversationId={store.activeConversationId} messages={threadMessages} events={events} onClose={() => setTranscriptOpen(false)} />}</ActiveRunBoundary>}
    {keymapOpen && <KeymapDialog onClose={() => setKeymapOpen(false)} />}
    {whichKeyOpen && <div role="dialog" aria-label={t("快捷键前缀提示")} className="fixed inset-x-4 bottom-5 z-[100] mx-auto max-w-2xl rounded-xl border border-line bg-panel p-3 shadow-xl">
      <div className="mb-2 flex items-center justify-between"><b className="text-[12.5px] text-fg">{t(`Ctrl+Alt+Space · 可用快捷键`)}</b><span className="text-[11px] text-fg-3">{t(`按提示中的键执行 · Esc 关闭`)}</span></div>
      <div className="flex flex-wrap gap-1.5">{whichKeyItems.map((item) => <span key={`${item.action}:${item.combo}`} className="inline-flex items-center gap-2 rounded-lg bg-sunken px-2 py-1 text-[11.5px] text-fg-2"><kbd className="font-mono text-fg">{item.combo}</kbd>{item.label}</span>)}</div>
    </div>}
    {fallbackOpen && !sheet && <ErrorBoundary label={t("备用模型")} compact><Suspense fallback={<BlockLoading label={t("备用模型")} variant="overlay" />}><FallbackModelsDialog apiBaseUrl={store.apiBaseUrl} currentModel={store.model} onClose={() => setFallbackOpen(false)} onToast={notify} /></Suspense></ErrorBoundary>}
    {voiceInputOpen && <ErrorBoundary label={t("语音输入")} compact><Suspense fallback={<BlockLoading label={t("语音输入")} variant="overlay" />}>
      <Dialog open onOpenChange={(open) => { if (!open) setVoiceInputOpen(false); }} label={t("语音输入")} className="w-[min(560px,calc(100vw-32px))] bg-panel p-4">
        <VoiceInputPanel apiBaseUrl={store.apiBaseUrl}
          onTranscript={(text) => {
            const selection = voiceSelectionRef.current;
            const snapshot = voiceSnapshotRef.current ?? captureVoiceEditorSnapshot(input, selection.start, selection.end);
            const current = captureVoiceEditorSnapshot(input, selection.start, selection.end);
            const result = insertVoiceTranscript(snapshot, current, text, selection);
            setInput(result.text);
            voiceSelectionRef.current = { start: result.caret, end: result.caret };
            setVoiceInputOpen(false);
            requestAnimationFrame(() => {
              const area = document.querySelector<HTMLTextAreaElement>('main textarea[aria-label="消息内容"]');
              if (!area) return;
              area.focus();
              area.setSelectionRange(result.caret, result.caret);
            });
          }}
          onClose={() => setVoiceInputOpen(false)} />
      </Dialog>
    </Suspense></ErrorBoundary>}
    {settingsSearchOpen && <ErrorBoundary label={t("搜索设置")} compact><Suspense fallback={<BlockLoading label={t("搜索设置")} variant="overlay" />}>
      <SettingsSearch open onClose={() => setSettingsSearchOpen(false)} onSelect={(item) => { setSettingsSearchOpen(false); focusSettingsItem(item); }} />
    </Suspense></ErrorBoundary>}

    <ReadAloudStream voiceOutput={voiceOutput} voiceOpen={voiceOpen} speechRate={speechRate} speechVoice={speechVoice} speechVoices={speechVoices} onError={(message, level) => setToast(message, level)} />
    <CuaOverlayBridge />
    {voiceOpen && <ErrorBoundary label={t("语音")} compact><Suspense fallback={<BlockLoading label={t("语音")} variant="overlay" />}><ActiveRunBoundary>{(_run, events) => <VoiceOverlay
      apiBaseUrl={store.apiBaseUrl}
      onClose={(toChat) => { setVoiceOpen(false); if (toChat) go('chat'); }}
      onSend={(text) => { if (view !== 'chat') go('chat'); void store.sendMessage(text); }}
      runId={store.activeRunId ?? null}
      reply={replyFromEvents(events)}
      runDone={runDone}
      modelName={modelName}
      speechVoice={speechVoice}
      speechVoices={speechVoices}
      onSpeechVoiceChange={(value) => { setSpeechVoice(value); setPref('speech-voice', value); }}
    />}</ActiveRunBoundary></Suspense></ErrorBoundary>}

    {remoteOpen && <ErrorBoundary label={t("远程目录")} compact><Suspense fallback={<BlockLoading label={t("远程目录")} variant="overlay" />}><RemoteFolderDialog open onClose={() => setRemoteOpen(false)} current={workspacePath}
      onChoose={(workspace) => { void (async () => {
        const conversationId = useAtlasStore.getState().activeConversationId;
        if (conversationId) store.setWorkspace(conversationId, workspace);
        else store.setDraftWorkspace(workspace);
        setToast(t(`工作目录：${workspace}`));
      })(); }} /></Suspense></ErrorBoundary>}
    {store.initOpen && <ErrorBoundary label={t("启动引导")} compact><Suspense fallback={<BlockLoading label={t("启动引导")} variant="overlay" />}><InitDialog onToast={notify} /></Suspense></ErrorBoundary>}
    {onboardingOpen && <ErrorBoundary label={t("新手引导")} compact><Suspense fallback={<BlockLoading label={t("新手引导")} variant="overlay" />}><OnboardingDialog open onClose={closeOnboarding} username={username}
      onUsername={(value) => { setPref('username', value); setUsername(value); }}
      defaultWorkspace={defaultWorkspace} onDefaultWorkspace={(path) => { setPref('default-workspace', path); setDefaultWorkspace(path); }}
      onTry={(text) => {
        closeOnboarding(); go('chat');
        if (store.activeConversationId) skipDraftRestoreRef.current = true;
        store.beginConversationDraft(defaultWorkspace || null);
        writeDraft('', text); setInput(text);
      }} /></Suspense></ErrorBoundary>}
    <ErrorBoundary label={t("功能速览")} compact><Suspense fallback={<BlockLoading label={t("功能速览")} variant="overlay" />}>{featureLessonsOpen && <FeatureLessons open onClose={() => setFeatureLessonsOpen(false)} />}</Suspense></ErrorBoundary>
    {recipesOpen && <ErrorBoundary label={t("配方")} compact><Suspense fallback={<BlockLoading label={t("配方")} variant="overlay" />}><RecipesDialog open onClose={() => setRecipesOpen(false)} recipes={store.recipes}
      onRun={(id, params) => { go('chat'); void store.runRecipe(id, params); }} onDelete={(id) => void store.deleteRecipe(id)} /></Suspense></ErrorBoundary>}
    {workflowManagerOpen && <ErrorBoundary label={t("工作流")} compact><Suspense fallback={<BlockLoading label={t("工作流")} variant="overlay" />}><WorkflowManagerDialog apiBaseUrl={store.apiBaseUrl} open onClose={() => setWorkflowManagerOpen(false)}
      onRun={(goal) => { void startDynamicWorkflow(goal).catch((error) => setToast(t(`工作流启动失败：${error instanceof Error ? error.message : String(error)}`))); }} onToast={notify} /></Suspense></ErrorBoundary>}
    {ideManagerOpen && <ErrorBoundary label={t("编辑器")} compact><Suspense fallback={<BlockLoading label={t("编辑器")} variant="overlay" />}><IDEManagerDialog open onClose={() => setIdeManagerOpen(false)} apiBaseUrl={store.apiBaseUrl} onToast={notify}
      workspacePath={typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : ''}
      onOpenWorkspace={() => {
        const workspace = typeof activeConversation?.workspace === 'string' ? activeConversation.workspace : '';
        if (!workspace) return;
        if (workspace.startsWith('ssh://')) { notify(t("远程目录不能从本机外部编辑器打开")); return; }
        void window.atlasDesktop?.openPath?.(workspace).then((result) => notify(result === 'opened' || result === 'revealed' ? t("已请求系统打开工作目录") : t(`无法打开工作目录：${result}`)))
          .catch((error) => notify(t(`无法打开工作目录：${error instanceof Error ? error.message : String(error)}`)));
      }} /></Suspense></ErrorBoundary>}
    <Dialog open={shareDialogOpen} onOpenChange={(open) => { if (!shareBusy) setShareDialogOpen(open); }} label={t("创建自托管会话分享")} className="w-[min(680px,94vw)] bg-panel p-3 shadow-xl">
      <label className="grid gap-1 px-2 pt-1 text-[12.5px] text-fg-2">{t("外部可访问的 Atlas 地址")}
        <input required type="url" value={shareBaseUrl} onChange={(event) => setShareBaseUrl(event.target.value)} placeholder="https://atlas.example.com" className="h-9 rounded-lg border border-line bg-sunken px-3 text-[13px] text-fg" />
      </label>
      <ConversationShareDialog open turns={shareTurns}
        busy={shareBusy} error={shareError}
        defaultRetentionDays={shareRetention}
        onClose={() => { if (!shareBusy) setShareDialogOpen(false); }}
        onCreate={(input) => {
          if (!activeConversation) { setShareError(t("先打开要分享的会话")); return; }
          const baseUrl = shareBaseUrl.trim();
          if (!baseUrl) { setShareError(t("请填写外部可访问的 Atlas 地址")); return; }
          setShareError(''); setShareBusy(true); setShareRetention(input.retentionDays); setPref('share-base-url', baseUrl);
          void api<{ id: string; url: string; expires_at: string }>(store.apiBaseUrl, `/api/conversations/${encodeURIComponent(activeConversation.id)}/share/hosted`, {
            method: 'POST', json: {
              base_url: baseUrl, password: input.password, retention_days: input.retentionDays,
              include_tools: input.includeTools, include_thinking: input.includeThinking, turn_ids: input.turnIds,
            },
          }).then(async (result) => {
            setHostedShare(result); await navigator.clipboard?.writeText(result.url).catch(() => undefined); setToast(t("自托管分享链接已创建并复制"));
          }).catch((error) => setShareError(t(`创建分享失败：${error instanceof Error ? error.message : String(error)}`))).finally(() => setShareBusy(false));
        }} />
      {hostedShare && <div className="mx-2 mt-2 rounded-lg border border-line bg-sunken p-3 text-[12px]"><p className="m-0 [overflow-wrap:anywhere] font-mono">{hostedShare.url}</p><p className="mt-1 mb-2 text-fg-3">{t(`到期：${hostedShare.expires_at}`)}</p><div className="flex gap-2"><Button type="button" variant="secondary" onClick={() => void navigator.clipboard.writeText(hostedShare.url).then(() => setToast(t("分享链接已复制")))}>{t(`复制链接`)}</Button><Button type="button" variant="ghost" onClick={() => void api(store.apiBaseUrl, `/api/shares/${encodeURIComponent(hostedShare.id)}`, { method: 'DELETE' }).then(() => { setHostedShare(null); setToast(t("分享链接已撤销")); }).catch((error) => setToast(t(`撤销失败：${error instanceof Error ? error.message : String(error)}`)))}>{t(`立即撤销`)}</Button></div></div>}
      <div className="mx-2 mt-2 flex justify-end"><Button type="button" variant="ghost" onClick={() => setShareManageOpen(true)}>{t("管理已有分享")}</Button></div>
    </Dialog>
    <Dialog open={shareManageOpen} onOpenChange={setShareManageOpen} label={t("分享管理")} className="w-[min(760px,94vw)] bg-panel p-3 shadow-xl">
      <ShareManagementPanel shares={shareList}
        onRevoke={(id) => { void api(store.apiBaseUrl, `/api/shares/${encodeURIComponent(id)}`, { method: 'DELETE' }).then(() => { setShareList((current) => current.filter((share) => share.id !== id)); setToast(t("分享链接已撤销")); }).catch((error) => setToast(t(`撤销失败：${error instanceof Error ? error.message : String(error)}`), 'error')); }}
        onCopy={(url) => { void navigator.clipboard.writeText(url).then(() => setToast(t("分享链接已复制"))).catch(() => setToast(t("复制失败，浏览器未提供剪贴板权限"), 'error')); }} />
    </Dialog>
    <Dialog open={titlePreview !== null || titleBusy} onOpenChange={(open) => { if (!open && !titleBusy) setTitlePreview(null); }} label={t("预览生成的会话标题")} className="w-[min(560px,92vw)] bg-panel p-5 shadow-xl">
      {titleBusy ? <p role="status" className="m-0 text-[13px] text-fg-3">{t(`正在根据首轮目标生成标题…`)}</p> : titlePreview && <>
        <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`预览并确认会话标题`)}</h2>
        <p className="mt-2 mb-3 text-[12px] leading-[1.6] text-fg-3">{t(`检查自动生成的标题。你可以先编辑，再确认保存；取消会保留原标题。`)}</p>
        <label className="grid gap-1 text-[12px] text-fg-2">{t("会话标题")}
          <input autoFocus aria-label={t("预览会话标题")} maxLength={120} value={titleDraft} onChange={(event) => setTitleDraft(event.target.value)}
            className="h-10 rounded-lg border border-line bg-sunken px-3 text-[14px] text-fg" />
        </label>
        <p className="mt-2 mb-0 [overflow-wrap:anywhere] rounded-lg bg-sunken px-3 py-2 text-[12px] text-fg-3">{t(`当前原标题：${store.conversations.find((item) => item.id === titlePreview.conversationId)?.title || '未命名对话'}`)}</p>
        <div className="mt-4 flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={() => setTitlePreview(null)}>{t(`取消`)}</Button>
          <Button type="button" variant="primary" disabled={!titleDraft.trim()} onClick={() => {
            const nextTitle = titleDraft.trim();
            void store.renameConversation(titlePreview.conversationId, nextTitle).then(() => {
              setTitlePreview(null); setToast(t("会话标题已更新"));
            }).catch((error) => setToast(t(`保存标题失败，原标题保留：${error instanceof Error ? error.message : String(error)}`)));
          }}>{t("确认并保存")}</Button>
        </div>
      </>}
    </Dialog>
    <Dialog open={rawText !== null} onOpenChange={(open) => { if (!open) setRawText(null); }} label={rawTextTitle} className="flex max-h-[82vh] w-[min(900px,92vw)] flex-col bg-panel p-4 shadow-xl">
      <div className="mb-3 flex items-center gap-2">
        <h2 className="m-0 text-[15px] font-semibold text-heading">{rawTextTitle}</h2>
        <span className="flex-1" />
        <button type="button" aria-label={t("复制原始回复")} onClick={() => {
          if (!rawText) return;
          void navigator.clipboard.writeText(rawText).then(() => setToast(t("已复制原始回复"))).catch(() => setToast(t("复制失败")));
        }} className="rounded-lg px-3 py-1.5 text-[12.5px] text-fg-2 hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand">{t("复制")}</button>
        <button type="button" aria-label={t("关闭原始文本")} onClick={() => setRawText(null)} className="grid size-8 place-items-center rounded-lg hover:bg-hover focus-visible:outline focus-visible:outline-2 focus-visible:outline-brand"><X size={16} /></button>
      </div>
      <pre className="m-0 min-h-0 flex-1 overflow-auto overscroll-contain whitespace-pre-wrap break-words rounded-xl bg-sunken p-3 font-mono text-[12px] leading-relaxed text-fg" tabIndex={0}>{rawText}</pre>
    </Dialog>
    <Dialog open={Boolean(handoffDraft) || handoffBusy} onOpenChange={(open) => { if (!open && !handoffBusy) { setHandoffDraft(''); setHandoffSource(''); } }} label={t("预览任务交接摘要")} className="flex max-h-[88vh] w-[min(900px,92vw)] flex-col bg-panel p-5 shadow-xl">
      <div className="flex items-center gap-2"><h2 className="m-0 text-[16px] font-semibold text-heading">{t(`交接摘要`)}</h2><span className="flex-1" /><button type="button" onClick={() => { setHandoffDraft(''); setHandoffSource(''); }} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`取消`)}</button></div>
      <p className="my-2 text-[12px] text-fg-3">{t(`摘要由完整会话记录生成，可编辑。新会话会保存原会话引用，摘要会放入新会话输入框供你继续编辑后发送。`)}</p>
      {handoffBusy ? <p role="status" className="m-0 py-8 text-center text-[13px] text-fg-3">{t(`正在整理目标、决策、约束、文件状态和待办…`)}</p> : <textarea aria-label={t("交接摘要预览与编辑")} autoFocus value={handoffDraft} onChange={(event) => setHandoffDraft(event.target.value)} className="min-h-0 flex-1 resize-y rounded-xl border border-line bg-sunken p-3 font-mono text-[12px] leading-relaxed text-fg outline-none focus:border-brand" />}
      {!handoffBusy && <div className="mt-3 flex justify-end gap-2"><Button variant="secondary" onClick={() => { setHandoffDraft(''); setHandoffSource(''); }}>{t(`取消`)}</Button><Button variant="primary" disabled={!handoffDraft.trim()} onClick={() => void createHandoffConversation()}>{t(`创建关联的新会话`)}</Button></div>}
    </Dialog>
    <Dialog open={Boolean(memoryMarkerDrafts?.length)} onOpenChange={(open) => { if (!open && !memoryMarkerSaving) dismissMemoryMarkerReview(); }} label={t("审阅待保存记忆")} className="flex max-h-[86vh] w-[min(720px,92vw)] flex-col bg-panel p-5 shadow-xl">
      <div className="flex items-center gap-2"><h2 className="m-0 text-[16px] font-semibold text-heading">{t(`审阅待保存记忆`)}</h2><span className="flex-1"/><button type="button" disabled={memoryMarkerSaving} onClick={dismissMemoryMarkerReview} className="rounded-lg px-3 py-1.5 text-[12px] text-fg-2 hover:bg-hover">{t(`关闭`)}</button></div>
      <p className="mt-2 mb-3 text-[12px] text-fg-3">{t(`原消息已完整发送，标记内容不会从消息正文移除。检查或编辑后再确认写入记忆库；“仅发送”会放弃保存。`)}</p>
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto overscroll-contain">{memoryMarkerDrafts?.map((item, index) => <section key={index} className="rounded-xl border border-line p-3">
        <label className="mb-1 block text-[11px] text-fg-3" htmlFor={`memory-marker-${index}`}>{t(`记忆内容 ${index + 1}`)}</label>
        <textarea id={`memory-marker-${index}`} value={item.text} onChange={(event) => setMemoryMarkerDrafts((current) => current?.map((row, rowIndex) => rowIndex === index ? { ...row, text: event.target.value } : row) ?? null)} className="min-h-20 w-full resize-y rounded-lg border border-line bg-sunken p-2 text-[13px] text-fg" />
        <label className="mt-2 flex items-center gap-2 text-[11px] text-fg-3">{t("保存到")}<select aria-label={t(`记忆内容 ${index + 1} 保存页面`)} value={item.path} onChange={(event) => setMemoryMarkerDrafts((current) => current?.map((row, rowIndex) => rowIndex === index ? { ...row, path: event.target.value } : row) ?? null)} className="rounded-md border border-line bg-panel px-2 py-1 text-fg"><option value={t("我.md")}>{t(`关于我`)}</option><option value={t("现状.md")}>{t(`当前情况`)}</option><option value={t("它自己.md")}>{t(`Atlas 的记录`)}</option></select></label>
      </section>)}</div>
      <p className="mt-3 mb-0 text-[11px] text-fg-3">{t(`语法：单行 \`# 记忆内容\` 或 \`#记住：记忆内容\`；后续非空行属于同一条，空行开始新段。代码围栏中的 # 不触发；行首写 \`\#\` 表示普通文本。`)}</p>
      <div className="mt-4 flex justify-end gap-2"><Button variant="ghost" disabled={memoryMarkerSaving} onClick={dismissMemoryMarkerReview}>{t(`仅发送，不保存`)}</Button><Button variant="primary" disabled={memoryMarkerSaving || !memoryMarkerDrafts?.length || memoryMarkerDrafts.some((item) => !item.text.trim())} onClick={() => void saveMemoryMarkerDrafts()}>{memoryMarkerSaving ? t("正在保存…") : t("确认保存记忆")}</Button></div>
    </Dialog>
    {(side.open || sideChatWindow) && <ErrorBoundary label={t("侧边对话")} compact><Suspense fallback={<BlockLoading label={t("侧边对话")} variant="overlay" />}><SideChat open onClose={() => { setSide({ open: false }); if (sideChatWindow) window.close(); }} conversationId={side.blank ? undefined : activeConversation?.id} blank={side.blank || (!activeConversation && !sideChatWindow)} sourceContext={activeMessages.map((message) => `${message.role}: ${message.content}`).join('\n\n').slice(-200_000)} model={store.model} initialQuestion={side.question || sideChatQuestion} /></Suspense></ErrorBoundary>}
    <Dialog open={schedulePromptOpen} onOpenChange={setSchedulePromptOpen} label={t("安排插话")} className="w-[min(480px,92vw)] bg-panel p-5 shadow-xl">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`这条消息怎么交给正在运行的任务？`)}</h2>
      <p className="mt-2 mb-4 text-[13px] text-fg-3">{t(`Atlas 会按文本初步识别意图；请确认执行时机。${/(刚才|上一步|改成|修改|更正|补充|不要|改为)/.test(input) ? '这句话看起来像对当前任务的修正。' : '这句话看起来可能是一个后续任务。'}`)}</p>
      <div className="grid gap-2">
        <Button variant="secondary" onClick={() => { scheduleBypass.current = true; setSchedulePromptOpen(false); void submit(false); }}>{t(`当前步骤完成后排队`)}</Button>
        <Button variant="primary" onClick={() => { scheduleBypass.current = true; setSchedulePromptOpen(false); void submit(false, true); }}>{t(`停止当前运行，优先处理这条`)}</Button>
        <Button variant="ghost" onClick={() => setSchedulePromptOpen(false)}>{t(`继续编辑`)}</Button>
      </div>
    </Dialog>
    {ultraplan && <ErrorBoundary label={t("高级计划")} compact><Suspense fallback={<BlockLoading label={t("高级计划")} variant="overlay" />}><UltraplanPanel open goal={ultraplan.goal}
      apiBaseUrl={store.apiBaseUrl} workspace={ultraplan.workspace}
      conversationId={ultraplan.conversationId} model={store.model} onClose={() => setUltraplan(null)} onToast={notify}
      onOpenArtifact={(path, title) => { setUltraplanArtifact({ id: `ultraplan-${path}`, runId: '', type: 'file', name: `高级计划：${ultraplan.title}`, path, summary: title, createdAt: new Date().toISOString() }); setInspectorOpen(true); setInspectorTab('artifacts'); }} /></Suspense></ErrorBoundary>}

    <Dialog open={scrollSpeedOpen} onOpenChange={setScrollSpeedOpen} label={t("滚轮速度调节")} className="w-[min(480px,92vw)] bg-panel p-5 shadow-xl">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`对话滚轮速度`)}</h2>
      <p className="mt-2 text-[12.5px] text-fg-3">{t(`只影响会话对话区域。拖动滑块时可立即滚动对话预览；触控板和水平滚动保持原有手感。`)}</p>
      <label className="grid gap-2 text-[12px] text-fg-2">{t("速度：")}{scrollSpeed.toFixed(2)}×
        <input aria-label={t("对话滚轮速度")} type="range" min="0.25" max="3" step="0.05" value={scrollSpeed} onChange={(event) => {
          const value = Number(event.target.value); setScrollSpeed(value); setPref('scroll-speed', String(value));
          window.dispatchEvent(new CustomEvent('atlas:scroll-speed', { detail: value }));
        }} />
      </label>
      <div className="mt-4 flex justify-between gap-2"><Button variant="ghost" onClick={() => {
        setScrollSpeed(1); setPref('scroll-speed', '1'); window.dispatchEvent(new CustomEvent('atlas:scroll-speed', { detail: 1 }));
      }}>{t("恢复默认")}</Button><Button variant="primary" onClick={() => setScrollSpeedOpen(false)}>{t(`完成`)}</Button></div>
    </Dialog>
    <Dialog open={windowTitleOpen} onOpenChange={setWindowTitleOpen} label={t("窗口标题信息选择")} className="w-[min(520px,92vw)] bg-panel p-5 shadow-xl">
      <h2 className="m-0 text-[16px] font-semibold text-heading">{t(`窗口标题显示内容`)}</h2>
      <p className="mt-2 text-[12.5px] text-fg-3">{t(`标题会立即同步到 Atlas 窗口和任务栏，最长 160 个字符。未选择工作区时该部分会自动略过。`)}</p>
      <div className="mt-4 grid gap-2">
        {([
          ['conversation', '会话标题'], ['model', '当前模型'], ['workspace', '工作目录'], ['status', '运行状态'],
        ] as Array<[WindowTitleField, string]>).map(([field, label]) => <label key={field} className="flex items-center gap-2 rounded-lg border border-line bg-sunken px-3 py-2 text-[13px] text-fg-2">
          <input type="checkbox" checked={windowTitleFields.includes(field)} onChange={(event) => updateWindowTitleFields(event.target.checked ? [...windowTitleFields, field] : windowTitleFields.filter((item) => item !== field))} />
          {label}
        </label>)}
      </div>
      <div className="mt-4 flex justify-between gap-2"><Button variant="ghost" onClick={() => updateWindowTitleFields([...DEFAULT_WINDOW_TITLE_FIELDS])}>{t(`恢复默认`)}</Button><Button variant="primary" onClick={() => setWindowTitleOpen(false)}>{t(`完成`)}</Button></div>
    </Dialog>
    {fileRewindTarget && <Suspense fallback={null}><ConversationRewindDialog key={fileRewindTarget.conversationId + ':' + fileRewindTarget.messageId}
      apiBaseUrl={store.apiBaseUrl} conversationId={fileRewindTarget.conversationId} messageId={fileRewindTarget.messageId}
      onConfirm={() => performRewind(fileRewindTarget.conversationId, fileRewindTarget.messageId, true)}
      onClose={() => setFileRewindTarget(null)} /></Suspense>}
    {recapViewerOpen && <div role="dialog" aria-modal="true" aria-label={t("最近自动回顾")} className="fixed inset-0 z-[90] grid place-items-center bg-black/40 p-4" onMouseDown={(event) => { if (event.target === event.currentTarget) setRecapViewerOpen(false); }}><section className="card-surface flex max-h-[75vh] w-full max-w-2xl flex-col gap-3 rounded-2xl p-5 shadow-xl"><header className="flex items-center gap-2"><h2 className="m-0 flex-1 text-[16px] font-semibold text-heading">{t(`最近自动回顾 · ${activeConversation?.title ?? '当前会话'}`)}</h2><button type="button" aria-label={t("关闭最近回顾")} className="btn ghost" onClick={() => setRecapViewerOpen(false)}>{t(`关闭`)}</button></header><div className="min-h-0 flex-1 space-y-3 overflow-auto overscroll-contain">{recentRecaps.map((recap) => <article key={recap.run_id} className="rounded-xl border border-line bg-sunken p-3"><div className="mb-2 flex items-center gap-2 text-[11px] text-fg-3"><span>{t(`运行 ${recap.run_id.slice(0, 8)}`)}</span><time>{new Date(recap.created_at).toLocaleString()}</time></div><div className="whitespace-pre-wrap text-[12.5px] leading-relaxed text-fg-2">{recap.summary}</div></article>)}{!recentRecaps.length && <p role="status" className="m-0 p-6 text-center text-[12px] text-fg-3">{t(`这个会话还没有自动回顾。可在外观与语音设置中开启“每轮自动回顾”。`)}</p>}</div></section></div>}

    {view !== 'chat' && view !== 'home' && <ErrorBoundary label={t("专家模式")} compact><Suspense fallback={<BlockLoading label={t("专家模式")} />}><ExpertModeBadge apiBaseUrl={store.apiBaseUrl} onOpen={() => setSheet('expert')} /></Suspense></ErrorBoundary>}
    <ErrorBoundary label={t("模型建议")} compact><Suspense fallback={<BlockLoading label={t("模型建议")} />}><SettingsProposalCards apiBaseUrl={store.apiBaseUrl} onModel={(model) => void store.selectModel(model)} onToast={notify} currentModel={store.model} modelName={(id) => store.models.find((model) => model.id === id)?.name ?? id} /></Suspense></ErrorBoundary>
    <SlotOutlet name={BUILTIN_DIAGNOSTICS_SLOT} props={{ apiBaseUrl: store.apiBaseUrl }} />
    {screenRecorderOpen && <ErrorBoundary label={t("录屏")} compact><Suspense fallback={<BlockLoading label={t("录屏")} variant="overlay" />}><ScreenRecorderDialog open onClose={() => setScreenRecorderOpen(false)} onToast={notify} onAttach={(file) => setFiles((current) => [...current, file])} /></Suspense></ErrorBoundary>}
    <Toaster items={toasts.items} onDismiss={toasts.dismiss} />
  </TooltipProvider></AnnotatedImageAttachProvider>;
}

/**
 * Root wrapper: everything renders inside one boundary, so an unexpected render
 * error shows a recoverable card instead of a white screen. `App` stays the
 * default export (and the only importer, main.tsx, is untouched).
 */
function AppRoot() {
  return (
    <ErrorBoundary label={t("应用")} className="grid h-full place-items-center p-6">
      <AppContent />
    </ErrorBoundary>
  );
}

// B-F03-RENDER-02: the application root is a single/root-scoped slot. App renders
// only the outlet; the built-in shell occupies it. A second, different registration
// into "app.root" is rejected by SlotRegistry instead of silently shadowing Atlas.
installBuiltinSlots();
declareSlot('app.root', { kind: 'single', scope: 'root', description: t("Atlas 应用根（唯一 root 槽）") });
registerSlot('app.root', { id: 'atlas.app-root', component: AppRoot });

export default function App() {
  return <SlotOutlet name="app.root" />;
}

function TranscriptDialog({ conversationId, messages, events, onClose }: {
  conversationId: string;
  messages: HistoryMessage[]; events: Array<{ type: string; timestamp?: string; data: Record<string, unknown> }>;
  onClose: () => void;
}) {
  const [query, setQuery] = useState('');
  const [allMessages, setAllMessages] = useState(messages);
  const [loading, setLoading] = useState(false);
  useEffect(() => registerEscapeHandler('app:transcript', ESCAPE_PRIORITY.overlay, onClose), [onClose]);
  useEffect(() => {
    if (!conversationId) return;
    let stale = false;
    void (async () => {
      setLoading(true);
      const pages: HistoryMessage[][] = [];
      let beforeId: string | undefined;
      while (true) {
        const page = await backend.getMessages(conversationId, { limit: 1000, ...(beforeId ? { beforeId } : {}) });
        if (stale) return;
        if (!page.length) break;
        pages.unshift(page);
        if (page.length < 1000) break;
        const nextBeforeId = String(page[0]?.id ?? '');
        if (!nextBeforeId || nextBeforeId === beforeId) break;
        beforeId = nextBeforeId;
      }
      setAllMessages(pages.flat());
      setLoading(false);
    })().catch(() => { if (!stale) { setAllMessages(messages); setLoading(false); } });
    return () => { stale = true; };
  }, [conversationId]);
  const text = useMemo(() => [
    ...allMessages.map((item) => `[${item.role}] ${item.content}`),
    ...events.map((event) => `[${event.timestamp ?? ''}] ${event.type}\n${JSON.stringify(event.data, null, 2)}`),
  ].join('\n\n'), [allMessages, events]);
  const filtered = useMemo(() => query.trim() ? text.split(/\n\n/).filter((line) => line.toLocaleLowerCase().includes(query.trim().toLocaleLowerCase())).join('\n\n') : text, [query, text]);
  return <div role="dialog" aria-modal="true" aria-label={t("完整对话记录")} className="fixed inset-0 z-[100] flex flex-col bg-panel p-4 text-fg">
    <div className="flex items-center gap-2 border-b border-line pb-3"><h2 className="m-0 text-[15px] font-semibold">{t(`完整对话记录`)}</h2><span className="text-[12px] text-fg-3">{loading ? t("正在读取完整历史…") : t(`${allMessages.length} 条消息 · ${events.length} 个运行事件`)}</span><span className="flex-1" /><button type="button" onClick={() => void navigator.clipboard.writeText(filtered)} className="rounded-lg px-3 py-1.5 text-[12px] hover:bg-hover">{t(`复制文本`)}</button><button type="button" aria-label={t("关闭完整对话记录")} onClick={onClose} className="rounded-lg px-3 py-1.5 text-[12px] hover:bg-hover">{t(`关闭`)}</button></div>
    <input autoFocus value={query} onChange={(event) => setQuery(event.target.value)} placeholder={t("搜索全部对话记录…")} aria-label={t("搜索完整对话记录")} className="my-3 h-9 rounded-lg border border-line bg-sunken px-3 text-[13px] outline-none focus:border-brand" />
    <pre className="m-0 min-h-0 flex-1 overflow-auto overscroll-contain whitespace-pre-wrap break-words rounded-xl bg-code p-4 font-mono text-[12px] leading-5 text-fg-2">{filtered || t("没有匹配的记录")}</pre>
    <span className="pt-2 text-[11px] text-fg-3">{t(`Ctrl+T 关闭 · Esc 关闭`)}</span>
  </div>;
}

function MessageAction({ label, onClick, children }: { label: string; onClick: () => void; children: React.ReactNode }) {
  return <Tip label={label}><button aria-label={label} onClick={onClick} className="grid size-7 place-items-center rounded-lg text-fg-3 hover:bg-hover hover:text-fg">{children}</button></Tip>;
}
