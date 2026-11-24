import { renderToStaticMarkup } from 'react-dom/server';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import { ApprovalPanel } from './ApprovalPanel';
import type { ApprovalPrompt } from './pendingApproval';

const approvals: readonly ApprovalPrompt[] = [
  {
    requestKey: 'approval:1',
    toolName: 'local_shell',
    title: '工具 local_shell 请求越权执行',
    description: '写入工作区之外。',
    status: 'pending',
  },
  {
    requestKey: 'approval:2',
    toolName: 'files_write',
    reason: '用户要求覆盖配置',
    status: 'approved',
  },
];

const render = (items: readonly ApprovalPrompt[] = approvals, emptyLabel?: string | null) => renderToStaticMarkup(
  <ApprovalPanel approvals={items} onAllow={() => undefined} onReject={() => undefined} emptyLabel={emptyLabel} />,
);

describe('ApprovalPanel', () => {
  it('stacks one card per request and shows the count', () => {
    const html = render();
    expect(html).toContain('data-approval-panel');
    expect(html).toContain('待审批操作');
    expect(html).toContain('2 项');
    expect(html).toContain('data-approval-key="approval:1"');
    expect(html).toContain('data-approval-key="approval:2"');
    expect(html).toContain('写入工作区之外。');
    // Missing title falls back to the tool name; settled status still renders.
    expect(html).toContain('工具 files_write 请求越权执行');
    expect(html).toContain('已允许');
  });

  it('renders an empty state, or nothing when the caller opts out', () => {
    expect(render([])).toContain('没有待审批的操作');
    expect(render([], '当前没有需要确认的操作')).toContain('当前没有需要确认的操作');
    expect(render([], null)).toBe('');
  });

  it('routes allow and reject callbacks with the request identity', () => {
    const onAllow = vi.fn();
    const onReject = vi.fn();
    const onAlways = vi.fn();
    const answerable = approvals.map((approval) => ({ ...approval, status: 'pending' as const }));
    let view!: ReactTestRenderer;
    act(() => {
      view = create(<ApprovalPanel approvals={answerable} onAllow={onAllow} onReject={onReject} onAlways={onAlways} />);
    });
    const buttons = (label: string) => view.root.findAll((node) => node.type === 'button' && node.children.join('') === label);

    act(() => { buttons('允许一次')[1].props.onClick(); });
    expect(onAllow).toHaveBeenCalledWith('approval:2');
    act(() => { buttons('拒绝')[0].props.onClick(); });
    expect(onReject).toHaveBeenCalledWith('approval:1');
    act(() => { buttons('始终允许')[0].props.onClick(); });
    expect(onAlways).toHaveBeenCalledWith('approval:1');
  });

  it('omits the persistent choice when the caller cannot save one', () => {
    const html = renderToStaticMarkup(<ApprovalPanel approvals={approvals} onAllow={() => undefined} onReject={() => undefined} />);
    expect(html).not.toContain('始终允许');
  });
});