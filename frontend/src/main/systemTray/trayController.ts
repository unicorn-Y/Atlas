/**
 * Tray update controller: structural fingerprinting plus a trailing-edge
 * throttle for the native tray context menu and icon.
 *
 * Why this module exists (pre-audit 4.3): the renderer reports its runtime
 * state once per streamed delta, so a busy run can call the tray updater
 * ~12.5 times per second. Even when the *discrete* state is unchanged, every
 * call rebuilt `Menu.buildFromTemplate` and regenerated the SVG icon, which
 * blocks the main process and makes the tray flicker. The controller:
 *
 *  - compares a structural fingerprint (menu labels/flags/submenus + icon
 *    state/tooltip/SVG) and never touches the native objects when nothing
 *    changed;
 *  - merges every update inside a >=500ms window into one trailing-edge
 *    application, so an update storm produces at most one rebuild per window
 *    (and zero when the burst reverts to the applied state);
 *  - keeps the Electron specifics behind dependency injection, so it can be
 *    unit-tested with fake timers instead of a live `Tray`.
 *
 * No `electron` runtime import: `buildMenu`, `createImage` and the setters
 * are supplied by the caller (electron.ts), which keeps this controller pure.
 */

export type TrayRuntimeState = 'running' | 'waiting' | 'idle';

/** The subset of Electron's MenuItemConstructorOptions the tray actually uses. */
export type TrayMenuClickItem = {
  /** Checkbox state after the click, mirroring Electron's MenuItem.checked. */
  readonly checked: boolean;
};

export type TrayMenuItemTemplate = {
  label?: string;
  type?: 'normal' | 'separator' | 'checkbox' | 'radio';
  checked?: boolean;
  enabled?: boolean;
  accelerator?: string;
  submenu?: TrayMenuItemTemplate[];
  /** Never part of the fingerprint: a handler identity change is not a menu change. */
  click?: (item: TrayMenuClickItem) => void;
};

export type TrayMenuTemplate = TrayMenuItemTemplate[];

export type TrayIconView = {
  /** Discrete run state; the icon colour derives from it. */
  readonly state: TrayRuntimeState;
  /** Full tooltip, including the localized state label. */
  readonly tooltip: string;
  /** Rendered SVG/ICO payload; identical state must yield an identical string. */
  readonly svg: string;
};

export type TrayView = {
  readonly menu: TrayMenuTemplate;
  readonly icon: TrayIconView;
};

export type TrayControllerDeps<TMenu, TImage> = {
  /** `Menu.buildFromTemplate`. */
  readonly buildMenu: (template: TrayMenuTemplate) => TMenu;
  /** `nativeImage.createFromDataURL` (or any renderer of the icon payload). */
  readonly createImage: (svg: string) => TImage;
  readonly setMenu: (menu: TMenu) => void;
  readonly setImage: (image: TImage) => void;
  readonly setToolTip: (tooltip: string) => void;
  /** Timer injection so tests can run on fake timers. */
  readonly setTimer: (handler: () => void, delayMs: number) => unknown;
  readonly clearTimer: (handle: unknown) => void;
  /** Diagnostics only; never console.* in the main process. */
  readonly onError?: (error: unknown) => void;
  /** Throttle window; values below {@link TRAY_MIN_INTERVAL_MS} are raised. */
  readonly minIntervalMs?: number;
};

export type TrayControllerStats = {
  /** `update()` calls received. */
  readonly updates: number;
  /** Updates merged into an already scheduled window. */
  readonly coalesced: number;
  /** Windows that produced at least one native mutation. */
  readonly applied: number;
  readonly menuBuilds: number;
  readonly iconBuilds: number;
  /** Windows whose final state fingerprint matched the applied one. */
  readonly skipped: number;
};

type MutableTrayControllerStats = {
  -readonly [Key in keyof TrayControllerStats]: TrayControllerStats[Key];
};

/** The tray must never rebuild faster than twice per second. */
export const TRAY_MIN_INTERVAL_MS = 500;

function menuItemFingerprint(item: TrayMenuItemTemplate): string {
  return JSON.stringify({
    label: item.label ?? '',
    type: item.type ?? 'normal',
    checked: item.checked === true,
    enabled: item.enabled !== false,
    accelerator: item.accelerator ?? '',
    submenu: (item.submenu ?? []).map(menuItemFingerprint),
  });
}

/** Structural menu fingerprint; click handlers and object identity are ignored. */
export function trayMenuFingerprint(template: TrayMenuTemplate): string {
  return JSON.stringify(template.map(menuItemFingerprint));
}

/** Icon fingerprint: discrete state + tooltip + rendered payload. */
export function trayIconFingerprint(icon: TrayIconView): string {
  return JSON.stringify([icon.state, icon.tooltip, icon.svg]);
}

/**
 * Stateful controller bound to one live `Tray`.
 *
 * `attach()` applies the initial view immediately (the tray has no native
 * state yet); all later `update()` calls flow through the throttle window.
 */
export class TrayController<TMenu = unknown, TImage = unknown> {
  private readonly deps: TrayControllerDeps<TMenu, TImage>;
  private readonly intervalMs: number;
  private appliedMenu: string | null = null;
  private appliedIcon: string | null = null;
  private appliedSvg: string | null = null;
  private appliedTooltip: string | null = null;
  private pending: TrayView | null = null;
  private timerHandle: unknown = null;
  private timerActive = false;
  private disposed = false;
  private counters: MutableTrayControllerStats = {
    updates: 0,
    coalesced: 0,
    applied: 0,
    menuBuilds: 0,
    iconBuilds: 0,
    skipped: 0,
  };

  constructor(deps: TrayControllerDeps<TMenu, TImage>) {
    this.deps = deps;
    const requested = deps.minIntervalMs ?? TRAY_MIN_INTERVAL_MS;
    this.intervalMs = Number.isFinite(requested)
      ? Math.max(TRAY_MIN_INTERVAL_MS, Math.floor(requested))
      : TRAY_MIN_INTERVAL_MS;
  }

  get stats(): TrayControllerStats {
    return { ...this.counters };
  }

  /** Apply the initial view now and adopt its fingerprints. */
  attach(view: TrayView): void {
    if (this.disposed) return;
    this.cancelTimer();
    this.pending = null;
    this.appliedMenu = null;
    this.appliedIcon = null;
    this.appliedSvg = null;
    this.appliedTooltip = null;
    this.applyView(view);
  }

  /** Tray recreated (or icon lost): force a re-application even if unchanged. */
  refresh(view: TrayView): void {
    this.attach(view);
  }

  /**
   * Merge a view state. The first update after an idle window schedules one
   * flush `intervalMs` later; every update until then is coalesced. A burst
   * that ends at the applied state produces no native mutation at all.
   */
  update(view: TrayView): void {
    if (this.disposed) return;
    this.counters.updates += 1;
    this.pending = view;
    if (this.timerActive) {
      this.counters.coalesced += 1;
      return;
    }
    this.timerActive = true;
    this.timerHandle = this.deps.setTimer(() => {
      this.timerHandle = null;
      this.timerActive = false;
      this.flush();
    }, this.intervalMs);
  }

  /** Apply the pending view immediately (explicit user action, tests, shutdown). */
  flush(): void {
    if (this.disposed) return;
    this.cancelTimer();
    const view = this.pending;
    this.pending = null;
    if (view === null) return;
    this.applyView(view);
  }

  /** Drop the pending update and mark the controller unusable. */
  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.cancelTimer();
    this.pending = null;
  }

  private cancelTimer(): void {
    if (!this.timerActive) return;
    const handle = this.timerHandle;
    this.timerActive = false;
    this.timerHandle = null;
    this.deps.clearTimer(handle);
  }

  private applyView(view: TrayView): void {
    const menuFingerprint = trayMenuFingerprint(view.menu);
    const iconFingerprint = trayIconFingerprint(view.icon);
    const menuChanged = menuFingerprint !== this.appliedMenu;
    const iconChanged = iconFingerprint !== this.appliedIcon;
    if (!menuChanged && !iconChanged) {
      this.counters.skipped += 1;
      return;
    }
    try {
      if (menuChanged) {
        this.deps.setMenu(this.deps.buildMenu(view.menu));
        this.appliedMenu = menuFingerprint;
        this.counters.menuBuilds += 1;
      }
      if (iconChanged) {
        if (view.icon.svg !== this.appliedSvg) {
          this.deps.setImage(this.deps.createImage(view.icon.svg));
          this.appliedSvg = view.icon.svg;
          this.counters.iconBuilds += 1;
        }
        if (view.icon.tooltip !== this.appliedTooltip) {
          this.deps.setToolTip(view.icon.tooltip);
          this.appliedTooltip = view.icon.tooltip;
        }
        this.appliedIcon = iconFingerprint;
      }
      this.counters.applied += 1;
    } catch (error) {
      this.deps.onError?.(error);
    }
  }
}