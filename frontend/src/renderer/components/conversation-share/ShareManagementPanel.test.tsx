// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import ShareManagementPanel from './ShareManagementPanel';
import type { ShareSummary } from './shareManagement';

const NOW = Date.parse('2026-11-29T12:00:00Z');
const shares: ShareSummary[] = [
  { id: 's1', title: '有效分享', conversation_id: 'c1', url: 'https://atlas.example/api/shared/t1', created_at: '2026-11-29T10:00:00Z', expires_at: '2026-12-02T12:00:00Z', password_protected: true },
  { id: 's2', title: '过期分享', conversation_id: 'c2', created_at: '2026-11-20T10:00:00Z', expires_at: '2026-11-21T10:00:00Z' },
];

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('ShareManagementPanel', () => {
  it('renders status, remaining time and copy/restore actions', async () => {
    const onCopy = vi.fn();
    const onRestore = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ShareManagementPanel shares={shares} now={NOW} onCopy={onCopy} onRestore={onRestore} />);
    });
    const text = nodeText(view.toJSON());
    expect(text).toContain('有效分享');
    expect(text).toContain('有效');
    expect(text).toContain('还剩 3 天');
    expect(text).toContain('口令');
    expect(text).toContain('过期分享');
    expect(text).toContain('已过期');

    const copy = view.root.findAll((node) => node.type === 'button' && nodeText(node.children).includes('复制链接'))[0];
    await act(async () => { copy.props.onClick(); });
    expect(onCopy).toHaveBeenCalledWith('https://atlas.example/api/shared/t1');

    const restore = view.root.findAll((node) => node.type === 'button' && nodeText(node.children).includes('重新分享'))[0];
    await act(async () => { restore.props.onClick(); });
    expect(onRestore).toHaveBeenCalledWith(expect.objectContaining({ conversation_id: 'c2', title: '过期分享' }));
  });

  it('filters by status tab', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ShareManagementPanel shares={shares} now={NOW} />);
    });
    const activeTab = view.root.findAll((node) => node.type === 'button' && node.props.role === 'tab' && nodeText(node.children) === '已过期')[0];
    await act(async () => { activeTab.props.onClick(); });
    const text = nodeText(view.toJSON());
    expect(text).toContain('过期分享');
    expect(text).not.toContain('有效分享');
  });
});
