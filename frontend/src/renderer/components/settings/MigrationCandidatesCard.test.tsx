// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import MigrationCandidatesCard from './MigrationCandidatesCard';

const sessions = [
  { key: 'a', title: 'Alpha 会话', workspace: 'C:/work/atlas', message_count: 10, preview: '导出失败', modified_at: '2026-11-28T10:00:00Z' },
  { key: 'b', title: 'Beta 会话', workspace: 'C:/work/other', message_count: 3, preview: 'slow export' },
];

function nodeText(node: unknown): string {
  if (node === null || node === undefined || node === false) return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(nodeText).join('');
  if (typeof node === 'object' && 'children' in node) return nodeText((node as { children: unknown }).children);
  return '';
}

describe('MigrationCandidatesCard', () => {
  it('renders workspace/device columns and the limit input', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<MigrationCandidatesCard sessions={sessions} checked={new Set(['a'])} onToggle={() => {}} limit={50} />);
    });
    const text = nodeText(view.toJSON());
    expect(text).toContain('工作区');
    expect(text).toContain('设备');
    expect(text).toContain('atlas');
    expect(text).toContain('本机');
    expect(text).toContain('10');
    expect(view.root.findByProps({ 'aria-label': '迁移候选显示条数' }).props.value).toBe(50);
  });

  it('filters by workspace and reports checkbox changes', async () => {
    const onToggle = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<MigrationCandidatesCard sessions={sessions} checked={new Set()} onToggle={onToggle} />);
    });
    await act(async () => {
      view.root.findByProps({ 'aria-label': '按工作区筛选' }).props.onChange({ target: { value: 'atlas' } });
    });
    expect(nodeText(view.toJSON())).toContain('Alpha 会话');
    expect(nodeText(view.toJSON())).not.toContain('Beta 会话');

    const checkbox = view.root.findByProps({ 'aria-label': '选择会话 Alpha 会话' });
    await act(async () => { checkbox.props.onChange({ target: { checked: true } }); });
    expect(onToggle).toHaveBeenCalledWith('a', true);
  });

  it('shows the empty filter state', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<MigrationCandidatesCard sessions={sessions} checked={new Set()} onToggle={() => {}} />);
    });
    await act(async () => {
      view.root.findByProps({ 'aria-label': '搜索迁移候选' }).props.onChange({ target: { value: 'zzz-none' } });
    });
    expect(nodeText(view.toJSON())).toContain('没有符合筛选条件的历史会话');
  });
});
