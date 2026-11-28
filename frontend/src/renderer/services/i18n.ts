import { messages as zhCN } from './locales/zh-CN';

export type Locale = 'zh-CN' | 'en-US' | 'ja-JP' | 'ko-KR' | 'ru-RU';
export const SUPPORTED_LOCALES: readonly Locale[] = ['zh-CN', 'en-US', 'ja-JP', 'ko-KR', 'ru-RU'];
export type LocaleNamespace = string;

const KEY = 'atlas.preference.locale';
const SLOT_PATTERN = /__U26_SLOT_(\d+)__/g;
const namespaceCatalogs = new Map<LocaleNamespace, Partial<Record<Locale, Record<string, string>>>>();
const namespacePatternCache = new Map<string, ReturnType<typeof compilePatterns>>();
export type LocaleNamespaceLoader = () => Promise<{ messages: Record<string, string> } | Record<string, string>>;
interface DeferredNamespace { loader: LocaleNamespaceLoader; generation: number; promise?: Promise<boolean>; loaded: boolean; failed: boolean }
const deferredNamespaces = new Map<string, DeferredNamespace>();
const namespaceListeners = new Map<string, Set<() => void>>();
const catalogListeners = new Set<() => void>();
let catalogRevision = 0;

function namespaceKey(namespace: LocaleNamespace, locale: Locale): string { return `${namespace}\u0000${locale}`; }
function namespacePatternKey(namespace: LocaleNamespace, locale: Locale): string { return `${namespace}\u0000patterns\u0000${locale}`; }
function invalidateNamespacePatterns(namespace: LocaleNamespace): void {
  for (const key of [...namespacePatternCache.keys()]) {
    if (key.startsWith(`${namespace}\u0000patterns\u0000`)) namespacePatternCache.delete(key);
  }
}
function notifyCatalog(): void { catalogRevision += 1; for (const listener of [...catalogListeners]) listener(); }
function isStringCatalog(value: unknown): value is Record<string, string> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    && Object.values(value).every(item => typeof item === 'string');
}

/** Runtime guard for persisted preferences, `navigator.language`, and DOM event payloads. */
export function isLocale(value: unknown): value is Locale {
  return typeof value === 'string' && (SUPPORTED_LOCALES as readonly string[]).includes(value);
}

/**
 * Map a BCP 47 language tag to a bundled locale by primary subtag.
 * ja → ja-JP, ko → ko-KR, ru → ru-RU, zh variants → zh-CN, en variants → en-US;
 * anything else keeps the Chinese source default.
 */
export function detectLocale(language?: string): Locale {
  const tag = (language ?? (typeof navigator !== 'undefined' ? navigator.language : '') ?? '').toLowerCase();
  const prefix = tag.split(/[-_]/)[0];
  if (prefix === 'ja') return 'ja-JP';
  if (prefix === 'ko') return 'ko-KR';
  if (prefix === 'ru') return 'ru-RU';
  if (prefix === 'en') return 'en-US';
  return 'zh-CN';
}

function legacyLocale(value: string): Locale | undefined {
  if (value === 'zh') return 'zh-CN';
  if (value === 'en') return 'en-US';
  if (value === 'ja') return 'ja-JP';
  if (value === 'ko') return 'ko-KR';
  if (value === 'ru') return 'ru-RU';
  return undefined;
}

/**
 * 每个非中文目录都保持懒加载：中文是源语言，不需要恒等映射。切换到
 * ja/ko/ru 时只加载对应目录；首次渲染若目录尚未就绪则回退到 en-US
 * （已加载时）或中文原文，目录落地后通过 `subscribeLocaleCatalog` 重绘。
 */
interface LocaleCatalogState {
  messages: Record<string, string>;
  patterns: ReturnType<typeof compilePatterns>;
  loaded: boolean;
}
type BundledLocale = Exclude<Locale, 'zh-CN'>;
const localeCatalogStates: Record<Locale, LocaleCatalogState> = {
  'zh-CN': { messages: zhCN, patterns: [], loaded: true },
  'en-US': { messages: {}, patterns: [], loaded: false },
  'ja-JP': { messages: {}, patterns: [], loaded: false },
  'ko-KR': { messages: {}, patterns: [], loaded: false },
  'ru-RU': { messages: {}, patterns: [], loaded: false },
};
const localeLoaders: Record<BundledLocale, () => Promise<{ messages: Record<string, string> }>> = {
  'en-US': () => import('./locales/en-US'),
  'ja-JP': () => import('./locales/ja-JP'),
  'ko-KR': () => import('./locales/ko-KR'),
  'ru-RU': () => import('./locales/ru-RU'),
};
const localeLoading = new Map<Locale, Promise<void>>();

export function isLocaleMessagesLoaded(locale: Locale): boolean {
  return localeCatalogStates[locale]?.loaded ?? false;
}

/** 懒加载某个语言的完整目录；中文已静态内置，立即完成。 */
export function loadLocaleMessages(locale: Locale): Promise<void> {
  const state = localeCatalogStates[locale];
  if (!state || locale === 'zh-CN' || state.loaded) return Promise.resolve();
  const inflight = localeLoading.get(locale);
  if (inflight) return inflight;
  const loader = localeLoaders[locale as BundledLocale];
  if (!loader) return Promise.resolve();
  const loading = loader()
    .then((module) => {
      state.messages = module.messages;
      state.patterns = compilePatterns(module.messages);
      state.loaded = true;
      localeLoading.delete(locale);
      // Components that render `t()` copy need a rerender once the catalog lands;
      // without this they would keep the source copy until an unrelated update.
      notifyCatalog();
    })
    .catch((error: unknown) => {
      localeLoading.delete(locale);
      // A missing catalog must never break the UI: fall back to English or the
      // Chinese source. Failure state is intentionally not cached, so the next
      // caller retries.
      if (typeof console !== 'undefined') console.warn(`${locale} locale load failed`, error);
    });
  localeLoading.set(locale, loading);
  return loading;
}

/**
 * Subscribe to lazy catalog availability (and manual namespace registration that
 * replaces global fallback copy). Components rendering `t()`/`tn()` should use
 * this so the first English paint after `loadLocaleMessages` is not stale.
 */
export function subscribeLocaleCatalog(listener: () => void): () => void {
  catalogListeners.add(listener);
  return () => { catalogListeners.delete(listener); };
}

/** Monotonic revision for `useSyncExternalStore` consumers of `subscribeLocaleCatalog`. */
export function getLocaleCatalogRevision(): number { return catalogRevision; }

registerLocaleNamespace('updates', 'en-US', {
  '查看说明': 'View details',
  '收起': 'Collapse',
  '跳过这个版本': 'Skip this version',
  '稍后提醒': 'Remind me later',
  '下载并重启安装': 'Download and restart installation',
  '立即更新源码': 'Update source now',
  '必须更新 Atlas': 'Atlas update required',
  '下载并安装受支持版本': 'Download and install a supported version',
  '该 Release 暂无 Windows 安装包，应用将保持锁定，直到发布包可用。': 'This release has no Windows installer yet. Atlas will stay locked until one is available.',
  '当前版本 __U26_SLOT_0__ 已停止支持。最低支持版本为 __U26_SLOT_1__，请安装 __U26_SLOT_2__ 后继续使用。': 'Version __U26_SLOT_0__ is no longer supported. The minimum supported version is __U26_SLOT_1__. Install __U26_SLOT_2__ to continue.',
});
registerLocaleNamespace('updates', 'zh-CN', {
  '查看说明': '查看说明',
  '收起': '收起',
  '跳过这个版本': '跳过这个版本',
  '稍后提醒': '稍后提醒',
  '下载并重启安装': '下载并重启安装',
  '立即更新源码': '立即更新源码',
  '必须更新 Atlas': '必须更新 Atlas',
  '下载并安装受支持版本': '下载并安装受支持版本',
  '该 Release 暂无 Windows 安装包，应用将保持锁定，直到发布包可用。': '该 Release 暂无 Windows 安装包，应用将保持锁定，直到发布包可用。',
  '当前版本 __U26_SLOT_0__ 已停止支持。最低支持版本为 __U26_SLOT_1__，请安装 __U26_SLOT_2__ 后继续使用。': '当前版本 __U26_SLOT_0__ 已停止支持。最低支持版本为 __U26_SLOT_1__，请安装 __U26_SLOT_2__ 后继续使用。',
});

export function registerLocaleNamespace(namespace: LocaleNamespace, locale: Locale, messages: Record<string, string>): void {
  const catalogs = namespaceCatalogs.get(namespace) ?? {};
  catalogs[locale] = { ...catalogs[locale], ...messages };
  namespaceCatalogs.set(namespace, catalogs);
  invalidateNamespacePatterns(namespace);
  const key = namespaceKey(namespace, locale);
  deferredNamespaces.delete(key);
  notifyNamespace(key);
  notifyCatalog();
}

/** Register a locale catalog behind an explicit deferred load seam. Rendering may keep using its fallback meanwhile. */
export function registerDeferredLocaleNamespace(namespace: LocaleNamespace, locale: Locale, loader: LocaleNamespaceLoader): void {
  const key = namespaceKey(namespace, locale);
  const previous = deferredNamespaces.get(key);
  deferredNamespaces.set(key, { loader, generation: (previous?.generation ?? 0) + 1, loaded: false, failed: false });
  notifyNamespace(key);
}

export type LocaleNamespaceState = 'static' | 'deferred' | 'loading' | 'loaded' | 'failed';

/**
 * Observable state of one namespace/locale pair, for loading and error affordances.
 * A failed deferred loader stays retryable: this returns `failed` until the next
 * `loadLocaleNamespace` call, which starts from scratch.
 */
export function localeNamespaceState(namespace: LocaleNamespace, locale: Locale): LocaleNamespaceState {
  const entry = deferredNamespaces.get(namespaceKey(namespace, locale));
  if (!entry) return namespaceCatalogs.get(namespace)?.[locale] === undefined ? 'static' : 'loaded';
  if (entry.loaded) return 'loaded';
  if (entry.promise !== undefined) return 'loading';
  if (entry.failed) return 'failed';
  return 'deferred';
}

/** Load a deferred namespace once; failures retain source/global fallback and can be retried. */
export function loadLocaleNamespace(namespace: LocaleNamespace, locale: Locale): Promise<boolean> {
  const key = namespaceKey(namespace, locale);
  const entry = deferredNamespaces.get(key);
  if (!entry) return Promise.resolve(namespaceCatalogs.get(namespace)?.[locale] !== undefined);
  if (entry.loaded) return Promise.resolve(true);
  if (entry.promise) return entry.promise;
  const generation = entry.generation;
  entry.failed = false;
  entry.promise = entry.loader().then(module => {
    if (deferredNamespaces.get(key) !== entry || entry.generation !== generation) return false;
    const wrapped = module as { messages?: unknown };
    const messages: Record<string, string> = isStringCatalog(wrapped.messages) ? wrapped.messages : module as Record<string, string>;
    const catalogs = namespaceCatalogs.get(namespace) ?? {};
    catalogs[locale] = { ...catalogs[locale], ...messages };
    namespaceCatalogs.set(namespace, catalogs);
    invalidateNamespacePatterns(namespace);
    entry.loaded = true;
    notifyNamespace(key);
    notifyCatalog();
    return true;
  }).catch((error: unknown) => {
    // Failure is not cached: `failed` only describes the last attempt, and
    // `loadLocaleNamespace` may be called again to retry.
    entry.failed = true;
    notifyNamespace(key);
    if (typeof console !== 'undefined') console.warn(`locale namespace load failed: ${namespace}/${locale}`, error);
    return false;
  }).finally(() => { entry.promise = undefined; });
  return entry.promise;
}

/** `tnDeferred` subscribers rerender when its lazy catalog arrives. */
export function subscribeLocaleNamespace(namespace: LocaleNamespace, locale: Locale, listener: () => void): () => void {
  const key = namespaceKey(namespace, locale);
  const listeners = namespaceListeners.get(key) ?? new Set<() => void>();
  listeners.add(listener);
  namespaceListeners.set(key, listeners);
  return () => { listeners.delete(listener); if (!listeners.size) namespaceListeners.delete(key); };
}

/** Subscribe to the persisted renderer locale preference for React external stores. */
export function subscribeLocalePreference(listener: () => void): () => void {
  if (typeof window === 'undefined') return () => undefined;
  const onChange = (event: Event): void => {
    const locale = (event as CustomEvent<unknown>).detail;
    if (isLocale(locale)) listener();
  };
  window.addEventListener('atlas:locale-change', onChange);
  return () => window.removeEventListener('atlas:locale-change', onChange);
}

function notifyNamespace(key: string): void { for (const listener of namespaceListeners.get(key) ?? []) listener(); }

/** Resolve current copy and start a deferred namespace load only for a fresh, retryable entry. */
export function tnDeferred(namespace: LocaleNamespace, source: string, locale: Locale = readLocale()): string {
  // Failed catalogs are not auto-retried on every render; callers with a retry
  // affordance invoke `loadLocaleNamespace` explicitly.
  if (localeNamespaceState(namespace, locale) === 'deferred') void loadLocaleNamespace(namespace, locale);
  return tn(namespace, source, locale);
}

function compilePatterns(catalog: Record<string, string>) { return Object.entries(catalog)
  .filter(([source]) => /__U26_SLOT_\d+__/.test(source))
  .map(([source, translated]) => {
    SLOT_PATTERN.lastIndex = 0;
    const slots: number[] = [];
    let expression = '^';
    let cursor = 0;
    for (const match of source.matchAll(SLOT_PATTERN)) {
      const index = match.index ?? 0;
      expression += source.slice(cursor, index).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      expression += '([\\s\\S]*?)';
      slots.push(Number(match[1]));
      cursor = index + match[0].length;
    }
    expression += source.slice(cursor).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '$';
    return { regex: new RegExp(expression), slots, translated };
  }); }

function translatePattern(source: string, patterns: ReturnType<typeof compilePatterns>): string | undefined {
  if (!/[\u3400-\u9fff]/.test(source)) return undefined;
  for (const pattern of patterns) {
    const match = pattern.regex.exec(source);
    if (!match) continue;
    const values = new Map(pattern.slots.map((slot, index) => [slot, match[index + 1]]));
    return pattern.translated.replace(SLOT_PATTERN, (_token, slot: string) => values.get(Number(slot)) ?? '');
  }
  return undefined;
}

const originals = new WeakMap<Text, { source: string; translated: string }>();
const attributeOriginals = new WeakMap<Element, Map<string, { source: string; translated: string }>>();
/** 裸单字（开/关/中/高/低…）在任意正文里都可能出现；不参与整页翻译。 */
const BARE_SINGLE_CHAR = /^[\u3400-\u9fff]$/;

function localizeNode(node: Node, locale: Locale): void {
  if (node.nodeType === Node.TEXT_NODE) {
    const text = node as Text;
    if (/^(SCRIPT|STYLE|CODE|PRE|TEXTAREA)$/.test(text.parentElement?.tagName ?? '') || text.parentElement?.closest('[data-no-i18n]')) return;
    let saved = originals.get(text);
    const current = text.nodeValue ?? '';
    if (!saved) {
      saved = { source: current, translated: current };
      originals.set(text, saved);
    } else if (current !== saved.translated) {
      // React or another owner replaced the node text since the last locale pass.
      saved.source = current;
    }
    const parts = /^(\s*)([\s\S]*?)(\s*)$/.exec(saved.source);
    if (!parts) return;
    if (BARE_SINGLE_CHAR.test(parts[2])) return;
    const translated = t(parts[2], locale);
    const value = `${parts[1]}${translated}${parts[3]}`;
    if (text.nodeValue !== value) text.nodeValue = value;
    saved.translated = value;
    return;
  }
  if (node.nodeType !== Node.ELEMENT_NODE) return;
  const element = node as Element;
  if (element.closest?.('[data-no-i18n]')) return;
  localizeAttributes(element, locale);
  for (const child of Array.from(node.childNodes)) localizeNode(child, locale);
}

function localizeAttributes(element: Element, locale: Locale): void {
  if (element.closest?.('[data-no-i18n]')) return;
  let saved = attributeOriginals.get(element);
  if (!saved) { saved = new Map(); attributeOriginals.set(element, saved); }
  for (const name of ['aria-label', 'title', 'placeholder']) {
    const current = element.getAttribute(name);
    if (current === null) continue;
    let value = saved.get(name);
    if (!value) {
      value = { source: current, translated: current };
      saved.set(name, value);
    } else if (current !== value.translated) {
      value.source = current;
    }
    const translated = t(value.source, locale);
    if (current !== translated) element.setAttribute(name, translated);
    value.translated = translated;
  }
}

/** Direct one-shot DOM migration seam; deprecated — new React callers must use `t`/`tn` during render. */
export function localizeCopy(root: HTMLElement, locale: Locale): void {
  localizeNode(root, locale);
}

/** @deprecated Direct DOM mutation seam kept for legacy tests; product code must not call it. */
export function localizeTextNode(node: Text, locale: Locale): void { localizeNode(node, locale); }

/**
 * @deprecated Retired global DOM rewriting path (PACK-11 / audit 4.3).
 *
 * The product entry point no longer installs a page-wide `MutationObserver`:
 * React-owned text must be translated at render time with `t`/`tn`/
 * `useLocaleText`. This function survives only because the historical
 * compatibility tests in `i18n.test.ts` still pin its characterData behavior.
 * No renderer component, hook, or store may call it; `useLegacyLocaleSurface`
 * is deliberately a no-op for that reason.
 */
export function observeLocalizedCopy(root: HTMLElement, locale: Locale): () => void {
  let stop = false;
  let currentLocale = locale;
  const apply = () => { if (!stop) localizeNode(root, currentLocale); };
  if (currentLocale !== 'zh-CN' && !isLocaleMessagesLoaded(currentLocale)) {
    // 首次进入非中文模式：先按中文原样渲染，目录就绪后只重跑一次整树本地化。
    void loadLocaleMessages(currentLocale).then(apply);
  }
  apply();
  const observer = typeof MutationObserver === 'undefined' ? undefined : new MutationObserver((records) => {
    // While a lazy catalog is in flight the tree is intentionally untouched.
    if (currentLocale !== 'zh-CN' && !isLocaleMessagesLoaded(currentLocale)) return;
    for (const record of records) {
      if (record.type === 'attributes' && record.target.nodeType === Node.ELEMENT_NODE) localizeAttributes(record.target as Element, currentLocale);
      else if (record.type === 'characterData') localizeNode(record.target, currentLocale);
      else for (const added of Array.from(record.addedNodes)) localizeNode(added, currentLocale);
    }
  });
  observer?.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ['aria-label', 'title', 'placeholder'] });
  const onLocaleChange = (event: Event) => {
    const detail = (event as CustomEvent<unknown>).detail;
    if (!isLocale(detail)) return;
    currentLocale = detail;
    if (detail !== 'zh-CN' && !isLocaleMessagesLoaded(detail)) void loadLocaleMessages(detail).then(apply);
    else apply();
  };
  if (typeof window !== 'undefined') window.addEventListener('atlas:locale-change', onLocaleChange);
  return () => { stop = true; observer?.disconnect(); if (typeof window !== 'undefined') window.removeEventListener('atlas:locale-change', onLocaleChange); };
}

export function readLocale(): Locale {
  try {
    const stored = localStorage.getItem(KEY);
    if (isLocale(stored)) return stored;
    if (!stored) {
      const legacy = /"language":"(zh|en|ja|ko|ru)"/.exec(localStorage.getItem('atlas.preference.u4-appearance') ?? '');
      const mapped = legacy ? legacyLocale(legacy[1]) : undefined;
      if (mapped) return mapped;
      // Only auto-select the newly bundled locales. zh-CN stays the default
      // for an unset preference, so existing Chinese/English behavior and the
      // stored user choice are untouched.
      const detected = detectLocale();
      if (detected === 'ja-JP' || detected === 'ko-KR' || detected === 'ru-RU') return detected;
    }
  } catch { /* storage can be unavailable; keep the source locale */ }
  return 'zh-CN';
}

export function saveLocale(locale: Locale): void {
  try { localStorage.setItem(KEY, locale); } catch { /* storage can be unavailable */ }
  if (locale !== 'zh-CN') void loadLocaleMessages(locale);
  if (typeof document !== 'undefined') {
    document.documentElement.lang = locale;
    document.body.dataset.language = locale;
  }
  if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('atlas:locale-change', { detail: locale }));
}

/** Explicit alias for `saveLocale`: switch the renderer locale and start loading its catalog. */
export function setLocale(locale: Locale): void { saveLocale(locale); }

function lookupLocaleCopy(source: string, locale: Locale): string | undefined {
  const state = localeCatalogStates[locale];
  if (!state || locale === 'zh-CN' || !state.loaded) return undefined;
  const exact = state.messages[source];
  if (exact !== undefined) return exact;
  return translatePattern(source, state.patterns);
}

export function t(source: string, locale: Locale = readLocale()): string {
  if (locale === 'zh-CN') return zhCN[source] ?? source;
  const localized = lookupLocaleCopy(source, locale);
  if (localized !== undefined) return localized;
  // Missing ja/ko/ru entries fall back to the English catalog when it is
  // available, then to the Chinese source. A missing catalog is never fatal.
  if (locale !== 'en-US') {
    const fallback = lookupLocaleCopy(source, 'en-US');
    if (fallback !== undefined) return fallback;
  }
  return zhCN[source] ?? source;
}

function namespacePatterns(namespace: LocaleNamespace, locale: Locale): ReturnType<typeof compilePatterns> {
  const key = namespacePatternKey(namespace, locale);
  const cached = namespacePatternCache.get(key);
  if (cached) return cached;
  const patterns = compilePatterns(namespaceCatalogs.get(namespace)?.[locale] ?? {});
  namespacePatternCache.set(key, patterns);
  return patterns;
}

export function tn(namespace: LocaleNamespace, source: string, locale: Locale = readLocale()): string {
  const scoped = namespaceCatalogs.get(namespace)?.[locale]?.[source];
  if (scoped !== undefined) return scoped;
  if (locale !== 'zh-CN') {
    const translated = translatePattern(source, namespacePatterns(namespace, locale));
    if (translated !== undefined) return translated;
  }
  return t(source, locale);
}

/** Namespace lookup with named runtime values; untranslated/fallback templates retain unresolved placeholders. */
export function tnf(
  namespace: LocaleNamespace,
  source: string,
  values: Readonly<Record<string, unknown>>,
  locale: Locale = readLocale(),
): string {
  return tn(namespace, source, locale).replace(/\{(\w+)\}/g, (match, name: string) =>
    Object.prototype.hasOwnProperty.call(values, name) ? String(values[name]) : match);
}

/**
 * Wrap a module-level label table so string values resolve through `t()` on
 * every property access instead of freezing the locale at import time.
 * Arrays, nested objects and `{ label, hint }` rows are supported.
 */
export function localizeTable<T>(value: T): T {
  const proxies = new WeakMap<object, unknown>();
  const wrap = (input: unknown): unknown => {
    if (typeof input === 'string') return t(input);
    if (Array.isArray(input)) {
      const cached = proxies.get(input);
      if (cached) return cached;
      const proxy = new Proxy(input, {
        get(target, property, receiver) {
          const current = Reflect.get(target, property, receiver);
          return typeof property === 'string' && /^\d+$/.test(property) ? wrap(current) : current;
        },
      });
      proxies.set(input, proxy);
      return proxy;
    }
    if (input && typeof input === 'object') {
      const prototype = Object.getPrototypeOf(input);
      if (prototype !== Object.prototype && prototype !== null) return input;
      const cached = proxies.get(input);
      if (cached) return cached;
      const proxy = new Proxy(input, {
        get(target, property, receiver) {
          const current = Reflect.get(target, property, receiver);
          return typeof current === 'string' ? t(current) : current && typeof current === 'object' ? wrap(current) : current;
        },
      });
      proxies.set(input, proxy);
      return proxy;
    }
    return input;
  };
  return wrap(value) as T;
}
