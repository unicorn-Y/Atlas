// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import RadarPage from './RadarPage';
import { href, type Item } from '../components/radar/radarApi';

const item = {
  id: 'entry',
  cluster_id: 'event',
  source_id: 'hn',
  platform: 'hn',
  title: '合成模型发布',
  summary: '<img onerror=alert(1)>',
  url: 'https://example.org/paper',
  published_at: new Date().toISOString(),
  priority: 'P0',
  category: '模型与发布',
  score_reasons: ['2 源共现'],
  source_count: 2,
  mentions: [],
  is_read: false,
  is_starred: false,
  saved_to_cortex: false,
} as unknown as Item;
async function fixture(fail = false, capped = false, previewStatus = 200) {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  const requests: { url: URL; method: string; body: Record<string, unknown> }[] = [];
  let starred = false,
    errors = fail;
  vi.stubGlobal('fetch', async (input: string, init: RequestInit = {}) => {
    const url = new URL(input, 'https://example.org'),
      method = init.method || 'GET',
      body = JSON.parse(String(init.body || '{}'));
    requests.push({ url, method, body });
    const path = url.pathname;
    if (path.endsWith('/feed'))
      return Response.json({
        items:
          capped && !url.searchParams.has('cluster_id')
            ? []
            : [{ ...item, is_starred: starred }],
      });
    if (path.endsWith('/sources/hn') && method === 'PUT') return Response.json({ ok: true });
    if (path.endsWith('/sources'))
      return Response.json({
        sources: [
          {
            id: 'hn',
            kind: 'hn',
            name: '快讯',
            category: 'AI',
            enabled: true,
            poll_interval_sec: 300,
            config_json: {},
          },
        ],
      });
    if (path.endsWith('/boards'))
      return Response.json({
        boards: [
          {
            platform: 'rss',
            count: 0,
            sources: [{ id: 'journal', name: '学刊', count: 0, last_success_at: null }],
            items: [],
          },
          {
            platform: 'hn',
            count: 1,
            sources: [{ id: 'hn', name: '快讯', count: 1, last_success_at: null }],
            items: [item],
          },
        ],
      });
    if (path.endsWith('/health'))
      return Response.json({
        errors: errors ? [{ source_id: 'hn', name: '快讯', last_error: 'timeout' }] : [],
      });
    if (path.endsWith('/poll')) {
      errors = false;
      return Response.json({ status: 'ok' });
    }
    if (path.endsWith('/brief'))
      return Response.json({
        mode: 'rule_fallback',
        window_hours: Number(url.searchParams.get('window_hours')),
        effective_window_hours: 24,
        fallback_used: url.searchParams.get('window_hours') === '2',
        points: [{ cluster_id: 'event', text: '观察模型发布' }],
      });
    if (path.endsWith('/action')) {
      if (body.action === 'star') starred = true;
      return Response.json({ ok: true });
    }
    if (path.endsWith('/rules')) return Response.json({ rules_text: '[模型]\n模型' });
    if (path.endsWith('/rules/test'))
      return Response.json(
        { total: 1, matched_count: 1, blocked_count: 0, samples: [item] },
        { status: previewStatus },
      );
    throw Error('unexpected fixture call');
  });
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  await act(async () => {
    root.render(<RadarPage apiBaseUrl="" />);
  });
  const click = async (label: string) => {
    await act(async () => {
      const b = [...host.querySelectorAll('button')].find((el) => el.textContent === label);
      expect(b).toBeTruthy();
      b!.click();
    });
  };
  return {
    host,
    requests,
    click,
    close: async () => {
      await act(async () => root.unmount());
      host.remove();
      vi.unstubAllGlobals();
    },
  };
}
it('renders the timeline as inert text; Cortex is never called by a read or star', async () => {
  const f = await fixture();
  try {
    expect(f.host.querySelector('img')).toBeNull();
    expect(f.host.textContent).toContain(item.summary);
    expect(f.host.querySelector('.radar-notice')).toBeNull();
    expect(f.requests.filter((r) => r.method === 'POST')).toHaveLength(0);
    await f.click('星标');
    expect(f.host.textContent).toContain('取消星标');
    expect(f.requests.some((r) => r.body.action === 'save_to_cortex')).toBe(false);
    await f.click('收入记忆');
    expect(f.requests.filter((r) => r.body.action === 'save_to_cortex')).toHaveLength(1);
  } finally {
    await f.close();
  }
});
it('switches boards, refreshes one column, locates cited events and clears recovered notices', async () => {
  const f = await fixture(true);
  try {
    expect(f.host.querySelector('.radar-notice')?.textContent).toContain('timeout');
    await f.click('重试');
    expect(f.host.querySelector('.radar-notice')).toBeNull();
    await f.click('分平台看板');
    expect(f.host.querySelector('.radar-board')?.textContent).toContain('Hacker News');
    await f.click('刷新本列');
    expect(f.requests.filter((r) => r.url.pathname.endsWith('/hn/poll')).length).toBe(2);
    await f.click('观察模型发布');
    expect(f.host.querySelector('.radar-highlight')?.textContent).toContain(item.title);
  } finally {
    await f.close();
  }
});
it('previews a rule without writing; persists only on explicit save', async () => {
  const f = await fixture();
  try {
    await f.click('源与规则');
    await f.click('过滤与关键词规则');
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350));
    });
    expect(f.host.textContent).toContain('命中 1');
    expect(f.requests.some((r) => r.method === 'PUT')).toBe(false);
    await f.click('保存规则');
    expect(f.requests.find((r) => r.method === 'PUT')?.body.rules_text).toContain('[模型]');
    await f.click('关闭');
    expect(f.host.querySelector('dialog')).toBeNull();
  } finally {
    await f.close();
  }
});
it('does not open executable schemes or credential-bearing links', () => {
  for (const raw of [
    'javascript:alert(1)',
    'data:text/html,Hi',
    'file:///fixture',
    'https://reader@example.org/x',
  ])
    expect(href(raw)).toBeUndefined();
  expect(href('https://example.org/a')).toBe('https://example.org/a');
});

it('locates a cited cluster outside the capped first page by exact id', async () => {
  const f = await fixture(false, true);
  try {
    expect(f.host.querySelector('.radar-timeline article')).toBeNull();
    await f.click('观察模型发布');
    expect(f.requests.some((r) => r.url.searchParams.get('cluster_id') === 'event')).toBe(true);
    expect(f.host.querySelector('.radar-highlight')?.textContent).toContain(item.title);
  } finally {
    await f.close();
  }
});
it('propagates priority and time filters and disables a source only on click', async () => {
  const f = await fixture();
  try {
    for (const [label, value] of [
      ['优先级', 'P0'],
      ['时间窗', '6'],
    ]) {
      const select = f.host.querySelector<HTMLSelectElement>(
        'select[aria-label="' + label + '"]',
      )!;
      await act(async () => {
        select.value = value;
        select.dispatchEvent(new Event('change', { bubbles: true }));
      });
    }
    expect(
      f.requests.some(
        (r) =>
          r.url.searchParams.get('priority') === 'P0' &&
          r.url.searchParams.get('hours') === '6',
      ),
    ).toBe(true);
    await f.click('源与规则');
    await act(async () => {
      f.host.querySelector<HTMLInputElement>('input[type=checkbox]')!.click();
    });
    expect(
      f.requests.some(
        (r) =>
          r.url.pathname.endsWith('/sources/hn') &&
          r.method === 'PUT' &&
          r.body.enabled === false,
      ),
    ).toBe(true);
  } finally {
    await f.close();
  }
});

it('opens the actual App shell through the sidebar and /radar in the Composer', async () => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('fetch', async () =>
    Response.json({ detail: 'isolated offline fixture' }, { status: 503 }),
  );
  const { default: App } = await import('../App');
  const { KeybindingsProvider } = await import('../shortcuts/useKeybindings');
  const host = document.createElement('div');
  document.body.appendChild(host);
  const root = createRoot(host);
  const settle = () =>
    act(async () => {
      await new Promise((r) => setTimeout(r, 80));
    });
  const find = async <T,>(read: () => T | undefined | null) => {
    for (let i = 0; i < 35; i++) {
      const found = read();
      if (found) return found;
      await settle();
    }
    throw Error('Missing fixture control: ' + host.textContent?.slice(0, 300));
  };
  const nav = (name: string) =>
    find(() =>
      [...host.querySelectorAll<HTMLButtonElement>('aside button')].find(
        (b) => b.getAttribute('aria-label') === name || b.textContent?.trim() === name,
      ),
    );
  try {
    await act(async () =>
      root.render(
        <KeybindingsProvider>
          <App />
        </KeybindingsProvider>,
      ),
    );
    const radar = await nav('情报雷达');
    await act(async () => radar.click());
    expect(await find(() => host.querySelector('main.radar-page h2'))).toHaveProperty(
      'textContent',
      '情报雷达',
    );
    const home = await nav('首页');
    await act(async () => home.click());
    const area = await find(() =>
      host.querySelector<HTMLTextAreaElement>('textarea[aria-label="消息内容"]'),
    );
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set;
      set!.call(area, '/radar');
      area.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await settle();
    await act(async () => {
      area.dispatchEvent(
        new KeyboardEvent('keydown', {
          key: 'Enter',
          code: 'Enter',
          bubbles: true,
          cancelable: true,
        }),
      );
    });
    expect(await find(() => host.querySelector('main.radar-page h2'))).toHaveProperty(
      'textContent',
      '情报雷达',
    );
  } finally {
    await act(async () => root.unmount());
    host.remove();
    vi.unstubAllGlobals();
  }
}, 20000);

it('requests 24h first; shows an explicit short-window fallback and uses that window to locate citations', async () => {
  const f = await fixture(false, true);
  try {
    const select = f.host.querySelector<HTMLSelectElement>('select[aria-label="简报时间窗"]')!;
    expect(select.value).toBe('24');
    expect(
      f.requests
        .find((r) => r.url.pathname.endsWith('/brief'))
        ?.url.searchParams.get('window_hours'),
    ).toBe('24');
    await act(async () => {
      select.value = '2';
      select.dispatchEvent(new Event('change', { bubbles: true }));
    });
    expect(f.host.textContent).toContain('近 2 小时暂无突发，已展示近 24 小时重点');
    await f.click('AI 异动态势简报');
    expect(f.host.querySelector('#radar-brief-content')).toBeNull();
    await f.click('AI 异动态势简报');
    await f.click('观察模型发布');
    expect(f.host.querySelector<HTMLSelectElement>('select[aria-label="时间窗"]')!.value).toBe(
      '24',
    );
    expect(f.host.querySelector('.radar-highlight')?.textContent).toContain(item.title);
  } finally {
    await f.close();
  }
});
it('keeps populated boards before collapsed empty platforms', async () => {
  const f = await fixture();
  try {
    await f.click('分平台看板');
    expect(f.host.querySelectorAll('.radar-column')).toHaveLength(1);
    expect(f.host.querySelector('.radar-column')?.textContent).toContain('Hacker News');
    const empty = f.host.querySelector<HTMLDetailsElement>('.radar-empty-boards')!;
    expect(empty.open).toBe(false);
    expect(empty.textContent).toContain('RSS / Atom');
    expect(f.host.querySelector('.radar-rank')?.textContent).toBe('01');
  } finally {
    await f.close();
  }
});
it('explains a denied preview without exposing raw backend errors or saving rules', async () => {
  const f = await fixture(false, false, 403);
  try {
    await f.click('源与规则');
    await f.click('过滤与关键词规则');
    await act(async () => {
      await new Promise((r) => setTimeout(r, 350));
    });
    expect(f.host.querySelector('.radar-drawer-body [role=alert]')?.textContent).toContain(
      '请在同源地址使用',
    );
    expect(f.requests.some((r) => r.method === 'PUT')).toBe(false);
  } finally {
    await f.close();
  }
});
