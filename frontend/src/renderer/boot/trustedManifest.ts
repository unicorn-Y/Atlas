/**
 * Trusted boot manifest source for the Atlas renderer build.
 *
 * `vite.config.ts` feeds the actual emitted app chunk and stylesheet into this
 * builder and injects the result into the built index.html as
 * `window.__ATLAS_BOOT_MANIFEST__`; `runtime.test.ts` and the parser tests use
 * the same builder. Nothing here reads the network or the filesystem.
 */

export interface TrustedBootManifestInput {
  /** Application version from frontend/package.json. */
  version: string;
  /** Optional build commit, from ATLAS_BUILD_COMMIT in the build environment. */
  commit?: string;
  /** Emitted entry chunk, e.g. `./assets/app-<hash>.js`. */
  entryUrl: string;
  /** Emitted application stylesheet, e.g. `./assets/app-<hash>.css`. */
  styleUrl: string;
}

/** Wire shape injected into index.html; `parseBootManifest` normalizes it. */
export interface TrustedBootEntry {
  id: string;
  url: string;
  rev: string;
  dependsOn: string[];
  inject: string[];
  external: string[];
}

export interface TrustedBootBatch {
  phase: 'bootstrap' | 'application';
  url: string;
  rev: string;
  entries: string[];
}

export interface TrustedBootWire {
  rev: string;
  release: { version: string; commit?: string };
  entries: TrustedBootEntry[];
  batches: TrustedBootBatch[];
  assets: string[];
}

interface TrustedModuleSpec {
  id: string;
  phase: 'bootstrap' | 'application';
  dependsOn: string[];
  inject: string[];
  url: 'entry' | 'style';
}

/**
 * The renderer's local boot graph. The bootstrap batch is deliberately written
 * out of dependency order to prove that the runtime, not the author, applies
 * `dependsOn`; the application batch likewise lists buildInfo before root.
 */
export const TRUSTED_BOOT_MODULES: readonly TrustedModuleSpec[] = [
  { id: 'atlas.shell.theme', phase: 'bootstrap', dependsOn: ['atlas.shell.styles'], inject: ['style'], url: 'style' },
  { id: 'atlas.shell.fonts', phase: 'bootstrap', dependsOn: [], inject: ['font'], url: 'style' },
  { id: 'atlas.shell.styles', phase: 'bootstrap', dependsOn: [], inject: ['style'], url: 'style' },
  { id: 'atlas.app.buildInfo', phase: 'application', dependsOn: ['atlas.app.root'], inject: [], url: 'entry' },
  { id: 'atlas.app.root', phase: 'application', dependsOn: ['atlas.shell.theme', 'atlas.shell.fonts'], inject: [], url: 'entry' },
];

/** Stable 32-bit FNV-1a hash used for a deterministic manifest revision. */
export function bootRevision(seed: string): string {
  let hash = 0x811c9dc5;
  for (let index = 0; index < seed.length; index += 1) {
    hash ^= seed.charCodeAt(index);
    hash = Math.imul(hash, 0x01000193);
  }
  return `atlas-boot-${(hash >>> 0).toString(16).padStart(8, '0')}`;
}

export function createTrustedBootManifest(input: TrustedBootManifestInput): TrustedBootWire {
  const { version, commit, entryUrl, styleUrl } = input;
  if (!version.trim()) throw new Error('createTrustedBootManifest: version is required');
  for (const url of [entryUrl, styleUrl]) {
    if (!url.startsWith('./') || url.includes('..') || /[:\\?#]/.test(url)) {
      throw new Error(`createTrustedBootManifest: refusing non-local build path ${url}`);
    }
  }
  const rev = bootRevision(JSON.stringify({ version, commit: commit ?? null, entryUrl, styleUrl }));
  const moduleUrl = (spec: TrustedModuleSpec): string => (spec.url === 'entry' ? entryUrl : styleUrl);
  const entries: TrustedBootEntry[] = TRUSTED_BOOT_MODULES.map((spec) => ({
    id: spec.id,
    url: moduleUrl(spec),
    rev,
    dependsOn: [...spec.dependsOn],
    inject: [...spec.inject],
    external: [],
  }));
  const batchUrl = (phase: 'bootstrap' | 'application'): string => (phase === 'bootstrap' ? styleUrl : entryUrl);
  const batchEntries = (phase: 'bootstrap' | 'application'): string[] => TRUSTED_BOOT_MODULES
    .filter((spec) => spec.phase === phase)
    .map((spec) => spec.id);

  return {
    rev,
    release: commit ? { version, commit } : { version },
    entries,
    batches: [
      { phase: 'bootstrap', url: batchUrl('bootstrap'), rev, entries: batchEntries('bootstrap') },
      { phase: 'application', url: batchUrl('application'), rev, entries: batchEntries('application') },
    ],
    assets: [...new Set([entryUrl, styleUrl])],
  };
}