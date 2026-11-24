import { createContext, useContext, useMemo, useSyncExternalStore, type ReactNode } from 'react';
import {
  applyFileBindings,
  defaultBindings,
  loadBindings,
  sameBindings,
  saveBindings,
  SHORTCUTS,
  type ShortcutBindings,
} from '../services/shortcuts';
import {
  createHttpKeybindingsTransport,
  KeybindingsConflictError,
  KeybindingsReplayConflictError,
  KeybindingsSync,
  type KeybindingsConflictDetail,
  type KeybindingsDocument,
  type KeybindingsEdit,
  type KeybindingsResolution,
} from '../services/keybindings';

export type KeybindingsConflictState = { bindings: ShortcutBindings; message: string };

type Snapshot = {
  bindings: ShortcutBindings;
  conflict: KeybindingsConflictState | null;
  replayConflicts: KeybindingsConflictDetail[] | null;
  resolutions: Record<string, KeybindingsResolution>;
  note: string;
};

/**
 * One device-level keybindings controller per renderer window.
 *
 * DSH declares a single shortcuts store shared by the reference overlay and
 * the Settings row (packages/client/ui-shortcuts/src/client/index.ts:31-33);
 * two independent KeybindingsSync instances in the same window would read the
 * same file at different revisions and then 409 each other after the first
 * save. The provider in main.tsx makes Settings → 快捷键 and the reference
 * overlay share this controller, so they share the file revision, the pending
 * edits, the conflict state and the localStorage cache write.
 *
 * Without a provider (unit tests, isolated mounts) useKeybindings falls back to
 * a per-component controller with the exact previous behaviour.
 */
class KeybindingsStore {
  private readonly sync: KeybindingsSync;
  private readonly listeners = new Set<() => void>();
  private state: Snapshot;
  private started = false;
  private disposed = false;
  private readonly onShortcutsChanged = () => { this.patch({ bindings: loadBindings() }); };

  constructor(apiBaseUrl: string) {
    this.sync = new KeybindingsSync(createHttpKeybindingsTransport(apiBaseUrl), defaultBindings());
    this.state = {
      bindings: loadBindings(),
      conflict: null,
      replayConflicts: null,
      resolutions: {},
      note: '',
    };
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    this.start();
    return () => { this.listeners.delete(listener); };
  };

  getSnapshot = (): Snapshot => this.state;

  dispose = (): void => {
    if (this.disposed) return;
    this.disposed = true;
    this.listeners.clear();
    if (typeof window !== 'undefined') window.removeEventListener('atlas:shortcuts', this.onShortcutsChanged);
  };

  private patch(patch: Partial<Snapshot>): void {
    if (this.disposed) return;
    this.state = { ...this.state, ...patch };
    for (const listener of this.listeners) listener();
  }

  private start(): void {
    if (this.started || this.disposed) return;
    this.started = true;
    window.addEventListener('atlas:shortcuts', this.onShortcutsChanged);
    void this.sync.refresh().then((file) => {
      if (this.disposed || file.revision === null) return;
      const local = loadBindings();
      const defaults = defaultBindings();
      // Local rebinds from older builds win over the file; only adopt the file
      // when this machine has no preferences of its own yet.
      const localUntouched = SHORTCUTS.every(({ action }) => sameBindings(local[action], defaults[action]));
      if (localUntouched && Object.keys(file.bindings).length > 0) {
        applyFileBindings(file.bindings);
        this.patch({ bindings: loadBindings() });
      }
    }).catch((error) => {
      if (this.disposed) return;
      this.patch({ note: this.state.note || `keybindings.json 无法读取：${error instanceof Error ? error.message : String(error)}` });
    });
  }

  setNote = (note: string): void => { this.patch({ note }); };

  update = (next: ShortcutBindings, edit: KeybindingsEdit): void => {
    if (this.state.conflict) { this.setNote('请先重新加载或重试保存，解决冲突后再修改快捷键'); return; }
    this.sync.record(edit);
    this.patch({ bindings: next });
    saveBindings(next);
    void this.sync.save(next).then(() => {
      this.patch({ conflict: null, replayConflicts: null, resolutions: {}, note: '快捷键已保存到 keybindings.json' });
    }).catch((error) => {
      if (error instanceof KeybindingsConflictError) {
        this.patch({
          conflict: { bindings: next, message: error.message },
          replayConflicts: null,
          resolutions: {},
          note: `保存冲突：${error.message}`,
        });
        return;
      }
      this.setNote(`已在本机保存；文件同步失败：${error instanceof Error ? error.message : String(error)}`);
    });
  };

  adoptFile = (file: KeybindingsDocument): void => {
    applyFileBindings(file.bindings);
    this.patch({ bindings: loadBindings(), conflict: null, replayConflicts: null, resolutions: {} });
  };

  reloadFromFile = (): void => {
    void this.sync.refresh().then((file) => {
      if (file.revision === null) {
        this.patch({ conflict: null, replayConflicts: null, resolutions: {}, note: 'keybindings.json 不存在，已保留本机快捷键' });
        return;
      }
      this.adoptFile(file);
      this.setNote('已重新加载 keybindings.json');
    }).catch((error) => this.setNote(`重新加载失败：${error instanceof Error ? error.message : String(error)}`));
  };

  private runRetry = (choices?: Record<string, KeybindingsResolution>): void => {
    this.setNote('正在读取最新 keybindings.json，并只重放本窗口改过的操作…');
    void this.sync.retry(choices).then((file) => {
      this.adoptFile(file);
      this.setNote(choices ? '已按选择保存，本窗口改过的操作已重放，其他窗口的修改已保留' : '已重放本机改动并保存，其他窗口的修改已保留');
    }).catch((error) => {
      if (error instanceof KeybindingsReplayConflictError) {
        this.patch({
          replayConflicts: error.conflicts,
          resolutions: {},
          note: `有 ${error.conflicts.length} 项快捷键与文件冲突，请逐项选择保留本机或采用文件`,
        });
        return;
      }
      if (error instanceof KeybindingsConflictError) {
        this.patch({
          replayConflicts: null,
          resolutions: {},
          conflict: this.state.conflict ?? { bindings: loadBindings(), message: error.message },
          note: `再次冲突：${error.message}`,
        });
        return;
      }
      this.setNote(`重试失败：${error instanceof Error ? error.message : String(error)}`);
    });
  };

  retrySave = (): void => { this.runRetry(); };

  chooseResolution = (action: string, resolution: KeybindingsResolution): void => {
    this.patch({ resolutions: { ...this.state.resolutions, [action]: resolution } });
  };

  applyResolutions = (): void => {
    const { replayConflicts, resolutions } = this.state;
    if (!replayConflicts || replayConflicts.some((item) => !resolutions[item.action])) return;
    this.runRetry(resolutions);
  };
}

export type KeybindingsController = Snapshot & {
  defaults: ShortcutBindings;
  setNote: (note: string) => void;
  update: (next: ShortcutBindings, edit: KeybindingsEdit) => void;
  adoptFile: (file: KeybindingsDocument) => void;
  reloadFromFile: () => void;
  retrySave: () => void;
  chooseResolution: (action: string, resolution: KeybindingsResolution) => void;
  applyResolutions: () => void;
};

type SharedController = Omit<KeybindingsController, keyof Snapshot | 'defaults'> & {
  subscribe: (listener: () => void) => () => void;
  getSnapshot: () => Snapshot;
};

type ProviderValue = { get: (apiBaseUrl: string) => SharedController };

const KeybindingsContext = createContext<ProviderValue | null>(null);

/**
 * Share one controller between Settings → 快捷键 and the reference overlay.
 * The controller lives for the renderer window lifetime; both surfaces come and
 * go while the window keeps the same keybindings.json revision in memory.
 */
export function KeybindingsProvider({ children }: { children: ReactNode }) {
  const value = useMemo<ProviderValue>(() => {
    const controllers = new Map<string, SharedController>();
    return {
      get: (apiBaseUrl: string) => {
        let controller = controllers.get(apiBaseUrl);
        if (!controller) {
          controller = new KeybindingsStore(apiBaseUrl);
          controllers.set(apiBaseUrl, controller);
        }
        return controller;
      },
    };
  }, []);
  return <KeybindingsContext.Provider value={value}>{children}</KeybindingsContext.Provider>;
}

export function useKeybindings(apiBaseUrl: string): KeybindingsController {
  const provider = useContext(KeybindingsContext);
  const local = useMemo(
    () => (provider ? null : new KeybindingsStore(apiBaseUrl)),
    [provider, apiBaseUrl],
  );
  const controller: SharedController = provider ? provider.get(apiBaseUrl) : local!;
  const snapshot = useSyncExternalStore(controller.subscribe, controller.getSnapshot, controller.getSnapshot);
  return {
    ...snapshot,
    defaults: defaultBindings(),
    setNote: controller.setNote,
    update: controller.update,
    adoptFile: controller.adoptFile,
    reloadFromFile: controller.reloadFromFile,
    retrySave: controller.retrySave,
    chooseResolution: controller.chooseResolution,
    applyResolutions: controller.applyResolutions,
  };
}