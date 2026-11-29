// @vitest-environment happy-dom
import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import RemotePromptTransferQueue from './RemotePromptTransferQueue';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

type FetchCall = { url: string; method: string };

const TRANSFERS = {
  attachment_id: 'att_queue',
  transfers: [
    {
      transferId: 'ptf_active', attachmentId: 'att_queue', direction: 'pull', filename: 'photo.png',
      mime: 'image/png', size: 4096, sha256: 'a'.repeat(64), chunkSize: 1024, chunksTotal: 4,
      chunksReceived: 2, receivedSize: 2048, progress: 0.5, status: 'transferring', error: null,
      landingPath: null, canRetry: false, canCancel: true,
    },
    {
      transferId: 'ptf_failed', attachmentId: 'att_queue', direction: 'push', filename: 'report.pdf',
      mime: 'application/pdf', size: 8192, sha256: 'b'.repeat(64), chunkSize: 1024, chunksTotal: 8,
      chunksReceived: 3, receivedSize: 3072, progress: 0.375, status: 'failed',
      error: 'SHA-256 校验失败', landingPath: null, canRetry: true, canCancel: false,
    },
  ],
};

function stubFetch(): FetchCall[] {
  const calls: FetchCall[] = [];
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    const method = (init?.method ?? 'GET').toUpperCase();
    calls.push({ url, method });
    let body: unknown = {};
    if (url.endsWith('/api/remote/attachments/att_queue/transfers')) body = TRANSFERS;
    return { ok: true, status: 200, json: async () => body } as Response;
  }));
  return calls;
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

afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  vi.unstubAllGlobals();
});

describe('RemotePromptTransferQueue', () => {
  it('renders transfer state, chunk progress and per-row actions', async () => {
    const calls = stubFetch();
    const container = await render(
      <RemotePromptTransferQueue apiBaseUrl="http://atlas" attachmentId="att_queue" onToast={() => {}} />,
    );

    const active = container.querySelector('[data-transfer-id="ptf_active"]');
    expect(active?.textContent).toContain('photo.png');
    expect(active?.textContent).toContain('传输中');
    expect(active?.textContent).toContain('2/4 分块');
    const progress = active?.querySelector('[role="progressbar"]');
    expect(progress?.getAttribute('aria-valuenow')).toBe('50');

    const failed = container.querySelector('[data-transfer-id="ptf_failed"]');
    expect(failed?.textContent).toContain('失败');
    expect(failed?.textContent).toContain('SHA-256 校验失败');

    const retry = failed?.querySelector('button[aria-label="重试传输 report.pdf"]');
    expect(retry).toBeTruthy();
    await act(async () => {
      (retry as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/attachments/att_queue/transfers/ptf_failed/retry', method: 'POST' },
    ]));

    const cancel = active?.querySelector('button[aria-label="取消传输 photo.png"]');
    expect(cancel).toBeTruthy();
    await act(async () => {
      (cancel as HTMLButtonElement).click();
      await flush();
    });
    expect(calls).toEqual(expect.arrayContaining([
      { url: 'http://atlas/api/remote/attachments/att_queue/transfers/ptf_active/cancel', method: 'POST' },
    ]));
  });

  it('shows a hint until a shared attachment lease is selected', async () => {
    stubFetch();
    const container = await render(
      <RemotePromptTransferQueue apiBaseUrl="http://atlas" onToast={() => {}} />,
    );
    expect(container.textContent).toContain('选择共享附件通道后显示传输队列');
  });
});
