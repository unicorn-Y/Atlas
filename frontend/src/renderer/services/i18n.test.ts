import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { isLocaleMessagesLoaded, loadLocaleMessages, observeLocalizedCopy, readLocale, registerLocaleNamespace, saveLocale, t, tn } from './i18n';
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
});
