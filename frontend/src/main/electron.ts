import './stdoutSafety.js';
import { app, BrowserWindow, clipboard, contentTracing, desktopCapturer, dialog, globalShortcut, ipcMain, Menu, nativeImage, powerSaveBlocker, protocol, screen, session, shell, systemPreferences, Tray, webContents } from 'electron';
import { randomBytes, randomUUID } from 'node:crypto';
import { spawn, spawnSync } from 'node:child_process';
import { appendFileSync, chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { readFile } from 'node:fs/promises';
import { setImmediate } from 'node:timers';
import path from 'node:path';
import { injectBackendPort } from './backendPort.js';
import { createDesktopLogger, desktopLogPath, type DesktopLogger } from './logger.js';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { ensureBackendRunning, readRunningBackendPidAsync, shouldRetryBackendStartup, stopManagedBackend, terminateBackendPid } from './backendProcess.js';
import { checkSourceUpdate, launchSourceUpdater, sourceRoot } from './sourceUpdate.js';
import { buildSideChatLoadTarget } from './lifecycle/sideChatUrl.js';
import { createExpectedExitStore, installCrashForensics, type ExpectedExitReason } from './lifecycle/crashForensics.js';
import { createQuitFinalization } from './lifecycle/quitFinalization.js';
import { createStreamThrottle } from './lifecycle/streamThrottle.js';
import { shouldAllowWindowFocus, shouldRetryWithSoftwareRendering } from './lifecycle/windowsRuntimeGuard.js';
import { expandWindowsEnvRefs, readWindowsUserEnvVar } from './lifecycle/windowsUserEnv.js';
import { DeepLinkQueue, findDeepLinkArgument, parseDeepLinkIntent } from './lifecycle/deepLinkQueue.js';
import { claimSingleInstance } from './lifecycle/singleInstance.js';
import { createNodeDataRootDeps, switchDataRoot } from './lifecycle/dataRootSwitch.js';
import {
  CONVERSATION_WINDOW_SPEC,
  SIDE_CHAT_WINDOW_SPEC,
  WindowRegistry,
  conversationWindowKey,
  mainWindowOptions,
  windowOptionsForSpec,
} from './lifecycle/windowManager.js';
import { PermissionGate, ShortcutRegistry, TrayController, type ShortcutRegistrationResult, type TrayMenuItemTemplate, type TrayView } from './systemTray/index.js';
import {
  appSenderPolicy,
  appWindowNavigationPolicy,
  applyDesktopNetworkPolicy,
  assertTrustedAppSender as assertTrustedSenderEvent,
  attachWindowNavigationGuard,
  auxiliaryWindowNavigationPolicy,
  createAppTrustPolicy,
  createBackendTokenGuard,
  installWebviewPolicy,
  isRunnablePath,
  isTrustedAppUrl,
  isTrustedAuxiliaryPageUrl,
  isTrustedSenderEvent,
  type IpcSenderPolicy,
} from './securityBridge/index.js';
import {
  EmbeddedBrowserPermissionPolicy,
  isEmbeddedBrowserPermission,
  normalizeSitePermissionOrigin,
} from './embeddedBrowserPermissionPolicy.js';
import { createElectronBrowserHost, registerBrowserCdpIpc, registerBrowserHostIpc } from './browserHostElectron.js';
import { browserTabResidencyRegistry } from './browserTabResidency.js';
import type { BrowserHost } from './browserHost.js';
import { checkReleaseUpdate, createUpdateLifecycleStore, downloadVerifiedInstaller, launchVerifiedInstaller, setReleasePreference } from './releaseUpdate.js';
import { DesktopUpdateCoordinator } from './updateCoordinator.js';
import { clipboardImageLimits, readClipboardImage, readWslWindowsClipboardImage, wslPathToWindowsPath } from './clipboardImage.js';
import { disposeCuaOverlay, hideCuaOverlay, setCuaFocusHandler, showCuaOverlay } from './cuaOverlay.js';
import { disposeResourceManagerWindow, openResourceManagerWindow } from './resourceManagerWindow.js';
import { projectAppMetrics } from './appMetrics.js';
import { readHostDeviceInfo } from './deviceInfo.js';
import { FileDragGrants, validateDroppedPaths } from './fileDrag.js';
import { OwnerScopedFileActions } from './fileActions/index.js';
import { initialUpdateChannelState, packagedUpdateChannel, isUpdateChannel } from './updateChannel.js';
import { applyTitlebarAppearance, bindTitlebarAppearance, isTitlebarColor, resolveTitlebarAppearance, TITLEBAR_HEIGHT } from './titlebar.js';
import { assertReleaseIntegrity } from './releaseIntegrity.js';
import {
  APP_METRICS_CHANNEL,
  BACKEND_LIFECYCLE_CHANNEL,
  BACKEND_STARTUP_CHANNEL,
  BROWSER_HOST_EVENT_CHANNEL,
  CUA_OVERLAY_HIDE_CHANNEL,
  CUA_OVERLAY_SHOW_CHANNEL,
  CUA_FOCUS_SESSION_CHANNEL,
  RESOURCE_MANAGER_OPEN_CHANNEL,
  UPDATE_CHANNEL_CHANGED,
  type AtlasDeepLink,
  type BackendStartupProgress,
  type BackendLifecycleEvent,
  type CaptureWindowOption,
  type CuaOverlayContent,
  type ElectronAppMetric,
  type GlobalShortcutState,
  type PlatformEditorId,
  type PlatformSettingsState,
  type RecentScreenshot,
  type TitlebarAppearance,
  type TitlebarRole,
  type UpdateChannel,
  type UpdateChannelChangeResult,
  type UpdateChannelState,
} from '../shared/ipc.js';

const here = path.dirname(fileURLToPath(import.meta.url));
/** Single renderer-trust authority (PACK-03); every URL/order comparison delegates here. */
const APP_TRUST = createAppTrustPolicy({
  devServerUrl: process.env.VITE_DEV_SERVER_URL,
  rendererRoot: path.resolve(here, '../../dist'),
});
const APP_SENDER_POLICY: IpcSenderPolicy = appSenderPolicy((url) => isTrustedAppUrl(url, APP_TRUST));
const STRICT_APP_SENDER_POLICY: IpcSenderPolicy = appSenderPolicy((url) => isTrustedAppUrl(url, APP_TRUST), { requireContentsUrl: true });
const backendTokenGuard = createBackendTokenGuard();
if (process.env.ATLAS_DESKTOP_USER_DATA_DIR) {
  app.setPath('userData', path.resolve(process.env.ATLAS_DESKTOP_USER_DATA_DIR));
}
process.env.ATLAS_LOG_ROOT ??= app.isPackaged
  ? app.getPath('userData')
  : path.resolve(app.getAppPath(), '..');

// Automation-only: keep BrowserWindows off-screen/hidden so a GUI smoke run
// cannot steal focus from the user. Playwright still drives them over CDP.
const GUI_HIDDEN = process.env.ATLAS_GUI_HIDDEN === '1';
const SOFTWARE_RENDERING_ARG = '--atlas-software-rendering';
let softwareRenderingRetry = process.argv.includes(SOFTWARE_RENDERING_ARG);
if (process.platform === 'win32' && softwareRenderingRetry) app.disableHardwareAcceleration();

/**
 * Safe custom scheme for pdf.js static assets (cMaps and standard fonts).
 *
 * A `file://` renderer cannot XHR its sibling `file://.../dist/pdfjs/*` files,
 * so non-embedded CJK PDFs fell back to system fonts and rendered wrong glyphs.
 * Serving the same directory over a registered protocol fixes that without
 * opening the whole filesystem: the handler only resolves inside
 * `<app>/dist/pdfjs`, rejects traversal/symlink escapes, and only serves the
 * asset extensions pdf.js asks for.
 */
const PDF_ASSET_SCHEME = 'atlas-asset';
const PDF_ASSET_HOST = 'pdfjs';
const PDF_ASSET_EXTENSIONS = new Map<string, string>([
  ['.bcmap', 'application/octet-stream'],
  ['.bin', 'application/octet-stream'],
  ['.pfb', 'application/x-font-type1'],
  ['.ttf', 'font/ttf'],
  ['.otf', 'font/otf'],
  ['.woff', 'font/woff'],
  ['.woff2', 'font/woff2'],
]);

protocol.registerSchemesAsPrivileged([
  {
    scheme: PDF_ASSET_SCHEME,
    privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true, stream: true },
  },
]);

function pdfAssetRoot(): string {
  return path.resolve(app.getAppPath(), 'dist', 'pdfjs');
}

function notFound(): Response {
  return new Response('Not found', { status: 404, headers: { 'content-type': 'text/plain' } });
}

/** Resolve one request path inside the pdfjs root, or null when unsafe. */
function resolvePdfAsset(root: string, requestUrl: string): { file: string; mime: string } | null {
  let parsed: URL;
  try {
    parsed = new URL(requestUrl);
  } catch {
    return null;
  }
  if (parsed.protocol !== `${PDF_ASSET_SCHEME}:`) return null;
  if (parsed.username || parsed.password || parsed.port || parsed.hash) return null;
  if (parsed.hostname && parsed.hostname !== PDF_ASSET_HOST) return null;
  let relative: string;
  try {
    relative = decodeURIComponent(parsed.pathname);
  } catch {
    return null;
  }
  relative = relative.replace(/^[/\\]+/, '');
  if (relative.startsWith(`${PDF_ASSET_HOST}/`)) relative = relative.slice(PDF_ASSET_HOST.length + 1);
  if (!relative || relative.includes('\0') || relative.includes('\\') || relative.split('/').some((part) => part === '..' || part === '.')) {
    return null;
  }
  const extension = path.extname(relative).toLowerCase();
  const mime = PDF_ASSET_EXTENSIONS.get(extension);
  if (!mime) return null;
  const resolved = path.resolve(root, relative);
  const prefix = root.endsWith(path.sep) ? root : `${root}${path.sep}`;
  if (resolved !== root && !resolved.startsWith(prefix)) return null;
  try {
    // A junction/symlink inside dist must not escape the pdfjs root.
    const realRoot = realpathSync(root);
    const realFile = realpathSync(resolved);
    const realPrefix = realRoot.endsWith(path.sep) ? realRoot : `${realRoot}${path.sep}`;
    if (realFile !== realRoot && !realFile.startsWith(realPrefix)) return null;
  } catch {
    return null;
  }
  return { file: resolved, mime };
}

function registerPdfAssetProtocol(): void {
  const root = pdfAssetRoot();
  protocol.handle(PDF_ASSET_SCHEME, async (request) => {
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response('Method not allowed', { status: 405 });
    }
    const asset = resolvePdfAsset(root, request.url);
    if (!asset) return notFound();
    try {
      const data = await readFile(asset.file);
      return new Response(request.method === 'HEAD' ? null : data, {
        status: 200,
        headers: {
          'content-type': asset.mime,
          'content-length': String(data.byteLength),
          'cache-control': 'public, max-age=31536000, immutable',
        },
      });
    } catch {
      return notFound();
    }
  });
}

/**
 * Redirect the renderer's legacy `file://.../dist/pdfjs/...` XHRs to the
 * protocol above. This keeps the existing renderer URL builder working: no
 * renderer change is needed for the custom scheme to take effect.
 */
function installPdfAssetRedirect(target: Electron.Session): void {
  target.webRequest.onBeforeRequest({ urls: ['file://*/*'] }, (details, callback) => {
    if (!details.url.startsWith('file://')) {
      callback({});
      return;
    }
    let parsed: URL;
    try {
      parsed = new URL(details.url);
    } catch {
      callback({});
      return;
    }
    const marker = '/pdfjs/';
    const at = parsed.pathname.indexOf(marker);
    if (at < 0) {
      callback({});
      return;
    }
    let relative: string;
    try {
      relative = decodeURIComponent(parsed.pathname.slice(at + marker.length));
    } catch {
      callback({});
      return;
    }
    if (!relative || relative.includes('\\') || relative.split('/').some((part) => part === '..')) {
      callback({});
      return;
    }
    const encoded = relative.split('/').map((part) => encodeURIComponent(part)).join('/');
    callback({ redirectURL: `${PDF_ASSET_SCHEME}://${PDF_ASSET_HOST}/${encoded}` });
  });
}

/** Window/taskbar icon per UI theme (assets/icon/icon-<theme>.png); the exe icon stays 夜航. */
const THEME_ICONS = new Set(['light', 'aurora', 'dark']);
function themeIcon(theme: string): Electron.NativeImage | undefined {
  if (!THEME_ICONS.has(theme)) return undefined;
  const image = nativeImage.createFromPath(path.join(app.getAppPath(), 'assets', 'icon', `icon-${theme}.png`));
  return image.isEmpty() ? undefined : image;
}
let windowRef: BrowserWindow | null = null;
let petOverlayWindow: BrowserWindow | null = null;
let floatingComposerWindow: BrowserWindow | null = null;
let voiceHudWindow: BrowserWindow | null = null;
let voiceHudRequested = false;
let voiceHudReady = false;
let voiceHudHandoff = 0;
let voiceHudHandoffSequence = 0;
let taskHudWindow: BrowserWindow | null = null;
let taskHudClickThrough = false;
type TaskHudData = { state: 'running' | 'waiting' | 'idle'; summary: string; conversationId: string };
let taskHudData: TaskHudData = { state: 'idle', summary: '', conversationId: '' };
const taskHudDataByWindow = new Map<number, TaskHudData>();
const pendingVoiceHudResults: string[] = [];
const windows = new WindowRegistry<BrowserWindow>();
const sideChatWindows = new Set<BrowserWindow>();
let updateChannelState: UpdateChannelState = { channel: packagedUpdateChannel(app.isPackaged), packagedChannel: packagedUpdateChannel(app.isPackaged), changing: false };
let updateChannelRequests = 0;
type WindowBounds = { x: number; y: number; width: number; height: number };
type PlatformPreferences = { alwaysOnTop: boolean; globalShortcut: string | null; screenshotShortcut: string | null; voiceShortcut: string | null; openAtLogin: boolean; safeModeOnNextStart: boolean; windowBounds?: WindowBounds; updateChannel?: UpdateChannel; updateChannelError?: 'format' };
let platformPreferences: PlatformPreferences = { alwaysOnTop: false, globalShortcut: null, screenshotShortcut: 'Control+Shift+X', voiceShortcut: 'Control+Shift+V', openAtLogin: true, safeModeOnNextStart: false };
let globalShortcutState: GlobalShortcutState = { accelerator: null, registered: false };
let screenshotShortcutState: GlobalShortcutState = { accelerator: 'Control+Shift+X', registered: false };
let voiceShortcutState: GlobalShortcutState = { accelerator: 'Control+Shift+V', registered: false };
let screenshotContext: { conversationId: string; lastInteractionAt: number } = { conversationId: '', lastInteractionAt: 0 };
let floatingComposerContext: { selectedText: string; conversationId?: string } = { selectedText: '' };
const recentScreenshots: RecentScreenshot[] = [];
let keepAwakeEnabled = false;
let keepAwakeBlockerId: number | null = null;
let performanceTraceActive = false;
let runtimeState: 'running' | 'waiting' | 'idle' = 'idle';
let quitActivitySummary = { runningTasks: 0, scheduledTasks: 0 };
// Each app window reports its own state; the tray/HUD shows the busiest one and
// the quit prompt uses the sum. A conversation window must never overwrite the
// main window's runtime state with its own idle.
const runtimeStateByWindow = new Map<number, 'running' | 'waiting' | 'idle'>();
const streamingWindows = new Set<number>();
const streamThrottle = createStreamThrottle();
function syncStreamThrottle(): void {
  streamThrottle.update([...streamingWindows].some((id) => runtimeStateByWindow.get(id) === 'running'));
}
function registerStreamingWindow(win: BrowserWindow): void {
  if (typeof win.webContents.setBackgroundThrottling !== 'function') return;
  const id = win.webContents.id;
  streamingWindows.add(id);
  streamThrottle.register(win);
  const refresh = () => streamThrottle.refresh(win);
  win.on('show', refresh);
  win.on('hide', refresh);
  win.on('minimize', refresh);
  win.on('restore', refresh);
  win.on('closed', () => { streamThrottle.unregister(win); streamingWindows.delete(id); syncStreamThrottle(); });
}
const quitActivityByWindow = new Map<number, { runningTasks: number; scheduledTasks: number }>();
function aggregateRuntimeState(): 'running' | 'waiting' | 'idle' {
  const states = [...runtimeStateByWindow.values()];
  if (states.includes('running')) return 'running';
  if (states.includes('waiting')) return 'waiting';
  return 'idle';
}
function aggregateQuitActivity(): { runningTasks: number; scheduledTasks: number } {
  let runningTasks = 0;
  let scheduledTasks = 0;
  for (const item of quitActivityByWindow.values()) {
    runningTasks += item.runningTasks;
    scheduledTasks += item.scheduledTasks;
  }
  return { runningTasks, scheduledTasks };
}
let lastBackendLifecycle: BackendLifecycleEvent | null = null;
let backendLifecycleSequence = 0;
let browserAddressShortcutTarget: Electron.WebContents | null = null;
let browserAddressShortcutListener: ((event: Electron.Event, input: Electron.Input) => void) | null = null;
let closePromptOpen = false;
let deepLinkSubscriber: Electron.WebContents | null = null;
/** Cold-start/single-instance deep links: queued until the window layer or the renderer is ready. */
const deepLinks = new DeepLinkQueue({
  openConversation: ({ conversationId, turnNumber }) => {
    openConversationWindow(conversationId, false, turnNumber);
    focusAtlasWindow();
  },
});
process.env.ATLAS_SKILL_CENTER_TOKEN ??= randomBytes(32).toString('base64url');
let trayRef: Tray | null = null;
let trayController: TrayController<Electron.Menu, Electron.NativeImage> | null = null;
let permissionGate: PermissionGate | null = null;
let shortcutRegistry: ShortcutRegistry | null = null;
let trayStateTimer: NodeJS.Timeout | null = null;
let backendAttempt = 0;
let pendingRetry: NodeJS.Timeout | null = null;
let trayRefreshTimer: NodeJS.Timeout | null = null;
let explicitQuit = false;
let lastProgress: BackendStartupProgress = { phase: 'probing', managed: false, elapsedMs: 0 };
let componentStatuses: Record<string, string> = {};
let consecutiveBackendHealthFailures = 0;
let backendAvailability: BackendAvailability = 'unknown';
let backendSafeModeActive = false;

/** Session for pages shown in the browser panel. Separate from the app's, so they never get the backend token. */
export const BROWSER_PARTITION = 'persist:atlas-browser';

/** Main-window WebContentsView host; recreated with the window, disposed when it closes. */
let browserHost: BrowserHost | null = null;

let browserPermissionPolicyInstance: EmbeddedBrowserPermissionPolicy | null = null;
function browserSitePermissionsPath(): string { return path.join(app.getPath('userData'), 'browser-site-permissions.json'); }
function getBrowserPermissionPolicy(): EmbeddedBrowserPermissionPolicy {
  if (browserPermissionPolicyInstance) return browserPermissionPolicyInstance;
  const policy = new EmbeddedBrowserPermissionPolicy({
    load: () => {
      try { return JSON.parse(readFileSync(browserSitePermissionsPath(), 'utf8')) as Record<string, unknown>; }
      catch { return {}; }
    },
    save: (state) => {
      try {
        const target = browserSitePermissionsPath();
        mkdirSync(path.dirname(target), { recursive: true });
        writeFileSync(target, `${JSON.stringify(state, null, 2)}\n`, { encoding: 'utf8', mode: 0o600 });
      } catch (error) { console.warn('Could not save browser site permissions', error); }
    },
    onPrompt: (prompt) => {
      if (windowRef && !windowRef.isDestroyed()) {
        windowRef.webContents.send('browser:site-permission-request', prompt);
      } else {
        // No prompt surface: deny immediately instead of leaving the request
        // pending until its timeout.
        policy.resolve(prompt.id, { choice: 'deny' });
      }
    },
  });
  browserPermissionPolicyInstance = policy;
  return policy;
}

const IDE_COMMANDS: Record<PlatformEditorId, string> = {
  vscode: process.platform === 'win32' ? 'Code.exe' : 'code',
  cursor: process.platform === 'win32' ? 'Cursor.exe' : 'cursor',
  zed: process.platform === 'win32' ? 'zed.exe' : 'zed',
  idea: process.platform === 'win32' ? 'idea64.exe' : 'idea',
  pycharm: process.platform === 'win32' ? 'pycharm64.exe' : 'pycharm',
  webstorm: process.platform === 'win32' ? 'webstorm64.exe' : 'webstorm',
  goland: process.platform === 'win32' ? 'goland64.exe' : 'goland',
  rider: process.platform === 'win32' ? 'rider64.exe' : 'rider',
  clion: process.platform === 'win32' ? 'clion64.exe' : 'clion',
  phpstorm: process.platform === 'win32' ? 'phpstorm64.exe' : 'phpstorm',
  rubymine: process.platform === 'win32' ? 'rubymine64.exe' : 'rubymine',
  datagrip: process.platform === 'win32' ? 'datagrip64.exe' : 'datagrip',
};

function preferencesPath(): string {
  return path.join(app.getPath('userData'), 'platform-settings.json');
}

function dataRootPreferencePath(): string {
  return path.join(app.getPath('userData'), 'atlas-data-root.json');
}

function currentDataRoot(): string {
  return path.resolve(process.env.ATLAS_DATA_DIR ?? process.env.ATLAS_ROOT ?? (app.isPackaged ? app.getPath('userData') : path.resolve(app.getAppPath(), '..')));
}

function saveDesktopCrashReport(reason: string, details: Record<string, unknown>): void {
  try {
    const directory = path.join(currentDataRoot(), 'data', 'crash-reports');
    mkdirSync(directory, { recursive: true });
    const report = { id: randomUUID(), created_at: new Date().toISOString(), reason: reason.slice(0, 300),
      app_version: app.getVersion(), platform: process.platform, electron: process.versions.electron,
      details: Object.fromEntries(Object.entries(details).filter(([key]) => !/(key|token|secret|password|credential)/i.test(key))) };
    writeFileSync(path.join(directory, `crash-${report.id}.json`), `${JSON.stringify(report, null, 2)}\n`, 'utf8');
  } catch { /* a crash archive must never prevent window recovery or shutdown */ }
}

function markExpectedExit(reason: ExpectedExitReason): void {
  if (process.versions.electron) createExpectedExitStore(app.getPath('userData')).mark(reason);
}

function applySavedDataRoot(): void {
  try {
    const saved = JSON.parse(readFileSync(dataRootPreferencePath(), 'utf8')) as { current_root?: unknown };
    if (typeof saved.current_root === 'string' && path.isAbsolute(saved.current_root) && existsSync(saved.current_root)) {
      process.env.ATLAS_DATA_DIR = path.resolve(saved.current_root);
    }
  } catch { /* first launch uses the configured default data root */ }
}

function loadPlatformPreferences(): PlatformPreferences {
  try {
    const data = JSON.parse(readFileSync(preferencesPath(), 'utf8')) as Record<string, unknown>;
    const storedChannel = data.updateChannel;
    return {
      alwaysOnTop: data.alwaysOnTop === true,
      globalShortcut: typeof data.globalShortcut === 'string' ? data.globalShortcut : null,
      screenshotShortcut: typeof data.screenshotShortcut === 'string' ? data.screenshotShortcut : 'Control+Shift+X',
      voiceShortcut: typeof data.voiceShortcut === 'string' ? data.voiceShortcut : 'Control+Shift+V',
      openAtLogin: data.openAtLogin !== false,
      safeModeOnNextStart: data.safeModeOnNextStart === true,
      ...(isUpdateChannel(storedChannel) ? { updateChannel: storedChannel } : storedChannel !== undefined ? { updateChannelError: 'format' as const } : {}),
      ...(isWindowBounds(data.windowBounds) ? { windowBounds: data.windowBounds } : {}),
    };
  } catch {
    return { alwaysOnTop: false, globalShortcut: null, screenshotShortcut: 'Control+Shift+X', voiceShortcut: 'Control+Shift+V', openAtLogin: true, safeModeOnNextStart: false };
  }
}

function isWindowBounds(value: unknown): value is WindowBounds {
  if (!value || typeof value !== 'object') return false;
  const bounds = value as Record<string, unknown>;
  return ['x', 'y', 'width', 'height'].every((key) => typeof bounds[key] === 'number' && Number.isFinite(bounds[key]))
    && Number(bounds.width) >= 1050 && Number(bounds.height) >= 680;
}

function restoredWindowBounds(): WindowBounds {
  const saved = platformPreferences.windowBounds;
  if (!saved) return { x: 0, y: 0, width: 1440, height: 920 };
  const overlapsDisplay = screen.getAllDisplays().some(({ workArea }) =>
    saved.x < workArea.x + workArea.width && saved.x + saved.width > workArea.x
      && saved.y < workArea.y + workArea.height && saved.y + saved.height > workArea.y);
  return overlapsDisplay ? saved : { x: 0, y: 0, width: 1440, height: 920 };
}

function savePlatformPreferences(next: PlatformPreferences): void {
  const target = preferencesPath();
  mkdirSync(path.dirname(target), { recursive: true });
  // A malformed legacy value is a read-time state, never a fact to write back.
  const { updateChannelError: _readError, ...persisted } = next;
  writeFileSync(target, `${JSON.stringify(persisted, null, 2)}\n`, 'utf8');
  platformPreferences = next;
}

function platformSettingsSnapshot(): PlatformSettingsState {
  return { alwaysOnTop: platformPreferences.alwaysOnTop, openAtLogin: platformPreferences.openAtLogin, globalShortcut: { ...globalShortcutState }, screenshotShortcut: { ...screenshotShortcutState }, voiceShortcut: { ...voiceShortcutState } };
}

/** Broadcast channel state to every Atlas window, matching DSH's all-window publish. */
function publishUpdateChannel(state: UpdateChannelState): UpdateChannelState {
  updateChannelState = state;
  for (const win of BrowserWindow.getAllWindows()) {
    if (!win.isDestroyed()) win.webContents.send(UPDATE_CHANNEL_CHANGED, { ...state });
  }
  return { ...state };
}

function getUpdateChannelState(): UpdateChannelState {
  return { ...updateChannelState };
}

function initializeUpdateChannelState(): void {
  const packaged = packagedUpdateChannel(app.isPackaged);
  updateChannelState = platformPreferences.updateChannelError
    ? { channel: null, packagedChannel: packaged, changing: false, error: 'format' }
    : initialUpdateChannelState(platformPreferences.updateChannel, packaged);
}

/**
 * Persist and publish an explicit channel switch. Only Atlas's own two channels exist;
 * nothing here touches accounts, credentials or network endpoints. A save failure leaves
 * the previous channel selected and reports `error: 'read'` so the UI can say so.
 */
function switchUpdateChannel(channel: UpdateChannel): UpdateChannelChangeResult {
  if (!isUpdateChannel(channel)) throw new Error('更新渠道无效。');
  if (updateChannelState.channel === channel && updateChannelState.error === undefined) {
    return { kind: 'unchanged', state: getUpdateChannelState() };
  }
  const previousChannel = updateChannelState.channel;
  updateChannelRequests += 1;
  publishUpdateChannel({ channel: previousChannel, packagedChannel: packagedUpdateChannel(app.isPackaged), changing: true });
  try {
    savePlatformPreferences({ ...platformPreferences, updateChannel: channel });
    const state = publishUpdateChannel({ channel, packagedChannel: packagedUpdateChannel(app.isPackaged), changing: --updateChannelRequests > 0 });
    // The prepared release belongs to the previous channel selection: drop it so a
    // confirmation captured before this switch can never install it.
    releaseUpdateCoordinator?.invalidate();
    return { kind: 'applied', state };
  } catch (error) {
    const state = publishUpdateChannel({
      channel: previousChannel,
      packagedChannel: packagedUpdateChannel(app.isPackaged),
      changing: --updateChannelRequests > 0,
      error: 'read',
    });
    return { kind: 'failed', state, reason: error instanceof Error ? error.message : String(error) };
  }
}

/** Which Atlas window (and role) owns a sender; anything else is untrusted. */
function appWindowForContents(sender: Electron.WebContents): { window: BrowserWindow; role: TitlebarRole } | null {
  if (windowRef && !windowRef.isDestroyed() && sender === windowRef.webContents) return { window: windowRef, role: 'main' };
  for (const win of windows.values()) {
    if (!win.isDestroyed() && sender === win.webContents) return { window: win, role: 'conversation' };
  }
  for (const win of sideChatWindows) {
    if (!win.isDestroyed() && sender === win.webContents) return { window: win, role: 'side-chat' };
  }
  return null;
}

function runtimeDir(): string {
  const dataDir = process.env.ATLAS_DATA_DIR
    ? path.join(path.resolve(process.env.ATLAS_DATA_DIR), 'data')
    : app.isPackaged ? app.getPath('userData') : path.resolve(app.getAppPath(), '..', 'data');
  return path.join(dataDir, 'runtime');
}

function prepareSharedApiToken(): void {
  const dir = runtimeDir();
  mkdirSync(dir, { recursive: true });
  const file = path.join(dir, 'api-token');
  let token = '';
  try { token = readFileSync(file, 'utf8').trim(); } catch { /* create below */ }
  if (!token) {
    token = randomBytes(32).toString('base64url');
    writeFileSync(file, `${token}\n`, { mode: 0o600 });
  }
  try { chmodSync(file, 0o600); } catch { /* Windows ACL is handled below */ }
  if (process.platform === 'win32') restrictTokenFile(file);
  process.env.ATLAS_API_TOKEN = token;
}

/** Best effort: let only the current account read the shared token. DOMAIN\USERNAME from the
 * environment does not always resolve (icacls exit 1332 on the 主机 stopped startup before the
 * window existed), so grant by SID. A failure is logged, never fatal: the file already lives in
 * the user's own data directory. */
function restrictTokenFile(file: string): void {
  let account = process.env.USERNAME ?? '';
  const who = spawnSync('whoami', ['/user', '/fo', 'csv', '/nh'], { windowsHide: true, encoding: 'utf8' });
  const sid = who.status === 0 ? /"(S-1-[0-9-]+)"/.exec(who.stdout ?? '')?.[1] : undefined;
  if (sid) account = `*${sid}`;
  else if (process.env.USERDOMAIN && account) account = `${process.env.USERDOMAIN}\\${account}`;
  const acl = spawnSync('icacls', [file, '/inheritance:r', '/grant:r', `${account}:(R)`], { windowsHide: true, stdio: 'ignore' });
  if (acl.error || acl.status !== 0) {
    console.warn(`Atlas: could not restrict the shared API token file (icacls ${acl.error?.message ?? `exit ${acl.status}`}); continuing`);
  }
}

function setOpenAtLogin(enabled: boolean): void {
  platformPreferences = { ...platformPreferences, openAtLogin: enabled };
  savePlatformPreferences(platformPreferences);
  app.setLoginItemSettings({ openAtLogin: enabled, args: enabled ? ['--background'] : [] });
}

/**
 * The whole tray state as one immutable view. `TrayController` fingerprints it and
 * only rebuilds the native menu/icon when it actually changed (PACK-02 / audit 4.3).
 */
function trayView(): TrayView {
  const busyNote = backendAvailability === 'degraded' ? '（响应慢，仍在运行）' : '';
  const statusText = lastProgress.phase === 'ready' ? `后台：可用${busyNote}`
    : lastProgress.phase === 'failed' ? `后台：启动失败${lastProgress.detail ? `（${lastProgress.detail.slice(0, 60)}）` : ''}`
      : `后台：${lastProgress.detail || '正在启动'}`;
  const label = runtimeState === 'running' ? '运行中' : runtimeState === 'waiting' ? '等待你处理' : '空闲';
  const color = runtimeState === 'running' ? '#3e63dd' : runtimeState === 'waiting' ? '#e2a336' : '#30a46c';
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32" viewBox="0 0 32 32"><circle cx="16" cy="16" r="14" fill="#20232b"/><path d="M8 23 15.8 7 24 23h-4l-4.2-8.4L12 23z" fill="white"/><circle cx="25" cy="7" r="5" fill="${color}" stroke="#fff" stroke-width="1.5"/></svg>`;
  const menu: TrayMenuItemTemplate[] = [
    { label: '打开 Atlas', click: focusAtlasWindow },
    { label: statusText, enabled: false },
    { label: '后台组件', submenu: Object.entries(componentStatuses).length
      ? Object.entries(componentStatuses).map(([name, state]) => ({ label: `${name}：${state}`, enabled: false }))
      : [{ label: '等待状态', enabled: false }] },
    { label: '以安全模式重启', click: () => { void restartBackendNow('tray_safe_mode', true); } },
    ...(platformPreferences.safeModeOnNextStart ? [{ label: '正常重启', click: () => { void restartBackendNow('tray_normal_mode', false); } }] : []),
    ...(!platformPreferences.safeModeOnNextStart ? [{ label: '重启后台', click: () => { void restartBackendNow('tray_menu', false); } }] : []),
    { label: '查看日志', click: () => { void shell.openPath(backendLogPath()); } },
    { type: 'separator' },
    { label: '开机自启', type: 'checkbox', checked: platformPreferences.openAtLogin, click: (item) => setOpenAtLogin(item.checked) },
    { type: 'separator' },
    { label: '退出 Atlas', click: () => { void requestExplicitQuit(); } },
  ];
  return { menu, icon: { state: runtimeState, tooltip: `Atlas · ${label}`, svg } };
}

function updateTray(): void {
  trayController?.update(trayView());
}

export function createTray(): void {
  if (trayRef) return;
  const image = nativeImage.createFromPath(path.join(app.getAppPath(), 'assets', 'icon', 'icon-dark.png'));
  trayRef = new Tray(image.isEmpty() ? nativeImage.createEmpty() : image);
  trayRef.on('double-click', focusAtlasWindow);
  trayController = new TrayController<Electron.Menu, Electron.NativeImage>({
    buildMenu: (template) => Menu.buildFromTemplate(template as Electron.MenuItemConstructorOptions[]),
    createImage: (svg) => nativeImage.createFromDataURL(`data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`),
    setMenu: (menu) => { trayRef?.setContextMenu(menu); },
    setImage: (icon) => { trayRef?.setImage(icon); },
    setToolTip: (tooltip) => { trayRef?.setToolTip(tooltip); },
    setTimer: (handler, delayMs) => setTimeout(handler, delayMs),
    clearTimer: (handle) => clearTimeout(handle as NodeJS.Timeout),
  });
  // First paint is immediate; later updates are coalesced into one >=500 ms window.
  trayController.attach(trayView());
  updateRuntimeState(runtimeState);
}

function syncKeepAwake(): void {
  const running = runtimeState === 'running' && keepAwakeEnabled;
  if (running && (keepAwakeBlockerId === null || !powerSaveBlocker.isStarted(keepAwakeBlockerId))) {
    keepAwakeBlockerId = powerSaveBlocker.start('prevent-app-suspension');
  } else if (!running && keepAwakeBlockerId !== null) {
    if (powerSaveBlocker.isStarted(keepAwakeBlockerId)) powerSaveBlocker.stop(keepAwakeBlockerId);
    keepAwakeBlockerId = null;
  }
}

function syncTaskHudData(): void {
  const reports = [...taskHudDataByWindow.values()].reverse();
  const running = reports.find((report) => report.state === 'running');
  const waiting = reports.find((report) => report.state === 'waiting');
  const state = running || runtimeState === 'running' ? 'running' : waiting || runtimeState === 'waiting' ? 'waiting' : 'idle';
  const next = reports.find((report) => report.state === state) ?? { state, summary: '', conversationId: '' };
  if (next.state === taskHudData.state && next.summary === taskHudData.summary && next.conversationId === taskHudData.conversationId) return;
  taskHudData = next;
  if (taskHudWindow && !taskHudWindow.isDestroyed()) taskHudWindow.webContents.send('task-hud:data', next);
}

/** 离散状态应用；相同状态重复上报直接短路（渲染进程可能在每次 delta 后上报）。 */
function updateRuntimeState(state: 'running' | 'waiting' | 'idle'): void {
  const changed = runtimeState !== state;
  runtimeState = state;
  if (changed) {
    syncTaskHudData();
    if (petOverlayWindow && !petOverlayWindow.isDestroyed()) petOverlayWindow.webContents.send('pet-overlay:state', state);
  }
  syncKeepAwake();
  updateTray();
}

/** 150ms 合并连续状态上报；托盘/菜单只应用最终离散状态。 */
function scheduleRuntimeStateUpdate(): void {
  if (trayStateTimer !== null) return;
  trayStateTimer = setTimeout(() => {
    trayStateTimer = null;
    updateRuntimeState(aggregateRuntimeState());
  }, 150);
}

function setTaskHudClickThrough(win: BrowserWindow, enabled: boolean): void {
  taskHudClickThrough = enabled;
  win.setIgnoreMouseEvents(enabled, { forward: true });
  win.webContents.send('task-hud:click-through-state', enabled);
}

function toggleTaskHud(): boolean {
  if (taskHudWindow && !taskHudWindow.isDestroyed()) {
    if (!taskHudWindow.isVisible() && taskHudWindow.webContents.isLoading()) {
      taskHudWindow.close();
      return false;
    }
    const wasClickThrough = taskHudClickThrough;
    setTaskHudClickThrough(taskHudWindow, false);
    if (taskHudWindow.isVisible()) {
      if (!wasClickThrough) taskHudWindow.hide();
    } else if (!taskHudWindow.webContents.isLoading()) taskHudWindow.showInactive();
    return taskHudWindow.isVisible();
  }
  const { workArea } = screen.getPrimaryDisplay();
  const width = Math.min(440, workArea.width);
  const win = new BrowserWindow({
    x: Math.max(workArea.x, workArea.x + workArea.width - width - 24),
    y: workArea.y + Math.min(132, Math.max(0, workArea.height - 82)),
    width, height: 82, show: false, frame: false, transparent: true,
    resizable: false, movable: true, focusable: true, skipTaskbar: true,
    alwaysOnTop: true, hasShadow: false,
    webPreferences: { preload: path.join(here, '../preload/index.cjs'), contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  win.setContentProtection?.(true);
  taskHudWindow = win;
  win.setAlwaysOnTop(true, 'floating');
  guardAuxiliaryPage(win, 'task-hud.html');
  win.on('closed', () => {
    if (taskHudWindow === win) { taskHudWindow = null; taskHudClickThrough = false; }
  });
  win.once('ready-to-show', () => win.showInactive());
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  if (devUrl) void win.loadURL(new URL('/task-hud.html', devUrl).href);
  else void win.loadFile(path.join(here, '../../dist/task-hud.html'));
  return true;
}

function activityDetail(): string {
  const lines = [
    `本地运行任务：${quitActivitySummary.runningTasks} 个（退出会中断仍在运行的任务）`,
    `已启用排期任务：${quitActivitySummary.scheduledTasks} 个（退出期间不会触发，Atlas 下次启动后恢复）`,
  ];
  return lines.join('\n');
}

function publishBackendLifecycle(event: Omit<BackendLifecycleEvent, 'timestamp' | 'sequence'>): void {
  lastBackendLifecycle = { ...event, sequence: ++backendLifecycleSequence, timestamp: new Date().toISOString() } satisfies BackendLifecycleEvent;
  windowRef?.webContents.send(BACKEND_LIFECYCLE_CHANNEL, lastBackendLifecycle);
}

async function requestExplicitQuit(owner?: BrowserWindow | null): Promise<boolean> {
  publishBackendLifecycle({ kind: 'quit-inspection', ...quitActivitySummary });
  const hasActivity = quitActivitySummary.runningTasks > 0 || quitActivitySummary.scheduledTasks > 0;
  if (hasActivity) {
    const options = {
      type: 'warning' as const,
      title: '退出 Atlas？',
      message: '退出会停止本地活动并暂停排期任务。',
      detail: activityDetail(),
      buttons: ['退出并中断任务', '取消'],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
    };
    const result = owner && !owner.isDestroyed()
      ? await dialog.showMessageBox(owner, options)
      : await dialog.showMessageBox(options);
    if (result.response !== 0) return false;
  }
  explicitQuit = true;
  app.quit();
  return true;
}

function backendLogPath(): string {
  if (process.env.ATLAS_DATA_DIR) return path.join(path.resolve(process.env.ATLAS_DATA_DIR), 'data', 'logs', 'backend-stdio.log');
  if (app.isPackaged) return path.join(app.getPath('userData'), 'data', 'logs', 'backend-stdio.log');
  return path.resolve(app.getAppPath(), '..', 'data', 'logs', 'backend-stdio.log');
}

type BackendAvailability = 'unknown' | 'ok' | 'degraded';

let desktopLoggerInstance: DesktopLogger | null = null;

/** Durable main-process log next to backend-stdio.log; picked up by the bundle. */
function desktopLogger(): DesktopLogger {
  desktopLoggerInstance ??= createDesktopLogger(desktopLogPath(backendLogPath()));
  return desktopLoggerInstance;
}

/** Diagnostic trail for probe/restart decisions: "why was it killed" must be answerable. */
function recordDesktopLifecycle(event: string, fields: Record<string, unknown>): void {
  try {
    appendFileSync(backendLogPath(), `${JSON.stringify({ timestamp: new Date().toISOString(), event, ...fields })}\n`);
  } catch {
    // A diagnostic sink must never break the tray.
  }
  desktopLogger().info(event, fields);
}

async function refreshTrayBackendStatus(): Promise<void> {
  try {
    const response = await fetch(`http://127.0.0.1:${process.env.ATLAS_PORT ?? '8765'}/api/health`, { signal: AbortSignal.timeout(1_500) });
    if (!response.ok) { componentStatuses = {}; recordBackendHealthFailure(); updateTray(); return; }
    consecutiveBackendHealthFailures = 0;
    backendAvailability = 'ok';
    updateTray();
    const body = await response.json() as { components?: Record<string, string | { status?: string }> };
    componentStatuses = Object.fromEntries(Object.entries(body.components ?? {}).map(([name, item]) => [
      name, typeof item === 'string' ? item : item?.status ?? 'unknown',
    ]));
    updateTray();
  } catch { componentStatuses = {}; recordBackendHealthFailure(); updateTray(); }
}

/**
 * A missed probe means "busy or degraded", never "dead". Killing a slow backend aborted
 * whatever the user was running, so a restart is left to the user or to real process
 * exit; the tray only reports the degraded state.
 */
let healthFailureCheck: Promise<void> | null = null;
function recordBackendHealthFailure(): void {
  consecutiveBackendHealthFailures += 1;
  // A slow answer is not evidence of death, but a vanished pid is. Verifying the pid is
  // expensive (netstat + PowerShell), so only ask once a probe has failed twice - and
  // this is the only signal allowed to trigger an automatic restart. PID verification is
  // async now: the old synchronous PowerShell lookup froze the window for up to 3 s.
  if (consecutiveBackendHealthFailures >= 2 && lastProgress.phase === 'ready' && healthFailureCheck === null) {
    healthFailureCheck = (async () => {
      const pid = await readRunningBackendPidAsync();
      if (pid === null) {
        if (backendAvailability !== 'degraded') {
          backendAvailability = 'degraded';
          recordDesktopLifecycle('backend.health_degraded', {
            consecutive_failures: consecutiveBackendHealthFailures,
            action: 'restart',
            note: 'process is gone, not slow; restarting',
          });
        }
        startBackend();
        return;
      }
      // Alive and ours: report it, never end it.
      if (backendAvailability !== 'degraded') {
        backendAvailability = 'degraded';
        recordDesktopLifecycle('backend.health_degraded', {
          consecutive_failures: consecutiveBackendHealthFailures,
          action: 'none',
          note: 'left running deliberately: a slow backend is not a dead backend',
          pid,
        });
      }
    })().finally(() => { healthFailureCheck = null; });
  }
}

function publishProgress(progress: BackendStartupProgress): void {
  lastProgress = progress;
  windowRef?.webContents.send(BACKEND_STARTUP_CHANNEL, progress);
  updateTray();
}

function startBackend(manual = false): void {
  if (pendingRetry) { clearTimeout(pendingRetry); pendingRetry = null; }
  const attempt = ++backendAttempt;
  if (manual) retryCount = 0;
  void ensureBackendRunning({ onProgress: publishProgress, safeMode: platformPreferences.safeModeOnNextStart }).then(() => {
    if (attempt !== backendAttempt) return;
    backendSafeModeActive = platformPreferences.safeModeOnNextStart;
    retryCount = 0;
    publishBackendLifecycle({ kind: 'ready' });
  }).catch((error: unknown) => {
    if (attempt !== backendAttempt || explicitQuit) return;
    backendSafeModeActive = false;
    const message = error instanceof Error ? error.message : String(error);
    const detail = message.slice(-6000);
    publishBackendLifecycle({ kind: 'fatal', detail });
    publishProgress({ phase: 'failed', managed: false, elapsedMs: lastProgress.elapsedMs, detail, message: detail, logPath: backendLogPath() });
    if (retryCount < 3 && shouldRetryBackendStartup(error)) {
      const delay = [1_000, 3_000, 10_000][retryCount++];
      pendingRetry = setTimeout(() => { pendingRetry = null; startBackend(); }, delay);
    }
  });
}
let retryCount = 0;

function shortcutState(result: ShortcutRegistrationResult, accelerator: string | null): GlobalShortcutState {
  // A cleared binding is not an error; only real validation/registration failures get a message.
  if (accelerator === null) return { accelerator: null, registered: false };
  return {
    accelerator: result.accelerator,
    registered: result.status === 'registered',
    ...(result.error ? { error: result.error } : {}),
  };
}

/** One registry owns every OS-wide shortcut (validation, conflicts, atomic rebinds). */
function shortcutAuthority(): ShortcutRegistry {
  shortcutRegistry ??= new ShortcutRegistry({
    adapter: {
      register: (accelerator, handler) => globalShortcut.register(accelerator, handler),
      unregister: (accelerator) => { globalShortcut.unregister(accelerator); },
    },
    onError: (error) => { recordDesktopLifecycle('shortcut.registration_failed', { message: String(error) }); },
  });
  return shortcutRegistry;
}

function focusAtlasWindow(): void {
  if (!app.isReady()) return;
  if (!windowRef || windowRef.isDestroyed()) createWindow();
  if (!windowRef || windowRef.isDestroyed()) return;
  if (windowRef.isMinimized()) windowRef.restore();
  windowRef.show();
  windowRef.focus();
}

// PiP / indicator activation returns to the owning Atlas window. The router
// lives in cuaOverlay.ts; this callback owns the window lookup so a
// conversation-specific window wins over the shared main window.
setCuaFocusHandler((request) => {
  if (!app.isReady()) return false;
  const conversationId = typeof request.conversationId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(request.conversationId)
    ? request.conversationId : '';
  const existing = conversationId ? windows.get(conversationWindowKey(conversationId)) : undefined;
  const target = existing && !existing.isDestroyed() ? existing : windowRef;
  if (!target || target.isDestroyed()) {
    focusAtlasWindow();
  } else {
    if (target.isMinimized()) target.restore();
    target.show();
    target.focus();
  }
  if (windowRef && !windowRef.isDestroyed()) {
    windowRef.webContents.send(CUA_FOCUS_SESSION_CHANNEL, {
      ...(request.sessionId ? { sessionId: request.sessionId } : {}),
      ...(conversationId ? { conversationId } : {}),
    });
  }
  return true;
});

function showChatWindowWhenReady(win: BrowserWindow): void {
  if (GUI_HIDDEN || explicitQuit || win.isDestroyed()) return;
  const focused = BrowserWindow.getFocusedWindow?.();
  if (shouldAllowWindowFocus({ appIsFocused: Boolean(focused), windowIsFocused: focused === win })) win.show();
  else win.showInactive();
}

function showPetOverlay(): boolean {
  if (petOverlayWindow && !petOverlayWindow.isDestroyed()) return true;
  const area = screen.getPrimaryDisplay().workArea;
  const width = 166;
  const height = 174;
  const win = new BrowserWindow({
    x: Math.max(area.x, area.x + area.width - width - 16),
    y: Math.max(area.y, area.y + area.height - height - 12),
    width, height,
    show: false,
    frame: false,
    transparent: true,
    resizable: false,
    movable: true,
    skipTaskbar: true,
    alwaysOnTop: true,
    hasShadow: false,
    webPreferences: {
      preload: path.join(here, '../preload/index.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  petOverlayWindow = win;
  guardAuxiliaryPage(win, 'pet-overlay.html');
  backendTokenGuard.watch(win.webContents, (url) => isTrustedAuxiliaryPageUrl(url, 'pet-overlay.html', APP_TRUST));
  win.once('ready-to-show', () => win.showInactive());
  win.on('closed', () => { if (petOverlayWindow === win) petOverlayWindow = null; });
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  if (devUrl) void win.loadURL(new URL('/pet-overlay.html', devUrl).href);
  else void win.loadFile(path.join(here, '../../dist/pet-overlay.html'));
  return true;
}

function togglePetOverlay(): boolean {
  if (!petOverlayWindow || petOverlayWindow.isDestroyed()) return showPetOverlay();
  petOverlayWindow.close();
  return false;
}

function showFloatingComposer(context?: { selectedText?: string; conversationId?: string }): void {
  if (!app.isReady()) return;
  floatingComposerContext = {
    selectedText: typeof context?.selectedText === 'string' ? context.selectedText.slice(0, 12_000) : '',
    conversationId: typeof context?.conversationId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(context.conversationId)
      ? context.conversationId : screenshotContext.conversationId || undefined,
  };
  if (!floatingComposerWindow || floatingComposerWindow.isDestroyed()) {
    const devUrl = process.env.VITE_DEV_SERVER_URL;
    const win = new BrowserWindow({
      width: 580,
      height: 440,
      minWidth: 360,
      minHeight: 296,
      maxWidth: 900,
      maxHeight: 900,
      show: false,
      frame: false,
      resizable: true,
      skipTaskbar: true,
      alwaysOnTop: true,
      backgroundColor: '#faf9f6',
      webPreferences: {
        preload: path.join(here, '../preload/index.cjs'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    floatingComposerWindow = win;
    win.webContents.on('did-finish-load', () => {
      if (!win.isDestroyed()) win.webContents.send('floating-composer:context', floatingComposerContext);
    });
    guardAuxiliaryPage(win, 'floating-composer.html');
    backendTokenGuard.watch(win.webContents, (url) => isTrustedAuxiliaryPageUrl(url, 'floating-composer.html', APP_TRUST));
    win.on('closed', () => { if (floatingComposerWindow === win) floatingComposerWindow = null; });
    if (devUrl) void win.loadURL(`${devUrl.replace(/\/$/, '')}/floating-composer.html`);
    else void win.loadFile(path.join(here, '../../dist/floating-composer.html'));
    win.once('ready-to-show', () => { win.show(); win.focus(); });
  } else {
    floatingComposerWindow.webContents.send('floating-composer:context', floatingComposerContext);
    floatingComposerWindow.show();
    floatingComposerWindow.focus();
  }
}

export function openConversationWindow(conversationId?: string, newSession = false, turnNumber?: number): void {
  if (conversationId && !/^[A-Za-z0-9_-]{1,128}$/.test(conversationId)) throw new Error('无效的会话 ID。');
  if (turnNumber !== undefined && (!conversationId || !Number.isInteger(turnNumber) || turnNumber < 1 || turnNumber > 1_000_000)) {
    throw new Error('无效的对话轮次。');
  }
  // `#/c/<id>/t/<n>` is the renderer's deep-link hash. A new window carries it
  // from the first paint (cold start); an existing window receives a hash-only
  // navigation instead of a reload, so its run state and drafts survive. A
  // plain conversation window keeps no hash: the query parameter is enough and
  // a trailing `#/c/<id>` would trigger a second, redundant open-turn pass.
  const hash = conversationId && turnNumber !== undefined
    ? `/c/${encodeURIComponent(conversationId)}/t/${turnNumber}`
    : undefined;
  const existing = conversationId ? windows.get(conversationWindowKey(conversationId)) : undefined;
  if (existing && !existing.isDestroyed()) {
    if (hash) {
      void existing.webContents.executeJavaScript(
        `window.location.hash = ${JSON.stringify(`#${hash}`)}`,
      ).catch(() => undefined);
    }
    if (existing.isMinimized()) existing.restore();
    if (!GUI_HIDDEN) {
      existing.show(); existing.focus();
    }
    return;
  }
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  const win = new BrowserWindow(windowOptionsForSpec({ spec: CONVERSATION_WINDOW_SPEC, mainDir: here, guiHidden: GUI_HIDDEN }));
  registerStreamingWindow(win);
  if (conversationId) windows.set(conversationWindowKey(conversationId), win);
  bindTitlebarAppearance(win, 'conversation');
  // Credential and navigation guards are attached before the first load. The token
  // guard is registered first so both listeners see the navigation (the test doubles
  // keep only one handler per event; the real Electron emitter keeps both).
  backendTokenGuard.watch(win.webContents, (url) => isTrustedAppUrl(url, APP_TRUST));
  guardAppPageNavigation(win);
  if (devUrl) {
    const target = new URL(devUrl);
    if (conversationId) target.searchParams.set('conversationId', conversationId);
    else if (newSession) target.searchParams.set('newSession', '1');
    if (hash) target.hash = hash;
    void win.loadURL(target.href);
  } else void win.loadFile(path.join(here, '../../dist/index.html'), {
    query: conversationId ? { conversationId } : newSession ? { newSession: '1' } : {},
    ...(hash ? { hash } : {}),
  });
  win.once('ready-to-show', () => showChatWindowWhenReady(win));
}

function openSideChatWindow(conversationId: string, initialQuestion?: string): void {
  if (!/^[A-Za-z0-9_-]{1,128}$/.test(conversationId)) throw new Error('无效的会话 ID。');
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  const win = new BrowserWindow(windowOptionsForSpec({ spec: SIDE_CHAT_WINDOW_SPEC, mainDir: here, guiHidden: GUI_HIDDEN }));
  registerStreamingWindow(win);
  // Packaged builds live in dist-electron/main, so the renderer bundle is ../../dist/index.html
  // (never the dev-only ../renderer/index.html that made side chat blank in packaged builds).
  const target = buildSideChatLoadTarget({
    conversationId,
    ...(initialQuestion ? { initialQuestion } : {}),
    mainDir: here,
    ...(devUrl ? { devServerUrl: devUrl } : {}),
    exists: existsSync,
  });
  backendTokenGuard.watch(win.webContents, (url) => isTrustedAppUrl(url, APP_TRUST));
  guardAppPageNavigation(win);
  sideChatWindows.add(win);
  bindTitlebarAppearance(win, 'side-chat');
  win.on('closed', () => { sideChatWindows.delete(win); });
  void win.loadURL(target.url);
  win.once('ready-to-show', () => showChatWindowWhenReady(win));
}

export function createApplicationMenu(): void {
  const mac = process.platform === 'darwin';
  const menu = Menu.buildFromTemplate([
    ...(mac ? [{ label: app.name, submenu: [{ role: 'about' as const }, { type: 'separator' as const }, { role: 'quit' as const }] }] : []),
    { label: '文件', submenu: [
      { label: '新建窗口', accelerator: 'CommandOrControl+Shift+N', click: () => openConversationWindow() },
      { label: '新会话并在新窗口打开', accelerator: 'CommandOrControl+Alt+N', click: () => openConversationWindow(undefined, true) },
      { type: 'separator' }, { label: '关闭当前窗口', click: () => BrowserWindow.getFocusedWindow()?.close() },
    ] },
    { label: '编辑', submenu: [{ role: 'undo' }, { role: 'redo' }, { type: 'separator' }, { role: 'cut' }, { role: 'copy' }, { role: 'paste' }, { role: 'selectAll' }] },
    { label: '视图', submenu: [{ label: '刷新窗口', click: () => BrowserWindow.getFocusedWindow()?.webContents.reload() }, { role: 'toggleDevTools' }, { type: 'separator' }, { role: 'resetZoom' }, { role: 'zoomIn' }, { role: 'zoomOut' }, { role: 'togglefullscreen' }] },
    { label: '帮助', submenu: [{ label: '窗口关闭行为', click: () => {
      const options: Electron.MessageBoxOptions = {
        type: 'info', title: 'Atlas 窗口行为',
        message: '关闭独立窗口只关闭该窗口；会话仍保存在历史记录中。关闭主窗口会收起到系统托盘，退出 Atlas 请使用托盘菜单中的“退出”。',
      };
      const focused = BrowserWindow.getFocusedWindow();
      void (focused ? dialog.showMessageBox(focused, options) : dialog.showMessageBox(options));
    } }] },
  ]);
  Menu.setApplicationMenu(menu);
}

function registerPreferredGlobalShortcut(): void {
  // Fixed composer shortcut first: a user binding that collides with it must be
  // reported as a conflict instead of silently losing one of the two registrations.
  const fixed = shortcutAuthority().register('floating-composer-fixed', 'Control+Alt+Space', showFloatingComposer);
  if (fixed.status !== 'registered') {
    recordDesktopLifecycle('shortcut.fixed_unavailable', { error: fixed.error ?? fixed.status });
  }
  globalShortcutState = shortcutState(
    shortcutAuthority().register('floating-composer', platformPreferences.globalShortcut, showFloatingComposer),
    platformPreferences.globalShortcut,
  );
  screenshotShortcutState = shortcutState(
    shortcutAuthority().register('screenshot', platformPreferences.screenshotShortcut, () => { void captureSessionScreenshot(); }),
    platformPreferences.screenshotShortcut,
  );
  voiceShortcutState = shortcutState(
    shortcutAuthority().register('voice', platformPreferences.voiceShortcut, triggerVoiceShortcut),
    platformPreferences.voiceShortcut,
  );
}

/** Avoid changing OS-wide protocol, login-item, or shortcut registrations in isolated automation. */
export function registerHostStartupIntegrations(): void {
  if (process.env.ATLAS_AUTOMATION === '1') return;
  app.setLoginItemSettings({ openAtLogin: platformPreferences.openAtLogin, args: platformPreferences.openAtLogin ? ['--background'] : [] });
  registerPreferredGlobalShortcut();
  if (app.isPackaged) app.setAsDefaultProtocolClient('atlas');
  else if (process.platform === 'win32' || process.platform === 'linux') {
    app.setAsDefaultProtocolClient('atlas', process.execPath, [path.resolve(process.argv[1] ?? '.')]);
  }
}

function showVoiceHudWhenReady(win: BrowserWindow): void {
  if (win.isDestroyed() || !voiceHudRequested || !voiceHudReady || voiceHudHandoff || win.isVisible()) return;
  win.showInactive();
  win.webContents.send('voice-hud:start');
}

async function triggerVoiceShortcut(): Promise<void> {
  if (voiceHudRequested) {
    voiceHudRequested = false;
    if (voiceHudWindow && !voiceHudWindow.isDestroyed()) {
      if (voiceHudReady) voiceHudWindow.webContents.send('voice-hud:stop');
      voiceHudWindow.hide();
    }
    return;
  }
  voiceHudRequested = true;
  // The shortcut can be toggled while the Composer is releasing its microphone.
  // Each handoff may only open the window if it is still the newest request.
  const handoff = ++voiceHudHandoffSequence;
  voiceHudHandoff = handoff;
  if (!voiceHudWindow || voiceHudWindow.isDestroyed()) {
    const { workArea } = screen.getPrimaryDisplay();
    const width = Math.min(440, workArea.width);
    const win = new BrowserWindow({
      x: Math.max(workArea.x, workArea.x + workArea.width - width - 24), y: workArea.y + 24,
      width, height: 94, show: false, frame: false, transparent: true,
      resizable: false, movable: true, focusable: true, skipTaskbar: true,
      alwaysOnTop: true, hasShadow: false,
      webPreferences: { preload: path.join(here, '../preload/index.cjs'), contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false },
    });
    voiceHudWindow = win;
    voiceHudReady = false;
    win.setAlwaysOnTop(true, 'floating');
    guardAuxiliaryPage(win, 'voice-hud.html');
    backendTokenGuard.watch(win.webContents, (url) => isTrustedAuxiliaryPageUrl(url, 'voice-hud.html', APP_TRUST));
    win.webContents.on('did-start-loading', () => { voiceHudReady = false; });
    win.on('closed', () => {
      if (voiceHudWindow === win) {
        voiceHudWindow = null;
        voiceHudRequested = voiceHudReady = false;
        voiceHudHandoff = 0;
      }
    });
    const devUrl = process.env.VITE_DEV_SERVER_URL;
    if (devUrl) void win.loadURL(new URL('/voice-hud.html', devUrl).href);
    else void win.loadFile(path.join(here, '../../dist/voice-hud.html'));
  }
  const win = voiceHudWindow;
  const main = windowRef;
  if (main && !main.isDestroyed()) {
    await new Promise<void>((resolve) => {
      const finish = () => {
        clearTimeout(timer);
        ipcMain.removeListener('app:voice-hotkey-stopped', onStopped);
        resolve();
      };
      const onStopped = (event: Electron.IpcMainEvent) => {
        if (isAuxiliarySender(event, main)) finish();
      };
      const timer = setTimeout(finish, 1800);
      ipcMain.on('app:voice-hotkey-stopped', onStopped);
      main.webContents.send('app:voice-hotkey-stop');
    });
  }
  if (voiceHudHandoff !== handoff) return;
  voiceHudHandoff = 0;
  showVoiceHudWhenReady(win);
}

function disposeVoiceHud(): void {
  if (voiceHudWindow && !voiceHudWindow.isDestroyed()) voiceHudWindow.destroy();
}

async function captureSessionScreenshot(): Promise<void> {
  const { conversationId, lastInteractionAt } = screenshotContext;
  const targetWindow = windowForConversation(conversationId);
  if (!conversationId || Date.now() - lastInteractionAt > 60_000 || !targetWindow || targetWindow.isDestroyed()) return;
  try {
    const access = getSystemAccessStatus();
    if (process.platform === 'darwin' && access.screen !== 'granted') {
      targetWindow.webContents.send('app:session-screenshot-error', access.screen === 'denied' || access.screen === 'restricted' ? '系统拒绝了屏幕录制权限。请在系统设置 → 隐私与安全性 → 屏幕录制中允许 Atlas，然后重新尝试。' : '尚未授予屏幕录制权限，请先在系统设置中允许 Atlas。');
      return;
    }
    const cursor = screen.getCursorScreenPoint();
    const display = screen.getDisplayNearestPoint(cursor);
    const sources = await desktopCapturer.getSources({
      types: ['screen'], thumbnailSize: { width: display.size.width, height: display.size.height },
    });
    const source = sources.find((item) => item.display_id === String(display.id)) ?? sources[0];
    if (source?.thumbnail && !source.thumbnail.isEmpty()) {
      deliverScreenshot(screenshotDataUrl(source.thumbnail), source.name || '屏幕截图', conversationId);
    } else {
      targetWindow.webContents.send('app:session-screenshot-error', '系统没有返回可捕获的屏幕画面。请检查屏幕录制权限与显示器状态，然后在设置 → 电脑操控中点“重新捕获截图”。');
    }
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    targetWindow.webContents.send('app:session-screenshot-error', /permission|denied|not allowed|屏幕录制/i.test(detail)
      ? `系统拒绝了屏幕捕获权限：${detail}。请检查系统隐私设置后重试。`
      : `截图捕获失败：${detail}。请重试；若持续失败，请检查显示器与 Atlas 日志。`);
    console.error('Session screenshot capture failed:', error);
  }
}

function deliverScreenshot(dataUrl: string, title: string, conversationId: string): RecentScreenshot {
  pruneRecentScreenshots();
  const screenshot: RecentScreenshot = { id: randomUUID(), title: title.slice(0, 160), capturedAt: Date.now(), dataUrl };
  recentScreenshots.unshift(screenshot);
  recentScreenshots.splice(8);
  const target = windowForConversation(conversationId);
  if (target && !target.isDestroyed()) target.webContents.send('app:session-screenshot', dataUrl, conversationId);
  return screenshot;
}

function screenshotDataUrl(image: Electron.NativeImage): string {
  const resized = image.resize({ width: 1600, height: 1000, quality: 'good' });
  return `data:image/jpeg;base64,${resized.toJPEG(82).toString('base64')}`;
}

function windowForConversation(conversationId: string): BrowserWindow | null {
  return BrowserWindow.getAllWindows().find((item) => !item.isDestroyed() && item.webContents.getURL().includes(encodeURIComponent(conversationId))) ?? windowRef;
}

function pruneRecentScreenshots(): void {
  const cutoff = Date.now() - 30 * 60 * 1000;
  for (let index = recentScreenshots.length - 1; index >= 0; index -= 1) {
    if (recentScreenshots[index].capturedAt < cutoff) recentScreenshots.splice(index, 1);
  }
  recentScreenshots.splice(8);
}

function getSystemAccessStatus() {
  if (process.platform === 'darwin') {
    let screenStatus = 'unknown';
    let accessibility = 'unknown';
    try { screenStatus = systemPreferences.getMediaAccessStatus('screen'); } catch { /* unavailable on older Electron */ }
    try { accessibility = systemPreferences.isTrustedAccessibilityClient(false) ? 'granted' : 'not-determined'; } catch { /* macOS only */ }
    return { platform: process.platform, screen: screenStatus, accessibility, supported: true };
  }
  return { platform: process.platform, screen: 'not-required', accessibility: 'not-required', supported: false };
}

function setScreenshotShortcut(accelerator: string | null): GlobalShortcutState {
  const result = shortcutAuthority().rebind('screenshot', accelerator, () => { void captureSessionScreenshot(); });
  savePlatformPreferences({ ...platformPreferences, screenshotShortcut: accelerator });
  screenshotShortcutState = shortcutState(result, accelerator);
  return { ...screenshotShortcutState };
}

function setVoiceShortcut(accelerator: string | null): GlobalShortcutState {
  const result = shortcutAuthority().rebind('voice', accelerator, triggerVoiceShortcut);
  savePlatformPreferences({ ...platformPreferences, voiceShortcut: accelerator });
  voiceShortcutState = shortcutState(result, accelerator);
  return { ...voiceShortcutState };
}

/**
 * Privileged IPC gate: checked by the single security-bridge authority (PACK-03).
 * Any full Atlas app page may call these APIs (main/conversation/side chat all load
 * the same bundle + preload); auxiliary surfaces and subframes are rejected.
 */
function assertTrustedAppSender(event: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent): void {
  assertTrustedSenderEvent(event, APP_SENDER_POLICY);
}

/** Update-install paths additionally require the sender's committed contents URL to stay on the app page. */
function assertStrictAppSender(event: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent): void {
  assertTrustedSenderEvent(event, STRICT_APP_SENDER_POLICY);
}

/** True when a URL belongs to the loaded Atlas app bundle (main or auxiliary page). */
function isTrustedAtlasPageUrl(raw: string): boolean {
  return isTrustedAppUrl(raw, APP_TRUST);
}

function isAuxiliarySender(event: Electron.IpcMainEvent, win: BrowserWindow | null): boolean {
  return Boolean(win && !win.isDestroyed() && event.sender === win.webContents && event.senderFrame === event.sender.mainFrame);
}

function isAuxiliaryPageUrl(raw: string, pageFile: string): boolean {
  return isTrustedAuxiliaryPageUrl(raw, pageFile, APP_TRUST);
}

/** Helper windows can only navigate to their own bundled page (navigate + redirect). */
function guardAuxiliaryPage(win: BrowserWindow, pageFile: string): void {
  attachWindowNavigationGuard(win, auxiliaryWindowNavigationPolicy(
    (url) => isTrustedAuxiliaryPageUrl(url, pageFile, APP_TRUST),
  ));
}

/**
 * Full app pages (index.html variants) keep the same navigation policy as the main
 * window: stay on the Atlas bundle, send real HTTPS links to the system browser.
 */
function guardAppPageNavigation(win: BrowserWindow): void {
  attachWindowNavigationGuard(win, appWindowNavigationPolicy(
    (url) => isTrustedAppUrl(url, APP_TRUST),
    { openExternal: (url) => { void shell.openExternal(url); } },
  ));
}

/** The BrowserWindow that sent this IPC, so window chrome never acts on another window. */
function senderWindow(event: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent): BrowserWindow | null {
  return BrowserWindow.fromWebContents(event.sender);
}

/**
 * Renderer-delivered deep links (share import + settings). Kept as a stable export for the
 * existing test/IPC contract; the queue's intent parser additionally understands `#/c/<id>/t/<n>`.
 */
export function parseAtlasDeepLink(raw: string): AtlasDeepLink | null {
  const intent = parseDeepLinkIntent(raw);
  return intent?.kind === 'route' ? intent.route : null;
}

function receiveAtlasDeepLink(raw: string): boolean {
  const received = deepLinks.receive(raw);
  if (received) focusAtlasWindow();
  return received;
}

function setGlobalShortcut(accelerator: string | null): GlobalShortcutState {
  const result = shortcutAuthority().rebind('floating-composer', accelerator, showFloatingComposer);
  savePlatformPreferences({ ...platformPreferences, globalShortcut: accelerator });
  globalShortcutState = shortcutState(result, accelerator);
  return { ...globalShortcutState };
}

function openWorkspaceInEditor(editor: PlatformEditorId, workspacePath: string): Promise<void> {
  if (!Object.hasOwn(IDE_COMMANDS, editor)) throw new Error('不支持的编辑器。');
  if (typeof workspacePath !== 'string' || !path.isAbsolute(workspacePath)) {
    throw new Error('请选择一个有效的本地工作区目录。');
  }
  let canonicalPath: string;
  try {
    canonicalPath = realpathSync(workspacePath);
    if (!statSync(canonicalPath).isDirectory()) throw new Error('工作区路径不是目录。');
  } catch (error) {
    if (error instanceof Error && error.message === '工作区路径不是目录。') throw error;
    throw new Error('工作区目录不存在或无法访问。');
  }
  return new Promise((resolve, reject) => {
    const child = spawn(IDE_COMMANDS[editor], [canonicalPath], {
      detached: true,
      stdio: 'ignore',
      windowsHide: true,
      shell: false,
    });
    child.once('error', (error) => {
      if ('code' in error && error.code === 'ENOENT') {
        reject(new Error(`未找到 ${editor} 命令行工具。请安装该编辑器并将其命令加入 PATH。`));
      } else {
        reject(new Error(`无法启动 ${editor}：${error.message}`));
      }
    });
    child.once('spawn', () => {
      child.unref();
      resolve();
    });
  });
}

const REMOTE_EDITOR_PROTOCOLS: Partial<Record<PlatformEditorId, string>> = {
  vscode: 'vscode-remote:',
  cursor: 'cursor:',
};

/**
 * Validate a renderer-supplied VS Code Remote URI before handing it to the OS.
 * `ssh://` only, protocol must match the editor, host must equal the workspace
 * alias, and the decoded path must equal workspace base + relative file path.
 */
function assertRemoteEditorUri(editor: PlatformEditorId, workspacePath: string, filePath: string, remoteUri: string): void {
  const protocol = REMOTE_EDITOR_PROTOCOLS[editor];
  if (!protocol) throw new Error('该编辑器不支持通过 SSH Remote 打开远程文件。');
  if (typeof filePath !== 'string') throw new Error('请选择一个有效的远程工作区文件。');
  const match = /^ssh:\/\/([^/?#@:]+)(\/[^?#]*)$/.exec(workspacePath.trim());
  if (!match) throw new Error('远程工作区地址无效。');
  const host = match[1];
  const rawBase = match[2];
  if (typeof remoteUri !== 'string' || remoteUri.length > 8192 || /[\u0000-\u001f\u007f\\]/.test(remoteUri)) {
    throw new Error('远程编辑器链接无效。');
  }
  let parsed: URL;
  try { parsed = new URL(remoteUri); } catch { throw new Error('远程编辑器链接无效。'); }
  if (parsed.protocol !== protocol) throw new Error('远程编辑器链接协议不匹配。');
  if (parsed.username || parsed.password || parsed.search || parsed.hash) throw new Error('远程编辑器链接包含不允许的组件。');
  let uriPath: string;
  if (editor === 'vscode') {
    if (parsed.hostname.toLowerCase() !== `ssh-remote+${host}`.toLowerCase()) throw new Error('远程编辑器链接与工作区主机不匹配。');
    uriPath = parsed.pathname;
  } else {
    if (parsed.hostname.toLowerCase() !== 'vscode-remote') throw new Error('远程编辑器链接与工作区主机不匹配。');
    const prefix = `/ssh-remote+${host}`;
    if (parsed.pathname.slice(0, prefix.length).toLowerCase() !== prefix.toLowerCase() || parsed.pathname[prefix.length] !== '/') {
      throw new Error('远程编辑器链接与工作区主机不匹配。');
    }
    uriPath = parsed.pathname.slice(prefix.length);
  }
  let decoded: string;
  try { decoded = decodeURIComponent(uriPath); } catch { throw new Error('远程编辑器链接无效。'); }
  if (/[\u0000\r\n]/.test(decoded)) throw new Error('远程编辑器链接无效。');
  const relative = filePath.replace(/\\/g, '/');
  const parts = relative.split('/').filter((part) => part && part !== '.');
  if (relative.startsWith('/') || parts.includes('..')) throw new Error('目标文件必须位于当前工作区内。');
  let decodedBase = rawBase;
  try { decodedBase = decodeURIComponent(rawBase); } catch { /* keep the raw spelling */ }
  const basePath = path.posix.normalize(decodedBase.replace(/\\/g, '/'));
  const expectedPath = path.posix.normalize(path.posix.join(basePath, ...parts));
  if (decoded !== expectedPath) throw new Error('远程编辑器链接与目标文件不匹配。');
}

function openFileInEditor(editor: PlatformEditorId, workspacePath: string, filePath: string, remoteUri?: string): Promise<void> {
  if (!Object.hasOwn(IDE_COMMANDS, editor)) throw new Error('不支持的编辑器。');
  if (typeof workspacePath === 'string' && workspacePath.trim().startsWith('ssh://')) {
    if (typeof filePath !== 'string') throw new Error('请选择一个有效的远程工作区文件。');
    if (!remoteUri) throw new Error('远程工作区需要提供远程编辑器链接。');
    assertRemoteEditorUri(editor, workspacePath, filePath, remoteUri);
    // VS Code / Cursor register their product scheme with the OS; the CLI-style
    // `vscode-remote://` URI must be rewritten to the documented open-url form
    // `vscode://vscode-remote/ssh-remote+<alias>/<path>` before handing it over.
    const externalUri = editor === 'vscode'
      ? remoteUri.replace(/^vscode-remote:\/\//, 'vscode://vscode-remote/')
      : remoteUri;
    return shell.openExternal(externalUri);
  }
  if (remoteUri !== undefined) throw new Error('本地工作区不能使用远程编辑器链接。');
  if (typeof workspacePath !== 'string' || !path.isAbsolute(workspacePath) || typeof filePath !== 'string' || !path.isAbsolute(filePath)) {
    throw new Error('请选择一个有效的本地工作区文件。');
  }
  let canonicalRoot: string;
  let canonicalFile: string;
  try {
    canonicalRoot = realpathSync(workspacePath);
    canonicalFile = realpathSync(filePath);
    if (!statSync(canonicalFile).isFile()) throw new Error('目标路径不是文件。');
    const relative = path.relative(canonicalRoot, canonicalFile);
    if (!relative || relative === '..' || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) {
      throw new Error('目标文件必须位于当前工作区中。');
    }
  } catch (error) {
    if (error instanceof Error && ['目标路径不是文件。', '目标文件必须位于当前工作区中。'].includes(error.message)) throw error;
    throw new Error('工作区文件不存在或无法访问。');
  }
  return new Promise((resolve, reject) => {
    const child = spawn(IDE_COMMANDS[editor], [canonicalFile], { detached: true, stdio: 'ignore', windowsHide: true, shell: false });
    child.once('error', (error) => reject('code' in error && error.code === 'ENOENT'
      ? new Error(`未找到 ${editor} 命令行工具。请安装该编辑器并将其命令加入 PATH.`)
      : new Error(`无法启动 ${editor}：${error.message}`)));
    child.once('spawn', () => { child.unref(); resolve(); });
  });
}

/** Pages in the browser panel are ordinary web content: no preload, no Node, their own session, http(s)/blank only. */
function lockDownWebviews() {
  // Protocol allowlist, preference sanitization and guest navigation all live in the
  // security bridge (PACK-03): http(s) only, no file:/javascript:/data:, no preload.
  installWebviewPolicy(app, {
    partition: BROWSER_PARTITION,
    onWindowOpen: (guest, url) => {
      // A link that would open a new window stays in the panel instead.
      if (/^https?:/i.test(url)) void guest.loadURL?.(url);
    },
  });
  app.on('web-contents-created', (_event, contents) => {
    const clearReports = () => {
      const runtimeChanged = runtimeStateByWindow.delete(contents.id);
      const taskChanged = taskHudDataByWindow.delete(contents.id);
      const activityChanged = quitActivityByWindow.delete(contents.id);
      if (runtimeChanged) { syncStreamThrottle(); updateRuntimeState(aggregateRuntimeState()); }
      if (taskChanged) syncTaskHudData();
      if (activityChanged) quitActivitySummary = aggregateQuitActivity();
    };
    contents.once('destroyed', clearReports);
    contents.on('render-process-gone', clearReports);
    if (contents.getType() === 'webview') {
      // Guest navigation is screened by installWebviewPolicy; this listener only adds the panel UX.
      contents.setZoomMode('manual');
      contents.on('before-input-event', (event, input) => {
        if ((input.control || input.meta) && input.key.toLowerCase() === 'f') {
          event.preventDefault();
          if (windowRef && !windowRef.isDestroyed()) windowRef.webContents.send('browser:find');
          return;
        }
        if (input.type === 'keyDown' && (input.control || input.meta)) {
          const key = input.key.toLowerCase();
          const action = key === '+' || key === '=' || key === 'add' ? 'in'
            : key === '-' || key === '_' || key === 'subtract' ? 'out'
              : key === '0' ? 'reset' : null;
          if (action) {
            event.preventDefault();
            if (windowRef && !windowRef.isDestroyed()) windowRef.webContents.send('browser:zoom', {
              webContentsId: contents.id, action,
            });
          }
        }
      });
      contents.on('zoom-changed', (event, direction) => {
        event.preventDefault();
        if (windowRef && !windowRef.isDestroyed()) windowRef.webContents.send('browser:zoom', {
          webContentsId: contents.id, action: direction === 'in' ? 'in' : 'out',
        });
      });
    }
  });
}

function installBrowserSitePermissionPolicy(): void {
  const policy = getBrowserPermissionPolicy();
  const browserSession = session.fromPartition(BROWSER_PARTITION);
  const permissionName = (permission: string): string | null => {
    switch (permission.toLowerCase()) {
      case 'notifications': return 'notifications';
      case 'geolocation': return 'geolocation';
      case 'clipboard-read': return 'clipboard-read';
      case 'clipboard-sanitized-write':
      case 'clipboard-write': return 'clipboard-write';
      case 'media': return 'media';
      case 'display-capture': return 'display-capture';
      case 'midi': return 'midi';
      case 'midisysex': return 'midi-sysex';
      case 'idle-detection': return 'idle-detection';
      case 'speaker-selection': return 'speaker-selection';
      case 'window-management': return 'window-management';
      case 'keyboardlock': return 'keyboard-lock';
      case 'storage-access': return 'storage-access';
      case 'filesystem': return 'file-system';
      case 'fullscreen': return 'fullscreen';
      case 'pointerlock': return 'pointer-lock';
      case 'hid': return 'hid';
      case 'usb': return 'usb';
      case 'serial': return 'serial';
      case 'bluetooth': return 'bluetooth';
      default: return null;
    }
  };
  const requestDecision = async (
    origin: string,
    permission: string,
    options: { mediaTypes?: string[]; devices?: Array<{ id: string; name: string }> } = {},
  ): Promise<boolean> => {
    const mapped = permissionName(permission);
    if (!mapped || !isEmbeddedBrowserPermission(mapped)) return false;
    const response = await policy.request(origin, mapped, options);
    return Boolean(response && response.choice !== 'deny');
  };
  const originFromUrl = (value: unknown): string => {
    if (typeof value !== 'string') return '';
    try { return new URL(value).origin; } catch { return ''; }
  };

  browserSession.setPermissionRequestHandler?.((contents, permission, callback, details) => {
    const info = details as {
      requestingUrl?: unknown; securityOrigin?: unknown; mediaTypes?: unknown;
    };
    const origin = typeof info.securityOrigin === 'string' ? info.securityOrigin
      : typeof info.requestingUrl === 'string' ? info.requestingUrl : contents.getURL();
    const mediaTypes = Array.isArray(info.mediaTypes)
      ? info.mediaTypes.filter((item): item is string => typeof item === 'string')
      : [];
    void requestDecision(origin, permission, { mediaTypes }).then(callback).catch(() => callback(false));
  });
  browserSession.setPermissionCheckHandler?.((_contents, permission, origin) => {
    const mapped = permissionName(permission);
    return Boolean(mapped && policy.isAllowed(origin, mapped));
  });

  // Screen-share source picker: the prompt carries the real desktopCapturer
  // sources and the chosen id comes back to this callback.
  const displayMediaHandler = (browserSession as unknown as {
    setDisplayMediaRequestHandler?: (
      handler: (request: { securityOrigin?: string; frame?: { url?: string }; audioRequested?: boolean },
                callback: (streams: unknown) => void) => void,
      options?: { useSystemPicker?: boolean },
    ) => void;
  }).setDisplayMediaRequestHandler;
  if (typeof displayMediaHandler === 'function') {
    displayMediaHandler.call(browserSession, async (request, callback) => {
      const origin = request.securityOrigin
        || (() => { try { return request.frame?.url ? new URL(request.frame.url).origin : ''; } catch { return ''; } })();
      try {
        const { desktopCapturer } = await import('electron');
        const sources = await desktopCapturer.getSources({
          types: ['screen', 'window'], thumbnailSize: { width: 0, height: 0 }, fetchWindowIcons: false,
        });
        const devices = sources.map((source) => ({ id: source.id, name: source.name }));
        if (!devices.length) { callback({}); return; }
        let chosen: string | undefined;
        if (policy.isAllowed(origin, 'display-capture')) {
          chosen = devices[0].id;
        } else {
          const response = await policy.request(origin, 'display-capture', { sources: devices });
          if (!response || response.choice === 'deny') { callback({}); return; }
          chosen = response.deviceId || devices[0].id;
        }
        const source = sources.find((item) => item.id === chosen) ?? sources[0];
        callback({
          video: source,
          ...(request.audioRequested ? { audio: 'loopback' } : {}),
        });
      } catch {
        callback({});
      }
    }, { useSystemPicker: false });
  }

  // Device selection handlers.  Each prompt lists the devices Chromium
  // discovered; an offline/cancelled prompt selects nothing (fail closed).
  const bindDeviceSelector = (
    eventName: string,
    permission: string,
    select: (event: any, details: any, callback: (id: string) => void) => boolean,
  ): void => {
    const sessionEvents = browserSession as unknown as {
      on?: (name: string, listener: (...args: any[]) => void) => void;
    };
    if (typeof sessionEvents.on !== 'function') return;
    sessionEvents.on(eventName, (event: any, details: any, callback: (id: string) => void) => {
      try {
        if (select(event, details, callback)) return;
      } catch { /* fall through to the fail-closed callback */ }
      callback('');
    });
  };
  const decideDevice = (
    origin: string,
    permission: string,
    deviceList: Array<{ id: string; name: string }>,
    callback: (id: string) => void,
  ): void => {
    void policy.request(origin, permission, { devices: deviceList }).then((response) => {
      if (!response || response.choice === 'deny') { callback(''); return; }
      callback(response.deviceId || deviceList[0]?.id || '');
    }).catch(() => callback(''));
  };
  bindDeviceSelector('select-hid-device', 'hid', (event, details, callback) => {
    const devices = (Array.isArray(details?.deviceList) ? details.deviceList : []).map(
      (device: any, index: number) => ({
        id: String(device?.deviceId ?? index),
        name: String(device?.name || `HID device ${index + 1}`),
      }),
    );
    decideDevice(originFromUrl(details?.frame?.url), 'hid', devices, callback);
    return true;
  });
  bindDeviceSelector('select-usb-device', 'usb', (event, details, callback) => {
    const devices = (Array.isArray(details?.deviceList) ? details.deviceList : []).map(
      (device: any, index: number) => ({
        id: String(device?.deviceId ?? index),
        name: String(device?.name || `USB device ${index + 1}`),
      }),
    );
    decideDevice(originFromUrl(details?.frame?.url), 'usb', devices, callback);
    return true;
  });
  bindDeviceSelector('select-serial-port', 'serial', (event, portList, callback) => {
    const devices = (Array.isArray(portList) ? portList : []).map((port: any, index: number) => ({
      id: String(port?.portId ?? index),
      name: String(port?.displayName || port?.portName || `Serial port ${index + 1}`),
    }));
    decideDevice(originFromUrl(event?.sender?.getURL?.()), 'serial', devices, callback);
    return true;
  });
  bindDeviceSelector('select-bluetooth-device', 'bluetooth', (event, deviceList, callback) => {
    event?.preventDefault?.();
    const devices = (Array.isArray(deviceList) ? deviceList : []).map((device: any, index: number) => ({
      id: String(device?.deviceId ?? index),
      name: String(device?.deviceName || `Bluetooth device ${index + 1}`),
    }));
    decideDevice(originFromUrl(event?.sender?.getURL?.()), 'bluetooth', devices, callback);
    return true;
  });
}

function allowsBackendRequest(contents: Electron.WebContents, request: Electron.OnBeforeSendHeadersListenerDetails): boolean {
  if (contents.getType() === 'webview') return false;
  const pageUrl = contents.getURL();
  const owner = BrowserWindow.fromWebContents(contents);
  const url = new URL(request.url);
  const method = request.method;
  if (owner && owner === floatingComposerWindow) {
    return isAuxiliaryPageUrl(pageUrl, 'floating-composer.html') && url.protocol === 'http:' && method === 'POST' && url.pathname === '/api/quick-write';
  }
  if (owner && owner === petOverlayWindow) {
    return isAuxiliaryPageUrl(pageUrl, 'pet-overlay.html') && url.protocol === 'http:' && method === 'GET'
      && (url.pathname === '/api/pets' || /^\/api\/pets\/[a-z0-9][a-z0-9_-]{0,47}\/avatar$/.test(url.pathname));
  }
  if (owner && owner === voiceHudWindow) {
    return isAuxiliaryPageUrl(pageUrl, 'voice-hud.html') && url.protocol === 'ws:' && method === 'GET' && url.pathname === '/ws/asr';
  }
  if (owner && owner === taskHudWindow) return false;
  return isTrustedAtlasPageUrl(pageUrl);
}

function attachBackendToken() {
  const port = process.env.ATLAS_PORT ?? '8765';
  const urls = ['127.0.0.1', 'localhost'].flatMap((host) => [`http://${host}:${port}/*`, `ws://${host}:${port}/*`]);
  session.defaultSession.webRequest.onBeforeSendHeaders({ urls }, (details, callback) => {
    // The app uses the full API. Each auxiliary window gets credentials only for its own
    // endpoints, and workspace previews and webviews never receive a backend credential.
    const fromSubframe = details.resourceType === 'subFrame' || Boolean(details.frame?.parent);
    if (fromSubframe) { callback({ requestHeaders: details.requestHeaders }); return; }
    let trustedContents = false;
    const id = details.webContentsId;
    if (typeof id === 'number') {
      const contents = webContents?.fromId?.(id);
      // The token guard re-checks the *current* page URL and revokes the credential while
      // a navigation is in flight, so a window that leaves the app never keeps the token.
      trustedContents = Boolean(contents && !contents.isDestroyed()
        && backendTokenGuard.allows(contents) && allowsBackendRequest(contents, details));
    }
    if (!trustedContents) { callback({ requestHeaders: details.requestHeaders }); return; }
    callback({ requestHeaders: { ...details.requestHeaders, 'X-Atlas-Api-Token': process.env.ATLAS_API_TOKEN ?? '' } });
  });
}

export async function recoverRendererCrash(win: BrowserWindow, details: { reason: string; exitCode: number }): Promise<void> {
  if (details.reason === 'clean-exit') return;
  saveDesktopCrashReport('renderer-process-gone', { ...details, processType: 'renderer' });
  try {
    const { response } = await dialog.showMessageBox(win, {
      type: 'error', title: 'Atlas 页面意外退出',
      message: '请选择恢复方式。安全模式会禁用全部插件、扩展和 MCP，并重新启动后端。',
      buttons: ['重新加载', '禁用全部插件并重启', '稍后'], defaultId: 0, cancelId: 2,
    });
    if (response === 2) return;
    if (response === 1) await restartBackendNow('renderer_crash_safe_mode', true);
    if (!win.isDestroyed()) win.webContents.reload();
  } catch {
    saveDesktopCrashReport('renderer-recovery-failed', { action: 'reload-or-safe-mode-restart' });
    if (!win.isDestroyed()) win.webContents.reload();
  }
}

export function createWindow() {
  if (windowRef && !windowRef.isDestroyed()) {
    if (!GUI_HIDDEN) {
      windowRef.show();
      windowRef.focus();
    }
    return;
  }
  const bounds = restoredWindowBounds();
  windowRef = new BrowserWindow(mainWindowOptions({ bounds, mainDir: here, guiHidden: GUI_HIDDEN, icon: themeIcon('dark') }));
  const hostWindow = windowRef;
  browserHost?.dispose();
  browserHost = createElectronBrowserHost({
    getWindow: () => (hostWindow.isDestroyed() ? null : hostWindow),
    partition: BROWSER_PARTITION,
    residency: browserTabResidencyRegistry.attach(`window-${hostWindow.id}`),
    onEvent: (event) => {
      if (!hostWindow.isDestroyed()) hostWindow.webContents.send(BROWSER_HOST_EVENT_CHANNEL, event);
    },
  });
  registerStreamingWindow(windowRef);
  windowRef.once('ready-to-show', () => { if (!GUI_HIDDEN && !explicitQuit && !process.argv.includes('--background')) windowRef?.show(); });
  windowRef.setAlwaysOnTop(platformPreferences.alwaysOnTop);
  bindTitlebarAppearance(windowRef, 'main');
  let boundsSaveTimer: NodeJS.Timeout | undefined;
  const persistBounds = () => {
    if (!windowRef || windowRef.isDestroyed() || windowRef.isMaximized() || windowRef.isMinimized()) return;
    clearTimeout(boundsSaveTimer);
    boundsSaveTimer = setTimeout(() => {
      if (!windowRef || windowRef.isDestroyed() || windowRef.isMaximized() || windowRef.isMinimized()) return;
      const current = windowRef.getBounds();
      savePlatformPreferences({ ...platformPreferences, windowBounds: { x: current.x, y: current.y, width: current.width, height: current.height } });
    }, 250);
  };
  windowRef.on('move', persistBounds);
  windowRef.on('resize', persistBounds);

  windowRef.on('maximize', () => windowRef?.webContents.send('window:maximize-change', true));
  windowRef.on('unmaximize', () => windowRef?.webContents.send('window:maximize-change', false));
  windowRef.on('enter-full-screen', () => windowRef?.webContents.send('window:fullscreen-change', true));
  windowRef.on('leave-full-screen', () => windowRef?.webContents.send('window:fullscreen-change', false));
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  // The app window carries the preload API and its requests get the backend token, so it must
  // never become a window onto someone else's page: links open in the system browser instead,
  // and navigation away from the app is refused.
  // The app window carries the preload API and its requests get the backend token, so it must
  // never become a window onto someone else's page: links open in the system browser instead,
  // and navigation away from the app is refused. `atlas:` links are routed into the deep-link queue.
  attachWindowNavigationGuard(windowRef, appWindowNavigationPolicy(
    (url) => isTrustedAppUrl(url, APP_TRUST),
    {
      openExternal: (url) => { void shell.openExternal(url); },
      onBlockedNavigation: (url, kind) => { if (kind !== 'window-open' && /^atlas:/i.test(url)) receiveAtlasDeepLink(url); },
    },
  ));
  backendTokenGuard.watch(windowRef.webContents, (url) => isTrustedAppUrl(url, APP_TRUST));
  const win = windowRef;
  const loadApp = () => {
    if (devUrl) void win.loadURL(devUrl);
    else void win.loadFile(path.join(here, '../../dist/index.html'));
  };
  loadApp();
  // Recover a dead renderer with a reload or a plugin-disabled restart.
  win.webContents.on('render-process-gone', (_event, details) => {
    desktopLogger().error('desktop.renderer-process-gone', {
      reason: String(details?.reason ?? ''),
      exitCode: Number(details?.exitCode ?? 0),
    });
    void recoverRendererCrash(win, details);
  });
  let loadRetries = 0;
  win.webContents.on('did-fail-load', (_event, code, description, url, isMainFrame) => {
    if (!isMainFrame || code === -3) return; // -3: aborted by a newer navigation
    if (loadRetries >= 5) return;
    loadRetries += 1;
    setTimeout(() => loadApp(), 500 * loadRetries);
  });
  win.webContents.on('did-finish-load', () => { loadRetries = 0; });
  // Electron ships no right-click menu; give inputs and selected text the usual
  // edit menu. Pages that open their own menu call preventDefault and skip this.
  win.webContents.on('context-menu', (_event, params) => {
    const { editFlags, isEditable, selectionText } = params;
    const hasSelection = selectionText.trim().length > 0;
    if (!isEditable && !hasSelection) return;
    const items: Electron.MenuItemConstructorOptions[] = isEditable
      ? [
        { label: '撤销', role: 'undo', enabled: editFlags.canUndo },
        { label: '重做', role: 'redo', enabled: editFlags.canRedo },
        { type: 'separator' },
        { label: '剪切', role: 'cut', enabled: editFlags.canCut },
        { label: '复制', role: 'copy', enabled: editFlags.canCopy },
        { label: '粘贴', role: 'paste', enabled: editFlags.canPaste },
        { type: 'separator' },
        { label: '全选', role: 'selectAll', enabled: editFlags.canSelectAll },
      ]
      : [{ label: '复制', role: 'copy' }, { label: '全选', role: 'selectAll' }];
    if (hasSelection) items.push({ type: 'separator' }, {
      label: '随手写 / 改写选中文字',
      click: () => showFloatingComposer({ selectedText: selectionText.trim(), conversationId: screenshotContext.conversationId }),
    });
    Menu.buildFromTemplate(items).popup({ window: win });
  });
  win.webContents.on('did-start-loading', () => {
    if (deepLinkSubscriber === win.webContents) {
      deepLinkSubscriber = null;
      deepLinks.detach();
    }
  });
  win.webContents.on('did-finish-load', () => {
    win.webContents.send(BACKEND_STARTUP_CHANNEL, lastProgress);
    for (const transcript of pendingVoiceHudResults.splice(0)) {
      win.webContents.send('app:voice-hud-result', transcript);
    }
  });
  windowRef.on('close', (event) => {
    if (explicitQuit || shutdownStarted) return;
    event.preventDefault();
    disposeVoiceHud();
    if (quitActivitySummary.runningTasks === 0 && quitActivitySummary.scheduledTasks === 0) {
      windowRef?.hide();
      return;
    }
    if (closePromptOpen) return;
    closePromptOpen = true;
    const owner = windowRef;
    if (!owner || owner.isDestroyed()) { closePromptOpen = false; return; }
    void dialog.showMessageBox(owner, {
      type: 'warning',
      title: '关闭 Atlas',
      message: '当前仍有本地运行或排期任务。',
      detail: activityDetail(),
      buttons: ['继续后台运行', '退出并中断任务', '取消'],
      defaultId: 0,
      cancelId: 2,
      noLink: true,
    }).then(({ response }) => {
      closePromptOpen = false;
      if (response === 0) windowRef?.hide();
      else if (response === 1) { explicitQuit = true; app.quit(); }
    }).catch(() => { closePromptOpen = false; });
  });
  windowRef.on('closed', () => {
    windowRef = null;
    browserHost?.dispose();
    browserHost = null;
    disposeVoiceHud();
    // The overlay has no owner renderer left; never leave an orphan always-on-top window.
    disposeCuaOverlay();
  });
}

const hasSingleInstanceLock = claimSingleInstance(app, {
  receiveDeepLink: receiveAtlasDeepLink,
  focusMainWindow: focusAtlasWindow,
  focusConversationWindow: (conversationId) => {
    const owner = windows.get(conversationWindowKey(conversationId));
    if (!owner || owner.isDestroyed()) return false;
    if (owner.isMinimized()) owner.restore();
    owner.show();
    owner.focus();
    return true;
  },
}, { knownConversations: () => windows.conversationIds() });

if (hasSingleInstanceLock && process.versions.electron) {
  installCrashForensics({
    log: (detail) => saveDesktopCrashReport('main-process-error', { detail }),
    flush: () => { /* The crash report is written synchronously. */ },
    fatalExit: (code) => app.exit(code),
  });
  app.on('child-process-gone', (_event, details) => {
    desktopLogger().warn('desktop.child-process-gone', {
      type: String(details?.type ?? ''),
      reason: String(details?.reason ?? ''),
      exitCode: Number(details?.exitCode ?? 0),
    });
    if (explicitQuit || shutdownStarted || !shouldRetryWithSoftwareRendering({
      platform: process.platform, processType: details.type, exitCode: details.exitCode, alreadyRetried: softwareRenderingRetry,
    })) return;
    softwareRenderingRetry = true;
    saveDesktopCrashReport('windows-gpu-process-gone', { ...details });
    markExpectedExit('software-rendering');
    app.relaunch({ args: [...process.argv.slice(1), SOFTWARE_RENDERING_ARG] });
    explicitQuit = true;
    app.quit();
  });
}

ipcMain.handle('deep-link:subscribe', (event) => {
  assertTrustedAppSender(event);
  deepLinkSubscriber = event.sender;
  // Routes queued before this subscription are returned once (existing IPC contract).
  return deepLinks.attach((route) => {
    if (!event.sender.isDestroyed()) event.sender.send('app:deep-link', route);
  });
});
ipcMain.on('deep-link:unsubscribe', (event) => {
  if (deepLinkSubscriber === event.sender) {
    deepLinkSubscriber = null;
    deepLinks.detach();
  }
});
ipcMain.handle('conversation:open-window', (event, conversationId?: unknown, newSession?: unknown, turnNumber?: unknown) => {
  assertTrustedAppSender(event);
  if (conversationId !== undefined && typeof conversationId !== 'string') throw new Error('无效的会话 ID。');
  if (turnNumber !== undefined && (typeof turnNumber !== 'number' || !Number.isInteger(turnNumber))) {
    throw new Error('无效的对话轮次。');
  }
  openConversationWindow(
    conversationId as string | undefined, newSession === true,
    turnNumber as number | undefined,
  );
});
ipcMain.handle('app:focus-window', (event) => {
  assertTrustedAppSender(event);
  const target = senderWindow(event) ?? windowRef;
  if (!target || target.isDestroyed()) return;
  if (target.isMinimized()) target.restore();
  target.show();
  target.focus();
});
ipcMain.handle('pet-overlay:toggle', (event) => {
  assertTrustedAppSender(event);
  return togglePetOverlay();
});
ipcMain.handle('pet-overlay:show', (event) => {
  assertTrustedAppSender(event);
  return showPetOverlay();
});
ipcMain.handle('pet-overlay:refresh', (event) => {
  assertTrustedAppSender(event);
  if (petOverlayWindow && !petOverlayWindow.isDestroyed()) petOverlayWindow.webContents.send('pet-overlay:refresh');
});
ipcMain.on('pet-overlay:ready', (event) => {
  if (isAuxiliarySender(event, petOverlayWindow)) event.sender.send('pet-overlay:state', runtimeState);
});
ipcMain.on('pet-overlay:hide', (event) => {
  if (isAuxiliarySender(event, petOverlayWindow)) petOverlayWindow?.close();
});
// Cross-window CUA step overlay. Only the app shell may drive it; the payload is
// re-normalised and bounded inside cuaOverlay, never trusted as rendered HTML.
// Each operation event renews the window, but a stale step must not sit on top
// of the desktop forever: ZCode bounds one trigger to ten seconds.
let cuaOverlayHideTimer: ReturnType<typeof setTimeout> | null = null;
const CUA_OVERLAY_VISIBLE_MS = 10_000;
function scheduleCuaOverlayHide(): void {
  if (cuaOverlayHideTimer) clearTimeout(cuaOverlayHideTimer);
  cuaOverlayHideTimer = setTimeout(() => {
    cuaOverlayHideTimer = null;
    hideCuaOverlay();
  }, CUA_OVERLAY_VISIBLE_MS);
  cuaOverlayHideTimer.unref?.();
}
ipcMain.on(CUA_OVERLAY_SHOW_CHANNEL, (event, content: unknown) => {
  if (!isTrustedSenderEvent(event, APP_SENDER_POLICY)) return;
  showCuaOverlay(content && typeof content === 'object' ? content as CuaOverlayContent : undefined);
  scheduleCuaOverlayHide();
});
ipcMain.on(CUA_OVERLAY_HIDE_CHANNEL, (event) => {
  if (!isTrustedSenderEvent(event, APP_SENDER_POLICY)) return;
  if (cuaOverlayHideTimer) {
    clearTimeout(cuaOverlayHideTimer);
    cuaOverlayHideTimer = null;
  }
  hideCuaOverlay();
});
// Independent Resource Manager window: same renderer, ?sheet=resources. The app
// guards and backend token are attached before its first load.
ipcMain.on(RESOURCE_MANAGER_OPEN_CHANNEL, (event) => {
  if (!isTrustedSenderEvent(event, APP_SENDER_POLICY)) return;
  openResourceManagerWindow({
    devServerUrl: process.env.VITE_DEV_SERVER_URL,
    rendererFile: path.join(here, '../../dist/index.html'),
    preloadPath: path.join(here, '../preload/index.cjs'),
    onCreated: (win) => {
      backendTokenGuard.watch(win.webContents, (url) => isTrustedAppUrl(url, APP_TRUST));
      guardAppPageNavigation(win);
    },
  });
});
// Electron's own process metrics (Browser/renderer/GPU/utility). Only the trusted
// app bundle may read them; the projection keeps command lines and paths in main.
ipcMain.handle(APP_METRICS_CHANNEL, (event): ElectronAppMetric[] => {
  assertTrustedAppSender(event);
  try {
    return projectAppMetrics(app.getAppMetrics());
  } catch {
    // A metrics sample is best-effort: an unavailable source yields no extra rows.
    return [];
  }
});
ipcMain.handle('side-chat:open-window', (event, conversationId: unknown, initialQuestion?: unknown) => {
  assertTrustedAppSender(event);
  if (typeof conversationId !== 'string') throw new Error('无效的会话 ID。');
  if (initialQuestion !== undefined && typeof initialQuestion !== 'string') throw new Error('无效的旁聊问题。');
  openSideChatWindow(conversationId, initialQuestion as string | undefined);
});
ipcMain.handle('screenshot:list-windows', async (event): Promise<CaptureWindowOption[]> => {
  assertTrustedAppSender(event);
  const sources = await desktopCapturer.getSources({ types: ['window'], thumbnailSize: { width: 360, height: 220 }, fetchWindowIcons: true });
  return sources.filter((source) => source.name.trim() && !source.thumbnail.isEmpty()).map((source) => ({
    id: source.id, title: source.name.slice(0, 160), thumbnail: source.thumbnail.toDataURL(),
  }));
});
ipcMain.handle('screenshot:capture-window', async (event, sourceId: unknown, conversationId: unknown): Promise<RecentScreenshot> => {
  assertTrustedAppSender(event);
  if (typeof sourceId !== 'string' || sourceId.length > 512 || typeof conversationId !== 'string' || (conversationId && !/^[A-Za-z0-9_-]{1,128}$/.test(conversationId))) {
    throw new Error('请选择有效的窗口和目标会话。');
  }
  const sources = await desktopCapturer.getSources({ types: ['window'], thumbnailSize: { width: 1920, height: 1200 } });
  const source = sources.find((item) => item.id === sourceId);
  if (!source || source.thumbnail.isEmpty()) throw new Error('所选窗口已关闭或系统未返回截图。');
  const dataUrl = screenshotDataUrl(source.thumbnail);
  pruneRecentScreenshots();
  const screenshot: RecentScreenshot = { id: randomUUID(), title: source.name.slice(0, 160), capturedAt: Date.now(), dataUrl };
  recentScreenshots.unshift(screenshot); recentScreenshots.splice(8);
  return screenshot;
});
ipcMain.handle('screenshot:list-recent', (event) => {
  assertTrustedAppSender(event);
  pruneRecentScreenshots();
  return recentScreenshots.map((item) => ({ ...item }));
});
ipcMain.handle('screenshot:delete-recent', (event, id: unknown) => {
  assertTrustedAppSender(event);
  if (typeof id === 'string') {
    const index = recentScreenshots.findIndex((item) => item.id === id);
    if (index >= 0) recentScreenshots.splice(index, 1);
  }
});
/**
 * Read the current clipboard image. Electron 44 replaced the synchronous
 * clipboard.readImage with the async ClipboardItem API, while older runtimes (and the
 * packaged Electron this app may attach to) still expose readImage; support both.
 */
async function readClipboardNativeImage(): Promise<Electron.NativeImage | null> {
  const legacy = (clipboard as unknown as { readImage?: () => Electron.NativeImage }).readImage;
  if (typeof legacy === 'function') {
    const image = legacy.call(clipboard);
    if (image && !image.isEmpty()) return image;
  } else {
    const items = await clipboard.read();
    for (const item of items) {
      const type = item.types.find((value) => value.toLowerCase().startsWith('image/'));
      if (type === undefined) continue;
      const payload = await item.getType(type);
      if (typeof payload === 'string' || typeof (payload as { arrayBuffer?: unknown }).arrayBuffer !== 'function') continue;
      const bytes = Buffer.from(await (payload as Blob).arrayBuffer());
      const image = nativeImage.createFromBuffer(bytes);
      if (!image.isEmpty()) return image;
    }
  }
  const bytes = await readWslWindowsClipboardImage();
  return bytes ? nativeImage.createFromBuffer(bytes) : null;
}

ipcMain.handle('browser:site-permissions:get', (event, rawOrigin: unknown) => {
  assertTrustedAppSender(event);
  const policy = getBrowserPermissionPolicy();
  const origin = typeof rawOrigin === 'string' ? normalizeSitePermissionOrigin(rawOrigin) : null;
  if (!origin) return { origin: null, permissions: {} };
  return { origin, permissions: policy.get(origin) };
});
ipcMain.handle('browser:site-permissions:set', (event, rawOrigin: unknown, rawPermission: unknown, enabled: unknown) => {
  assertTrustedAppSender(event);
  const policy = getBrowserPermissionPolicy();
  const origin = typeof rawOrigin === 'string' ? normalizeSitePermissionOrigin(rawOrigin) : null;
  const permission = typeof rawPermission === 'string' && isEmbeddedBrowserPermission(rawPermission)
    ? rawPermission : null;
  if (!origin || !permission || typeof enabled !== 'boolean') return { ok: false };
  const permissions = policy.set(origin, permission, enabled);
  return { ok: true, origin, permissions };
});
ipcMain.handle('browser:site-permissions:respond', (event, rawReply: unknown) => {
  assertTrustedAppSender(event);
  if (!rawReply || typeof rawReply !== 'object' || Array.isArray(rawReply)) return { ok: false };
  const reply = rawReply as Record<string, unknown>;
  const requestId = Number(reply.requestId);
  const choice = reply.choice;
  if (!Number.isInteger(requestId) || requestId <= 0
    || (choice !== 'allow-once' && choice !== 'allow-site' && choice !== 'deny')) {
    return { ok: false };
  }
  const resolved = getBrowserPermissionPolicy().resolve(requestId, {
    choice,
    ...(typeof reply.deviceId === 'string' && reply.deviceId ? { deviceId: reply.deviceId } : {}),
  });
  return { ok: resolved };
});

// The WebContentsView host is main-window-only; conversation windows keep the
// <webview> fallback because their coordinate space is not the host's contentView.
registerBrowserHostIpc({
  getHost: () => browserHost,
  assertTrustedSender: (event) => {
    assertTrustedAppSender(event);
    if (!windowRef || senderWindow(event) !== windowRef) throw new Error('浏览器宿主只在主窗口可用。');
  },
});
// Bounded CDP control for exactly those embedded tab WebContents (never any other webContents).
registerBrowserCdpIpc({
  getHost: () => browserHost,
  assertTrustedSender: (event) => {
    assertTrustedAppSender(event);
    if (!windowRef || senderWindow(event) !== windowRef) throw new Error('浏览器 CDP 只在主窗口可用。');
  },
});

ipcMain.handle('platform:get-settings', (event) => {
  assertTrustedAppSender(event);
  return platformSettingsSnapshot();
});
ipcMain.handle('clipboard:read-image', async (event) => {
  assertTrustedAppSender(event);
  // The real clipboard is read only for this explicit, trusted request.
  return readClipboardImage({ readImage: readClipboardNativeImage }, clipboardImageLimits());
});
ipcMain.handle('device:info', (event) => {
  assertTrustedAppSender(event);
  return readHostDeviceInfo();
});
const fileDropGrants = new WeakMap<Electron.WebContents, FileDragGrants>();
ipcMain.handle('file-drag:validate', (event, request: unknown) => {
  assertTrustedAppSender(event);
  return validateDroppedPaths(request, fileDropGrants.get(event.sender)?.getRoots(), false);
});
ipcMain.handle('update-channel:get', (event) => {
  assertTrustedAppSender(event);
  return getUpdateChannelState();
});
ipcMain.handle('update-channel:set', (event, channel: unknown) => {
  assertTrustedAppSender(event);
  if (!isUpdateChannel(channel)) throw new Error('更新渠道无效。');
  return switchUpdateChannel(channel);
});
ipcMain.handle('platform:get-system-access-status', (event) => {
  assertTrustedAppSender(event);
  return getSystemAccessStatus();
});
ipcMain.handle('platform:retry-session-screenshot', async (event) => {
  assertTrustedAppSender(event);
  const { conversationId, lastInteractionAt } = screenshotContext;
  if (!conversationId || Date.now() - lastInteractionAt > 60_000) {
    return { started: false, reason: '请先打开一个会话并进行一次交互，然后再试。' };
  }
  await captureSessionScreenshot();
  return { started: true };
});
ipcMain.handle('platform:request-system-access', async (event) => {
  assertTrustedAppSender(event);
  if (process.platform === 'darwin') {
    try { systemPreferences.isTrustedAccessibilityClient(true); } catch { /* OS permission APIs are version-specific */ }
    try { await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 16, height: 16 } }); } catch { /* A denied screen permission is reported below. */ }
  }
  return getSystemAccessStatus();
});
ipcMain.handle('platform:open-system-privacy-settings', async (event, section: unknown) => {
  assertTrustedAppSender(event);
  if (process.platform === 'darwin') await shell.openExternal(section === 'accessibility'
    ? 'x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility'
    : 'x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture');
});
ipcMain.handle('platform:set-always-on-top', (event, enabled: unknown) => {
  assertTrustedAppSender(event);
  if (typeof enabled !== 'boolean') throw new Error('置顶设置必须是布尔值。');
  savePlatformPreferences({ ...platformPreferences, alwaysOnTop: enabled });
  if (windowRef && !windowRef.isDestroyed()) windowRef.setAlwaysOnTop(enabled);
  return platformSettingsSnapshot();
});
ipcMain.handle('platform:set-keep-awake', (event, enabled: unknown) => {
  assertTrustedAppSender(event);
  if (typeof enabled !== 'boolean') throw new Error('防休眠设置必须是布尔值。');
  keepAwakeEnabled = enabled;
  updateRuntimeState(runtimeState);
});
ipcMain.on('voice-hud:ready', (event) => {
  if (!voiceHudWindow || !isAuxiliarySender(event, voiceHudWindow)) return;
  voiceHudReady = true;
  showVoiceHudWhenReady(voiceHudWindow);
});
ipcMain.on('voice-hud:hide', (event) => {
  if (!voiceHudWindow || !isAuxiliarySender(event, voiceHudWindow)) return;
  voiceHudRequested = false;
  voiceHudWindow.hide();
});
ipcMain.on('voice-hud:result', (event, value: unknown) => {
  if (!isAuxiliarySender(event, voiceHudWindow) || typeof value !== 'string') return;
  const transcript = value.trim().slice(0, 12000);
  if (!transcript) return;
  const deliver = () => {
    if (windowRef && !windowRef.isDestroyed()) windowRef.webContents.send('app:voice-hud-result', transcript);
  };
  if (!windowRef || windowRef.isDestroyed()) {
    // Keep the result until the user next opens Atlas; never raise the window
    // merely because a dictation completed in another app.
    pendingVoiceHudResults.push(transcript);
    return;
  }
  if (windowRef.webContents.isLoading()) windowRef.webContents.once('did-finish-load', deliver);
  else deliver();
});

ipcMain.on('runtime:set-state', (event, state: unknown) => {
  assertTrustedAppSender(event);
  if (state === 'running' || state === 'waiting' || state === 'idle') {
    if (runtimeStateByWindow.get(event.sender.id) === state) return;
    runtimeStateByWindow.set(event.sender.id, state);
    if (streamingWindows.has(event.sender.id)) syncStreamThrottle();
    if (aggregateRuntimeState() === runtimeState) return;
    scheduleRuntimeStateUpdate();
  }
});
ipcMain.handle('task-hud:toggle', (event) => { assertTrustedAppSender(event); return toggleTaskHud(); });
ipcMain.on('browser:address-shortcut-target', (event, rawId: unknown) => {
  assertTrustedAppSender(event);
  if (browserAddressShortcutTarget && browserAddressShortcutListener) browserAddressShortcutTarget.removeListener('before-input-event', browserAddressShortcutListener);
  browserAddressShortcutTarget = null; browserAddressShortcutListener = null;
  if (typeof rawId !== 'number' || !Number.isInteger(rawId)) return;
  const guest = webContents.fromId(rawId);
  if (!guest || guest.isDestroyed()) return;
  browserAddressShortcutTarget = guest;
  browserAddressShortcutListener = (inputEvent, input) => {
    if (input.type !== 'keyDown' || !(input.control || input.meta) || input.key.toLowerCase() !== 'l') return;
    inputEvent.preventDefault();
    const owner = senderWindow(event);
    if (owner && !owner.isDestroyed()) owner.webContents.send('browser:focus-address');
  };
  guest.on('before-input-event', browserAddressShortcutListener);
});
ipcMain.on('task-hud:update', (event, raw: unknown) => {
  assertTrustedAppSender(event);
  if (!raw || typeof raw !== 'object') return;
  const data = raw as Record<string, unknown>;
  if (data.state !== 'running' && data.state !== 'waiting' && data.state !== 'idle') return;
  const next: TaskHudData = {
    state: data.state,
    summary: typeof data.summary === 'string' ? data.summary.slice(0, 180) : '',
    conversationId: typeof data.conversationId === 'string' ? data.conversationId.slice(0, 128) : '',
  };
  const previous = taskHudDataByWindow.get(event.sender.id);
  if (next.state === previous?.state && next.summary === previous.summary && next.conversationId === previous.conversationId) return;
  taskHudDataByWindow.delete(event.sender.id);
  taskHudDataByWindow.set(event.sender.id, next);
  syncTaskHudData();
});
ipcMain.on('task-hud:ready', (event) => {
  if (!isAuxiliarySender(event, taskHudWindow)) return;
  event.sender.send('task-hud:data', taskHudData);
  event.sender.send('task-hud:click-through-state', taskHudClickThrough);
});
ipcMain.on('task-hud:click-through', (event, enabled: unknown) => {
  if (!taskHudWindow || !isAuxiliarySender(event, taskHudWindow) || typeof enabled !== 'boolean') return;
  setTaskHudClickThrough(taskHudWindow, enabled);
});
ipcMain.on('task-hud:return', (event) => {
  if (!isAuxiliarySender(event, taskHudWindow)) return;
  focusAtlasWindow();
  if (taskHudData.conversationId && windowRef && !windowRef.isDestroyed()) {
    windowRef.webContents.send('task-hud:return', taskHudData.conversationId);
  }
});
ipcMain.on('task-hud:hide', (event) => {
  if (isAuxiliarySender(event, taskHudWindow)) taskHudWindow?.hide();
});
ipcMain.on('task-hud:close', (event) => {
  if (isAuxiliarySender(event, taskHudWindow)) taskHudWindow?.close();
});
ipcMain.on('app:set-quit-activity', (event, summary: unknown) => {
  assertTrustedAppSender(event);
  if (!summary || typeof summary !== 'object') return;
  const value = summary as Record<string, unknown>;
  const count = (raw: unknown) => typeof raw === 'number' && Number.isFinite(raw) ? Math.max(0, Math.min(10000, Math.floor(raw))) : 0;
  const next = { runningTasks: count(value.runningTasks), scheduledTasks: count(value.scheduledTasks) };
  const previous = quitActivityByWindow.get(event.sender.id);
  if (previous && previous.runningTasks === next.runningTasks && previous.scheduledTasks === next.scheduledTasks) return;
  quitActivityByWindow.set(event.sender.id, next);
  const aggregate = aggregateQuitActivity();
  if (aggregate.runningTasks === quitActivitySummary.runningTasks && aggregate.scheduledTasks === quitActivitySummary.scheduledTasks) return;
  quitActivitySummary = aggregate;
});
ipcMain.handle('app:quit-request', async (event) => {
  assertTrustedAppSender(event);
  return requestExplicitQuit(BrowserWindow.fromWebContents(event.sender));
});
ipcMain.handle('platform:set-open-at-login', (event, enabled: unknown) => {
  assertTrustedAppSender(event);
  if (typeof enabled !== 'boolean') throw new Error('开机自启设置必须是布尔值。');
  setOpenAtLogin(enabled);
  return platformSettingsSnapshot();
});
/**
 * The only path that ends a running backend. It is user-initiated (tray menu, explicit
 * restart IPC), never a probe result: a slow answer is not a reason to abort the user's
 * work. A backend we did not spawn is only replaced when the user asked for it here.
 */
async function restartBackendNow(reason: string, safeMode = platformPreferences.safeModeOnNextStart): Promise<void> {
  savePlatformPreferences({ ...platformPreferences, safeModeOnNextStart: safeMode });
  await stopManagedBackend(reason);
  publishBackendLifecycle({ kind: 'shutdown-complete' });
  const pid = await readRunningBackendPidAsync();
  if (pid !== null) await terminateBackendPid(pid, reason);
  startBackend(true);
}

ipcMain.handle('backend:retry', (event) => {
  assertTrustedAppSender(event);
  void restartBackendNow('user_retry');
});
ipcMain.handle('backend:get-lifecycle', (event) => {
  assertTrustedAppSender(event);
  return lastBackendLifecycle;
});
ipcMain.handle('backend:restart', async (event, safeMode: unknown) => {
  assertTrustedAppSender(event);
  if (typeof safeMode !== 'boolean') throw new Error('重启模式参数无效。');
  await restartBackendNow(safeMode ? 'user_safe_mode_restart' : 'user_normal_restart', safeMode);
});
ipcMain.handle('backend:get-safe-mode', (event) => {
  assertTrustedAppSender(event);
  return backendSafeModeActive;
});
ipcMain.handle('backend:get-safe-mode-preference', (event) => {
  assertTrustedAppSender(event);
  return platformPreferences.safeModeOnNextStart;
});
ipcMain.handle('backend:set-safe-mode-preference', (event, enabled: unknown) => {
  assertTrustedAppSender(event);
  if (typeof enabled !== 'boolean') throw new Error('安全模式偏好必须是布尔值。');
  savePlatformPreferences({ ...platformPreferences, safeModeOnNextStart: enabled });
});
ipcMain.handle('data-root:switch', async (event, rawTarget: unknown) => {
  assertTrustedAppSender(event);
  // Order is the safety contract: verify -> read the OLD pid (async) -> stop managed backend
  // -> stop the external pid -> persist preference -> switch env -> relaunch. Any failure
  // aborts before the environment changes, so a leaked old backend cannot survive the switch.
  const deps = createNodeDataRootDeps({
    currentRoot: currentDataRoot,
    preferencePath: dataRootPreferencePath,
    setDataRoot: (target) => { process.env.ATLAS_DATA_DIR = target; },
    relaunch: () => { markExpectedExit('data-root-switch'); app.relaunch(); app.exit(0); },
  });
  await switchDataRoot(rawTarget, deps);
  return { restarting: true };
});
ipcMain.handle('backend:open-log', async (event) => {
  assertTrustedAppSender(event);
  const error = await shell.openPath(backendLogPath());
  if (error) throw new Error(error);
});
ipcMain.handle('platform:request-microphone-access', async (event) => {
  assertTrustedAppSender(event);
  const owner = senderWindow(event);
  const foreground = Boolean(owner && !owner.isDestroyed() && owner.isFocused());
  return permissionGate?.requestAccess({ kind: 'microphone', explicit: true, foreground })
    ?? { granted: false, reason: 'disposed', status: 'unknown', message: '权限门控未初始化。' };
});
ipcMain.handle('platform:set-global-shortcut', (event, accelerator: unknown) => {
  assertTrustedAppSender(event);
  if (accelerator !== null && typeof accelerator !== 'string') throw new Error('快捷键格式无效。');
  return setGlobalShortcut(accelerator as string | null);
});
ipcMain.handle('platform:set-screenshot-shortcut', (event, accelerator: unknown) => {
  assertTrustedAppSender(event);
  if (accelerator !== null && typeof accelerator !== 'string') throw new Error('截图快捷键格式无效。');
  return setScreenshotShortcut(accelerator as string | null);
});
ipcMain.handle('platform:set-voice-shortcut', (event, accelerator: unknown) => {
  assertTrustedAppSender(event);
  if (accelerator !== null && typeof accelerator !== 'string') throw new Error('语音快捷键格式无效。');
  return setVoiceShortcut(accelerator as string | null);
});
ipcMain.on('platform:set-screenshot-context', (event, conversationId: unknown, lastInteractionAt: unknown) => {
  assertTrustedAppSender(event);
  if (typeof conversationId !== 'string' || typeof lastInteractionAt !== 'number' || !Number.isFinite(lastInteractionAt)) return;
  screenshotContext = { conversationId: conversationId.slice(0, 128), lastInteractionAt };
});
ipcMain.handle('platform:open-workspace-in-editor', async (event, editor: unknown, workspacePath: unknown) => {
  assertTrustedAppSender(event);
  if (typeof editor !== 'string' || !Object.prototype.hasOwnProperty.call(IDE_COMMANDS, editor)) {
    throw new Error('不支持的编辑器。');
  }
  if (typeof workspacePath !== 'string') throw new Error('请选择一个有效的本地工作区目录。');
  await openWorkspaceInEditor(editor as PlatformEditorId, workspacePath);
});
ipcMain.handle('floating-composer:show', (event, context: unknown) => {
  assertTrustedAppSender(event);
  showFloatingComposer(context && typeof context === 'object' ? context as { selectedText?: string; conversationId?: string } : undefined);
});
ipcMain.handle('floating-composer:get-context', (event) => {
  if (event.sender !== floatingComposerWindow?.webContents || event.senderFrame !== event.sender.mainFrame) return { selectedText: '' };
  return floatingComposerContext;
});
ipcMain.on('floating-composer:hide', (event) => {
  if (event.sender === floatingComposerWindow?.webContents && event.senderFrame === event.sender.mainFrame) {
    floatingComposerWindow.hide();
  }
});
ipcMain.on('floating-composer:submit', (event, text: unknown) => {
  if (event.sender !== floatingComposerWindow?.webContents || event.senderFrame !== event.sender.mainFrame) return;
  if (typeof text !== 'string' || !text.trim() || text.length > 20_000) return;
  if (windowRef && !windowRef.isDestroyed()) {
    windowRef.webContents.send('floating-composer:deliver', text.trim());
    focusAtlasWindow();
  }
  floatingComposerWindow?.hide();
});
ipcMain.on('floating-composer:return-draft', (event, payload: unknown) => {
  if (event.sender !== floatingComposerWindow?.webContents || event.senderFrame !== event.sender.mainFrame) return;
  if (!payload || typeof payload !== 'object') return;
  const draft = payload as { text?: unknown; conversationId?: unknown };
  if (typeof draft.text !== 'string' || !draft.text.trim() || draft.text.length > 20_000) return;
  const conversationId = typeof draft.conversationId === 'string' && /^[A-Za-z0-9_-]{1,128}$/.test(draft.conversationId)
    ? draft.conversationId : '';
  if (windowRef && !windowRef.isDestroyed()) {
    windowRef.webContents.send('floating-composer:return-draft', { text: draft.text.trim(), conversationId });
    focusAtlasWindow();
  }
  floatingComposerWindow?.hide();
});

ipcMain.handle('platform:open-file-in-editor', async (event, editor: unknown, workspacePath: unknown, filePath: unknown, remoteUri?: unknown) => {
  assertTrustedAppSender(event);
  if (typeof editor !== 'string' || !Object.prototype.hasOwnProperty.call(IDE_COMMANDS, editor)) throw new Error('不支持的编辑器。');
  if (typeof workspacePath !== 'string' || typeof filePath !== 'string') throw new Error('请选择一个有效的本地工作区文件。');
  if (remoteUri !== undefined && typeof remoteUri !== 'string') throw new Error('远程编辑器链接无效。');
  await openFileInEditor(editor as PlatformEditorId, workspacePath, filePath, remoteUri as string | undefined);
});

ipcMain.on('window:minimize', (event) => senderWindow(event)?.minimize());
ipcMain.on('window:maximize', (event) => {
  const win = senderWindow(event);
  if (!win) return;
  if (win.isMaximized()) win.unmaximize();
  else win.maximize();
});
ipcMain.handle('window:set-fullscreen', (event, enabled: unknown) => {
  assertTrustedAppSender(event);
  if (typeof enabled !== 'boolean') throw new Error('全屏状态必须为布尔值。');
  const win = senderWindow(event);
  if (!win || win.isDestroyed()) return false;
  if (win.isFullScreen() !== enabled) win.setFullScreen(enabled);
  return win.isFullScreen();
});
// Developer-tools setting (B-F03-SETTINGS-09): the renderer asks for DevTools on its own
// window only; detached mode keeps the app layout visible while inspecting.
ipcMain.handle('window:open-devtools', (event) => {
  assertTrustedAppSender(event);
  const win = senderWindow(event);
  if (!win || win.isDestroyed()) return false;
  win.webContents.openDevTools({ mode: 'detach' });
  return true;
});
ipcMain.on('window:set-title', (event, value: unknown) => {
  assertTrustedAppSender(event);
  const win = senderWindow(event);
  if (typeof value !== 'string' || !win || win.isDestroyed()) return;
  win.setTitle(value.trim().slice(0, 180) || 'Atlas');
});
ipcMain.handle('window:apply-titlebar-color', (event, raw: unknown) => {
  if (event.senderFrame !== event.sender.mainFrame || !isTrustedAtlasPageUrl(event.senderFrame.url)) {
    throw new Error('此操作仅允许 Atlas 应用窗口调用。');
  }
  const target = appWindowForContents(event.sender);
  if (!target) throw new Error('此操作仅允许 Atlas 应用窗口调用。');
  if (raw !== undefined && (raw === null || typeof raw !== 'object')) throw new Error('标题栏颜色参数无效。');
  const requested = (raw ?? {}) as { color?: unknown; symbolColor?: unknown };
  if (requested.color !== undefined && !isTitlebarColor(requested.color)) throw new Error('标题栏颜色无效。');
  if (requested.symbolColor !== undefined && !isTitlebarColor(requested.symbolColor)) throw new Error('标题栏颜色无效。');
  const appearance: Partial<TitlebarAppearance> = {
    ...(requested.color !== undefined ? { color: requested.color as string } : {}),
    ...(requested.symbolColor !== undefined ? { symbolColor: requested.symbolColor as string } : {}),
  };
  if (process.platform !== 'win32') {
    // The overlay API is Windows-only; resolve the palette so callers still see the role mapping.
    return { role: target.role, ...resolveTitlebarAppearance(target.role, appearance), height: TITLEBAR_HEIGHT, applied: false };
  }
  return applyTitlebarAppearance(target.window, target.role, appearance);
});
ipcMain.on('window:close', (event) => senderWindow(event)?.close());
// Source mode (running from a git checkout without the Vite dev server): updates are
// pulled and rebuilt by scripts/atlas-update.mjs instead of reinstalling a package.
const updateRoot = () => (!app.isPackaged && !process.env.VITE_DEV_SERVER_URL ? sourceRoot(app.getAppPath()) : null);
let releaseUpdateSource = '';
let releaseUpdateCoordinator: DesktopUpdateCoordinator | null = null;
let sourceUpdateApply: Promise<boolean> | undefined;

function selectReleaseUpdateSource(source: string): void {
  const next = source.trim();
  if (releaseUpdateSource === next) return;
  releaseUpdateSource = next;
  releaseUpdateCoordinator?.invalidate();
}
/**
 * One coordinator owns the release update from check to handoff: stale confirmations,
 * a channel switch mid-download, and a quit during install all settle here instead of
 * racing the IPC handlers. Transport and installer launch stay in releaseUpdate.ts.
 */
function updateCoordinator(): DesktopUpdateCoordinator {
  if (releaseUpdateCoordinator) return releaseUpdateCoordinator;
  const lifecycle = createUpdateLifecycleStore(app.getPath('userData'), () => hasSingleInstanceLock);
  releaseUpdateCoordinator = new DesktopUpdateCoordinator(
    (state) => {
      if (state.percent !== undefined && windowRef && !windowRef.isDestroyed()) {
        windowRef.webContents.send('update:release-progress', state.percent);
      }
    },
    {
      enabled: () => releaseUpdateSource.trim().length > 0,
      currentVersion: () => app.getVersion(),
      check: (source, signal) => checkReleaseUpdate(source, app.getVersion(), app.getPath('userData'), signal),
      download: (source, version, onProgress, signal) =>
        downloadVerifiedInstaller(source, version, app.getPath('userData'), onProgress, { signal }),
      install: (installer) => launchVerifiedInstaller(
        installer, app.getPath('exe'), () => {
          markExpectedExit('release-update');
          explicitQuit = true;
          setImmediate(() => app.quit());
        }, () => { /* The returned promise carries the launch error. */ },
      ),
      beforeRestart: async () => { await stopManagedBackend('release-update'); return true; },
      restoreAfterInstallFailure: () => { if (!explicitQuit && !shutdownStarted) startBackend(true); },
      isSwitching: () => updateChannelState.changing,
      isQuitting: () => explicitQuit || shutdownStarted,
      acquireOwner: lifecycle.acquireOwner,
      releaseOwner: lifecycle.releaseOwner,
      persistStage: lifecycle.persistStage,
      recoverInterrupted: () => {
        const stage = lifecycle.recoverInterrupted();
        if (stage && stage.ownerPid !== process.pid) recordDesktopLifecycle('update.stage-recovered', { phase: stage.phase });
      },
    },
    () => releaseUpdateSource,
  );
  return releaseUpdateCoordinator;
}
ipcMain.handle('update:check', (event) => { assertStrictAppSender(event); return checkSourceUpdate(updateRoot()); });
ipcMain.handle('update:apply', async (event) => {
  assertStrictAppSender(event);
  const root = updateRoot();
  if (!root || explicitQuit || shutdownStarted) return false;
  sourceUpdateApply ??= (async () => {
    try {
      await stopManagedBackend('source-update');
      if (explicitQuit || shutdownStarted) return false;
      await launchSourceUpdater(root);
      markExpectedExit('source-update');
      explicitQuit = true;
      setImmediate(() => app.quit());
      return true;
    } catch (error) {
      sourceUpdateApply = undefined;
      if (!explicitQuit && !shutdownStarted) startBackend(true);
      throw error;
    }
  })();
  return sourceUpdateApply;
});
ipcMain.handle('update:release-check', async (event, source: unknown) => {
  assertStrictAppSender(event);
  selectReleaseUpdateSource(typeof source === 'string' ? source : '');
  const coordinator = updateCoordinator();
  const state = await coordinator.check(true);
  const status = coordinator.lastStatus ?? {
    supported: false, available: false, current: app.getVersion(),
  };
  if (state.phase === 'error') {
    return { ...status, supported: true, available: false, current: app.getVersion(), error: state.message };
  }
  return status;
});
ipcMain.handle('update:release-download', async (event, source: unknown, version: unknown) => {
  assertStrictAppSender(event);
  if (typeof source !== 'string' || typeof version !== 'string') throw new Error('更新源和版本号不能为空。');
  selectReleaseUpdateSource(source);
  const coordinator = updateCoordinator();
  const state = await coordinator.download(version);
  if (state.phase === 'error') throw new Error(state.message ?? '更新下载失败。');
  if (!coordinator.installerPath) throw new Error('更新包没有准备好。');
  return coordinator.installerPath;
});
ipcMain.handle('update:release-cancel-download', (event) => {
  assertStrictAppSender(event);
  return releaseUpdateCoordinator?.cancelDownload() ?? false;
});
ipcMain.handle('update:release-install', async (event) => {
  assertStrictAppSender(event);
  const coordinator = updateCoordinator();
  const state = await coordinator.install();
  if (state.phase === 'error') throw new Error(state.message ?? '更新安装失败。');
  return state.phase === 'installing';
});
ipcMain.handle('update:release-skip', (event, version: unknown) => {
  assertStrictAppSender(event);
  if (typeof version !== 'string' || !/^v?\d+\.\d+\.\d+/.test(version)) throw new Error('版本号无效。');
  setReleasePreference(app.getPath('userData'), { skipped: version });
});
ipcMain.handle('update:release-snooze', (event) => {
  assertStrictAppSender(event);
  return setReleasePreference(app.getPath('userData'), { remindAfter: Date.now() + 24 * 60 * 60 * 1000 });
});
ipcMain.on('window:theme', (event, theme: unknown) => {
  const icon = typeof theme === 'string' ? themeIcon(theme) : undefined;
  const win = senderWindow(event);
  if (icon && win && !win.isDestroyed()) win.setIcon(icon);
});
const nativeFileActions = new OwnerScopedFileActions<BrowserWindow>({
  resolveOwner: ({ sender, senderFrame }) => {
    const contents = sender as Electron.WebContents;
    const frame = senderFrame as Electron.WebFrameMain | null;
    const owner = appWindowForContents(contents)?.window;
    if (!owner || !frame || frame !== contents.mainFrame || !isTrustedAtlasPageUrl(frame.url)) {
      throw new Error('Directory selection requires its owning Atlas page.');
    }
    return owner;
  },
  showDirectoryDialog: (owner, options) => dialog.showOpenDialog(owner, {
    ...options, properties: [...options.properties],
  }),
});

ipcMain.handle('dialog:open-directory', async (event, defaultPath?: unknown) => {
  const selected = await nativeFileActions.selectDirectory(
    event, typeof defaultPath === 'string' ? defaultPath : undefined,
  );
  // Only a live owner can turn an explicit native selection into a drop root.
  if (selected) {
    const grants = fileDropGrants.get(event.sender) ?? new FileDragGrants();
    if (grants.grant(selected)) fileDropGrants.set(event.sender, grants);
  }
  return selected;
});
const savedScreenRecordings = new Set<string>();
// HTTPS-only link opening with explicit host/port/query support. Parsing with URL keeps
// `https://example.com:8443/path?q=1` working without the old regex's port/query holes.
function isSafeExternalHttpsUrl(target: string): boolean {
  if (/[\u0000-\u001f\u007f\\]/.test(target)) return false;
  try {
    const parsed = new URL(target);
    return parsed.protocol === 'https:' && !parsed.username && !parsed.password
      && /^[a-z0-9.-]+$/i.test(parsed.hostname) && !parsed.hostname.startsWith('.') && !parsed.hostname.endsWith('.');
  } catch { return false; }
}
ipcMain.handle('diagnostics:heap-snapshot', async (event) => {
  assertTrustedAppSender(event);
  const owner = BrowserWindow.fromWebContents(event.sender);
  const defaultPath = path.join(app.getPath('downloads'), `atlas-heap-${new Date().toISOString().replace(/[:.]/g, '-')}.heapsnapshot`);
  const options = { title: '导出 JavaScript Heap Snapshot', defaultPath, filters: [{ name: 'Heap Snapshot', extensions: ['heapsnapshot'] }] };
  const result = owner ? await dialog.showSaveDialog(owner, options) : await dialog.showSaveDialog(options);
  if (result.canceled || !result.filePath) return null;
  const contents = event.sender;
  if (contents.isDestroyed()) throw new Error('Atlas 窗口已关闭。');
  await contents.takeHeapSnapshot(result.filePath);
  return result.filePath;
});
ipcMain.handle('diagnostics:bug-bundle-save', async (event, payload: unknown, fileName: unknown) => {
  assertTrustedAppSender(event);
  if (typeof payload !== 'string' || Buffer.byteLength(payload, 'utf8') > 1024 * 1024) throw new Error('缺陷包内容无效或超过 1 MiB。');
  const parsed: unknown = JSON.parse(payload);
  if (!parsed || typeof parsed !== 'object' || (parsed as Record<string, unknown>).kind !== 'atlas-local-bug-bundle') throw new Error('缺陷包格式无效。');
  const requestedName = typeof fileName === 'string' ? fileName : 'atlas-bug-bundle.json';
  const safeName = path.basename(requestedName).replace(/[^\p{L}\p{N}._-]+/gu, '-').replace(/\.json$/i, '') + '.json';
  const options = {
    title: '保存脱敏 Bug Bundle',
    defaultPath: path.join(app.getPath('downloads'), safeName),
    filters: [{ name: 'JSON 文件', extensions: ['json'] }],
  };
  const owner = BrowserWindow.fromWebContents(event.sender);
  const result = owner ? await dialog.showSaveDialog(owner, options) : await dialog.showSaveDialog(options);
  if (result.canceled || !result.filePath) return null;
  writeFileSync(result.filePath, payload.endsWith('\n') ? payload : `${payload}\n`, { encoding: 'utf8', flag: 'w' });
  return path.resolve(result.filePath);
});
ipcMain.handle('diagnostics:trace-start', async (event) => {
  assertTrustedAppSender(event);
  if (performanceTraceActive) throw new Error('性能追踪已经在运行。');
  await contentTracing.startRecording({
    recording_mode: 'record-continuously',
    included_categories: ['-*', 'v8.execute', 'blink.user_timing', 'disabled-by-default-v8.cpu_profiler', 'disabled-by-default-devtools.timeline'],
  });
  performanceTraceActive = true;
});
ipcMain.handle('diagnostics:trace-stop', async (event) => {
  assertTrustedAppSender(event);
  if (!performanceTraceActive) throw new Error('当前没有运行中的性能追踪。');
  const temporaryDirectory = mkdtempSync(path.join(app.getPath('temp'), 'atlas-trace-'));
  const temporaryPath = path.join(temporaryDirectory, 'trace.json');
  try {
    const owner = BrowserWindow.fromWebContents(event.sender);
    const defaultPath = path.join(app.getPath('downloads'), `atlas-perf-${new Date().toISOString().replace(/[:.]/g, '-')}.json`);
    const options = { title: '保存性能追踪', defaultPath, filters: [{ name: 'Chrome Trace', extensions: ['json'] }] };
    const result = owner ? await dialog.showSaveDialog(owner, options) : await dialog.showSaveDialog(options);
    await contentTracing.stopRecording(temporaryPath);
    performanceTraceActive = false;
    if (result.canceled || !result.filePath) return null;
    const { copyFileSync } = await import('node:fs');
    copyFileSync(temporaryPath, result.filePath);
    return result.filePath;
  } finally {
    if (performanceTraceActive) {
      try { await contentTracing.stopRecording(temporaryPath); } catch { /* best-effort trace cleanup */ }
      performanceTraceActive = false;
    }
    rmSync(temporaryDirectory, { recursive: true, force: true });
  }
});
ipcMain.handle('screen-recording:save', async (event, dataBase64: unknown, fileName: unknown) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame || typeof dataBase64 !== 'string' || typeof fileName !== 'string') throw new Error('屏幕录制只能从 Atlas 主窗口保存');
  if (dataBase64.length > 14 * 1024 * 1024 || !/^[A-Za-z0-9+/]*={0,2}$/.test(dataBase64)) throw new Error('录制视频数据格式无效或超过 10 MiB');
  const bytes = Buffer.from(dataBase64, 'base64');
  if (!bytes.length || bytes.length > 10 * 1024 * 1024) throw new Error('录制视频不得超过 10 MiB');
  const folder = path.join(app.getPath('videos'), 'Atlas'); mkdirSync(folder, { recursive: true });
  const safeName = path.basename(fileName).replace(/[^\p{L}\p{N}._-]+/gu, '-').replace(/\.webm$/i, '') + '.webm';
  const owner = BrowserWindow.fromWebContents(event.sender);
  const result = owner
    ? await dialog.showSaveDialog(owner, { title: '保存屏幕录制', defaultPath: path.join(folder, safeName), filters: [{ name: 'WebM 视频', extensions: ['webm'] }] })
    : await dialog.showSaveDialog({ title: '保存屏幕录制', defaultPath: path.join(folder, safeName), filters: [{ name: 'WebM 视频', extensions: ['webm'] }] });
  if (result.canceled || !result.filePath) return null;
  writeFileSync(result.filePath, bytes, { flag: 'w' });
  const savedPath = path.resolve(result.filePath); savedScreenRecordings.add(savedPath);
  return savedPath;
});
ipcMain.handle('screen-recording:delete', (event, target: unknown) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame || typeof target !== 'string') return false;
  const savedPath = path.resolve(target);
  if (!savedScreenRecordings.has(savedPath)) return false;
  rmSync(savedPath, { force: true }); savedScreenRecordings.delete(savedPath); return true;
});
ipcMain.handle('shell:open-path', async (event, target?: unknown) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame
      || typeof target !== 'string') return 'invalid path';
  const hostPath = process.platform === 'win32' ? wslPathToWindowsPath(target) ?? target : target;
  if (!path.isAbsolute(hostPath)) return 'invalid path';
  // UNC paths make Explorer contact an attacker-controlled SMB host (NTLM leak / remote
  // code execution via search connectors). Refuse them outright.
  if (hostPath.startsWith('\\\\') || hostPath.startsWith('//')) return 'invalid path';
  if (isRunnablePath(hostPath)) { shell.showItemInFolder(hostPath); return 'revealed'; }
  const error = await shell.openPath(hostPath);
  return error || 'opened';
});
ipcMain.handle('shell:open-external', async (event, target?: unknown) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame || typeof target !== 'string') return false;
  let dashboardUrl = false;
  try {
    const parsed = new URL(target);
    dashboardUrl = parsed.protocol === 'http:' && parsed.hostname === '127.0.0.1'
      && /^\d+$/.test(parsed.port) && parsed.pathname === '/dashboard'
      && /^[A-Za-z0-9_-]{32,256}$/.test(parsed.hash.slice(1));
  } catch { /* other explicitly supported schemes are checked below */ }
  if (!dashboardUrl && !['chrome://extensions', 'edge://extensions', 'ms-settings:network-proxy'].includes(target)
      && !isSafeExternalHttpsUrl(target)) return false;
  await shell.openExternal(target);
  return true;
});

ipcMain.handle('speech:synthesize', async (event, rawText: unknown, rawVoice: unknown, rawRate: unknown) => {
  assertTrustedAppSender(event);
  if (process.platform !== 'win32') throw new Error('可路由的本机语音输出目前只支持 Windows System.Speech。');
  if (typeof rawText !== 'string' || !rawText.trim() || rawText.length > 6000
      || typeof rawVoice !== 'string' || rawVoice.length > 256
      || typeof rawRate !== 'number' || !Number.isFinite(rawRate) || rawRate < 0.5 || rawRate > 2) {
    throw new Error('语音文本、音色或语速参数无效。');
  }
  const temporaryWave = path.join(app.getPath('temp'), `atlas-speech-${randomUUID()}.wav`);
  const payload = Buffer.from(JSON.stringify({ text: rawText, voice: rawVoice, rate: rawRate, outputPath: temporaryWave }), 'utf8').toString('base64');
  const script = [
    "$ErrorActionPreference = 'Stop'",
    'Add-Type -AssemblyName System.Speech',
    `$data = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${payload}')) | ConvertFrom-Json`,
    "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer",
    'try {',
    '  if ($data.voice) { if (-not ($synth.GetInstalledVoices() | Where-Object { $_.VoiceInfo.Name -eq $data.voice })) { throw \'Selected system voice is unavailable\' }; $synth.SelectVoice($data.voice) }',
    '  $synth.Rate = [Math]::Max(-10, [Math]::Min(10, [int][Math]::Round(($data.rate - 1) * 10)))',
    '  $synth.SetOutputToWaveFile([string]$data.outputPath)',
    '  $synth.Speak([string]$data.text)',
    '  [Convert]::ToBase64String([IO.File]::ReadAllBytes([string]$data.outputPath))',
    '} finally { $synth.Dispose(); Remove-Item -LiteralPath ([string]$data.outputPath) -Force -ErrorAction SilentlyContinue }',
  ].join('\n');
  const encoded = Buffer.from(script, 'utf16le').toString('base64');
  // 异步 spawn：30 秒语音合成不再同步冻结 Electron 主进程事件循环。
  try {
    return await new Promise<string>((resolve, reject) => {
      const child = spawn('powershell.exe', ['-NoLogo', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], {
        windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'],
      });
      let stdout = '';
      let stderr = '';
      let settled = false;
      let timedOut = false;
      const finish = (error: Error | null, value?: string) => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        if (error) { rmSync(temporaryWave, { force: true }); reject(error); }
        else resolve(value ?? '');
      };
      const timeout = setTimeout(() => {
        timedOut = true;
        child.kill();
      }, 30_000);
      child.stdout?.setEncoding('utf8');
      child.stderr?.setEncoding('utf8');
      child.stdout?.on('data', (chunk: string) => {
        stdout += chunk;
        // 与 spawnSync 的 maxBuffer 对齐：超限立即终止，避免无界内存。
        if (stdout.length > 16 * 1024 * 1024) { timedOut = false; child.kill(); finish(new Error('Windows 语音合成输出超过 16 MB 上限。')); }
      });
      child.stderr?.on('data', (chunk: string) => { stderr += chunk; if (stderr.length > 1_000_000) stderr = stderr.slice(-1_000_000); });
      child.once('error', (error) => finish(new Error(`Windows 语音合成失败：${error.message}`)));
      child.once('close', (code) => {
        if (timedOut) { finish(new Error('Windows 语音合成超时（30 秒）。')); return; }
        if (code !== 0 || !stdout.trim()) {
          finish(new Error(`Windows 语音合成失败：${(stderr || `PowerShell exit ${code}`).trim().slice(-500)}`));
          return;
        }
        finish(null, stdout.trim());
      });
    });
  } catch (error) {
    rmSync(temporaryWave, { force: true });
    throw error;
  }
});

ipcMain.handle('editor:open-message', async (event, rawText?: unknown) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame) {
    throw new Error('External editor can only be opened from the Atlas main window');
  }
  const tempDir = mkdtempSync(path.join(app.getPath('temp'), 'atlas-message-'));
  const filePath = path.join(tempDir, 'message.md');
  writeFileSync(filePath, typeof rawText === 'string' ? rawText : '', 'utf8');
  const configured = process.env.VISUAL || process.env.EDITOR || '';
  const parts = configured.match(/(?:"[^"]*"|'[^']*'|[^\s]+)/g)?.map((item) => item.replace(/^(?:"(.*)"|'(.*)')$/, (_match, doubleQuoted, singleQuoted) => doubleQuoted ?? singleQuoted)) ?? [];
  const command = parts[0] || (process.platform === 'win32' ? 'notepad.exe' : process.platform === 'darwin' ? 'open' : 'xdg-open');
  const args = [...parts.slice(1), ...(command === 'open' ? ['-W', '-t', filePath] : [filePath])];
  try {
    await new Promise<void>((resolve, reject) => {
      const child = spawn(command, args, { stdio: 'ignore', windowsHide: true });
      child.once('error', reject);
      child.once('exit', (code) => code === 0 || code === null ? resolve() : reject(new Error(`Editor exited with code ${code}`)));
    });
    return readFileSync(filePath, 'utf8');
  } finally { rmSync(tempDir, { recursive: true, force: true }); }
});
ipcMain.handle('skill-center:token', (event) => {
  if (event.sender !== windowRef?.webContents || event.senderFrame !== event.sender.mainFrame) {
    throw new Error('Skill Center authority is available only to the Atlas main window');
  }
  const frameUrl = event.senderFrame.url;
  const devUrl = process.env.VITE_DEV_SERVER_URL;
  const appFileUrl = pathToFileURL(path.resolve(here, '../../dist/index.html')).href;
  const isTrustedFile = frameUrl === appFileUrl;
  const isTrustedDevOrigin = Boolean(devUrl && new URL(frameUrl).origin === new URL(devUrl).origin);
  if (!isTrustedFile && !isTrustedDevOrigin) {
    throw new Error('Skill Center authority is unavailable to untrusted pages');
  }
  return process.env.ATLAS_SKILL_CENTER_TOKEN;
});

const onSessionCreated = app.on as unknown as (
  event: 'session-created',
  listener: (createdSession: unknown) => void,
) => void;
onSessionCreated.call(app, 'session-created', (createdSession) => {
  applyDesktopNetworkPolicy(createdSession as Parameters<typeof applyDesktopNetworkPolicy>[0]);
});

app.whenReady().then(async () => {
  if (!hasSingleInstanceLock) return;
  if (process.versions.electron && process.platform === 'win32') {
    const missing = (['ATLAS_DATA_ROOT', 'ATLAS_HOME'] as const).filter((name) => !process.env[name]?.trim());
    const values = await Promise.all(missing.map((name) => readWindowsUserEnvVar(name)));
    missing.forEach((name, index) => {
      const value = values[index];
      if (value) process.env[name] = expandWindowsEnvRefs(value);
    });
    if (process.env.ATLAS_DATA_ROOT) process.env.ATLAS_DATA_DIR ??= process.env.ATLAS_DATA_ROOT;
  }
  await injectBackendPort();
  applySavedDataRoot();
  desktopLogger().info('desktop.ready', {
    version: app.getVersion(),
    packaged: app.isPackaged,
    platform: process.platform,
    electron: process.versions.electron ?? '',
    chromium: process.versions.chrome ?? '',
  });
  if (process.versions.electron) {
    const reason = createExpectedExitStore(app.getPath('userData')).consume();
    if (reason) recordDesktopLifecycle('desktop.expected-exit', { reason });
  }
  platformPreferences = loadPlatformPreferences();
  initializeUpdateChannelState();
  registerHostStartupIntegrations();
  // Atlas draws its own title bar; the default menu's hidden accelerators (Ctrl+W closes the
  // window, Ctrl+R reloads) would fire over the app's own shortcuts.
  createApplicationMenu();
  if (app.isPackaged) {
    process.env.ATLAS_ROOT ??= path.join(process.resourcesPath, 'atlas');
    process.env.ATLAS_DATA_DIR ??= app.getPath('userData');
    process.env.ATLAS_BACKEND_EXECUTABLE ??= path.join(process.resourcesPath, 'atlas', 'backend', 'atlas_backend.exe');
    process.env.ATLAS_NODE_RUNTIME_DIR = path.join(process.resourcesPath, 'atlas', 'runtime', 'node');
    process.env.ATLAS_NODE_RUNTIME_REQUIRED = '1';
    const packageJson = JSON.parse(readFileSync(path.join(app.getAppPath(), 'package.json'), 'utf8'));
    const selectedPackages = [
      '@agentclientprotocol/claude-agent-acp',
      '@agentclientprotocol/codex-acp',
      '@ast-grep/cli',
      '@mariozechner/pi-coding-agent',
      '@playwright/mcp',
      'chrome-devtools-mcp',
    ];
    process.env.ATLAS_NPM_PACKAGE_VERSIONS = JSON.stringify(
      Object.fromEntries(selectedPackages.map((name) => [name, packageJson.dependencies?.[name]])),
    );
    // Fail closed before any window, token, or backend process exists: a packaged tree
    // whose release manifest is missing or disagrees with the bytes on disk must not run.
    // Development runs (`app.isPackaged === false`) never enter this branch.
    assertReleaseIntegrity({
      installRoot: path.dirname(process.execPath),
      expected: {
        appVersion: packageJson.version,
        electronVersion: process.versions.electron,
        platform: process.platform,
        architecture: process.arch,
      },
    });
  }
  prepareSharedApiToken();
  attachBackendToken();
  lockDownWebviews();
  applyDesktopNetworkPolicy(session.defaultSession as Parameters<typeof applyDesktopNetworkPolicy>[0]);
  // PDF CJK assets must be served before the first renderer navigates; the
  // redirect keeps the existing file:// asset URLs working.
  registerPdfAssetProtocol();
  installPdfAssetRedirect(session.defaultSession);
  installBrowserSitePermissionPolicy();
  // Media capture is fail-closed (PACK-02): only a trusted, foreground Atlas page may ask,
  // background/auxiliary surfaces are denied without ever showing an OS prompt.
  permissionGate = new PermissionGate({
    adapter: {
      platform: process.platform,
      getMediaAccessStatus: (kind) => {
        try { return systemPreferences.getMediaAccessStatus(kind); } catch { return 'unknown'; }
      },
      ...(process.platform === 'darwin'
        ? { requestMediaAccess: (kind: 'microphone' | 'camera') => systemPreferences.askForMediaAccess(kind) }
        : {}),
    },
    isTrustedPage: (url) => isTrustedAtlasPageUrl(url),
    onAudit: (event) => { recordDesktopLifecycle('permission.audit', { ...event }); },
  });
  session.defaultSession.setPermissionRequestHandler?.((contents, permission, callback, details) => {
    if (permission !== 'media') { callback(true); return; }
    const owner = appWindowForContents(contents);
    const mediaDetails = details as { mediaTypes?: unknown; requestingUrl?: unknown; isMainFrame?: unknown };
    const mediaTypes = Array.isArray(mediaDetails.mediaTypes)
      ? mediaDetails.mediaTypes.filter((type): type is string => typeof type === 'string')
      : [];
    const requestingUrl = typeof mediaDetails.requestingUrl === 'string' && mediaDetails.requestingUrl
      ? mediaDetails.requestingUrl
      : contents.getURL();
    const eligible = mediaTypes.length === 1 && mediaTypes[0] === 'audio'
      && mediaDetails.isMainFrame !== false && owner !== null && isTrustedAtlasPageUrl(requestingUrl);
    if (!eligible) { callback(false); return; }
    // getUserMedia itself is the user gesture; the gate still requires a foreground window
    // and caches a denial so a renderer loop cannot re-prompt the OS.
    const foreground = !owner.window.isDestroyed() && owner.window.isFocused();
    void permissionGate?.requestAccess({ kind: 'microphone', explicit: true, foreground })
      .then((result) => callback(result.granted), () => callback(false));
  });
  createTray();
  createWindow();
  deepLinks.markReady();
  if (platformPreferences.safeModeOnNextStart) void restartBackendNow('safe_mode_preference_start', true);
  else startBackend();
  void refreshTrayBackendStatus();
  trayRefreshTimer = setInterval(() => { void refreshTrayBackendStatus(); }, 5_000);
  const initialDeepLink = findDeepLinkArgument(process.argv);
  if (initialDeepLink) receiveAtlasDeepLink(initialDeepLink);
  // The window may appear after boot already finished (fast external backend): give the
  // renderer the current state once so its startup surfaces resolve immediately.
  windowRef?.webContents.send(BACKEND_STARTUP_CHANNEL, lastProgress);
  app.on('activate', () => { if (BrowserWindow.getAllWindows().length === 0) createWindow(); });
}).catch((error: unknown) => {
  // An exception here used to leave a windowless main process running with no backend.
  const message = error instanceof Error ? error.stack ?? error.message : String(error);
  dialog.showErrorBox('Atlas 启动失败', `Atlas 启动时出错，请把下面的信息发给维护者：\n\n${message}`);
  app.exit(1);
});

let shutdownStarted = false;
let shutdownComplete = false;
const quitFinalization = createQuitFinalization({ isWindows: process.platform === 'win32', hardExit: (code) => app.exit(code) });
app.on('will-quit', () => quitFinalization.arm());
app.on('quit', () => quitFinalization.cancel());
app.on('before-quit', (event) => {
  if (shutdownComplete) return;
  event.preventDefault();
  if (shutdownStarted) return;
  shutdownStarted = true;
  releaseUpdateCoordinator?.dispose();
  streamThrottle.dispose();
  disposeCuaOverlay();
  disposeResourceManagerWindow();
  if (pendingRetry) { clearTimeout(pendingRetry); pendingRetry = null; }
  if (trayRefreshTimer) { clearInterval(trayRefreshTimer); trayRefreshTimer = null; }
  trayController?.dispose();
  trayController = null;
  permissionGate?.dispose();
  permissionGate = null;
  shortcutRegistry?.dispose();
  shortcutRegistry = null;
  backendTokenGuard.dispose();
  deepLinks.clear();
  // Safety net: never leave a key registered if the registry missed an owner.
  globalShortcut.unregisterAll();
  void stopManagedBackend().finally(() => {
    publishBackendLifecycle({ kind: 'shutdown-complete' });
    shutdownComplete = true;
    app.quit();
  });
});

app.on('window-all-closed', () => { /* Atlas stays available from the tray. */ });
