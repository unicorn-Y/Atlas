import { localizeTable } from '../services/i18n';
/**
 * The complete set of modules the renderer boot runtime may assemble.
 *
 * Everything here is statically bundled by Vite; ids are compiled into the
 * application. A manifest entry that is not in this table can never execute,
 * which is the sandbox boundary for B-F03-RENDER-08. Initializers only touch
 * the local DOM and the bundled React root — they never fetch or evaluate a
 * manifest URL.
 */

import { BOOT_BUILD_INFO_GLOBAL, type BootModuleContext, type LocalBootModule, type LocalBootModuleTable } from './runtime';

const APPEARANCE_KEY = 'atlas.preference.appearance';
const THEME_VALUES = new Set(['light', 'dark', 'aurora']);

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => {
    if (typeof setTimeout === 'function') setTimeout(resolve, ms);
    else resolve();
  });
}

async function waitFor(predicate: () => boolean, timeoutMs: number, intervalMs = 25): Promise<boolean> {
  if (predicate()) return true;
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    await delay(intervalMs);
    if (predicate()) return true;
  }
  return false;
}

function persistedTheme(window: Window): string | null {
  try {
    const value = window.localStorage.getItem(APPEARANCE_KEY);
    return value && THEME_VALUES.has(value) ? value : null;
  } catch {
    return null;
  }
}

function applyBootstrapStyleReadiness(context: BootModuleContext): Promise<void> {
  const link = context.document.querySelector('link[rel="stylesheet"][href*="/assets/"]');
  if (link && 'sheet' in link && (link as HTMLLinkElement).sheet) return Promise.resolve();
  // The stylesheet is part of the same local build. Waiting here keeps the
  // first React frame from flashing unstyled; a missing sheet is reported by
  // the manifest asset check, not by a fetch from this module.
  return waitFor(() => context.document.styleSheets.length > 0, 1500).then(() => undefined);
}

function applyBootstrapFontsReadiness(context: BootModuleContext): Promise<void> {
  const fonts = context.document.fonts;
  if (!fonts || typeof fonts.ready?.then !== 'function') return Promise.resolve();
  // Font files are bundled locally; cap the wait so a corrupt font resource
  // cannot hold the application phase hostage.
  return Promise.race([fonts.ready.then(() => undefined), delay(1500)]);
}

export const LOCAL_BOOT_MODULES = localizeTable({
  'atlas.shell.styles': {
    id: 'atlas.shell.styles',
    description: '等待本地构建样式表可用（bootstrap）',
    init: applyBootstrapStyleReadiness,
  },
  'atlas.shell.theme': {
    id: 'atlas.shell.theme',
    description: '在挂载前应用持久化外观主题（bootstrap）',
    init: (context) => {
      const theme = persistedTheme(context.window);
      if (theme) context.document.documentElement.dataset.theme = theme;
    },
  },
  'atlas.shell.fonts': {
    id: 'atlas.shell.fonts',
    description: '等待本地打包字体就绪（bootstrap）',
    init: applyBootstrapFontsReadiness,
  },
  'atlas.app.root': {
    id: 'atlas.app.root',
    description: '挂载 Atlas React 根（application）',
    init: (context) => {
      context.mount();
    },
  },
  'atlas.app.buildInfo': {
    id: 'atlas.app.buildInfo',
    description: '发布受信构建信息供诊断读取（application）',
    init: (context) => {
      (context.window as unknown as Record<string, unknown>)[BOOT_BUILD_INFO_GLOBAL] = {
        rev: context.manifest.rev,
        release: context.manifest.release ?? null,
        assembledBy: 'atlas-boot-manifest',
        assembledAt: new Date().toISOString(),
      };
    },
  },
} satisfies LocalBootModuleTable);

export type LocalBootModuleId = keyof typeof LOCAL_BOOT_MODULES;

export const LOCAL_BOOT_MODULE_IDS = Object.keys(LOCAL_BOOT_MODULES) as LocalBootModuleId[];

export function localBootModule(id: string): LocalBootModule | undefined {
  return (LOCAL_BOOT_MODULES as Record<string, LocalBootModule | undefined>)[id];
}