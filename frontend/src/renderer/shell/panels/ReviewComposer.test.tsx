import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import ReviewComposer from './ReviewComposer';
import { emptyReviewQueue, type ReviewCommentDraft, type ReviewQueueState } from './reviewQueue';

const ITEM: ReviewCommentDraft = {
  id: '1', path: 'src/auth.ts', line: 12, side: 'new', code: 'return token', text: '这里要判空',
};

const callbacks = () => ({
  onAdd: vi.fn(), onRemove: vi.fn(), onClear: vi.fn(), onModeChange: vi.fn(),
  onPublishQueue: vi.fn(), onPublishNow: vi.fn(), onDismissError: vi.fn(),
});

function render(state: ReviewQueueState, overrides: { disabledReason?: string } = {}): { renderer: ReactTestRenderer; props: ReturnType<typeof callbacks> } {
  const props = callbacks();
  let renderer!: ReactTestRenderer;
  act(() => {
    renderer = create(<ReviewComposer state={state} disabledReason={overrides.disabledReason} {...props} />);
  });
  return { renderer, props };
}

function textOf(renderer: ReactTestRenderer): string {
  const flatten = (node: unknown): string => {
    if (node === null || node === undefined) return '';
    if (typeof node === 'string' || typeof node === 'number') return String(node);
    if (Array.isArray(node)) return node.map(flatten).join('');
    if (typeof node === 'object' && 'children' in node) return flatten((node as { children: unknown }).children);
    return '';
  };
  return flatten(renderer.toJSON());
}

function buttonByText(renderer: ReactTestRenderer, label: string) {
  return renderer.root.findAllByType('button').find((button) => button.children.includes(label));
}

describe('ReviewComposer', () => {
  it('disables submit on empty content and queues a typed comment', () => {
    const { renderer, props } = render({ ...emptyReviewQueue, mode: 'queue' });
    expect(renderer.root.findByProps({ 'data-review-submit': true }).props.disabled).toBe(true);

    const textarea = renderer.root.findByProps({ 'aria-label': '评审意见' });
    act(() => { textarea.props.onChange({ target: { value: '这里要判空' } }); });
    expect(buttonByText(renderer, '加入队列')!.props.disabled).toBe(false);

    act(() => { buttonByText(renderer, '加入队列')!.props.onClick(); });
    expect(props.onAdd).toHaveBeenCalledWith('这里要判空');
    // The local draft is cleared after queueing, so an empty queue disables it again.
    expect(renderer.root.findByProps({ 'data-review-submit': true }).props.disabled).toBe(true);
  });

  it('publishes the queued batch without requiring a new draft', () => {
    const { renderer, props } = render({ ...emptyReviewQueue, mode: 'queue', items: [ITEM] });
    expect(renderer.root.findByProps({ 'data-review-submit': true }).props.disabled).toBe(true);
    const publishQueue = renderer.root.findByProps({ 'aria-label': '发布队列（1）' });
    expect(publishQueue.props.disabled).toBe(false);
    act(() => { publishQueue.props.onClick(); });
    expect(props.onPublishQueue).toHaveBeenCalledTimes(1);
    expect(textOf(renderer)).toContain('这里要判空');
  });

  it('switches to immediate publish and sends the queue even with an empty draft', () => {
    const { renderer, props } = render({ ...emptyReviewQueue, mode: 'queue', items: [ITEM] });
    act(() => { buttonByText(renderer, '立即发布')!.props.onClick(); });
    expect(props.onModeChange).toHaveBeenCalledWith('publish');

    const immediate = render({ ...emptyReviewQueue, mode: 'publish', items: [ITEM] });
    const submit = immediate.renderer.root.findByProps({ 'data-review-submit': true });
    expect(submit.props.disabled).toBe(false);
    act(() => { submit.props.onClick(); });
    expect(immediate.props.onPublishNow).toHaveBeenCalledWith('');
  });

  it('disables every action while publishing and surfaces the reason', () => {
    const { renderer } = render({ ...emptyReviewQueue, mode: 'publish', items: [ITEM], phase: 'publishing' });
    const text = textOf(renderer);
    expect(text).toContain('正在发布评论…');
    for (const button of renderer.root.findAllByType('button')) expect(button.props.disabled).toBe(true);
  });

  it('shows the publish error as an alert and supports dismiss / retry', () => {
    const { renderer, props } = render({
      ...emptyReviewQueue, mode: 'publish', items: [ITEM], phase: 'error', error: '后端没响应',
    });
    expect(textOf(renderer)).toContain('后端没响应');
    act(() => { renderer.root.findByProps({ 'aria-label': '关闭评审错误' }).props.onClick(); });
    expect(props.onDismissError).toHaveBeenCalledTimes(1);
    act(() => { buttonByText(renderer, '重试发布')!.props.onClick(); });
    expect(props.onPublishQueue).toHaveBeenCalledTimes(1);
  });

  it('explains why review is unavailable instead of faking a publish', () => {
    const { renderer } = render({ ...emptyReviewQueue }, { disabledReason: '当前会话不支持评注。' });
    expect(textOf(renderer)).toContain('当前会话不支持评注。');
    expect(renderer.root.findByProps({ 'data-review-submit': true }).props.disabled).toBe(true);
  });
});