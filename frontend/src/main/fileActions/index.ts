/** Owner-scoped native file actions adapted from DSH's file-actions contract. */

export interface FileActionWebContents {
  readonly mainFrame: object;
  isDestroyed?(): boolean;
  on(event: 'did-start-navigation', listener: (event: unknown, url: string, inPlace: boolean, mainFrame: boolean) => void): void;
  removeListener(event: 'did-start-navigation', listener: (event: unknown, url: string, inPlace: boolean, mainFrame: boolean) => void): void;
}

export interface FileActionOwner {
  readonly webContents: FileActionWebContents;
  isDestroyed(): boolean;
  isMinimized(): boolean;
  restore(): void;
  show(): void;
  focus(): void;
  once(event: 'closed', listener: () => void): void;
  removeListener(event: 'closed', listener: () => void): void;
}

export interface FileActionEvent {
  readonly sender: FileActionWebContents;
  readonly senderFrame: object | null;
}

export interface DirectoryDialogResult {
  readonly canceled: boolean;
  readonly filePaths: readonly string[];
}

export interface FileActionDependencies<Owner extends FileActionOwner = FileActionOwner> {
  /** Must reject untrusted origins, subframes and unknown windows. */
  readonly resolveOwner: (event: FileActionEvent) => Owner;
  /** Must show a real OS directory chooser parented to this owner. */
  readonly showDirectoryDialog: (owner: Owner, options: {
    title: string;
    properties: readonly ['openDirectory', 'createDirectory'];
    defaultPath?: string;
  }) => Promise<DirectoryDialogResult>;
}

interface OwnerScope {
  readonly signal: AbortSignal;
  assertCurrent(): void;
  dispose(): void;
}

function ownerScope(event: FileActionEvent, owner: FileActionOwner, resolveOwner: FileActionDependencies['resolveOwner'], external?: AbortSignal): OwnerScope {
  const controller = new AbortController();
  const abort = (): void => controller.abort(new DOMException('Owning window or document changed', 'AbortError'));
  const navigate = (_event: unknown, _url: string, inPlace: boolean, mainFrame: boolean): void => {
    if (mainFrame && !inPlace) abort();
  };
  owner.once('closed', abort);
  owner.webContents.on('did-start-navigation', navigate);
  const abortFromCaller = (): void => controller.abort(external?.reason);
  external?.addEventListener('abort', abortFromCaller, { once: true });
  if (external?.aborted) abortFromCaller();

  return {
    signal: controller.signal,
    assertCurrent(): void {
      controller.signal.throwIfAborted();
      let current: FileActionOwner;
      try { current = resolveOwner(event); }
      catch { abort(); controller.signal.throwIfAborted(); throw new DOMException('Owning window changed', 'AbortError'); }
      if (current !== owner || owner.isDestroyed() || owner.webContents.isDestroyed?.()
        || event.sender !== owner.webContents || event.senderFrame !== owner.webContents.mainFrame) {
        abort();
        controller.signal.throwIfAborted();
      }
    },
    dispose(): void {
      owner.removeListener('closed', abort);
      owner.webContents.removeListener('did-start-navigation', navigate);
      external?.removeEventListener('abort', abortFromCaller);
    },
  };
}

function abortedResult(signal: AbortSignal): Promise<null> {
  if (signal.aborted) return Promise.resolve(null);
  return new Promise((resolve) => signal.addEventListener('abort', () => resolve(null), { once: true }));
}

/** Main-process directory selection whose lifetime follows the requesting document. */
export class OwnerScopedFileActions<Owner extends FileActionOwner = FileActionOwner> {
  private readonly activePick = new WeakMap<FileActionOwner, { response: Promise<string | null> }>();

  constructor(private readonly dependencies: FileActionDependencies<Owner>) {}

  /** Open one visible native folder chooser for this owner; concurrent requests share its result. */
  selectDirectory(event: FileActionEvent, defaultPath?: string, signal?: AbortSignal): Promise<string | null> {
    const owner = this.dependencies.resolveOwner(event);
    if (event.sender !== owner.webContents || event.senderFrame !== owner.webContents.mainFrame || owner.isDestroyed()) {
      throw new Error('File selection requires the owning application window.');
    }
    const existing = this.activePick.get(owner);
    if (existing) return existing.response;

    const scope = ownerScope(event, owner, this.dependencies.resolveOwner, signal);
    if (owner.isMinimized()) owner.restore();
    owner.show();
    owner.focus();
    let response: Promise<string | null> | undefined;
    const dialogResult = Promise.resolve().then(() => {
      scope.assertCurrent();
      return this.dependencies.showDirectoryDialog(owner, {
        title: '选择文件夹',
        properties: ['openDirectory', 'createDirectory'],
        ...(typeof defaultPath === 'string' && defaultPath.trim() ? { defaultPath } : {}),
      });
    }).then(({ canceled, filePaths }) => {
      scope.assertCurrent();
      return canceled ? null : filePaths[0] ?? null;
    }).catch((error: unknown) => {
      if (scope.signal.aborted) return null;
      throw error;
    }).finally(() => {
      scope.dispose();
      if (response && this.activePick.get(owner)?.response === response) this.activePick.delete(owner);
    });
    response = Promise.race([dialogResult, abortedResult(scope.signal)]);
    this.activePick.set(owner, { response });
    return response;
  }

}
