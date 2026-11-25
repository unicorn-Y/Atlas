import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  TRAY_MIN_INTERVAL_MS,
  TrayController,
  trayIconFingerprint,
  trayMenuFingerprint,
  type TrayControllerDeps,
  type TrayView,
} from './trayController.js';

type Harness = {
  controller: TrayController<string, string>;
  deps: TrayControllerDeps<string, string>;
  menus: string[];
  images: string[];
  tooltips: string[];
  built: string[];
  errors: unknown[];
};

function makeHarness(): Harness {
  const menus: string[] = [];
  const images: string[] = [];
  const tooltips: string[] = [];
  const built: string[] = [];
  const errors: unknown[] = [];
  let sequence = 0;
  const deps: TrayControllerDeps<string, string> = {
    buildMenu: (template) => {
      sequence += 1;
      built.push(`menu#${sequence}:${trayMenuFingerprint(template)}`);
      return `menu-${sequence}`;
    },
    createImage: (svg) => {
      sequence += 1;
      built.push(`image#${sequence}:${svg.length}`);
      return `image-${sequence}`;
    },
    setMenu: (menu) => { menus.push(menu); },
    setImage: (image) => { images.push(image); },
    setToolTip: (tooltip) => { tooltips.push(tooltip); },
    setTimer: (handler, delayMs) => setTimeout(handler, delayMs),
    clearTimer: (handle) => { clearTimeout(handle as ReturnType<typeof setTimeout>); },
    onError: (error) => { errors.push(error); },
  };
  return { controller: new TrayController<string, string>(deps), deps, menus, images, tooltips, built, errors };
}

function idleView(): TrayView {
  return {
    menu: [
      { label: '打开 Atlas', click: () => undefined },
      { label: '后台：空闲', enabled: false },
      { type: 'separator' },
      { label: '退出 Atlas', click: () => undefined },
    ],
    icon: { state: 'idle', tooltip: 'Atlas · 空闲', svg: '<svg id="idle"/>' },
  };
}

function runningView(overrides: Partial<TrayView> = {}): TrayView {
  const base = idleView();
  return {
    menu: overrides.menu ?? [
      { label: '打开 Atlas', click: () => undefined },
      { label: '后台：可用', enabled: false },
      { type: 'separator' },
      { label: '退出 Atlas', click: () => undefined },
    ],
    icon: overrides.icon ?? { state: 'running', tooltip: 'Atlas · 运行中', svg: '<svg id="running"/>' },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
});

describe('fingerprints', () => {
  it('ignores handler identity but notices structure changes', () => {
    const first: TrayView['menu'] = [{ label: 'A', click: () => undefined }];
    const second: TrayView['menu'] = [{ label: 'A', click: () => undefined }];
    expect(trayMenuFingerprint(first)).toBe(trayMenuFingerprint(second));
    const third: TrayView['menu'] = [{ label: 'A', checked: true, type: 'checkbox', click: () => undefined }];
    expect(trayMenuFingerprint(third)).not.toBe(trayMenuFingerprint(first));
    const nested: TrayView['menu'] = [{ label: 'A', submenu: [{ label: 'child' }] }];
    expect(trayMenuFingerprint(nested)).not.toBe(trayMenuFingerprint(first));
  });

  it('distinguishes icon state, tooltip and payload', () => {
    expect(trayIconFingerprint({ state: 'idle', tooltip: 'a', svg: 'x' }))
      .not.toBe(trayIconFingerprint({ state: 'running', tooltip: 'a', svg: 'x' }));
    expect(trayIconFingerprint({ state: 'idle', tooltip: 'a', svg: 'x' }))
      .not.toBe(trayIconFingerprint({ state: 'idle', tooltip: 'b', svg: 'x' }));
    expect(trayIconFingerprint({ state: 'idle', tooltip: 'a', svg: 'x' }))
      .not.toBe(trayIconFingerprint({ state: 'idle', tooltip: 'a', svg: 'y' }));
  });
});

describe('TrayController', () => {
  it('applies the initial view once and never rebuilds for identical state', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    expect(harness.menus).toHaveLength(1);
    expect(harness.images).toHaveLength(1);
    expect(harness.tooltips).toEqual(['Atlas · 空闲']);

    for (let index = 0; index < 10; index += 1) harness.controller.update(idleView());
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS * 2);
    expect(harness.menus).toHaveLength(1);
    expect(harness.images).toHaveLength(1);
    expect(harness.controller.stats.skipped).toBeGreaterThan(0);
  });

  it('turns a 12.5 Hz update storm into exactly one native rebuild', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    const baselineMenus = harness.menus.length;
    const baselineImages = harness.images.length;

    // 12.5 reports per second: one update every 80ms for a whole second.
    // Every report carries the same "running" state (a streaming run).
    for (let index = 0; index < 13; index += 1) {
      harness.controller.update(runningView());
      vi.advanceTimersByTime(80);
    }
    expect(harness.menus.length).toBe(baselineMenus + 1);
    expect(harness.images.length).toBe(baselineImages + 1);
    expect(harness.tooltips.at(-1)).toBe('Atlas · 运行中');
    expect(harness.controller.stats.updates).toBe(13);
    expect(harness.controller.stats.coalesced).toBeGreaterThan(0);

    // Next second of identical reports: merged and compared, zero rebuilds.
    for (let index = 0; index < 13; index += 1) {
      harness.controller.update(runningView());
      vi.advanceTimersByTime(80);
    }
    expect(harness.menus.length).toBe(baselineMenus + 1);
    expect(harness.images.length).toBe(baselineImages + 1);
  });

  it('coalesces changing menu structure to the trailing state of the window', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    for (let index = 0; index < 6; index += 1) {
      harness.controller.update(runningView({
        menu: [
          { label: '打开 Atlas' },
          { label: `后台组件：worker-${index}`, enabled: false },
        ],
      }));
      vi.advanceTimersByTime(80);
    }
    // Nothing applied before the window closes.
    expect(harness.menus).toHaveLength(1);
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS);
    expect(harness.menus).toHaveLength(2);
    expect(harness.built.filter((entry) => entry.startsWith('menu#'))).toHaveLength(2);
    // The applied menu is the last reported state, not an intermediate one.
    expect(harness.controller.stats.menuBuilds).toBe(2);
  });

  it('skips the rebuild when a burst reverts to the applied state', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    harness.controller.update(runningView());
    vi.advanceTimersByTime(200);
    harness.controller.update(idleView());
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS);
    expect(harness.menus).toHaveLength(1);
    expect(harness.images).toHaveLength(1);
    expect(harness.controller.stats.skipped).toBe(1);
    expect(harness.controller.stats.applied).toBe(1);
  });

  it('clamps the interval to the 500ms floor', () => {
    const harness = makeHarness();
    const fast = new TrayController<string, string>({ ...harness.deps, minIntervalMs: 10 });
    fast.attach(idleView());
    const baseline = harness.menus.length;
    fast.update(runningView());
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS - 1);
    expect(harness.menus.length).toBe(baseline);
    vi.advanceTimersByTime(1);
    expect(harness.menus.length).toBe(baseline + 1);
    fast.dispose();
  });

  it('re-applies on refresh (tray recreated) even for identical state', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    harness.controller.refresh(idleView());
    expect(harness.menus).toHaveLength(2);
    expect(harness.images).toHaveLength(2);
    expect(harness.tooltips).toHaveLength(2);
  });

  it('drops a pending update on dispose and never applies after it', () => {
    const harness = makeHarness();
    harness.controller.attach(idleView());
    harness.controller.update(runningView());
    harness.controller.dispose();
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS * 2);
    expect(harness.menus).toHaveLength(1);
    harness.controller.update(runningView());
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS);
    expect(harness.menus).toHaveLength(1);
  });

  it('routes native failures to onError without breaking later updates', () => {
    const harness = makeHarness();
    let failNext = true;
    const controller = new TrayController<string, string>({
      ...harness.deps,
      setMenu: (menu) => {
        if (failNext) { failNext = false; throw new Error('native menu failed'); }
        harness.menus.push(menu);
      },
    });
    controller.attach(idleView());
    expect(harness.errors).toHaveLength(1);
    // attach failed before recording the fingerprint, so the retry still applies.
    controller.flush();
    controller.update(runningView());
    vi.advanceTimersByTime(TRAY_MIN_INTERVAL_MS);
    expect(harness.menus).toHaveLength(1);
    expect(harness.errors).toHaveLength(1);
    controller.dispose();
  });
});