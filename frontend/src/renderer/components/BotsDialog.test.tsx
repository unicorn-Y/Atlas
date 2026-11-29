// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import BotsDialog, { type BotRecord } from './BotsDialog';

vi.mock('qrcode', () => ({
  default: {
    toDataURL: vi.fn(async () => 'data:image/png;base64,QR'),
  },
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const BOTS: BotRecord[] = [{
  id: 'bot-1', name: 'Atlas Bot', provider: 'telegram', enabled: true, reply_mode: 'final',
  reply_granularity: 'assistantChanges',
  allowed_commands: ['/status', '/workspace'], allowed_workspaces: { mode: 'all', paths: [] },
  state: {
    bot_id: 'bot-1', provider_user_id: 'user-1', chat_id: 'dm', active_task_id: 'task-9',
    task_ids: ['task-9'], group_task_workspaces: {},
  },
}];

const FEISHU_BOTS: BotRecord[] = [{
  id: 'bot-fs', name: 'Feishu Bot', provider: 'feishu', enabled: true, reply_mode: 'stream',
  reply_granularity: 'streamingCard',
  allowed_commands: ['/status'], allowed_workspaces: { mode: 'all', paths: [] },
  state: {
    bot_id: 'bot-fs', provider_user_id: '', chat_id: '', active_task_id: '',
    task_ids: [], group_task_workspaces: {},
  },
}];

const PROVIDERS = [
  { id: 'telegram', label: 'Telegram', registration: 'botfather_qr', description: '创建机器人，再消息绑定。', external_blocked: false, available: true, registered: true, capabilities: {} },
  { id: 'feishu', label: '飞书', registration: 'feishu_app_qr', description: '扫码创建应用，再消息绑定。', external_blocked: false, available: true, registered: true, capabilities: {} },
  { id: 'lark', label: 'Lark', registration: 'feishu_app_qr', description: '扫码创建应用，再消息绑定。', external_blocked: false, available: true, registered: true, capabilities: {} },
  { id: 'weixin', label: '微信', registration: 'weixin_qr', description: '扫码登录，首条消息激活。', external_blocked: false, available: true, registered: true, capabilities: {} },
];

const REGISTRATION_PENDING = {
  session_id: 'reg-1', provider: 'feishu', domain: 'feishu', state: 'pending',
  qr: 'https://feishu.example/scan', qr_url: 'https://feishu.example/scan',
  hint: '用飞书扫码并确认创建应用。', error: '', external_blocked: false,
  expires_at: null, poll_interval: 1, credentials_saved: [], masked_credentials: {},
};

const REGISTRATION_SUCCESS = {
  ...REGISTRATION_PENDING, state: 'success', qr: '', credentials_saved: ['app_id', 'app_secret'],
  masked_credentials: { app_id: 'cli_…12', app_secret: '••••' },
};

type Result = { ok: boolean; status: number; body: unknown };
type FetchCall = { url: string; method: string; body?: unknown };

function stubFetch(responder: (url: string, method: string) => Result): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    calls.push({ url, method, body: init?.body });
    const result = responder(url, method);
    return { ok: result.ok, status: result.status, json: async () => result.body } as Response;
  }));
  return calls;
}

function defaultResponder(url: string, method: string): Result {
  if (url.endsWith('/api/channels/bots') && method === 'GET') return { ok: true, status: 200, body: { bots: BOTS } };
  if (url.endsWith('/api/channels/bot-providers') && method === 'GET') return { ok: true, status: 200, body: { providers: PROVIDERS } };
  if (url.includes('/bot-providers/feishu/registration') && method === 'POST') {
    return { ok: true, status: 200, body: { registration: REGISTRATION_PENDING } };
  }
  if (url.includes('/bot-providers/registration/reg-1') && method === 'GET') {
    return { ok: true, status: 200, body: { registration: REGISTRATION_SUCCESS } };
  }
  if (url.includes('/bot-providers/registration/reg-1') && method === 'DELETE') {
    return { ok: true, status: 200, body: { registration: { ...REGISTRATION_PENDING, state: 'cancelled' } } };
  }
  if (url.endsWith('/api/channels/bots') && method === 'POST') {
    return { ok: true, status: 201, body: { bot: { ...BOTS[0], id: 'bot-new', name: 'New Bot' } } };
  }
  if (url.endsWith('/bind-code')) {
    return { ok: true, status: 200, body: { bot_id: 'bot-1', code: '123456', command: '/bind 123456', expires_at: Date.now() / 1000 + 30, ttl_seconds: 30 } };
  }
  if (url.endsWith('/api/channels/bots/bot-1/groups') && method === 'GET') {
    return { ok: true, status: 200, body: { groups: [{ chat_id: 'group-1', thread_id: 'topic-1', task_id: 'task-9', workspace: 'C:/w', active: true }] } };
  }
  if (url.includes('/api/channels/bots/bot-1/groups') && method === 'DELETE') {
    return { ok: true, status: 200, body: { deleted: true } };
  }
  if (url.endsWith('/api/channels/bots/bot-1/pending') && method === 'GET') {
    return { ok: true, status: 200, body: { requests: [{ request_id: 'req-1', kind: 'permission', status: 'pending', payload: { tool: 'write_file' } }] } };
  }
  if (url.includes('/api/channels/bots/bot-1/pending/req-1/resolve')) {
    return { ok: true, status: 200, body: { request: { request_id: 'req-1', status: 'approved' } } };
  }
  return { ok: true, status: 200, body: {} };
}

let mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
async function flush(times = 8): Promise<void> {
  for (let index = 0; index < times; index += 1) await Promise.resolve();
}
async function render(node: ReactNode): Promise<HTMLDivElement> {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  await act(async () => { root.render(node); await flush(); });
  return container;
}

beforeEach(() => {
  Object.defineProperty(globalThis.navigator, 'clipboard', { configurable: true, value: { writeText: vi.fn(async () => undefined) } });
});
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) { act(() => root.unmount()); container.remove(); }
  vi.unstubAllGlobals();
});

describe('BotsDialog', () => {
  it('lists bots with bound state and allowed workspace scope', async () => {
    stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    const text = container.textContent ?? '';
    expect(text).toContain('Atlas Bot');
    expect(text).toContain('已绑定 user-1');
    expect(text).toContain('activeTaskId');
    expect(text).toContain('全部工作区');
  });

  it('creates a bot through the channel API', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    const input = container.querySelector('input[aria-label="Bot 名称"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set?.call(input, 'New Bot');
      input.dispatchEvent(new Event('input', { bubbles: true }));
      await flush();
    });
    await act(async () => {
      (container.querySelector('button[aria-label="创建 Bot"]') as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      expect.objectContaining({ url: 'http://atlas/api/channels/bots', method: 'POST' }),
    ]));
  });

  it('generates a 30-second /bind code and counts down', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    await act(async () => {
      (container.querySelector('button[aria-label="生成绑定码"]') as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      expect.objectContaining({ url: 'http://atlas/api/channels/bots/bot-1/bind-code', method: 'POST' }),
    ]));
    const text = container.textContent ?? '';
    expect(text).toContain('/bind 123456');
    expect(text).toContain('秒后失效');
    expect(container.querySelector('[data-bind-code="123456"]')).not.toBeNull();
  });

  it('saves the per-bot command policy', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    expect(container.querySelector('input[aria-label="允许 /status"]')).not.toBeNull();
    const modelToggle = container.querySelector('input[aria-label="允许 /model"]') as HTMLInputElement;
    await act(async () => {
      modelToggle.click();
      await flush();
    });
    const patch = calls.find((call) => call.url.endsWith('/api/channels/bots/bot-1') && call.method === 'PATCH');
    expect(patch).toBeTruthy();
    const body = JSON.parse(String(patch?.body));
    expect(body.allowed_commands).toEqual(expect.arrayContaining(['/status', '/workspace', '/model']));
  });

  it('lists bound groups and resolves pending permission cards', async () => {
    const calls = stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    expect(container.textContent).toContain('group-1 / topic-1 · task-9');
    expect(container.textContent).toContain('permission · write_file');

    await act(async () => {
      (container.querySelector('button[aria-label="批准 req-1"]') as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      expect.objectContaining({
        url: 'http://atlas/api/channels/bots/bot-1/pending/req-1/resolve', method: 'POST',
      }),
    ]));

    await act(async () => {
      (container.querySelector('button[aria-label="移除群 group-1"]') as HTMLButtonElement).click();
      await flush();
    });
    const unbind = calls.find((call) => call.url.includes('/api/channels/bots/bot-1/groups?') && call.method === 'DELETE');
    expect(unbind?.url).toContain('chat_id=group-1');
    expect(unbind?.url).toContain('thread_id=topic-1');
  });

  it('embeds provider settings with a BotFather QR for telegram', async () => {
    stubFetch(defaultResponder);
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    expect(container.querySelector('[data-testid="provider-settings"]')).not.toBeNull();
    expect(container.querySelector('a[aria-label="打开 BotFather"]')?.getAttribute('href')).toBe('https://t.me/BotFather');
    expect(container.querySelector('[data-testid="registration-qr"]')).not.toBeNull();
  });

  it('runs Feishu QR app registration and shows the saved masked credentials', async () => {
    const calls = stubFetch((url, method) => {
      if (url.endsWith('/api/channels/bots') && method === 'GET') return { ok: true, status: 200, body: { bots: FEISHU_BOTS } };
      return defaultResponder(url, method);
    });
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    await act(async () => {
      (container.querySelector('button[aria-label="扫码创建应用"]') as HTMLButtonElement).click();
      await flush();
    });
    const begin = calls.find((call) => call.url.endsWith('/api/channels/bot-providers/feishu/registration') && call.method === 'POST');
    expect(begin).toBeTruthy();
    expect(JSON.parse(String(begin?.body))).toEqual({ domain: '', bot_id: 'bot-fs' });
    expect(container.querySelector('[data-testid="registration-qr"]')).not.toBeNull();
    expect(container.textContent).toContain('等待扫码');

    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 1300));
      await flush(20);
    });
    expect(container.textContent).toContain('登录成功');
    expect(container.textContent).toContain('凭据已保存');
    expect(container.textContent).toContain('app_id=cli_…12');
    expect(container.querySelector('[data-registration-state="success"]')).not.toBeNull();
  });

  it('offers streamingCard granularity only for Feishu/Lark and patches it', async () => {
    const calls = stubFetch((url, method) => {
      if (url.endsWith('/api/channels/bots') && method === 'GET') return { ok: true, status: 200, body: { bots: FEISHU_BOTS } };
      return defaultResponder(url, method);
    });
    const container = await render(<BotsDialog apiBaseUrl="http://atlas" open onOpenChange={() => undefined} />);
    const select = container.querySelector('[data-testid="bot-reply-granularity"]') as HTMLSelectElement;
    expect(select.value).toBe('streamingCard');
    const streamingOption = Array.from(select.options).find((option) => option.value === 'streamingCard') as HTMLOptionElement;
    expect(streamingOption.disabled).toBe(false);

    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set?.call(select, 'summaryChanges');
      select.dispatchEvent(new Event('change', { bubbles: true }));
      await flush();
    });
    const patch = calls.find((call) => call.url.endsWith('/api/channels/bots/bot-fs') && call.method === 'PATCH');
    expect(JSON.parse(String(patch?.body))).toEqual({ reply_granularity: 'summaryChanges' });

    const draft = container.querySelector('[data-testid="draft-reply-granularity"]') as HTMLSelectElement;
    const draftStreaming = Array.from(draft.options).find((option) => option.value === 'streamingCard') as HTMLOptionElement;
    expect(draftStreaming.disabled).toBe(true); // draft provider defaults to telegram
  });
});
