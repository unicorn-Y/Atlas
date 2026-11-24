import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { registerDeferredLocaleNamespace, registerLocaleNamespace, saveLocale, type Locale } from '../i18n';
import { useLocaleText } from './useLocaleText';

function TextProbe({ namespace, source, locale, onRender }: {
  namespace: string;
  source: string;
  locale?: Locale;
  onRender(value: string): void;
}) {
  const value = useLocaleText(namespace, source, locale);
  onRender(value);
  return null;
}

describe('useLocaleText', () => {
  let renderer: ReactTestRenderer | undefined;
  const stored = new Map<string, string>();

  beforeEach(() => {
    stored.clear();
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => stored.get(key) ?? null,
      setItem: (key: string, value: string) => { stored.set(key, value); },
    });
    vi.stubGlobal('window', new EventTarget());
    vi.stubGlobal('CustomEvent', class<T> extends Event {
      readonly detail: T;
      constructor(type: string, init?: CustomEventInit<T>) { super(type); this.detail = init?.detail as T; }
    });
    vi.stubGlobal('document', { documentElement: { lang: '' }, body: { dataset: {} as Record<string, string> } });
  });

  afterEach(() => {
    if (renderer) act(() => renderer?.unmount());
    renderer = undefined;
    saveLocale('zh-CN');
    vi.unstubAllGlobals();
  });

  it('renders source fallback, then updates when a deferred locale dictionary arrives', async () => {
    const namespace = `hook-deferred-${Math.random()}`;
    let resolve!: (value: { messages: Record<string, string> }) => void;
    const loader = vi.fn(() => new Promise<{ messages: Record<string, string> }>(done => { resolve = done; }));
    registerDeferredLocaleNamespace(namespace, 'en-US', loader);
    const rendered: string[] = [];
    saveLocale('en-US');
    await act(async () => { renderer = create(<TextProbe namespace={namespace} source="延迟设置标题" onRender={value => rendered.push(value)} />); });
    expect(rendered.at(-1)).toBe('延迟设置标题');
    expect(loader).toHaveBeenCalledTimes(1);
    await act(async () => { resolve({ messages: { '延迟设置标题': 'Deferred settings title' } }); });
    expect(rendered.at(-1)).toBe('Deferred settings title');
  });

  it('follows persisted language changes and refreshes after namespace registration', async () => {
    const namespace = `hook-live-${Math.random()}`;
    const rendered: string[] = [];
    saveLocale('zh-CN');
    await act(async () => { renderer = create(<TextProbe namespace={namespace} source="外观标题" onRender={value => rendered.push(value)} />); });
    expect(rendered.at(-1)).toBe('外观标题');
    registerLocaleNamespace(namespace, 'en-US', { '外观标题': 'Appearance title' });
    await act(async () => { saveLocale('en-US'); });
    expect(rendered.at(-1)).toBe('Appearance title');
  });

  it('uses explicit locale without following global locale changes', async () => {
    const namespace = `hook-explicit-${Math.random()}`;
    registerLocaleNamespace(namespace, 'en-US', { '明确语言': 'Explicit language' });
    const rendered: string[] = [];
    saveLocale('zh-CN');
    await act(async () => { renderer = create(<TextProbe namespace={namespace} source="明确语言" locale="en-US" onRender={value => rendered.push(value)} />); });
    await act(async () => { saveLocale('en-US'); });
    expect(rendered.at(-1)).toBe('Explicit language');
    const count = rendered.length;
    await act(async () => { saveLocale('zh-CN'); });
    expect(rendered).toHaveLength(count);
  });

  it('releases locale and resource subscriptions when the component unmounts', async () => {
    const namespace = `hook-dispose-${Math.random()}`;
    const rendered: string[] = [];
    await act(async () => { renderer = create(<TextProbe namespace={namespace} source="卸载检查" onRender={value => rendered.push(value)} />); });
    const count = rendered.length;
    await act(async () => { renderer?.unmount(); });
    renderer = undefined;
    await act(async () => {
      saveLocale('en-US');
      registerLocaleNamespace(namespace, 'en-US', { '卸载检查': 'Unmount check' });
    });
    expect(rendered).toHaveLength(count);
  });
});
