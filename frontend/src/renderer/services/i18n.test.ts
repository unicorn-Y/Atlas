import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { isLocaleMessagesLoaded, loadLocaleMessages, loadLocaleNamespace, localizeCopy, localeNamespaceState, observeLocalizedCopy, readLocale, registerDeferredLocaleNamespace, registerLocaleNamespace, saveLocale, subscribeLocaleCatalog, subscribeLocaleNamespace, getLocaleCatalogRevision, t, tn, tnDeferred, tnf } from './i18n';
import { messages as enUS } from './locales/en-US';

describe('renderer locale resources', () => {
  const values = new Map<string, string>();
  const documentStub = { documentElement: { lang: '' }, body: { dataset: {} as Record<string, string> } };
  beforeEach(() => {
    values.clear();
    vi.stubGlobal('localStorage', { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value), removeItem: (key: string) => values.delete(key) });
    vi.stubGlobal('document', documentStub);
  });
  afterEach(() => vi.unstubAllGlobals());

  it('persists locale and translates catalog copy in English', async () => {
    expect(isLocaleMessagesLoaded('en-US')).toBe(false);
    saveLocale('en-US');
    await loadLocaleMessages('en-US');
    expect(isLocaleMessagesLoaded('en-US')).toBe(true);
    expect(readLocale()).toBe('en-US');
    expect(documentStub.documentElement.lang).toBe('en-US');
    expect(t('通知级别')).toBe('Notification level');
  });

  it('resolves a namespace override before the legacy locale catalog', async () => {
    registerLocaleNamespace('settings', 'en-US', { '通知级别': 'Settings notification level' });
    saveLocale('en-US');
    await loadLocaleMessages('en-US');
    expect(tn('settings', '通知级别')).toBe('Settings notification level');
    expect(tn('settings', '展开')).toBe(t('展开'));
    expect(tn('updates', '查看说明')).toBe('View details');
  });

  it('isolates identical keys between namespaces and refreshes compiled interpolated messages', () => {
    registerLocaleNamespace('wave3-one', 'en-US', { '目录': 'Directory one', '已加入 __U26_SLOT_0__ 项': 'Added __U26_SLOT_0__ entries' });
    registerLocaleNamespace('wave3-two', 'en-US', { '目录': 'Directory two' });
    expect(tn('wave3-one', '目录', 'en-US')).toBe('Directory one');
    expect(tn('wave3-two', '目录', 'en-US')).toBe('Directory two');
    expect(tn('wave3-one', '已加入 3 项', 'en-US')).toBe('Added 3 entries');
    registerLocaleNamespace('wave3-one', 'en-US', { '已加入 __U26_SLOT_0__ 项': '__U26_SLOT_0__ entries are ready' });
    expect(tn('wave3-one', '已加入 5 项', 'en-US')).toBe('5 entries are ready');
  });

  it('formats namespace templates with named values and leaves missing values visible', () => {
    registerLocaleNamespace('named-template-test', 'en-US', { '你好 {name}': 'Hello {name}; {missing}' });
    expect(tnf('named-template-test', '你好 {name}', { name: 'Atlas' }, 'en-US')).toBe('Hello Atlas; {missing}');
    expect(tnf('named-template-test', '尚未登记 {name}', { name: 'Atlas' }, 'en-US')).toBe('尚未登记 Atlas');
  });

  it('provides namespaced copy for mandatory update policy', async () => {
    saveLocale('en-US');
    await loadLocaleMessages('en-US');
    expect(tn('updates', '必须更新 Atlas')).toBe('Atlas update required');
    expect(tn('updates', '下载并安装受支持版本')).toBe('Download and install a supported version');
    expect(tn('updates', '当前版本 2.1.0 已停止支持。最低支持版本为 2.3.0，请安装 2.4.0 后继续使用。'))
      .toBe('Version 2.1.0 is no longer supported. The minimum supported version is 2.3.0. Install 2.4.0 to continue.');
  });

  it('keeps Chinese source copy when Chinese is selected and falls back safely', () => {
    saveLocale('zh-CN');
    expect(t('通知级别')).toBe('通知级别');
    expect(t('A user supplied label')).toBe('A user supplied label');
  });

  it('translates interpolated renderer copy and preserves runtime values', async () => {
    saveLocale('en-US');
    await loadLocaleMessages('en-US');
    expect(t('Atlas 3.0 已更新。')).toBe('Atlas 3.0 has been updated.');
    expect(t('已加入 4 张截图')).toBe('Added 4 screenshots');
    expect(t('收到用户输入：private value')).toBe('收到用户输入：private value');
    expect(Object.keys(enUS).length).toBeGreaterThan(6_000);
  });

  it('relocalizes renderer-owned text updates without reusing stale source copy', () => {
    let observerCallback: MutationCallback | undefined;
    class ObserverStub {
      constructor(callback: MutationCallback) { observerCallback = callback; }
      observe() {}
      disconnect() {}
    }
    const text = { nodeType: 3, nodeValue: '模型与服务', parentElement: { tagName: 'DIV', closest: () => null } };
    const root = {
      nodeType: 1,
      tagName: 'DIV',
      childNodes: [text],
      getAttribute: () => null,
      setAttribute: () => undefined,
    };
    vi.stubGlobal('Node', { TEXT_NODE: 3, ELEMENT_NODE: 1 });
    vi.stubGlobal('MutationObserver', ObserverStub);

    const disconnect = observeLocalizedCopy(root as unknown as HTMLElement, 'en-US');
    expect(text.nodeValue).toBe('Models & Services');
    text.nodeValue = '通知级别';
    observerCallback?.([{ type: 'characterData', target: text } as unknown as MutationRecord], {} as MutationObserver);
    expect(text.nodeValue).toBe('Notification level');
    disconnect();
  });

  it('loads deferred namespace copy on demand, coalesces callers, and notifies subscribers while preserving fallback', async () => {
    let resolve!: (value: { messages: Record<string, string> }) => void;
    const loader = vi.fn(() => new Promise<{ messages: Record<string, string> }>(done => { resolve = done; }));
    registerDeferredLocaleNamespace('lazy-test', 'en-US', loader);
    const changed = vi.fn();
    const unsubscribe = subscribeLocaleNamespace('lazy-test', 'en-US', changed);
    expect(tnDeferred('lazy-test', '延迟消息', 'en-US')).toBe('延迟消息');
    const first = loadLocaleNamespace('lazy-test', 'en-US');
    const second = loadLocaleNamespace('lazy-test', 'en-US');
    expect(loader).toHaveBeenCalledTimes(1);
    resolve({ messages: { '延迟消息': 'Deferred message' } });
    await expect(Promise.all([first, second])).resolves.toEqual([true, true]);
    expect(tn('lazy-test', '延迟消息', 'en-US')).toBe('Deferred message');
    expect(changed).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it('keeps source fallback and retries a failed deferred catalog without throwing', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    let attempts = 0;
    registerDeferredLocaleNamespace('lazy-retry-test', 'en-US', async () => {
      attempts += 1;
      if (attempts === 1) throw new Error('offline');
      return { messages: { '再次加载': 'Loaded on retry' } };
    });
    expect(tnDeferred('lazy-retry-test', '再次加载', 'en-US')).toBe('再次加载');
    await expect(loadLocaleNamespace('lazy-retry-test', 'en-US')).resolves.toBe(false);
    expect(tn('lazy-retry-test', '再次加载', 'en-US')).toBe('再次加载');
    await expect(loadLocaleNamespace('lazy-retry-test', 'en-US')).resolves.toBe(true);
    expect(tn('lazy-retry-test', '再次加载', 'en-US')).toBe('Loaded on retry');
    expect(warn).toHaveBeenCalledTimes(1);
    warn.mockRestore();
  });

  it('offers an explicit one-shot DOM localization seam when no MutationObserver is available', () => {
    vi.stubGlobal('Node', { TEXT_NODE: 3, ELEMENT_NODE: 1 });
    vi.stubGlobal('MutationObserver', undefined);
    const text = { nodeType: 3, nodeValue: '通知级别', parentElement: { tagName: 'DIV', closest: () => null } };
    const root = { nodeType: 1, childNodes: [text], getAttribute: () => null, setAttribute: () => undefined };
    localizeCopy(root as unknown as HTMLElement, 'en-US');
    expect(text.nodeValue).toBe('Notification level');
    text.nodeValue = '通知级别';
    const disconnect = observeLocalizedCopy(root as unknown as HTMLElement, 'en-US');
    expect(text.nodeValue).toBe('Notification level');
    disconnect();
  });

  it('publishes lazy namespace state and notifies catalog subscribers as catalogs become available', async () => {
    const namespace = `catalog-state-${Math.random()}`;
    expect(localeNamespaceState(namespace, 'en-US')).toBe('static');
    const revision = getLocaleCatalogRevision();
    const notifications = vi.fn();
    const unsubscribe = subscribeLocaleCatalog(notifications);
    let release!: (value: { messages: Record<string, string> }) => void;
    registerDeferredLocaleNamespace(namespace, 'en-US', () => new Promise((resolve) => { release = resolve; }));
    expect(localeNamespaceState(namespace, 'en-US')).toBe('deferred');
    // Registration itself changes no catalog copy; only resolution notifies.
    expect(notifications).toHaveBeenCalledTimes(0);
    const loading = loadLocaleNamespace(namespace, 'en-US');
    expect(localeNamespaceState(namespace, 'en-US')).toBe('loading');
    release({ messages: { '目录状态': 'Catalog state' } });
    await expect(loading).resolves.toBe(true);
    expect(localeNamespaceState(namespace, 'en-US')).toBe('loaded');
    expect(tn(namespace, '目录状态', 'en-US')).toBe('Catalog state');
    expect(getLocaleCatalogRevision()).toBeGreaterThan(revision);
    notifications.mockClear();
    registerLocaleNamespace(namespace, 'en-US', { '补充文案': 'Supplemental copy' });
    expect(notifications).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it('does not cache a failed namespace attempt and reports it as retryable', async () => {
    const namespace = `catalog-failure-${Math.random()}`;
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    registerDeferredLocaleNamespace(namespace, 'en-US', async () => { throw new Error('offline'); });
    await expect(loadLocaleNamespace(namespace, 'en-US')).resolves.toBe(false);
    expect(localeNamespaceState(namespace, 'en-US')).toBe('failed');
    registerDeferredLocaleNamespace(namespace, 'en-US', async () => ({ messages: { '恢复文案': 'Recovered copy' } }));
    expect(localeNamespaceState(namespace, 'en-US')).toBe('deferred');
    await expect(loadLocaleNamespace(namespace, 'en-US')).resolves.toBe(true);
    expect(localeNamespaceState(namespace, 'en-US')).toBe('loaded');
    expect(tn(namespace, '恢复文案', 'en-US')).toBe('Recovered copy');
    warn.mockRestore();
  });

  it('does not auto-retry a failed catalog from render-time tnDeferred', async () => {
    const namespace = `catalog-no-storm-${Math.random()}`;
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const loader = vi.fn(async () => { throw new Error('offline'); });
    registerDeferredLocaleNamespace(namespace, 'en-US', loader);
    await expect(loadLocaleNamespace(namespace, 'en-US')).resolves.toBe(false);
    expect(loader).toHaveBeenCalledTimes(1);
    expect(tnDeferred(namespace, '失败文案', 'en-US')).toBe('失败文案');
    // Rendering fallback copy must not launch another failed import.
    expect(loader).toHaveBeenCalledTimes(1);
    expect(localeNamespaceState(namespace, 'en-US')).toBe('failed');
    warn.mockRestore();
  });
});
