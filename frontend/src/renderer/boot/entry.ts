/**
 * Entry-mode resolution. The trusted manifest is injected into the built
 * index.html by Vite (see `vite.config.ts`). A normal Vite dev server or an
 * older release has no such injection, so those entries keep the original
 * direct-mount startup. `?atlasBoot=legacy` is an explicit escape hatch for
 * diagnosis and evidence.
 */

export const BOOT_MANIFEST_GLOBAL = '__ATLAS_BOOT_MANIFEST__';

export type BootMode =
  | { kind: 'manifest'; manifest: unknown; source: 'injected' }
  | { kind: 'legacy'; reason: 'missing-manifest' | 'forced-legacy' };

export interface BootModeInput {
  /** Value of `window.__ATLAS_BOOT_MANIFEST__`; `undefined` means absent. */
  manifest: unknown;
  /** `window.location.search`. */
  search: string;
}

function forcedLegacy(search: string): boolean {
  try {
    const params = new URLSearchParams(search);
    return params.get('atlasBoot') === 'legacy';
  } catch {
    return false;
  }
}

export function resolveBootMode(input: BootModeInput): BootMode {
  if (forcedLegacy(input.search)) return { kind: 'legacy', reason: 'forced-legacy' };
  if (input.manifest === undefined) return { kind: 'legacy', reason: 'missing-manifest' };
  return { kind: 'manifest', manifest: input.manifest, source: 'injected' };
}