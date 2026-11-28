import { t } from '../services/i18n';
/**
 * Atlas renderer boot manifest.
 *
 * The schema mirrors the DSH client boot manifest contract (B-F03-RENDER-08):
 * revision/version, entry identity (id/url/rev), duplicate and unknown checks,
 * bootstrap vs application batches, plus an explicit `dependsOn` edge list so
 * the renderer can order entries deterministically inside a phase.
 *
 * This parser is deliberately framework-free: it runs from the renderer entry,
 * from Vite's config (to generate the trusted manifest) and from unit tests.
 * It never fetches or evaluates a URL; URLs are provenance labels that must
 * stay inside the locally built application. The actual assembly is performed
 * by `runtime.ts`, which only resolves ids declared in the bundled module table.
 */

export const BOOT_PHASES = ['bootstrap', 'application'] as const;
export type BootPhase = (typeof BOOT_PHASES)[number];

export type BootErrorCode =
  | 'MANIFEST_NOT_OBJECT'
  | 'INVALID_REV'
  | 'INVALID_RELEASE'
  | 'INVALID_ASSETS'
  | 'INVALID_ENTRIES'
  | 'INVALID_ENTRY'
  | 'DUPLICATE_ENTRY_ID'
  | 'INVALID_INJECT'
  | 'INVALID_EXTERNAL'
  | 'INVALID_IMMEDIATELY'
  | 'INVALID_DEPENDS_ON'
  | 'DUPLICATE_DEPENDENCY'
  | 'SELF_DEPENDENCY'
  | 'UNKNOWN_DEPENDENCY'
  | 'DEPENDENCY_CYCLE'
  | 'PHASE_ORDER_VIOLATION'
  | 'INVALID_BATCHES'
  | 'INVALID_BATCH'
  | 'INVALID_BATCH_PHASE'
  | 'INVALID_BATCH_REV'
  | 'INVALID_BATCH_ENTRIES'
  | 'DUPLICATE_BATCH_ENTRY'
  | 'DUPLICATE_BATCH_URL'
  | 'UNKNOWN_BATCH_ENTRY'
  | 'ENTRY_IN_MULTIPLE_BATCHES'
  | 'ENTRY_WITHOUT_BATCH'
  | 'NON_LOCAL_URL'
  | 'MISSING_LOCAL_MODULE'
  | 'MISSING_LOCAL_ASSET'
  | 'MISSING_ROOT_MODULE'
  | 'MOUNT_NOT_REACHED'
  | 'MODULE_INIT_FAILED';

export interface BootModule {
  /** Stable entry identity. Must be unique across `entries`. */
  id: string;
  /** Local build asset that carries the module, e.g. `./assets/app-<hash>.js`. */
  url: string;
  /** Entry revision (string, may differ from the manifest revision). */
  rev: string;
  /** Module ids that must be assembled before this one. */
  dependsOn: string[];
  /** Optional injection hints preserved from the wire manifest. */
  inject: string[];
  /** Optional external module ids preserved from the wire manifest. */
  external: string[];
  /** Batch URL this entry initially loads from (derived from its sole batch). */
  initialUrl: string;
  /** True when the entry asks to be treated as an immediately loaded plugin. */
  immediately: boolean;
}

export interface BootPlugin {
  id: string;
  inject: string[];
  immediately: boolean;
}

export interface BootBatch {
  phase: BootPhase;
  url: string;
  rev: string;
  entries: string[];
}

export interface BootManifest {
  /** Manifest revision/version. Non-empty string. */
  rev: string;
  /** Optional release information. Unknown members are dropped. */
  release?: { version: string; commit?: string };
  /** Normalized module projection (declaration order). */
  modules: BootModule[];
  /** Normalized plugin projection (entries with `immediately: true`). */
  plugins: BootPlugin[];
  /** Declared batches (declaration order). */
  batches: BootBatch[];
  /**
   * Atlas extension for the sandbox gate: the complete set of local build
   * assets this manifest may reference. A referenced URL absent from this
   * list is a missing-resource error. Optional so hand-written manifests used
   * by unit tests remain valid; the generated product manifest always sets it.
   */
  assets?: string[];
}

export class BootManifestError extends Error {
  readonly name = 'BootManifestError';
  readonly recoverable = true;

  constructor(
    readonly code: BootErrorCode,
    readonly path: string,
    message: string,
    readonly hint?: string,
  ) {
    super(message);
  }

  toJSON(): { code: BootErrorCode; path: string; message: string; hint?: string; recoverable: true } {
    return { code: this.code, path: this.path, message: this.message, hint: this.hint, recoverable: true };
  }
}

export interface BootPhasePlan {
  phase: BootPhase;
  batches: BootBatch[];
  /** Dependency-ordered modules to assemble in this phase. */
  modules: BootModule[];
}

type UnknownRecord = Record<string, unknown>;

function fail(code: BootErrorCode, path: string, message: string, hint?: string): never {
  throw new BootManifestError(code, path, message, hint);
}

function isRecord(value: unknown): value is UnknownRecord {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function requireString(value: unknown, code: BootErrorCode, path: string, message: string): string {
  if (typeof value !== 'string' || value.trim() === '') fail(code, path, message);
  return value;
}

function optionalString(value: unknown, code: BootErrorCode, path: string, message: string): string | undefined {
  if (value === undefined) return undefined;
  return requireString(value, code, path, message);
}

function optionalStringArray(
  value: unknown,
  code: BootErrorCode,
  path: string,
  key: string,
): string[] {
  if (value === undefined) return [];
  if (!Array.isArray(value)) fail(code, path, t(`${key} 必须是字符串数组`));
  return value.map((item, index) => requireString(item, code, `${path}[${index}]`, `${key}[${index}] 必须是非空字符串`));
}

/**
 * Atlas only assembles assets shipped in its own build. Manifest URLs must be
 * relative build paths (`./assets/...`); schemes (http:, https:, data:,
 * javascript:), protocol-relative hosts, backslashes, traversal segments and
 * root-relative paths are rejected before anything is executed.
 */
export function isLocalBuildUrl(value: string): boolean {
  if (!value.startsWith('./')) return false;
  if (/[\\\r\n\t]/.test(value)) return false;
  if (/[?#]/.test(value)) return false;
  if (/^\.\/\//.test(value)) return false;
  const segments = value.slice(2).split('/');
  if (segments.length === 0) return false;
  for (const segment of segments) {
    if (segment === '' || segment === '.' || segment === '..') return false;
  }
  return /^[A-Za-z0-9._~!$&'()*+,;=:@%/-]+$/.test(value);
}

export function assertLocalBuildUrl(value: string, path: string): string {
  if (!isLocalBuildUrl(value)) {
    fail(
      'NON_LOCAL_URL',
      path,
      t(`启动清单引用了非本地构建资源：${value}`),
      t("只允许 Atlas 本地构建产物（./assets/...）；不加载网络脚本、data: 或 javascript: URL。"),
    );
  }
  return value;
}

function parseRelease(value: unknown): BootManifest['release'] {
  if (value === undefined) return undefined;
  if (!isRecord(value)) fail('INVALID_RELEASE', '$.release', t("release 必须是对象"));
  const version = requireString(value.version, 'INVALID_RELEASE', '$.release.version', 'release.version 必须是非空字符串');
  const commit = optionalString(value.commit, 'INVALID_RELEASE', '$.release.commit', 'release.commit 必须是非空字符串');
  return commit === undefined ? { version } : { version, commit };
}

function parseEntry(raw: unknown, index: number, seen: Set<string>): BootModule {
  const path = `$.entries[${index}]`;
  if (!isRecord(raw)) fail('INVALID_ENTRY', path, t("entry 必须是对象"));
  const id = requireString(raw.id, 'INVALID_ENTRY', `${path}.id`, 'entry.id 必须是非空字符串');
  if (seen.has(id)) {
    fail('DUPLICATE_ENTRY_ID', `${path}.id`, t(`条目 id 重复：${id}`), t("每个条目 id 只能出现一次。"));
  }
  seen.add(id);
  const url = assertLocalBuildUrl(
    requireString(raw.url, 'INVALID_ENTRY', `${path}.url`, 'entry.url 必须是非空字符串'),
    `${path}.url`,
  );
  const rev = requireString(raw.rev, 'INVALID_ENTRY', `${path}.rev`, 'entry.rev 必须是非空字符串');
  const inject = optionalStringArray(raw.inject, 'INVALID_INJECT', `${path}.inject`, 'inject');
  const external = optionalStringArray(raw.external, 'INVALID_EXTERNAL', `${path}.external`, 'external');
  const dependsOn = optionalStringArray(raw.dependsOn, 'INVALID_DEPENDS_ON', `${path}.dependsOn`, 'dependsOn');
  if (raw.immediately !== undefined && typeof raw.immediately !== 'boolean') {
    fail('INVALID_IMMEDIATELY', `${path}.immediately`, t("immediately 必须是布尔值"));
  }
  const immediately = raw.immediately === true;

  const dependencySeen = new Set<string>();
  for (const [depIndex, dependency] of dependsOn.entries()) {
    if (dependency === id) {
      fail('SELF_DEPENDENCY', `${path}.dependsOn[${depIndex}]`, t(`条目 ${id} 不能依赖自身`));
    }
    if (dependencySeen.has(dependency)) {
      fail('DUPLICATE_DEPENDENCY', `${path}.dependsOn[${depIndex}]`, t(`条目 ${id} 重复声明依赖 ${dependency}`));
    }
    dependencySeen.add(dependency);
  }

  // initialUrl is derived from the entry's single batch after batch parsing,
  // matching the DSH projection ({id,url,rev,inject,external,initialUrl}).
  return { id, url, rev, dependsOn, inject, external, initialUrl: '', immediately };
}

function parseBatch(raw: unknown, index: number, seenBatchUrls: Set<string>): BootBatch {
  const path = `$.batches[${index}]`;
  if (!isRecord(raw)) fail('INVALID_BATCH', path, t("batch 必须是对象"));
  const phase = raw.phase;
  if (phase !== 'bootstrap' && phase !== 'application') {
    fail('INVALID_BATCH_PHASE', `${path}.phase`, t("批次 phase 必须是 bootstrap 或 application"));
  }
  const url = assertLocalBuildUrl(
    requireString(raw.url, 'INVALID_BATCH', `${path}.url`, 'batch.url 必须是非空字符串'),
    `${path}.url`,
  );
  if (seenBatchUrls.has(url)) {
    fail('DUPLICATE_BATCH_URL', `${path}.url`, t(`批次 url 重复：${url}`));
  }
  seenBatchUrls.add(url);
  const rev = requireString(raw.rev, 'INVALID_BATCH_REV', `${path}.rev`, 'batch.rev 必须是非空字符串');
  if (!Array.isArray(raw.entries) || raw.entries.length === 0) {
    fail('INVALID_BATCH_ENTRIES', `${path}.entries`, t("batch.entries 必须是非空字符串数组"));
  }
  const entries: string[] = [];
  const localSeen = new Set<string>();
  for (const [entryIndex, entry] of raw.entries.entries()) {
    const id = requireString(entry, 'INVALID_BATCH_ENTRIES', `${path}.entries[${entryIndex}]`, 'batch.entries 项必须是非空字符串');
    if (localSeen.has(id)) {
      fail('DUPLICATE_BATCH_ENTRY', `${path}.entries[${entryIndex}]`, t(`批次内条目重复：${id}`));
    }
    localSeen.add(id);
    entries.push(id);
  }
  return { phase, url, rev, entries };
}

function parseAssets(raw: unknown): string[] | undefined {
  if (raw === undefined) return undefined;
  if (!Array.isArray(raw)) fail('INVALID_ASSETS', '$.assets', t("assets 必须是字符串数组"));
  const assets: string[] = [];
  const seen = new Set<string>();
  for (const [index, item] of raw.entries()) {
    const url = assertLocalBuildUrl(
      requireString(item, 'INVALID_ASSETS', `$.assets[${index}]`, 'assets 项必须是非空字符串'),
      `$.assets[${index}]`,
    );
    if (seen.has(url)) fail('INVALID_ASSETS', `$.assets[${index}]`, t(`assets 重复：${url}`));
    seen.add(url);
    assets.push(url);
  }
  return assets;
}

function assertAcyclic(modules: BootModule[], byId: Map<string, BootModule>): void {
  const state = new Map<string, 'visiting' | 'done'>();
  const stack: string[] = [];

  const visit = (id: string): void => {
    const current = state.get(id);
    if (current === 'done') return;
    if (current === 'visiting') {
      const cycle = [...stack.slice(stack.indexOf(id)), id];
      fail('DEPENDENCY_CYCLE', `$.entries[id=${id}].dependsOn`, t(`依赖成环：${cycle.join(' -> ')}`));
    }
    state.set(id, 'visiting');
    stack.push(id);
    for (const dependency of byId.get(id)!.dependsOn) {
      visit(dependency);
    }
    stack.pop();
    state.set(id, 'done');
  };

  for (const module of modules) visit(module.id);
}

/**
 * Strict manifest parser. Every rejection is a `BootManifestError` carrying a
 * stable code, a JSON-ish path and a recoverable hint; unknown object members
 * are dropped (forward compatibility), matching the DSH contract.
 */
export function parseBootManifest(raw: unknown): BootManifest {
  if (!isRecord(raw)) fail('MANIFEST_NOT_OBJECT', '$', t("启动清单必须是对象"));
  const rev = requireString(raw.rev, 'INVALID_REV', '$.rev', '清单 rev 必须是非空字符串');
  const release = parseRelease(raw.release);

  if (!Array.isArray(raw.entries)) fail('INVALID_ENTRIES', '$.entries', t("entries 必须是数组"));
  const entrySeen = new Set<string>();
  const modules = raw.entries.map((entry, index) => parseEntry(entry, index, entrySeen));
  const byId = new Map(modules.map((module) => [module.id, module]));

  if (!Array.isArray(raw.batches)) fail('INVALID_BATCHES', '$.batches', t("batches 必须是数组"));
  const batchUrlSeen = new Set<string>();
  const batches = raw.batches.map((batch, index) => parseBatch(batch, index, batchUrlSeen));

  const membership = new Map<string, number>();
  for (const [batchIndex, batch] of batches.entries()) {
    for (const [entryIndex, id] of batch.entries.entries()) {
      if (!byId.has(id)) {
        fail(
          'UNKNOWN_BATCH_ENTRY',
          `$.batches[${batchIndex}].entries[${entryIndex}]`,
          t(`批次引用了未声明条目：${id}`),
        );
      }
      if (membership.has(id)) {
        fail(
          'ENTRY_IN_MULTIPLE_BATCHES',
          `$.batches[${batchIndex}].entries[${entryIndex}]`,
          t(`条目 ${id} 同时属于多个批次`),
        );
      }
      membership.set(id, batchIndex);
    }
  }
  for (const [index, module] of modules.entries()) {
    const batchIndex = membership.get(module.id);
    if (batchIndex === undefined) {
      fail('ENTRY_WITHOUT_BATCH', `$.entries[${index}]`, t(`条目 ${module.id} 不属于任何批次`));
    }
    module.initialUrl = batches[batchIndex].url;
  }

  const phaseOf = new Map<string, BootPhase>();
  for (const batch of batches) for (const id of batch.entries) phaseOf.set(id, batch.phase);

  for (const module of modules) {
    for (const dependency of module.dependsOn) {
      const dependencyModule = byId.get(dependency);
      if (!dependencyModule) {
        fail('UNKNOWN_DEPENDENCY', `$.entries[id=${module.id}].dependsOn`, t(`条目 ${module.id} 依赖了未知条目 ${dependency}`));
      }
      if (phaseOf.get(module.id) === 'bootstrap' && phaseOf.get(dependency) === 'application') {
        fail(
          'PHASE_ORDER_VIOLATION',
          `$.entries[id=${module.id}].dependsOn`,
          t(`启动阶段条目 ${module.id} 不能依赖应用阶段条目 ${dependency}`),
          t("bootstrap 阶段先于 application 阶段执行，跨阶段依赖只能由后者指向前者。"),
        );
      }
    }
  }
  assertAcyclic(modules, byId);

  const assets = parseAssets(raw.assets);
  // DSH projects every row into the plugin view; `immediately` marks the
  // stage-one prefetch tier without removing rows from the module view.
  const plugins: BootPlugin[] = modules.map((module) => ({
    id: module.id,
    inject: [...module.inject],
    immediately: module.immediately,
  }));

  return { rev, release, modules, plugins, batches, assets };
}

function stableTopologicalOrder(modules: BootModule[], byId: Map<string, BootModule>): BootModule[] {
  const ordered: BootModule[] = [];
  const state = new Set<string>();
  const inPhase = new Set(modules.map((module) => module.id));

  const visit = (module: BootModule): void => {
    if (state.has(module.id)) return;
    state.add(module.id);
    for (const dependency of module.dependsOn) {
      const dependencyModule = byId.get(dependency);
      if (!dependencyModule) continue;
      if (!inPhase.has(dependencyModule.id)) continue;
      visit(dependencyModule);
    }
    ordered.push(module);
  };

  for (const module of modules) visit(module);
  return ordered;
}

/**
 * Projects the normalized manifest into an executable phase plan. Phases run
 * strictly bootstrap → application; within a phase the module order is a
 * stable topological sort of `dependsOn`, preserving declaration order for
 * independent entries. Batch entries may be authored in any order.
 */
export function planBootPhases(manifest: BootManifest): BootPhasePlan[] {
  const byId = new Map(manifest.modules.map((module) => [module.id, module]));
  const plans: BootPhasePlan[] = [];
  for (const phase of BOOT_PHASES) {
    const batches = manifest.batches.filter((batch) => batch.phase === phase);
    if (batches.length === 0) continue;
    const phaseModules: BootModule[] = [];
    const seen = new Set<string>();
    for (const batch of batches) {
      for (const id of batch.entries) {
        const module = byId.get(id);
        if (module && !seen.has(id)) {
          seen.add(id);
          phaseModules.push(module);
        }
      }
    }
    plans.push({ phase, batches, modules: stableTopologicalOrder(phaseModules, byId) });
  }
  return plans;
}