/** Backend boot progress, broadcast while the desktop backend starts (H8 §10.3). */
export type BackendStartupPhase = 'probing' | 'starting' | 'ready' | 'failed';
export interface BackendStartupProgress {
  phase: BackendStartupPhase;
  /** True when this Electron session spawned the backend (vs. attaching to an external one). */
  managed: boolean;
  elapsedMs: number;
  /** Short human-readable status for the UI, e.g. which health components are still starting. */
  detail?: string;
  message?: string;
  logPath?: string;
}
/** IPC channel the main process sends {@link BackendStartupProgress} events on. */
export const BACKEND_STARTUP_CHANNEL = 'backend:startup-progress';
export type BackendLifecycleKind = 'ready' | 'fatal' | 'shutdown-complete' | 'quit-inspection';
export interface BackendLifecycleEvent {
  kind: BackendLifecycleKind;
  sequence: number;
  timestamp: string;
  pid?: number;
  detail?: string;
  runningTasks?: number;
  scheduledTasks?: number;
}
export const BACKEND_LIFECYCLE_CHANNEL = 'backend:lifecycle';

/**
 * Cross-window CUA step overlay (Electron only).
 *
 * The renderer computes one display-ready step and sends it to the main process,
 * which owns the single always-on-top window. Web builds have no desktop API and
 * simply skip the call.
 */
export type CuaOverlayStatus = 'running' | 'waiting' | 'done' | 'error';
export interface CuaOverlayContent {
  title?: string;
  detail?: string;
  status?: CuaOverlayStatus;
  /** Show the compact always-on-top PiP preview for this session. */
  pip?: boolean;
  /** Bounded PNG/JPEG data URL for the PiP thumbnail. */
  thumbnail?: string;
  sessionId?: string;
  /** Conversation that owns the CUA session; used for cross-window focus. */
  conversationId?: string;
  /** Title of the app/window Atlas is driving; the PiP crops its live capture to it. */
  targetWindow?: string;
}
export const CUA_OVERLAY_SHOW_CHANNEL = 'atlas:cua-overlay:show';
export const CUA_OVERLAY_HIDE_CHANNEL = 'atlas:cua-overlay:hide';
/** Main → renderer: the PiP/indicator asked to return to this CUA session. */
export const CUA_FOCUS_SESSION_CHANNEL = 'atlas:cua-focus-session';
export interface CuaFocusRequest { sessionId?: string; conversationId?: string }

/** Open (or focus) the independent Resource Manager window. */
export const RESOURCE_MANAGER_OPEN_CHANNEL = 'atlas:resource-manager:open';

/**
 * Electron-internal process metrics, projected from `app.getAppMetrics()`.
 *
 * The Resource Manager shows the backend's psutil process tree; Chromium's
 * Browser/renderer/GPU/utility processes are not in that tree, so the renderer
 * asks the main process for this small, read-only projection instead. The
 * projection never carries command lines, executable paths or tokens.
 */
export const APP_METRICS_CHANNEL = 'app:get-metrics';
export type ElectronAppMetricRole = 'electron' | 'renderer' | 'gpu' | 'utility' | 'other';
export interface ElectronAppMetric {
  pid: number;
  /** Raw Electron type: `Browser`, `Tab`/`Renderer`, `GPU`, `Utility`, ... */
  type: string;
  /** Readable process name when Electron reports one, e.g. `Network Service`; otherwise ''. */
  name: string;
  /** CPU usage percent since the previous `getAppMetrics()` call, or null when unknown. */
  cpu_percent: number | null;
  /** Working set in bytes (Electron reports kilobytes and the main process converts). */
  memory_rss: number | null;
  /** Display bucket: main process, renderer, GPU or utility process. */
  role: ElectronAppMetricRole;
}

/** Source-mode update state (Atlas running from a git checkout). */
export interface SourceUpdateStatus {
  supported: boolean;
  available: boolean;
  behind: number;
  branch?: string;
  commits: Array<{ hash: string; subject: string }>;
  blocked?: string;
  error?: string;
}
export interface ReleaseUpdateStatus { supported: boolean; available: boolean; current: string; latest?: string; minimumVersion?: string; mandatory?: boolean; notes?: string; assetName?: string; error?: string; skipped?: boolean }

export type AtlasSettingsSection =
  | 'atlasIndex' | 'models' | 'advanced' | 'usage' | 'limits' | 'profiles' | 'hooks' | 'tools' | 'telegram' | 'channels'
  | 'devices' | 'localModels' | 'shortcuts' | 'appearance' | 'plugins' | 'notifications' | 'mcp'
  | 'skills' | 'recipes' | 'extensions' | 'transfer' | 'diagnostics' | 'security' | 'commands' | 'platform' | 'integrations' | 'network';

export type AtlasDeepLink =
  | { id: string; type: 'conversation'; conversationId: string; draft?: string }
  | { id: string; type: 'share-import'; token: string; shareUrl: string }
  | { id: string; type: 'settings'; section: AtlasSettingsSection };

export type PlatformEditorId =
  | 'vscode' | 'cursor' | 'zed' | 'idea' | 'pycharm' | 'webstorm' | 'goland' | 'rider'
  | 'clion' | 'phpstorm' | 'rubymine' | 'datagrip';

export interface GlobalShortcutState {
  accelerator: string | null;
  registered: boolean;
  error?: string;
}

export interface CaptureWindowOption { id: string; title: string; thumbnail: string }
export interface RecentScreenshot { id: string; title: string; capturedAt: number; dataUrl: string }

/** Clipboard image readback result (main process reads the OS clipboard on demand only). */
export type ClipboardImageFormat = 'png' | 'jpeg';
export interface ClipboardImageSuccess {
  status: 'ok';
  format: ClipboardImageFormat;
  width: number;
  height: number;
  byteLength: number;
  dataUrl: string;
  /** True when the source image was downscaled to fit the configured dimension limit. */
  resized: boolean;
}
export interface ClipboardImageEmpty { status: 'empty' }
export interface ClipboardImageTooLarge { status: 'too-large'; width: number; height: number; byteLength: number; limitBytes: number }
export interface ClipboardImageError { status: 'error'; message: string }
export type ClipboardImageResult = ClipboardImageSuccess | ClipboardImageEmpty | ClipboardImageTooLarge | ClipboardImageError;

/** A dropped path that survived workspace/authorization validation. */
export type DroppedPathKind = 'file' | 'directory';
export interface DroppedPathAccepted { path: string; name: string; kind: DroppedPathKind; size: number }
export interface DroppedPathRejected { path: string; reason: string }
export interface FileDragValidationRequest { paths: string[]; workspaceRoot?: string }
export interface FileDragValidationResult { accepted: DroppedPathAccepted[]; rejected: DroppedPathRejected[] }

/** Atlas has two update channels today: packaged releases and source (git) updates. */
export type UpdateChannel = 'source' | 'release';
export type UpdateChannelError = 'read' | 'format' | 'channel' | 'cleanup';
export interface UpdateChannelState {
  channel: UpdateChannel | null;
  packagedChannel: UpdateChannel;
  changing: boolean;
  error?: UpdateChannelError;
}
export interface UpdateChannelChangeResult { kind: 'applied' | 'unchanged' | 'failed'; state: UpdateChannelState; reason?: string }
/** Main-process broadcast of the update-channel state to every Atlas window. */
export const UPDATE_CHANNEL_CHANGED = 'update-channel:changed';

/** Windows titlebar overlay appearance, resolved per window role. */
export type TitlebarRole = 'main' | 'conversation' | 'side-chat';
export interface TitlebarAppearance { color: string; symbolColor: string }
export interface TitlebarAppearanceState extends TitlebarAppearance { role: TitlebarRole; height: number; applied: boolean }

export interface PlatformSettingsState {
  alwaysOnTop: boolean;
  openAtLogin: boolean;
  globalShortcut: GlobalShortcutState;
  screenshotShortcut: GlobalShortcutState;
  voiceShortcut: GlobalShortcutState;
}

/**
 * Main-process WebContentsView browser host (Electron only).
 *
 * The renderer keeps the tab strip/address bar/toolbar; the page itself is a child
 * view owned by the main process. Tabs stay alive when the panel hides or switches,
 * and WebContents are only destroyed on close or when the residency limit evicts
 * the least recently used background tab.
 */
export const BROWSER_HOST_EVENT_CHANNEL = 'browser-host:event';
/** Hard ceiling shared by the renderer tab strip and the main-process host. */
export const BROWSER_HOST_MAX_TABS = 32;
/** How many tabs may keep a live WebContents at once; older background tabs are recreated on activation.
 * Override with ATLAS_BROWSER_RESIDENT_TABS (1-32) when the machine has memory to spare. */
export const BROWSER_HOST_RESIDENT_LIMIT = 16;

export interface BrowserHostBounds { x: number; y: number; width: number; height: number }

/**
 * Renderer-visible tab state; `live` is true while a rendering WebContentsView
 * is resident (a logically suspended view keeps its WebContents but is not live).
 * `residency` mirrors ZCode's logical tab lifecycle:
 * - `visible`: attached to the window and showing the page;
 * - `background`: a live view that is detached but still resident;
 * - `suspended`: the view was logically suspended or reclaimed; only the tab
 *   shell remains addressable, and activating it resumes/recreates the view at
 *   the remembered URL.
 */
export type BrowserHostResidency = 'visible' | 'background' | 'suspended';

export interface BrowserHostTab {
  id: string;
  url: string;
  title: string;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
  live: boolean;
  residency: BrowserHostResidency;
  /** Chromium id of the hosted webContents, or 0 when the tab has no live view. */
  webContentsId: number;
}

export interface BrowserHostState { tabs: BrowserHostTab[]; activeId: string | null }

export type BrowserHostFailureCode =
  | 'tab-limit' | 'invalid-url' | 'url-credentials' | 'unknown-tab' | 'not-resident'
  | 'no-history' | 'invalid-request' | 'host-unavailable' | 'internal'
  // Embedded-browser CDP bridge failures.
  | 'cdp-unavailable' | 'cdp-attach-failed' | 'unknown-ref' | 'invalid-viewport'
  // Page export failures.
  | 'export-failed' | 'pdf-unavailable';

export interface BrowserHostFailure { ok: false; code: BrowserHostFailureCode; message: string }
export type BrowserHostStateResult = ({ ok: true } & BrowserHostState) | BrowserHostFailure;
export type BrowserHostCreateResult = ({ ok: true; tab: BrowserHostTab; reused: boolean } & BrowserHostState) | BrowserHostFailure;
export type BrowserHostOkResult = { ok: true } | BrowserHostFailure;
export type BrowserHostExecutionResult = { ok: true; value: unknown } | BrowserHostFailure;
export type BrowserHostCaptureResult = { ok: true; dataUrl: string } | BrowserHostFailure;
export type BrowserHostFindResult = { ok: true; requestId: number } | BrowserHostFailure;

/** PDF options accepted by `webContents.printToPDF`; bounded by the host. */
export interface BrowserHostPdfOptions {
  landscape?: boolean;
  printBackground?: boolean;
  pageSize?: 'A4' | 'A3' | 'Letter' | 'Legal';
}
export type BrowserHostPdfResult = { ok: true; dataBase64: string; bytes: number } | BrowserHostFailure;

/** Page export target chosen in the browser toolbar. */
export type BrowserExportFormat = 'png' | 'pdf';
export interface BrowserPageExportOptions {
  format: BrowserExportFormat;
  /** Preferred file name; the host sanitises it and forces the extension. */
  fileName?: string;
}
export type BrowserPageExportResult =
  | { ok: true; canceled: false; path: string; format: BrowserExportFormat; bytes: number }
  | { ok: true; canceled: true }
  | BrowserHostFailure;

export type BrowserHostSource = 'user' | 'agent';
export interface BrowserHostCreateInput {
  /** Renderer tab id, so a host round-trip preserves the panel's tab numbering. */
  id?: string;
  url?: string;
  /** `agent` reuses an existing tab of the same origin; `user` always creates. */
  source?: BrowserHostSource;
  activate?: boolean;
}
export interface BrowserHostFindOptions { forward?: boolean; findNext?: boolean; matchCase?: boolean }
export type BrowserHostFindStopAction = 'clearSelection' | 'keepSelection' | 'activateSelection';

/** Main-process site-permission prompt surfaced by the BrowserPanel bubble. */
export type BrowserSitePermissionChoice = 'allow-once' | 'allow-site' | 'deny';
export interface BrowserSitePermissionDevice { id: string; name: string }
export interface BrowserSitePermissionPrompt {
  id: number;
  origin: string;
  permission: string;
  mediaTypes: string[];
  devices: BrowserSitePermissionDevice[];
  sources?: BrowserSitePermissionDevice[];
  requestedAt: number;
}
export interface BrowserSitePermissionReply {
  requestId: number;
  choice: BrowserSitePermissionChoice;
  deviceId?: string;
}

export type BrowserHostEventType =
  | 'created' | 'activated' | 'closed' | 'navigated' | 'loading' | 'title'
  | 'failed' | 'find' | 'blocked' | 'state';

/** One host change with the complete post-change snapshot, so the panel never drifts. */
export interface BrowserHostEvent {
  type: BrowserHostEventType;
  tabs: BrowserHostTab[];
  activeId: string | null;
  tabId?: string;
  url?: string;
  title?: string;
  loading?: boolean;
  error?: { code: number; description: string; url: string };
  find?: { activeMatchOrdinal: number; matches: number };
  blocked?: { url: string; reason: 'invalid-url' | 'url-credentials' };
}

export interface BrowserHostApi {
  create(input: BrowserHostCreateInput): Promise<BrowserHostCreateResult>;
  navigate(id: string, url: string): Promise<BrowserHostStateResult>;
  back(id: string): Promise<BrowserHostStateResult>;
  forward(id: string): Promise<BrowserHostStateResult>;
  reload(id: string): Promise<BrowserHostStateResult>;
  stop(id: string): Promise<BrowserHostStateResult>;
  close(id: string): Promise<BrowserHostStateResult>;
  activate(id: string): Promise<BrowserHostStateResult>;
  /** Position the active child view inside the window content area; `visible=false` hides it. */
  bounds(bounds: BrowserHostBounds, visible: boolean): Promise<BrowserHostOkResult>;
  list(): Promise<BrowserHostStateResult>;
  /** Trusted renderer-only page scripting for agent/user tab commands and design tooling. */
  execute(id: string, code: string): Promise<BrowserHostExecutionResult>;
  capture(id: string): Promise<BrowserHostCaptureResult>;
  /** Render the tab to PDF via `webContents.printToPDF` (base64 result). */
  printPdf(id: string, options?: BrowserHostPdfOptions): Promise<BrowserHostPdfResult>;
  /** Capture/print the tab and save it through the native save dialog. */
  exportPage(id: string, options: BrowserPageExportOptions): Promise<BrowserPageExportResult>;
  find(id: string, query: string, options?: BrowserHostFindOptions): Promise<BrowserHostFindResult>;
  stopFind(id: string, action: BrowserHostFindStopAction): Promise<BrowserHostOkResult>;
  openDevTools(id: string): Promise<BrowserHostOkResult>;
  setZoom(id: string, factor: number): Promise<BrowserHostOkResult>;
  onEvent(callback: (event: BrowserHostEvent) => void): () => void;
}

/**
 * Embedded-browser CDP bridge (Electron `webContents.debugger`).
 *
 * The bridge attaches only to a WebContents owned by the main-process browser
 * host. Its command surface is deliberately bounded: an accessibility snapshot
 * with refs, ref-based click/type, an Emulation viewport override and page state.
 * The renderer can never name an arbitrary WebContents id or supply JavaScript.
 */
export const BROWSER_CDP_PROTOCOL_VERSION = '1.3';
/** Default and hard ceiling for emitted accessibility-tree nodes per snapshot. */
export const BROWSER_CDP_DEFAULT_SNAPSHOT_NODES = 600;
export const BROWSER_CDP_MAX_SNAPSHOT_NODES = 2_000;
/** Maximum typed text accepted by one `type` command. */
export const BROWSER_CDP_MAX_TEXT_LENGTH = 10_000;
/** Bounded CSS-pixel viewport overrides (smaller than the smallest Chromium window). */
export const BROWSER_CDP_MIN_VIEWPORT = 200;
export const BROWSER_CDP_MAX_VIEWPORT = 4_096;

export interface BrowserCdpSnapshotOptions {
  /** Upper bound on emitted nodes; clamped to [1, BROWSER_CDP_MAX_SNAPSHOT_NODES]. */
  maxNodes?: number;
  /** Include ignored/hidden accessibility nodes (still bounded by `maxNodes`). */
  includeHidden?: boolean;
}

/** One accessibility node in a bounded snapshot; `ref` is present when clickable/typeable. */
export interface BrowserCdpSnapshotNode {
  ref?: string;
  role: string;
  name: string;
  value?: string;
  description?: string;
  disabled?: boolean;
  checked?: boolean | 'mixed';
  expanded?: boolean;
  selected?: boolean;
  level?: number;
  depth: number;
}

export interface BrowserCdpSnapshot {
  url: string;
  title: string;
  /** Compact accessibility-tree text with `[ref=eN]` markers usable by click/type. */
  text: string;
  nodes: BrowserCdpSnapshotNode[];
  refCount: number;
  truncated: boolean;
}

export interface BrowserCdpPageState {
  url: string;
  title: string;
  readyState: string;
  loading: boolean;
  canGoBack: boolean;
  canGoForward: boolean;
  viewportWidth: number;
  viewportHeight: number;
  scrollX: number;
  scrollY: number;
  attached: boolean;
  /** Active Emulation override, or null when the page uses the view's real size. */
  viewport: BrowserCdpViewport | null;
}

export interface BrowserCdpViewport { width: number; height: number }
export interface BrowserCdpTypeOptions {
  /** Press Enter after the text is inserted. */
  submit?: boolean;
}

export type BrowserCdpAttachResult = { ok: true; attached: boolean; alreadyAttached: boolean } | BrowserHostFailure;
export type BrowserCdpSnapshotResult = { ok: true; snapshot: BrowserCdpSnapshot } | BrowserHostFailure;
export type BrowserCdpActionResult = { ok: true; action: 'click' | 'type'; ref: string; textLength?: number } | BrowserHostFailure;
export type BrowserCdpViewportResult = { ok: true; viewport: BrowserCdpViewport | null } | BrowserHostFailure;
export type BrowserCdpStateResult = { ok: true; state: BrowserCdpPageState } | BrowserHostFailure;

export interface BrowserCdpApi {
  /** Attach the debugger to the tab's embedded WebContents; idempotent. */
  attach(id: string): Promise<BrowserCdpAttachResult>;
  /** Detach the debugger; refs from earlier snapshots become stale. */
  detach(id: string): Promise<BrowserHostOkResult>;
  snapshot(id: string, options?: BrowserCdpSnapshotOptions): Promise<BrowserCdpSnapshotResult>;
  /** Click the element a snapshot assigned to `ref` (e.g. `e12` or `@e12`). */
  click(id: string, ref: string): Promise<BrowserCdpActionResult>;
  /** Focus, clear, and type into the element assigned to `ref`. */
  type(id: string, ref: string, text: string, options?: BrowserCdpTypeOptions): Promise<BrowserCdpActionResult>;
  /** Apply a bounded CSS-pixel viewport override via Emulation.setDeviceMetricsOverride. */
  setViewport(id: string, width: number, height: number): Promise<BrowserCdpViewportResult>;
  /** Clear the Emulation override and return to the view's real size. */
  resetViewport(id: string): Promise<BrowserCdpViewportResult>;
  state(id: string): Promise<BrowserCdpStateResult>;
}

export interface AtlasDesktopApi {
  platform: string;
  apiBaseUrl: string;
  minimize(): void;
  maximize(): void;
  setWindowFullScreen?(enabled: boolean): Promise<boolean>;
  setWindowTitle?(title: string): void;
  onWindowFullScreenChange?(callback: (fullScreen: boolean) => void): () => void;
  close(): void;
  requestQuit?(): Promise<boolean>;
  setQuitActivity?(summary: { runningTasks: number; scheduledTasks: number }): void;
  saveBugBundle?(payload: string, fileName?: string): Promise<string | null>;
  retryBackend?(): Promise<void>;
  restartBackend?(safeMode: boolean): Promise<void>;
  getSafeMode?(): Promise<boolean>;
  getSafeModePreference?(): Promise<boolean>;
  setSafeModePreference?(enabled: boolean): Promise<void>;
  openBackendLog?(): Promise<void>;
  captureHeapSnapshot?(): Promise<string | null>;
  startPerformanceTrace?(): Promise<void>;
  stopPerformanceTrace?(): Promise<string | null>;
  getSkillCenterToken(): Promise<string | undefined>;
  /** Native folder picker; resolves to the chosen absolute path, or null when cancelled. */
  selectDirectory(defaultPath?: string): Promise<string | null>;
  /** Open a file with its default app; programs and scripts are only revealed in Explorer, never run. */
  openPath(path: string): Promise<'opened' | 'revealed' | string>;
  /** Open allow-listed browser/settings URLs outside the embedded renderer. */
  openExternal?(url: string): Promise<boolean>;
  /** Attach Chromium DevTools to the calling window; false when the window is gone. */
  openDevTools?(): Promise<boolean>;
  /** Produce local WAV bytes using the installed Windows SAPI voice for routable playback. */
  synthesizeSpeech?(text: string, voice: string, rate: number): Promise<string>;
  openMessageEditor?(text: string): Promise<string | null>;
  saveScreenRecording?(dataBase64: string, fileName: string): Promise<string | null>;
  deleteScreenRecording?(path: string): Promise<boolean>;
  onMaximizeChange(callback: (maximized: boolean) => void): () => void;
  /** Read the current clipboard image through the main process (bounded PNG/JPEG; never a silent background read). */
  readClipboardImage?(): Promise<ClipboardImageResult>;
  /** Validate dropped paths against an explicit workspace or a user-authorized root; never reads file contents. */
  validateFileDrag?(request: FileDragValidationRequest): Promise<FileDragValidationResult>;
  /** Absolute path for a dropped File (Electron webUtils), or '' when the path is unavailable. */
  getPathForFile?(file: File): string;
  /** Minimal read-only machine description, `name=value` fields aligned with DSH device-info. */
  getDeviceInfo?(): Promise<string>;
  /** Read the persisted update channel (source or release). */
  getUpdateChannel?(): Promise<UpdateChannelState>;
  /** Switch the update channel; returns applied/unchanged/failed plus the broadcast state. */
  setUpdateChannel?(channel: UpdateChannel): Promise<UpdateChannelChangeResult>;
  onUpdateChannelChange?(callback: (state: UpdateChannelState) => void): () => void;
  /** Apply a Windows titlebar overlay color to this window's role (main/conversation/side-chat). */
  applyTitlebarColor?(appearance?: Partial<TitlebarAppearance>): Promise<TitlebarAppearanceState>;
  /** Follow the UI theme with the window/taskbar icon ('light' | 'aurora' | 'dark'). */
  setTheme?(theme: string): void;
  /** Source mode only: compare with the remote branch. */
  checkForUpdate?(): Promise<SourceUpdateStatus>;
  /** Source mode only: quit, pull, rebuild and relaunch. Resolves false when not possible. */
  applyUpdate?(): Promise<boolean>;
  checkReleaseUpdate?(source: string): Promise<ReleaseUpdateStatus>;
  downloadReleaseUpdate?(source: string, version: string): Promise<string>;
  cancelReleaseDownload?(): Promise<boolean>;
  installReleaseUpdate?(): Promise<boolean>;
  skipReleaseVersion?(version: string): Promise<void>;
  remindReleaseLater?(): Promise<void>;
  onReleaseDownloadProgress?(callback: (percent: number) => void): () => void;
  /** Read native platform preferences and global shortcut registration state. */
  getPlatformSettings?(): Promise<PlatformSettingsState>;
  setOpenAtLogin?(enabled: boolean): Promise<PlatformSettingsState>;
  /** Persist and apply the native window's always-on-top state. */
  setAlwaysOnTop?(enabled: boolean): Promise<PlatformSettingsState>;
  /** Register a single OS-wide show/focus shortcut, or clear it with null. */
  setGlobalShortcut?(accelerator: string | null): Promise<GlobalShortcutState>;
  setScreenshotShortcut?(accelerator: string | null): Promise<GlobalShortcutState>;
  setVoiceShortcut?(accelerator: string | null): Promise<GlobalShortcutState>;
  onVoiceHotkey?(callback: () => void): () => void;
  onVoiceHotkeyStop?(callback: () => void): () => void;
  acknowledgeVoiceHotkeyStop?(): void;
  onVoiceHudResult?(callback: (transcript: string) => void): () => void;
  submitVoiceHudResult?(transcript: string): void;
  readyVoiceHud?(): void;
  hideVoiceHud?(): void;
  onVoiceHudStart?(callback: () => void): () => void;
  onVoiceHudStop?(callback: () => void): () => void;
  switchDataRoot?(target: string): Promise<{ restarting: boolean }>;
  setScreenshotContext?(conversationId: string, lastInteractionAt: number): void;
  onSessionScreenshot?(callback: (imageDataUrl: string, conversationId: string) => void): () => void;
  onSessionScreenshotError?(callback: (message: string) => void): () => void;
  retrySessionScreenshot?(): Promise<{ started: boolean; reason?: string }>;
  getSystemAccessStatus?(): Promise<{ platform: string; screen: string; accessibility: string; supported: boolean }>;
  requestSystemAccess?(): Promise<{ platform: string; screen: string; accessibility: string; supported: boolean }>;
  openSystemPrivacySettings?(section?: 'screen' | 'accessibility'): Promise<void>;
  setKeepAwake?(enabled: boolean): Promise<void>;
  setRuntimeState?(state: 'running' | 'waiting' | 'idle'): void;
  /** Show/update the cross-window CUA step overlay; never focuses the overlay. */
  showCuaOverlay?(content: CuaOverlayContent): void;
  /** Hide the CUA overlay (run end, cancel, foreground denied). */
  hideCuaOverlay?(): void;
  /** The PiP/indicator asked to return to this CUA session (window already focused). */
  onCuaFocusSession?(callback: (request: CuaFocusRequest) => void): () => void;
  toggleTaskHud?(): Promise<boolean>;
  updateTaskHud?(data: { state: 'running' | 'waiting' | 'idle'; summary: string; conversationId?: string }): void;
  setTaskHudClickThrough?(enabled: boolean): void;
  readyTaskHud?(): void;
  onTaskHudData?(callback: (data: { state: 'running' | 'waiting' | 'idle'; summary: string; conversationId?: string }) => void): () => void;
  onTaskHudReturn?(callback: (conversationId: string) => void): () => void;
  onTaskHudClickThroughState?(callback: (enabled: boolean) => void): () => void;
  taskHudReturn?(): void;
  hideTaskHud?(): void;
  closeTaskHud?(): void;
  togglePetOverlay?(): Promise<boolean>;
  showPetOverlay?(): Promise<boolean>;
  hidePetOverlay?(): void;
  refreshPetOverlay?(): Promise<void>;
  readyPetOverlay?(): void;
  onPetOverlayRefresh?(callback: () => void): () => void;
  onPetOverlayStateChange?(callback: (state: 'running' | 'waiting' | 'idle') => void): () => void;
  /** Open an existing local workspace with a fixed allowlisted IDE CLI (never through a shell). */
  openWorkspaceInEditor?(editor: PlatformEditorId, workspacePath: string): Promise<void>;
  /** Open the small native floating composer. The desktop shell forwards submitted text to the main UI. */
  showFloatingComposer?(context?: { selectedText?: string; conversationId?: string }): void;
  /** Open the selected conversation in a separate synchronized desktop window. */
  openConversationWindow?(conversationId: string): void;
  /** Open (or focus) the standalone Resource Manager window showing the resources settings pane. */
  openResourceManagerWindow?(): void;
  /** Electron's own process metrics (Browser/renderer/GPU/utility); web builds omit it. */
  getAppMetrics?(): Promise<ElectronAppMetric[]>;
  focusApp?(): void;
  openSideChatWindow?(conversationId: string, initialQuestion?: string): void;
  openNewWindow?(): void;
  openNewSessionWindow?(): void;
  listCaptureWindows?(): Promise<CaptureWindowOption[]>;
  captureWindow?(sourceId: string, conversationId: string): Promise<RecentScreenshot>;
  listRecentScreenshots?(): Promise<RecentScreenshot[]>;
  deleteRecentScreenshot?(id: string): Promise<void>;
  hideFloatingComposer?(): void;
  submitFloatingComposer?(text: string): void;
  onFloatingComposerSubmit?(callback: (text: string) => void): () => void;
  returnFloatingDraft?(text: string, conversationId?: string): void;
  onFloatingDraft?(callback: (draft: { text: string; conversationId?: string }) => void): () => void;
  onFloatingComposerContext?(callback: (context: { selectedText: string; conversationId?: string }) => void): () => void;
  getFloatingComposerContext?(): Promise<{ selectedText: string; conversationId?: string }>;
  /**
   * Open one existing file in a fixed allowlisted IDE CLI, after validating it stays inside the workspace.
   * For `ssh://` workspaces pass `remoteUri` from `/api/workspace/remote-editor`; the main process
   * validates the VS Code Remote URI against the workspace alias and target file before opening it.
   */
  openFileInEditor?(editor: PlatformEditorId, workspacePath: string, filePath: string, remoteUri?: string): Promise<void>;
  /** Receive validated atlas://conversation/<id> or atlas://settings/<section> routes. */
  onDeepLink?(callback: (route: AtlasDeepLink) => void): () => void;
  /** Backend startup progress (H8 §10.3): fires during boot; `ready`/`failed` are terminal. */
  onBackendStartupProgress(callback: (progress: BackendStartupProgress) => void): () => void;
  onBackendLifecycleEvent(callback: (event: BackendLifecycleEvent) => void): () => void;
  /** Receive Ctrl+F from a focused embedded page (its keyboard events do not bubble to React). */
  onBrowserFind?(callback: () => void): () => void;
  /** Zoom shortcuts and Ctrl+wheel originating inside a focused embedded webview. */
  onBrowserZoom?(callback: (detail: { webContentsId: number; action: 'in' | 'out' | 'reset' | 'sync'; factor?: number }) => void): () => void;
  setBrowserAddressShortcutWebContents?(webContentsId: number | null): void;
  onBrowserAddressShortcut?(callback: () => void): () => void;
  /** Main-window WebContentsView host; web builds omit it and other windows fall back after list() is rejected. */
  browserHost?: BrowserHostApi;
  /** Bounded CDP control for the embedded-browser host (Electron main-window only). */
  browserCdp?: BrowserCdpApi;
}
