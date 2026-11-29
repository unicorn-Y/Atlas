// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import ConversationShareDialog from './ConversationShareDialog';
import { buildShareTurns } from './turnSelection';

const turns = buildShareTurns([
  { role: 'user', content: '第一个问题' },
  { role: 'assistant', content: '第一个回答' },
  { role: 'user', content: '第二个问题' },
  { role: 'assistant', content: '第二个回答' },
]);

describe('ConversationShareDialog', () => {
  it('defaults to all turns and submits selected ids plus permission/retention', async () => {
    const onCreate = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ConversationShareDialog open turns={turns} onClose={() => {}} onCreate={onCreate} />);
    });
    const turn2 = view.root.findByProps({ 'data-share-turn': '2' }).findByType('input');
    await act(async () => { turn2.props.onChange(); });

    await act(async () => { view.root.findByProps({ 'aria-label': '分享保留时间' }).props.onChange({ target: { value: '90' } }); });
    await act(async () => { view.root.findByProps({ 'data-share-create': true }).props.onClick(); });

    expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({
      turnIds: ['1'],
      permission: 'link-view',
      retentionDays: 90,
      includeTools: true,
      includeThinking: false,
    }));
  });

  it('supports range selection and blocks an empty selection', async () => {
    const onCreate = vi.fn();
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ConversationShareDialog open turns={turns} onClose={() => {}} onCreate={onCreate} />);
    });
    await act(async () => { view.root.findByProps({ 'aria-label': '起始轮次' }).props.onChange({ target: { value: '2' } }); });
    await act(async () => { view.root.findByProps({ 'aria-label': '结束轮次' }).props.onChange({ target: { value: '2' } }); });
    const apply = view.root.findAll((node) => node.type === 'button' && node.children.some((child) => typeof child === 'string' && child.includes('应用区间')))[0];
    await act(async () => { apply.props.onClick(); });
    await act(async () => { view.root.findByProps({ 'data-share-create': true }).props.onClick(); });
    expect(onCreate).toHaveBeenCalledWith(expect.objectContaining({ turnIds: ['2'] }));

    const clear = view.root.findAll((node) => node.type === 'button' && node.children.some((child) => typeof child === 'string' && child.includes('全不选')))[0];
    await act(async () => { clear.props.onClick(); });
    expect(view.root.findByProps({ 'data-share-create': true }).props.disabled).toBe(true);
  });

  it('renders permission options and an error', async () => {
    let view!: ReactTestRenderer;
    await act(async () => {
      view = create(<ConversationShareDialog open turns={turns} onClose={() => {}} onCreate={() => {}} error="创建失败" />);
    });
    expect(view.root.findAll((node) => node.type === 'input' && node.props.name === 'share-permission')).toHaveLength(3);
    expect(view.root.findByProps({ role: 'alert' }).children.join('')).toContain('创建失败');
  });
});
