import path from 'node:path';
import type { BrowserWindowConstructorOptions, NativeImage, WebPreferences } from 'electron';
import { rendererFileUrl, resolveRendererEntry } from './sideChatUrl.js';

/**
 * 窗口生命周期所有权、尺寸/样式常量与 webPreferences 基准。
 *
 * electron.ts 里 7 处 `new BrowserWindow({...})` 各自重复了 `contextIsolation / nodeIntegration /
 * sandbox / preload` 与窗口尺寸，主窗、会话窗口、旁聊、三个辅助面板之间只要有一处漏写
 * `sandbox: true` 就是安全回退；而 `backgroundColor` 每处硬编码一次，主题换色容易漏改。
 * 这里把「数据」（spec）与「创建」（注入的构造器）分开，因此可脱离 Electron 单测：
 * - {@link baseWebPreferences} 是唯一的安全基准，任何窗口都必须经过它；
 * - {@link WindowRegistry} 用 key 表达所有权（main / conversation:<id> / side-chat:<id>），
 *   第二实例按 `conversationIds()` 精准聚焦拥有该会话的窗口；
 * - `closed` 清理在注册时自动绑定，窗口销毁后查询立即失效（不再返回 isDestroyed 的僵尸）。
 */

/**
 * 窗口底色。主进程创建窗口时还读不到渲染层的 CSS 变量，这里必须与
 * `src/renderer/styles/app.css` 的浅色外壳（`--bg`/`--panel-bg` 家族）保持一致；
 * 这是唯一允许出现在主进程的"颜色常量"，不要在其他窗口里再新造色值。
 */
export const ATLAS_WINDOW_BACKGROUND = '#faf9f6';
/** 编译后 preload 相对主进程目录的位置（dist-electron/main → dist-electron/preload）。 */
export const ATLAS_PRELOAD_RELATIVE = '../preload/index.cjs';

/** 主进程目录下的 preload 绝对路径（所有窗口共用同一份 preload 门面）。 */
export function preloadPathFor(mainDir: string): string {
  return path.join(mainDir, ATLAS_PRELOAD_RELATIVE);
}

export interface BaseWebPreferencesOptions {
  preload?: string;
  /** 仅主窗/会话窗口/旁聊需要内嵌浏览器面板。 */
  webviewTag?: boolean;
  /** 显式覆盖节流（语音 HUD 需要后台也跑动画）。 */
  backgroundThrottling?: boolean;
}

/**
 * 所有窗口共用的 webPreferences 基准：隔离上下文、禁 Node、开沙箱。
 * 任何窗口都不得绕过这三项；需要的差异只能通过参数追加。
 */
export function baseWebPreferences(options: BaseWebPreferencesOptions = {}): WebPreferences {
  return {
    ...(options.preload ? { preload: options.preload } : {}),
    contextIsolation: true,
    nodeIntegration: false,
    sandbox: true,
    ...(options.webviewTag ? { webviewTag: true } : {}),
    ...(options.backgroundThrottling !== undefined ? { backgroundThrottling: options.backgroundThrottling } : {}),
  };
}

export interface WindowSpec {
  width: number;
  height: number;
  minWidth?: number;
  minHeight?: number;
  maxWidth?: number;
  maxHeight?: number;
  title?: string;
  frame?: boolean;
  transparent?: boolean;
  resizable?: boolean;
  movable?: boolean;
  skipTaskbar?: boolean;
  alwaysOnTop?: boolean;
  focusable?: boolean;
  hasShadow?: boolean;
  /** 内嵌 <webview> 的全尺寸窗口（主窗/会话/旁聊）。 */
  webviewTag?: boolean;
  /** 跟随 GUI_HIDDEN 自动化开关：隐藏运行时禁止后台节流。 */
  followGuiVisibility?: boolean;
  /** 显式节流值；与 followGuiVisibility 二选一。 */
  backgroundThrottling?: boolean;
}

/** 会话窗口（每个会话一窗，复用而非重造）。 */
export const CONVERSATION_WINDOW_SPEC: WindowSpec = {
  width: 1180, height: 820, minWidth: 760, minHeight: 560,
  title: 'Atlas · 对话', webviewTag: true, followGuiVisibility: true,
};

/** 旁聊窗口（旁聊白屏回归的尺寸/样式基准）。 */
export const SIDE_CHAT_WINDOW_SPEC: WindowSpec = {
  width: 720, height: 680, minWidth: 480, minHeight: 420,
  title: 'Atlas · 旁聊', webviewTag: true, followGuiVisibility: true,
};

/** 随手写浮窗：无边框、置顶、不进任务栏。 */
export const FLOATING_COMPOSER_WINDOW_SPEC: WindowSpec = {
  width: 580, height: 440, minWidth: 360, minHeight: 296, maxWidth: 900, maxHeight: 900,
  frame: false, resizable: true, skipTaskbar: true, alwaysOnTop: true,
};

/** 桌宠浮层：透明、无阴影、不可缩放。 */
export const PET_OVERLAY_WINDOW_SPEC: WindowSpec = {
  width: 166, height: 174, frame: false, transparent: true, resizable: false,
  movable: true, skipTaskbar: true, alwaysOnTop: true, hasShadow: false,
};

/** 任务 HUD：屏幕右上角常驻的 82px 条。 */
export const TASK_HUD_WINDOW_SPEC: WindowSpec = {
  width: 440, height: 82, frame: false, transparent: true, resizable: false,
  movable: true, focusable: true, skipTaskbar: true, alwaysOnTop: true, hasShadow: false,
};

/** 语音 HUD：录音期间必须持续更新电平，显式关闭节流。 */
export const VOICE_HUD_WINDOW_SPEC: WindowSpec = {
  width: 440, height: 94, frame: false, transparent: true, resizable: false,
  movable: true, focusable: true, skipTaskbar: true, alwaysOnTop: true, hasShadow: false,
  backgroundThrottling: false,
};

/** 主窗最小尺寸（页面布局在 1050×680 以下会被裁切）。 */
export const MAIN_WINDOW_MIN_SIZE = { minWidth: 1050, minHeight: 680 } as const;

export interface WindowShapeOptions {
  width: number;
  height: number;
  minWidth?: number;
  minHeight?: number;
  maxWidth?: number;
  maxHeight?: number;
  title?: string;
  frame?: boolean;
  transparent?: boolean;
  resizable?: boolean;
  movable?: boolean;
  skipTaskbar?: boolean;
  alwaysOnTop?: boolean;
  focusable?: boolean;
  hasShadow?: boolean;
}

/** spec 的布局部分 → BrowserWindow 构造参数（不含 webPreferences，避免误传）。 */
export function windowShapeOptions(spec: WindowSpec): WindowShapeOptions {
  const options: WindowShapeOptions = { width: spec.width, height: spec.height };
  if (spec.minWidth !== undefined) options.minWidth = spec.minWidth;
  if (spec.minHeight !== undefined) options.minHeight = spec.minHeight;
  if (spec.maxWidth !== undefined) options.maxWidth = spec.maxWidth;
  if (spec.maxHeight !== undefined) options.maxHeight = spec.maxHeight;
  if (spec.title !== undefined) options.title = spec.title;
  if (spec.frame !== undefined) options.frame = spec.frame;
  if (spec.transparent !== undefined) options.transparent = spec.transparent;
  if (spec.resizable !== undefined) options.resizable = spec.resizable;
  if (spec.movable !== undefined) options.movable = spec.movable;
  if (spec.skipTaskbar !== undefined) options.skipTaskbar = spec.skipTaskbar;
  if (spec.alwaysOnTop !== undefined) options.alwaysOnTop = spec.alwaysOnTop;
  if (spec.focusable !== undefined) options.focusable = spec.focusable;
  if (spec.hasShadow !== undefined) options.hasShadow = spec.hasShadow;
  return options;
}

export interface WindowOptionsForSpecOptions {
  spec: WindowSpec;
  mainDir: string;
  guiHidden?: boolean;
  /** 覆盖 preload（默认 mainDir 推导）。 */
  preloadPath?: string;
}

/** 辅助窗口的完整构造参数：spec + 统一底色 + 安全基准 webPreferences。 */
export function windowOptionsForSpec(options: WindowOptionsForSpecOptions): BrowserWindowConstructorOptions {
  const { spec } = options;
  return {
    ...windowShapeOptions(spec),
    show: false,
    backgroundColor: ATLAS_WINDOW_BACKGROUND,
    webPreferences: baseWebPreferences({
      preload: options.preloadPath ?? preloadPathFor(options.mainDir),
      ...(spec.webviewTag ? { webviewTag: true } : {}),
      ...(spec.followGuiVisibility
        ? { backgroundThrottling: !options.guiHidden }
        : spec.backgroundThrottling !== undefined
          ? { backgroundThrottling: spec.backgroundThrottling }
          : {}),
    }),
  };
}

export interface MainWindowOptionsOptions {
  bounds: { x: number; y: number; width: number; height: number };
  mainDir: string;
  guiHidden?: boolean;
  icon?: NativeImage | string;
}

/** 主窗构造参数：保留动态 bounds/图标与隐藏式标题栏，其余走同一基准。 */
export function mainWindowOptions(options: MainWindowOptionsOptions): BrowserWindowConstructorOptions {
  return {
    ...options.bounds,
    ...MAIN_WINDOW_MIN_SIZE,
    backgroundColor: ATLAS_WINDOW_BACKGROUND,
    title: 'Atlas · Agent Workspace',
    ...(options.icon !== undefined ? { icon: options.icon } : {}),
    titleBarStyle: 'hidden',
    show: false,
    trafficLightPosition: { x: 14, y: 13 },
    webPreferences: baseWebPreferences({
      preload: preloadPathFor(options.mainDir),
      webviewTag: true,
      backgroundThrottling: !options.guiHidden,
    }),
  };
}

export interface AuxiliaryPageTarget {
  kind: 'dev' | 'file';
  url: string;
  /** `kind === 'file'` 时的页面绝对路径。 */
  pagePath?: string;
  entryResolved: boolean;
}

export interface AuxiliaryPageOptions {
  /** 编译后主进程目录（electron.ts 的 `here`）。 */
  mainDir: string;
  /** 页面文件名，例如 `task-hud.html`、`voice-hud.html`。 */
  page: string;
  devServerUrl?: string;
  query?: string;
  hash?: string;
  rendererDir?: string;
  /** 入口存在性探测；与旁聊共用同一份 renderer 入口解析。 */
  exists?: (candidate: string) => boolean;
}

/**
 * 任意辅助页面的 load 目标：开发走 Vite，打包走「真实 renderer 入口同目录」的文件 URL。
 * 与旁聊共用 {@link resolveRendererEntry}，因此不会再出现某个窗口单独写死旧路径。
 */
export function auxiliaryPageTarget(options: AuxiliaryPageOptions): AuxiliaryPageTarget {
  const devUrl = options.devServerUrl?.replace(/\/$/, '');
  if (devUrl) {
    const search = options.query ? `?${options.query.replace(/^\?/, '')}` : '';
    const hash = options.hash ? `#${options.hash.replace(/^#/, '')}` : '';
    return { kind: 'dev', url: `${devUrl}/${options.page}${search}${hash}`, entryResolved: true };
  }
  const entry = resolveRendererEntry({
    mainDir: options.mainDir,
    ...(options.rendererDir ? { rendererDir: options.rendererDir } : {}),
    exists: options.exists ?? (() => true),
  });
  const pagePath = path.join(path.dirname(entry.entry), options.page);
  return {
    kind: 'file',
    url: rendererFileUrl(pagePath, options.query, options.hash),
    pagePath,
    entryResolved: entry.resolved,
  };
}

/** 注册表只需要窗口的两个能力：closed 事件与销毁状态（便于假窗口单测）。 */
export interface ManagedWindow {
  on(event: 'closed', listener: () => void): unknown;
  isDestroyed(): boolean;
}

export const MAIN_WINDOW_KEY = 'main';
export const conversationWindowKey = (conversationId: string): string => `conversation:${conversationId}`;
export const sideChatWindowKey = (conversationId: string): string => `side-chat:${conversationId}`;
export const auxiliaryWindowKey = (page: string): string => `auxiliary:${page}`;

const CONVERSATION_KEY_PREFIX = 'conversation:';

/**
 * 窗口所有权表：key 决定所有权，`closed` 时自动注销（并校验同一实例，防止
 * "旧窗口关闭把新窗口的登记删掉"）。会话窗口 key 形如 `conversation:<id>`，
 * 第二实例路由直接用 {@link WindowRegistry.conversationIds} 判断目标窗口是否存在。
 */
export class WindowRegistry<W extends ManagedWindow> {
  private readonly windows = new Map<string, W>();

  /** 取仍然存活的窗口；已销毁的登记会被顺手清掉。 */
  get(key: string): W | undefined {
    const win = this.windows.get(key);
    if (!win) return undefined;
    if (win.isDestroyed()) {
      this.windows.delete(key);
      return undefined;
    }
    return win;
  }

  has(key: string): boolean {
    return this.get(key) !== undefined;
  }

  /** 登记并绑定 closed 清理；同一 key 的新窗口替换旧登记。 */
  set(key: string, win: W): W {
    this.windows.set(key, win);
    win.on('closed', () => this.delete(key, win));
    return win;
  }

  /** 仅当登记的还是这个实例时才删除（避免误删替换后的新窗口）。 */
  delete(key: string, win?: W): boolean {
    const current = this.windows.get(key);
    if (!current) return false;
    if (win !== undefined && current !== win) return false;
    return this.windows.delete(key);
  }

  values(): W[] {
    return [...this.windows.values()].filter((win) => !win.isDestroyed());
  }

  entries(): Array<[string, W]> {
    return [...this.windows.entries()].filter(([, win]) => !win.isDestroyed());
  }

  keys(): string[] {
    return this.entries().map(([key]) => key);
  }

  /** 当前拥有窗口的会话 ID（second-instance 所有权路由的输入）。 */
  conversationIds(): Set<string> {
    return new Set(this.keys()
      .filter((key) => key.startsWith(CONVERSATION_KEY_PREFIX))
      .map((key) => key.slice(CONVERSATION_KEY_PREFIX.length)));
  }

  /** 清空登记（不销毁窗口：销毁由各自生命周期负责）。 */
  clear(): void {
    this.windows.clear();
  }
}

export interface AuxiliaryWindowRequest {
  /** 窗口规格（尺寸/边框/置顶等）。 */
  spec: WindowSpec;
  /** 编译后主进程目录。 */
  mainDir: string;
  /** 页面文件名；旁聊请直接用 `sideChatUrl.buildSideChatLoadTarget`。 */
  page: string;
  devServerUrl?: string;
  query?: string;
  hash?: string;
  guiHidden?: boolean;
  preloadPath?: string;
  rendererDir?: string;
  exists?: (candidate: string) => boolean;
}

export interface AuxiliaryWindowLike extends ManagedWindow {
  loadURL(url: string): unknown;
}

export interface CreatedAuxiliaryWindow<W> {
  window: W;
  target: AuxiliaryPageTarget;
  options: BrowserWindowConstructorOptions;
}

/**
 * 构造并加载一个辅助窗口：构造器由调用方注入（测试用假窗口，生产传 BrowserWindow），
 * 加载统一走 loadURL(辅助页 URL) —— 不再出现 `loadFile('../renderer/...')` 这类白屏分支。
 * 返回 window/target/options，便于调用方继续绑定标题栏外观或就绪事件。
 */
export function createAuxiliaryWindow<W extends AuxiliaryWindowLike>(
  request: AuxiliaryWindowRequest,
  create: (options: BrowserWindowConstructorOptions) => W,
): CreatedAuxiliaryWindow<W> {
  const target = auxiliaryPageTarget({
    mainDir: request.mainDir,
    page: request.page,
    ...(request.devServerUrl ? { devServerUrl: request.devServerUrl } : {}),
    ...(request.query ? { query: request.query } : {}),
    ...(request.hash ? { hash: request.hash } : {}),
    ...(request.rendererDir ? { rendererDir: request.rendererDir } : {}),
    ...(request.exists ? { exists: request.exists } : {}),
  });
  const options = windowOptionsForSpec({
    spec: request.spec,
    mainDir: request.mainDir,
    ...(request.guiHidden !== undefined ? { guiHidden: request.guiHidden } : {}),
    ...(request.preloadPath ? { preloadPath: request.preloadPath } : {}),
  });
  const window = create(options);
  void window.loadURL(target.url);
  return { window, target, options };
}