import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ConversationMemoryPanel from './ConversationMemoryPanel';

const mocks = vi.hoisted(() => ({ api: vi.fn() }));
vi.mock('../services/api', () => ({ api: mocks.api }));

async function settle() { await act(async () => { await Promise.resolve(); await Promise.resolve(); }); }

afterEach(() => { vi.clearAllMocks(); });

describe('ConversationMemoryPanel', () => {
  it('shows the per-device memory switch and persists its override', async () => {
    mocks.api.mockImplementation(async (_base: string, path: string, init?: { method?: string; json?: unknown }) => {
      if (path.startsWith('/api/conversations/')) return { metadata: { use_memories: true, generate_memories: false } };
      if (path.startsWith('/api/memlib/settings/device') && !init?.method) {
        return { device_id: 'self', enabled: false, default_enabled: true, is_overridden: true };
      }
      if (path === '/api/memlib/settings/device' && init?.method === 'PUT') {
        return { device_id: 'self', enabled: true, default_enabled: true, is_overridden: true };
      }
      throw new Error(`unexpected path ${path}`);
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<ConversationMemoryPanel apiBaseUrl="http://backend" conversationId="conv-1" />); });
    await settle();

    const text = JSON.stringify(view.toJSON());
    expect(text).toContain('本设备记忆');
    expect(text).toContain('已覆盖本机默认值');
    const toggle = view.root.findByProps({ 'aria-label': '本设备启用记忆' });
    expect(toggle.props.checked).toBe(false);
    expect(toggle.props.disabled).toBe(false);

    await act(async () => { toggle.props.onChange({ target: { checked: true } }); });
    await settle();

    const put = mocks.api.mock.calls.find(([, path, init]) => path === '/api/memlib/settings/device' && (init as { method?: string })?.method === 'PUT');
    expect(put).toBeTruthy();
    expect((put![2] as { json: { device_id: string; enabled: boolean } }).json).toEqual({ device_id: 'self', enabled: true });
    expect(view.root.findByProps({ 'aria-label': '本设备启用记忆' }).props.checked).toBe(true);
    act(() => view.unmount());
  });

  it('rolls the device switch back when the save fails', async () => {
    mocks.api.mockImplementation(async (_base: string, path: string, init?: { method?: string }) => {
      if (path.startsWith('/api/conversations/')) return { metadata: {} };
      if (path.startsWith('/api/memlib/settings/device') && !init?.method) {
        return { device_id: 'self', enabled: true, default_enabled: true, is_overridden: false };
      }
      throw new Error('device store unavailable');
    });
    let view!: ReactTestRenderer;
    await act(async () => { view = create(<ConversationMemoryPanel apiBaseUrl="http://backend" conversationId="conv-1" />); });
    await settle();

    const toggle = view.root.findByProps({ 'aria-label': '本设备启用记忆' });
    await act(async () => { toggle.props.onChange({ target: { checked: false } }); });
    await settle();

    expect(view.root.findByProps({ 'aria-label': '本设备启用记忆' }).props.checked).toBe(true);
    expect(JSON.stringify(view.toJSON())).toContain('设备记忆设置保存失败');
    act(() => view.unmount());
  });
});