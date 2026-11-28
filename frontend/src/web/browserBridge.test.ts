// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  applyWebConfig,
  buildEditorUrl,
  captureDisplayScreenshot,
  createBrowserBridge,
  createWebBridgeRuntime,
  detectWebCapabilities,
  DRAFT_WORKSPACE_KEY,
  downloadBlob,
  downloadServerFile,
  EDITOR_URL_KEY,
  getWebExtras,
  installBrowserBridge,
  installGlobalShortcuts,
  installUnloadGuard,
  installVisibilityTracking,
  installWebRuntime,
  looksLikeFilePath,
  normalizeEditorUrlTemplate,
  parseContentDispositionFilename,
  pickFiles,
  requestNotificationPermission,
  sanitizeFileName,
  setUnloadGuard,
  showBrowserNotification,
  startScreenRecording,
  WEB_CAPABILITIES_ENDPOINT,
  WEB_DOWNLOAD_ENDPOINT,
  WEB_DOWNLOAD_HEADER,
  WEB_NOTICE_EVENT,
  WEB_VISIBILITY_EVENT,
  writeClipboardImage,
  type ServerWebCapabilities,
  type WebNoticeDetail,
} from './browserBridge';

const restores: Array<() => void> = [];

function setValue(target: object, key: string, value: unknown): void {
  const original = Object.getOwnPropertyDescriptor(target, key);
  Object.defineProperty(target, key, { configurable: true, writable: true, value });
  restores.push(() => {
    if (original) Object.defineProperty(target, key, original);
    else delete (target as Record<string, unknown>)[key];
  });
}

function setGetter(target: object, key: string, get: () => unknown): void {
  const original = Object.getOwnPropertyDescriptor(target, key);
  Object.defineProperty(target, key, { configurable: true, get });
  restores.push(() => {
    if (original) Object.defineProperty(target, key, original);
    else delete (target as Record<string, unknown>)[key];
  });
}

function resetWindow(): void {
  while (restores.length) restores.pop()!();
  delete (window as unknown as { atlasDesktop?: unknown }).atlasDesktop;
  delete (window as unknown as { atlasWeb?: unknown }).atlasWeb;
  delete window.__ATLAS_WEB__;
  setUnloadGuard(false);
  localStorage.clear();
  sessionStorage.clear();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
}

afterEach(resetWindow);

function serverCaps(overrides: Partial<ServerWebCapabilities> = {}): ServerWebCapabilities {
  return {
    kind: 'atlas-web-capabilities',
    version: 1,
    desktop: false,
    origin: 'http://127.0.0.1:8765',
    workspace: null,
    tokenRequired: false,
    download: {
      enabled: true,
      maxBytes: 64 * 1024 * 1024,
      header: WEB_DOWNLOAD_HEADER,
    },
    editorUrlTemplate: 'vscode://file/{path}',
    ...overrides,
  };
}

function captureNotices(): WebNoticeDetail[] {
  const notices: WebNoticeDetail[] = [];
  window.addEventListener(WEB_NOTICE_EVENT, (event) => {
    notices.push((event as CustomEvent<WebNoticeDetail>).detail);
  });
  return notices;
}

function mockAnchorClick(): void {
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
    // Navigation is meaningless in happy-dom; the download attribute is what matters.
    void this;
  });
}

function mockObjectUrl(): { create: ReturnType<typeof vi.fn>; revoke: ReturnType<typeof vi.fn> } {
  const create = vi.fn().mockReturnValue('blob:atlas-mock');
  const revoke = vi.fn();
  setValue(URL, 'createObjectURL', create);
  setValue(URL, 'revokeObjectURL', revoke);
  mockAnchorClick();
  return { create, revoke };
}

function fakeDisplayStream(): { stream: MediaStream; trackStop: ReturnType<typeof vi.fn>; trackEnded: () => void } {
  const trackStop = vi.fn();
  let ended: (() => void) | null = null;
  const track = {
    stop: trackStop,
    addEventListener: (type: string, handler: () => void, _options?: { once?: boolean }) => {
      if (type === 'ended') ended = handler;
    },
    removeEventListener: () => undefined,
  };
  const stream = {
    getTracks: () => [track],
    getVideoTracks: () => [track],
  } as unknown as MediaStream;
  return {
    stream,
    trackStop,
    trackEnded: () => ended?.(),
  };
}

describe('browserBridge platform shape', () => {
  it('exposes a same-origin API base URL and browser platform', () => {
    const bridge = installBrowserBridge();
    expect(bridge).not.toBeNull();
    expect(window.atlasDesktop).toBe(bridge);
    expect(bridge!.apiBaseUrl).toBe(window.location.origin.replace(/\/$/, ''));
    expect(bridge!.platform).toBe('browser');
  });

  it('never overwrites an Electron preload bridge', () => {
    const existing = createBrowserBridge('http://127.0.0.1:8765');
    window.atlasDesktop = existing;
    expect(installBrowserBridge()).toBe(existing);
    expect(getWebExtras()).toBeNull();
  });

  it('removes only methods that would lie, and implements the real degradations', () => {
    const bridge = installBrowserBridge()!;
    for (const method of [
      'openMessageEditor', 'togglePetOverlay', 'showFloatingComposer', 'synthesizeSpeech',
      'setWindowTitle', 'restartBackend', 'retryBackend', 'validateFileDrag',
      'getPathForFile', 'captureHeapSnapshot', 'openDevTools',
    ]) {
      expect((bridge as unknown as Record<string, unknown>)[method]).toBeUndefined();
    }
    for (const method of [
      'setWindowFullScreen', 'onWindowFullScreenChange', 'saveBugBundle', 'saveScreenRecording',
      'deleteScreenRecording', 'captureWindow', 'listCaptureWindows', 'openFileInEditor',
      'openWorkspaceInEditor', 'readClipboardImage', 'toggleTaskHud',
    ] as const) {
      expect(typeof (bridge as unknown as Record<string, unknown>)[method]).toBe('function');
    }
  });

  it('rejects desktop-only window affordances with an explanatory error', async () => {
    const bridge = installBrowserBridge()!;
    await expect(bridge.toggleTaskHud!()).rejects.toThrow('桌面任务悬浮窗');
  });

  it('returns unsubscribers for the required desktop event APIs', () => {
    const bridge = installBrowserBridge()!;
    for (const name of ['onMaximizeChange', 'onBackendStartupProgress', 'onBackendLifecycleEvent'] as const) {
      const stop = (bridge[name] as (callback: () => void) => () => void)(() => undefined);
      expect(typeof stop).toBe('function');
      expect(() => stop()).not.toThrow();
    }
  });

  it('seeds the draft workspace only when the server passed one', () => {
    applyWebConfig({ origin: 'http://127.0.0.1:8765', workspace: ' C:\\repo ', tokenRequired: false, desktop: false });
    expect(localStorage.getItem(DRAFT_WORKSPACE_KEY)).toBe('C:\\repo');
    localStorage.clear();
    applyWebConfig({ origin: 'http://127.0.0.1:8765', workspace: null, tokenRequired: false, desktop: false });
    expect(localStorage.getItem(DRAFT_WORKSPACE_KEY)).toBeNull();
  });

  it('degrades the directory picker to a typed absolute path', async () => {
    const bridge = installBrowserBridge()!;
    const prompt = vi.fn().mockReturnValue('  D:\\work\\atlas  ');
    setValue(window, 'prompt', prompt);
    await expect(bridge.selectDirectory('C:\\old')).resolves.toBe('D:\\work\\atlas');
    expect(prompt).toHaveBeenCalledWith(expect.any(String), 'C:\\old');
    prompt.mockReturnValue('');
    await expect(bridge.selectDirectory()).resolves.toBeNull();
  });

  it('opens http(s) links in a new tab and refuses other protocols', async () => {
    const bridge = installBrowserBridge()!;
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    await expect(bridge.openExternal!('https://example.com/oauth?state=1')).resolves.toBe(true);
    expect(open).toHaveBeenCalledWith('https://example.com/oauth?state=1', '_blank', 'noopener,noreferrer');
    await expect(bridge.openExternal!('javascript:alert(1)')).resolves.toBe(false);
    expect(open).toHaveBeenCalledTimes(1);
  });
});

describe('capability detection', () => {
  it('reports absent browser APIs as false and configured features as true', () => {
    vi.stubGlobal('Notification', undefined);
    setValue(navigator, 'clipboard', {});
    setValue(navigator, 'mediaDevices', {});
    setValue(window, 'showOpenFilePicker', undefined);
    setValue(window, 'showSaveFilePicker', undefined);

    const bare = detectWebCapabilities();
    expect(bare.fileInput).toBe(true);
    expect(bare.fileSystemAccess).toBe(false);
    expect(bare.saveFilePicker).toBe(false);
    expect(bare.screenCapture).toBe(false);
    expect(bare.screenRecording).toBe(false);
    expect(bare.notifications).toBe(false);
    expect(bare.notificationPermission).toBe('unsupported');
    expect(bare.clipboardText).toBe(false);
    expect(bare.clipboardImage).toBe(false);
    expect(bare.serverDownload).toBe(false);
    expect(bare.externalEditor).toBe(false);

    const configured = detectWebCapabilities({
      server: serverCaps(),
      editorUrlTemplate: 'vscode://file/{path}',
    });
    expect(configured.serverDownload).toBe(true);
    expect(configured.externalEditor).toBe(true);
  });

  it('detects File System Access, display capture, notifications and clipboard', () => {
    setValue(window, 'showOpenFilePicker', vi.fn());
    setValue(window, 'showSaveFilePicker', vi.fn());
    setValue(navigator, 'mediaDevices', { getDisplayMedia: vi.fn() });
    setValue(navigator, 'clipboard', {
      writeText: vi.fn(),
      readText: vi.fn(),
      read: vi.fn(),
      write: vi.fn(),
    });
    class FakeNotification {
      static permission: NotificationPermission = 'denied';
    }
    vi.stubGlobal('Notification', FakeNotification);
    vi.stubGlobal('MediaRecorder', { isTypeSupported: () => true });
    vi.stubGlobal('ClipboardItem', class { constructor(public items: unknown) {} });

    const caps = detectWebCapabilities();
    expect(caps.fileSystemAccess).toBe(true);
    expect(caps.saveFilePicker).toBe(true);
    expect(caps.screenCapture).toBe(true);
    expect(caps.screenRecording).toBe(true);
    expect(caps.notifications).toBe(true);
    expect(caps.notificationPermission).toBe('denied');
    expect(caps.clipboardText).toBe(true);
    expect(caps.clipboardImage).toBe(true);
    expect(caps.clipboardImageWrite).toBe(true);
  });
});

describe('notifications and clipboard', () => {
  it('requests permission only once and never creates a notification without it', async () => {
    const requestPermission = vi.fn().mockResolvedValue('granted');
    class FakeNotification {
      static permission: NotificationPermission = 'default';
      static requestPermission = requestPermission;
      onclick: (() => void) | null = null;
      close = vi.fn();
      constructor(public title: string, public options?: NotificationOptions) {}
    }
    vi.stubGlobal('Notification', FakeNotification);
    setValue(navigator, 'clipboard', { writeText: vi.fn(), readText: vi.fn() });

    expect(showBrowserNotification('t', 'b')).toBe('default');
    await expect(requestNotificationPermission()).resolves.toBe('granted');
    expect(requestPermission).toHaveBeenCalledTimes(1);
    FakeNotification.permission = 'granted';
    expect(showBrowserNotification('t', 'b')).toBe('granted');
    FakeNotification.permission = 'granted';
    await expect(requestNotificationPermission()).resolves.toBe('granted');
    expect(requestPermission).toHaveBeenCalledTimes(1);
  });

  it('reports unsupported notifications instead of throwing', async () => {
    vi.stubGlobal('Notification', undefined);
    await expect(requestNotificationPermission()).resolves.toBe('unsupported');
    expect(showBrowserNotification('t', 'b')).toBe('unsupported');
  });

  it('reads and writes clipboard text, and writes images only with ClipboardItem', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    const readText = vi.fn().mockResolvedValue('hello');
    const write = vi.fn().mockResolvedValue(undefined);
    setValue(navigator, 'clipboard', { writeText, readText, write });
    const { extras } = createWebBridgeRuntime();

    await expect(extras.writeClipboardText('x')).resolves.toBe(true);
    expect(writeText).toHaveBeenCalledWith('x');
    await expect(extras.readClipboardText()).resolves.toBe('hello');

    vi.stubGlobal('ClipboardItem', undefined);
    await expect(writeClipboardImage(new Blob(['x'], { type: 'image/png' }))).resolves.toBe(false);

    vi.stubGlobal('ClipboardItem', class { constructor(public items: unknown) {} });
    await expect(writeClipboardImage(new Blob(['x'], { type: 'image/png' }))).resolves.toBe(true);
    expect(write).toHaveBeenCalledTimes(1);
  });

  it('reports a readable error when the Clipboard API cannot read images', async () => {
    setValue(navigator, 'clipboard', {});
    const bridge = installBrowserBridge()!;
    await expect(bridge.readClipboardImage!()).resolves.toEqual({
      status: 'error',
      message: '浏览器不支持读取剪贴板图片；请直接在输入框按 Ctrl+V 粘贴。',
    });
  });
});

describe('files and downloads', () => {
  it('uses the File System Access picker when present', async () => {
    const file = new File(['hello'], 'picked.txt', { type: 'text/plain' });
    const picker = vi.fn().mockResolvedValue([{ getFile: async () => file }]);
    setValue(window, 'showOpenFilePicker', picker);
    const files = await pickFiles({ multiple: true, accept: ['.txt'] });
    expect(files.map((item) => item.name)).toEqual(['picked.txt']);
    expect(picker).toHaveBeenCalledWith(expect.objectContaining({
      multiple: true,
      types: [{ description: '文件', accept: { '*/*': ['.txt'] } }],
    }));
  });

  it('treats a dismissed File System Access picker as an empty selection', async () => {
    setValue(window, 'showOpenFilePicker', vi.fn().mockRejectedValue(
      new DOMException('The user aborted a request.', 'AbortError'),
    ));
    await expect(pickFiles()).resolves.toEqual([]);
  });

  it('falls back to <input type=file> and resolves the selected files', async () => {
    setValue(window, 'showOpenFilePicker', undefined);
    const realCreate = document.createElement.bind(document);
    let input: HTMLInputElement | null = null;
    vi.spyOn(document, 'createElement').mockImplementation(((tag: string) => {
      const element = realCreate(tag);
      if (tag === 'input') {
        input = element as HTMLInputElement;
        queueMicrotask(() => {
          Object.defineProperty(input!, 'files', {
            configurable: true,
            value: [new File(['fallback'], 'fallback.txt')],
          });
          input!.dispatchEvent(new Event('change'));
        });
      }
      return element;
    }) as typeof document.createElement);
    const files = await pickFiles({ accept: ['image/*'] });
    expect(files.map((item) => item.name)).toEqual(['fallback.txt']);
    expect(input!.accept).toBe('image/*');
  });

  it('downloads a blob through an anchor and sanitizes the file name', () => {
    const { create } = mockObjectUrl();
    let captured: HTMLAnchorElement | null = null;
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) {
      captured = this;
    });
    const saved = downloadBlob(new Blob(['data']), '..\\reports/report.md');
    expect(saved).toBe('reports-report.md');
    expect(create).toHaveBeenCalledTimes(1);
    expect(captured).not.toBeNull();
    expect(captured!.download).toBe('reports-report.md');
    expect(sanitizeFileName('   ')).toBe('atlas-download');
  });

  it('parses RFC 5987 and plain Content-Disposition file names', () => {
    expect(parseContentDispositionFilename('attachment; filename="a.txt"')).toBe('a.txt');
    expect(parseContentDispositionFilename(
      "attachment; filename=\"fallback.txt\"; filename*=UTF-8''%E6%8A%A5%E5%91%8A.txt",
    )).toBe('报告.txt');
    expect(parseContentDispositionFilename(null)).toBeNull();
  });

  it('downloads through the guarded endpoint with a same-origin confirmation header', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(new Blob(['# report']), {
      status: 200,
      headers: {
        'content-type': 'application/octet-stream',
        'content-disposition': 'attachment; filename="report.md"',
      },
    }));
    vi.stubGlobal('fetch', fetchMock);
    const { create } = mockObjectUrl();

    const result = await downloadServerFile('http://127.0.0.1:8765/', 'C:\\data\\artifacts\\report.md');
    expect(result).toMatchObject({ ok: true, fileName: 'report.md' });
    expect(create).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(
      `http://127.0.0.1:8765${WEB_DOWNLOAD_ENDPOINT}?path=${encodeURIComponent('C:\\data\\artifacts\\report.md')}`,
    );
    expect(init.method).toBe('GET');
    expect(init.credentials).toBe('same-origin');
    expect((init.headers as Record<string, string>)[WEB_DOWNLOAD_HEADER]).toBe('1');
  });

  it('surfaces server download refusals and network failures', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: '只允许下载 Atlas 数据目录内的非敏感普通文件。' }),
      { status: 403, headers: { 'content-type': 'application/json' } },
    )));
    await expect(downloadServerFile('http://127.0.0.1:8765', '../etc/passwd')).resolves.toMatchObject({
      ok: false,
      status: 403,
      message: '只允许下载 Atlas 数据目录内的非敏感普通文件。',
    });

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 413 })));
    await expect(downloadServerFile('http://127.0.0.1:8765', 'big.bin')).resolves.toMatchObject({
      ok: false,
      status: 413,
      message: expect.stringContaining('大小上限'),
    });

    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('connection refused')));
    await expect(downloadServerFile('http://127.0.0.1:8765', 'a.txt')).resolves.toMatchObject({
      ok: false,
      message: expect.stringContaining('无法连接 Atlas 后端'),
    });
  });

  it('copies a local path when no server download is available', async () => {
    const bridge = installBrowserBridge()!;
    const writeText = vi.fn().mockResolvedValue(undefined);
    setValue(navigator, 'clipboard', { writeText });
    const notices = captureNotices();

    const result = await bridge.openPath('C:\\repo\\out\\report.md');
    expect(writeText).toHaveBeenCalledWith('C:\\repo\\out\\report.md');
    expect(result).toContain('浏览器模式无法用系统程序打开本机文件');
    expect(notices).toHaveLength(1);
    expect(notices[0].feature).toBe('打开本机文件');
  });

  it('downloads a file instead of pretending to open it when the server allows it', async () => {
    mockObjectUrl();
    const fetchMock = vi.fn().mockResolvedValue(new Response(new Blob(['x']), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const { bridge } = createWebBridgeRuntime('http://127.0.0.1:8765', { server: serverCaps() });
    const notices = captureNotices();

    const message = await bridge.openPath('C:\\data\\artifacts\\report.md');
    expect(message).toContain('浏览器模式不能启动系统程序');
    expect(message).toContain('report.md');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(notices[0].feature).toBe('打开本机文件');
  });

  it('falls back to the copied path when the download is refused', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: '只允许下载 Atlas 数据目录内的非敏感普通文件。' }),
      { status: 403, headers: { 'content-type': 'application/json' } },
    ));
    vi.stubGlobal('fetch', fetchMock);
    const writeText = vi.fn().mockResolvedValue(undefined);
    setValue(navigator, 'clipboard', { writeText });
    const { bridge } = createWebBridgeRuntime('http://127.0.0.1:8765', { server: serverCaps() });

    const message = await bridge.openPath('C:\\repo\\outside\\secret.txt');
    expect(message).toContain('只允许下载');
    expect(message).toContain('已复制到剪贴板');
  });

  it('heuristics only attempt a download for file-shaped values', () => {
    expect(looksLikeFilePath('C:\\data\\artifacts\\report.md')).toBe(true);
    expect(looksLikeFilePath('C:\\data\\artifacts')).toBe(false);
    expect(looksLikeFilePath('https://example.com/a.txt')).toBe(false);
  });
});

describe('screenshot and recording', () => {
  it('captures a display frame and always stops the captured tracks', async () => {
    const { stream, trackStop } = fakeDisplayStream();
    setValue(HTMLMediaElement.prototype, 'srcObject', null);
    setValue(navigator, 'mediaDevices', { getDisplayMedia: vi.fn().mockResolvedValue(stream) });
    vi.spyOn(HTMLVideoElement.prototype, 'play').mockResolvedValue(undefined);
    setGetter(HTMLVideoElement.prototype, 'videoWidth', () => 640);
    setGetter(HTMLVideoElement.prototype, 'videoHeight', () => 360);
    const drawImage = vi.fn();
    setValue(HTMLCanvasElement.prototype, 'getContext', vi.fn().mockReturnValue({ drawImage }));
    setValue(HTMLCanvasElement.prototype, 'toBlob', (callback: BlobCallback) => {
      callback(new Blob(['png'], { type: 'image/png' }));
    });

    const shot = await captureDisplayScreenshot();
    expect(shot.width).toBe(640);
    expect(shot.height).toBe(360);
    expect(shot.dataUrl.startsWith('data:image/png')).toBe(true);
    expect(drawImage).toHaveBeenCalledWith(expect.anything(), 0, 0, 640, 360);
    expect(trackStop).toHaveBeenCalledTimes(1);
  });

  it('reports a missing getDisplayMedia instead of hanging', async () => {
    setValue(navigator, 'mediaDevices', {});
    await expect(captureDisplayScreenshot()).rejects.toThrow('不支持屏幕截图');
  });

  it('exposes a window picker entry and captures through the existing composer flow', async () => {
    const { stream, trackStop } = fakeDisplayStream();
    setValue(HTMLMediaElement.prototype, 'srcObject', null);
    setValue(navigator, 'mediaDevices', { getDisplayMedia: vi.fn().mockResolvedValue(stream) });
    vi.spyOn(HTMLVideoElement.prototype, 'play').mockResolvedValue(undefined);
    setGetter(HTMLVideoElement.prototype, 'videoWidth', () => 800);
    setGetter(HTMLVideoElement.prototype, 'videoHeight', () => 450);
    setValue(HTMLCanvasElement.prototype, 'getContext', vi.fn().mockReturnValue({ drawImage: vi.fn() }));
    setValue(HTMLCanvasElement.prototype, 'toBlob', (callback: BlobCallback) => {
      callback(new Blob(['png'], { type: 'image/png' }));
    });
    const bridge = installBrowserBridge()!;

    const options = await bridge.listCaptureWindows!();
    expect(options).toHaveLength(1);
    expect(options[0].id).toBe('browser-display');
    expect(options[0].thumbnail.startsWith('data:image/svg+xml')).toBe(true);

    const shot = await bridge.captureWindow!('browser-display', 'conversation-1');
    expect(shot.title).toBe('浏览器截图');
    expect(shot.dataUrl.startsWith('data:image/png')).toBe(true);
    expect(shot.capturedAt).toBeGreaterThan(0);
    expect(trackStop).toHaveBeenCalled();
  });

  it('returns no picker options and explains the degradation without getDisplayMedia', async () => {
    setValue(navigator, 'mediaDevices', {});
    const bridge = installBrowserBridge()!;
    const notices = captureNotices();
    await expect(bridge.listCaptureWindows!()).resolves.toEqual([]);
    expect(notices[0].feature).toBe('窗口截图');
    expect(notices[0].variant).toBe('warning');
    await expect(bridge.captureWindow!('browser-display', 'c')).rejects.toThrow('浏览器截图失败');
  });

  it('records through MediaRecorder and resolves the blob on stop', async () => {
    const { stream, trackStop } = fakeDisplayStream();
    setValue(navigator, 'mediaDevices', { getDisplayMedia: vi.fn().mockResolvedValue(stream) });
    class FakeMediaRecorder {
      static isTypeSupported = vi.fn().mockReturnValue(true);
      state: 'inactive' | 'recording' = 'inactive';
      mimeType = 'video/webm';
      ondataavailable: ((event: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(public streamArg: MediaStream, public options?: MediaRecorderOptions) {}
      start(): void {
        this.state = 'recording';
      }
      stop(): void {
        this.state = 'inactive';
        this.ondataavailable?.({ data: new Blob(['video'], { type: 'video/webm' }) });
        this.onstop?.();
      }
    }
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);

    const handle = await startScreenRecording({ maxDurationMs: 60_000 });
    expect(handle.state).toBe('recording');
    const blob = await handle.stop();
    expect(blob?.size).toBeGreaterThan(0);
    expect(handle.state).toBe('stopped');
    expect(trackStop).toHaveBeenCalled();
  });

  it('auto-stops and reports a recording when the shared track ends', async () => {
    const { stream, trackEnded } = fakeDisplayStream();
    setValue(navigator, 'mediaDevices', { getDisplayMedia: vi.fn().mockResolvedValue(stream) });
    class FakeMediaRecorder {
      static isTypeSupported = vi.fn().mockReturnValue(true);
      state: 'inactive' | 'recording' = 'inactive';
      mimeType = 'video/webm';
      ondataavailable: ((event: { data: Blob }) => void) | null = null;
      onstop: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor(public streamArg: MediaStream, public options?: MediaRecorderOptions) {}
      start(): void {
        this.state = 'recording';
      }
      stop(): void {
        this.state = 'inactive';
        this.ondataavailable?.({ data: new Blob(['video'], { type: 'video/webm' }) });
        this.onstop?.();
      }
    }
    vi.stubGlobal('MediaRecorder', FakeMediaRecorder);
    const onAutoStop = vi.fn();
    await startScreenRecording({ onAutoStop });
    trackEnded();
    await vi.waitFor(() => expect(onAutoStop).toHaveBeenCalledTimes(1));
    expect(onAutoStop.mock.calls[0][0]).toBeInstanceOf(Blob);
  });

  it('downloads a base64 screen recording and refuses to pretend it deleted a file', async () => {
    mockObjectUrl();
    const bridge = installBrowserBridge()!;
    const notices = captureNotices();
    const saved = await bridge.saveScreenRecording!(btoa('webm-data'), 'atlas-screen.webm');
    expect(saved).toBe('atlas-screen.webm');
    await expect(bridge.deleteScreenRecording!('atlas-screen.webm')).resolves.toBe(false);
    expect(notices.at(-1)?.message).toContain('浏览器无法删除已下载的文件');
  });
});

describe('window and runtime', () => {
  it('maps fullscreen to the Fullscreen API and reports the actual state', async () => {
    setValue(document, 'fullscreenElement', null);
    const request = vi.fn().mockImplementation(async () => {
      setValue(document, 'fullscreenElement', document.documentElement);
    });
    const exit = vi.fn().mockImplementation(async () => {
      setValue(document, 'fullscreenElement', null);
    });
    setValue(document.documentElement, 'requestFullscreen', request);
    setValue(document, 'exitFullscreen', exit);
    const bridge = installBrowserBridge()!;

    await expect(bridge.setWindowFullScreen!(true)).resolves.toBe(true);
    expect(request).toHaveBeenCalledTimes(1);
    await expect(bridge.setWindowFullScreen!(false)).resolves.toBe(false);
    expect(exit).toHaveBeenCalledTimes(1);
  });

  it('forwards fullscreenchange events and unsubscribes', () => {
    setValue(document, 'fullscreenElement', document.documentElement);
    const bridge = installBrowserBridge()!;
    const seen: boolean[] = [];
    const stop = bridge.onWindowFullScreenChange!((value) => seen.push(value));
    document.dispatchEvent(new Event('fullscreenchange'));
    stop();
    document.dispatchEvent(new Event('fullscreenchange'));
    expect(seen).toEqual([true]);
  });

  it('guards beforeunload only while work is active', () => {
    const stop = installUnloadGuard();
    setUnloadGuard(true, '正在录屏');
    const first = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(first);
    expect(first.defaultPrevented).toBe(true);
    expect((first as unknown as { returnValue?: string }).returnValue).toBe('正在录屏');

    setUnloadGuard(false);
    const second = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(second);
    expect(second.defaultPrevented).toBe(false);
    stop();
  });

  it('tracks visibility state and re-emits it as a browser event', () => {
    const stop = installVisibilityTracking();
    const seen: string[] = [];
    window.addEventListener(WEB_VISIBILITY_EVENT, (event) => {
      seen.push((event as CustomEvent<{ state: string }>).detail.state);
    }, { once: true });
    document.dispatchEvent(new Event('visibilitychange'));
    expect(seen).toHaveLength(1);
    expect(document.documentElement.dataset.atlasVisibility).toBe(document.visibilityState);
    stop();
  });

  it('maps page-scoped shortcuts and ignores editable targets', () => {
    const screenshot = vi.fn();
    const recording = vi.fn();
    const fullscreen = vi.fn();
    const stop = installGlobalShortcuts({
      screenshot,
      toggleRecording: recording,
      toggleFullscreen: fullscreen,
    });
    const fire = (key: string, init: Partial<KeyboardEventInit> = {}): void => {
      window.dispatchEvent(new KeyboardEvent('keydown', {
        key, ctrlKey: true, shiftKey: true, cancelable: true, ...init,
      }));
    };
    fire('1');
    fire('2');
    fire('3');
    expect(screenshot).toHaveBeenCalledTimes(1);
    expect(recording).toHaveBeenCalledTimes(1);
    expect(fullscreen).toHaveBeenCalledTimes(1);

    fire('1', { ctrlKey: false });
    expect(screenshot).toHaveBeenCalledTimes(1);

    const input = document.createElement('input');
    document.body.append(input);
    input.dispatchEvent(new KeyboardEvent('keydown', {
      key: '1', ctrlKey: true, shiftKey: true, bubbles: true, cancelable: true,
    }));
    expect(screenshot).toHaveBeenCalledTimes(1);
    input.remove();
    stop();
  });
});

describe('external editor handoff', () => {
  it('builds encoded editor URLs and rejects non-editor schemes', () => {
    expect(buildEditorUrl('vscode://file/{path}', 'C:\\repo\\a b.md', 'vscode')).toBe(
      'vscode://file/C:/repo/a%20b.md',
    );
    expect(buildEditorUrl('idea://open?file={pathEncoded}', 'C:\\repo\\a b.md', 'idea')).toBe(
      'idea://open?file=C%3A%2Frepo%2Fa%20b.md',
    );
    expect(buildEditorUrl('https://editor/{editor}?file={file}', 'C:\\repo\\a.md', 'vscode')).toBe(
      'https://editor/vscode?file=a.md',
    );
    expect(normalizeEditorUrlTemplate('vscode://file/{path}')).toBe('vscode://file/{path}');
    expect(normalizeEditorUrlTemplate('javascript:alert({path})')).toBeNull();
    expect(normalizeEditorUrlTemplate('vscode://file/static')).toBeNull();
    expect(normalizeEditorUrlTemplate('vscode://file/{path}\n')).toBeNull();
  });

  it('downloads the file and hands a protocol URL to the browser without claiming success', async () => {
    mockObjectUrl();
    const fetchMock = vi.fn().mockResolvedValue(new Response(new Blob(['x']), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const open = vi.spyOn(window, 'open').mockReturnValue({} as Window);
    const { bridge } = createWebBridgeRuntime('http://127.0.0.1:8765', {
      server: serverCaps(),
      editorUrlTemplate: 'vscode://file/{path}',
    });
    const notices = captureNotices();

    await bridge.openFileInEditor!('vscode', 'C:\\repo', 'out\\a.md');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(open).toHaveBeenCalledWith(
      expect.stringMatching(/^vscode:\/\/file\/C:/), '_blank', 'noopener,noreferrer',
    );
    expect(notices.at(-1)?.message).toContain('网页无法确认编辑器是否真正收到文件');
  });

  it('can persist a user editor template and rejects an invalid one', () => {
    const { extras } = createWebBridgeRuntime();
    expect(extras.setEditorUrlTemplate('cursor://file/{path}')).toBe(true);
    expect(localStorage.getItem(EDITOR_URL_KEY)).toBe('cursor://file/{path}');
    expect(extras.editorUrlTemplate()).toBe('cursor://file/{path}');
    expect(extras.setEditorUrlTemplate('javascript:alert({path})')).toBe(false);
    expect(localStorage.getItem(EDITOR_URL_KEY)).toBe('cursor://file/{path}');
    expect(extras.setEditorUrlTemplate(null)).toBe(true);
    expect(localStorage.getItem(EDITOR_URL_KEY)).toBeNull();
  });

  it('throws instead of pretending when no editor template can be built', async () => {
    const { bridge } = createWebBridgeRuntime('http://127.0.0.1:8765', {
      server: serverCaps({ editorUrlTemplate: null }),
      editorUrlTemplate: null,
    });
    await expect(
      bridge.openFileInEditor!('unknown' as never, 'C:\\repo', 'a.md'),
    ).rejects.toThrow();
  });
});

describe('server capabilities and PWA runtime', () => {
  it('fetches the capabilities payload and merges it into the bridge', async () => {
    const payload = serverCaps();
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(payload), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    }));
    vi.stubGlobal('fetch', fetchMock);
    const { extras } = createWebBridgeRuntime('http://127.0.0.1:8765');

    expect(extras.capabilities().serverDownload).toBe(false);
    await expect(extras.refreshServerCapabilities()).resolves.toEqual(payload);
    expect(extras.capabilities().serverDownload).toBe(true);
    expect(extras.serverCapabilities()?.download.maxBytes).toBe(64 * 1024 * 1024);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(`http://127.0.0.1:8765${WEB_CAPABILITIES_ENDPOINT}`);
    expect(init.credentials).toBe('same-origin');
  });

  it('ignores a malformed capabilities payload', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{"kind":"other"}', {
      status: 200, headers: { 'content-type': 'application/json' },
    })));
    const { extras } = createWebBridgeRuntime('http://127.0.0.1:8765');
    await expect(extras.refreshServerCapabilities()).resolves.toBeNull();
    expect(extras.capabilities().serverDownload).toBe(false);
  });

  it('registers the service worker at root scope and prompts before activating an update', async () => {
    setValue(window, 'isSecureContext', true);
    let updateFound: (() => void) | null = null;
    let stateChange: (() => void) | null = null;
    const postMessage = vi.fn();
    const installing = {
      state: 'installed',
      addEventListener: (type: string, handler: () => void) => {
        if (type === 'statechange') stateChange = handler;
      },
      postMessage,
    };
    const register = vi.fn().mockResolvedValue({
      addEventListener: (type: string, handler: () => void) => {
        if (type === 'updatefound') updateFound = handler;
      },
      installing,
    });
    setValue(navigator, 'serviceWorker', { register, controller: {} });
    const notices = captureNotices();

    const runtime = installWebRuntime({
      installShortcuts: false, unloadGuard: false, visibility: false,
      notificationPrompt: false, fetchCapabilities: false,
    });
    await vi.waitFor(() => expect(register).toHaveBeenCalledWith('/service-worker.js', { scope: '/' }));
    expect(updateFound).not.toBeNull();
    updateFound!();
    expect(stateChange).not.toBeNull();
    stateChange!();
    const updateNotice = notices.find((item) => item.feature === '离线壳更新');
    expect(updateNotice).toBeDefined();
    expect(updateNotice!.action?.label).toBe('刷新更新');
    expect(updateNotice!.durationMs).toBe(0);
    updateNotice!.action!.onClick?.();
    expect(postMessage).toHaveBeenCalledWith({ type: 'SKIP_WAITING' });
    runtime?.dispose();
  });

  it('captures beforeinstallprompt and reports the user choice', async () => {
    const runtime = installWebRuntime({
      installShortcuts: false, unloadGuard: false, visibility: false,
      serviceWorker: false, notificationPrompt: false, fetchCapabilities: false,
    });
    expect(runtime).not.toBeNull();
    await expect(getWebExtras()!.promptInstall()).resolves.toBe('unavailable');

    const prompt = vi.fn().mockResolvedValue(undefined);
    const event = new Event('beforeinstallprompt', { cancelable: true }) as Event & {
      prompt: () => Promise<void>;
      userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>;
    };
    event.prompt = prompt;
    event.userChoice = Promise.resolve({ outcome: 'accepted' });
    window.dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
    await expect(getWebExtras()!.promptInstall()).resolves.toBe('accepted');
    expect(prompt).toHaveBeenCalledTimes(1);
    runtime?.dispose();
  });

  it('offers a one-time notification permission prompt through a toast action', async () => {
    const requestPermission = vi.fn().mockResolvedValue('granted');
    class FakeNotification {
      static permission: NotificationPermission = 'default';
      static requestPermission = requestPermission;
    }
    vi.stubGlobal('Notification', FakeNotification);
    const notices = captureNotices();
    vi.useFakeTimers();
    const runtime = installWebRuntime({
      installShortcuts: false, unloadGuard: false, visibility: false,
      serviceWorker: false, fetchCapabilities: false,
    });
    vi.advanceTimersByTime(3000);
    const prompt = notices.find((item) => item.feature === '浏览器通知');
    expect(prompt).toBeDefined();
    expect(prompt!.action?.label).toBe('开启通知');
    vi.useRealTimers();
    prompt!.action!.onClick?.();
    await vi.waitFor(() => expect(requestPermission).toHaveBeenCalledTimes(1));
    await vi.waitFor(() => {
      expect(notices.some((item) => item.message === '通知已开启。')).toBe(true);
    });
    runtime?.dispose();
  });
});