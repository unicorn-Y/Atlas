import { renderToStaticMarkup } from 'react-dom/server';
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import { ApprovalCard, type ApprovalCardProps } from './ApprovalCard';

const element = { closest: () => null } as unknown as Element;

const keydown = (key: string, overrides: Record<string, unknown> = {}) => ({
  key,
  defaultPrevented: false,
  target: element,
  ctrlKey: false,
  metaKey: false,
  altKey: false,
  shiftKey: false,
  repeat: false,
  keyCode: 0,
  nativeEvent: { isComposing: false },
  preventDefault: vi.fn(),
  stopPropagation: vi.fn(),
  ...overrides,
});

const baseProps: ApprovalCardProps = {
  requestKey: 'approval:7',
  title: '工具 local_shell 请求越权执行',
  description: '将写入工作区之外的系统目录。',
  warning: { label: '高风险', title: '会修改系统文件', detail: '第一段说明\n\n第二段说明' },
  subject: { name: 'Acme 工作区' },
  status: 'pending',
  onAllow: () => undefined,
  onReject: () => undefined,
};

const render = (overrides: Partial<ApprovalCardProps> = {}) => renderToStaticMarkup(<ApprovalCard {...baseProps} {...overrides} />);

describe('ApprovalCard', () => {
  it('renders the question, subject, warning paragraphs and pending actions', () => {
    const html = render();
    expect(html).toContain('data-approval-key="approval:7"');
    expect(html).toContain('data-approval-status="pending"');
    expect(html).toContain('工具 local_shell 请求越权执行');
    expect(html).toContain('将写入工作区之外的系统目录。');
    expect(html).toContain('Acme 工作区');
    expect(html).toContain('会修改系统文件');
    expect(html).toContain('第一段说明');
    expect(html).toContain('第二段说明');
    expect(html).toContain('允许一次');
    expect(html).toContain('拒绝');
    expect(html).not.toContain('始终允许');
    expect(html).not.toContain('disabled=""');
  });

  it('adds the persistent choice only when the caller can save it', () => {
    const html = render({ onAlways: () => undefined, allowLabel: '允许本次运行' });
    expect(html).toContain('始终允许');
    expect(html).toContain('允许本次运行');
  });

  it('shows the settled outcome and disables every action', () => {
    const html = render({ status: 'approved' });
    expect(html).toContain('data-approval-status="approved"');
    expect(html).toContain('已允许');
    expect(html.match(/disabled=""/g)).toHaveLength(2);
  });

  it('lifts allow, reject and always decisions through callbacks', () => {
    const onAllow = vi.fn();
    const onReject = vi.fn();
    const onAlways = vi.fn();
    let view!: ReactTestRenderer;
    act(() => {
      view = create(<ApprovalCard {...baseProps} onAllow={onAllow} onReject={onReject} onAlways={onAlways} />);
    });
    const button = (label: string) => view.root.find((node) => node.type === 'button' && node.children.join('') === label);

    act(() => { button('允许一次').props.onClick(); });
    expect(onAllow).toHaveBeenCalledTimes(1);
    act(() => { button('拒绝').props.onClick(); });
    expect(onReject).toHaveBeenCalledTimes(1);
    act(() => { button('始终允许').props.onClick(); });
    expect(onAlways).toHaveBeenCalledTimes(1);
  });

  it('maps Enter to allow and Escape to reject, ignoring modifiers and IME input', () => {
    const onAllow = vi.fn();
    const onReject = vi.fn();
    let view!: ReactTestRenderer;
    act(() => {
      view = create(<ApprovalCard {...baseProps} onAllow={onAllow} onReject={onReject} />);
    });
    const card = view.root.findByProps({ 'data-approval-key': 'approval:7' });

    const enter = keydown('Enter');
    act(() => { card.props.onKeyDown(enter); });
    expect(onAllow).toHaveBeenCalledTimes(1);
    expect(enter.preventDefault).toHaveBeenCalledTimes(1);

    const escape = keydown('Escape');
    act(() => { card.props.onKeyDown(escape); });
    expect(onReject).toHaveBeenCalledTimes(1);

    act(() => { card.props.onKeyDown(keydown('Enter', { shiftKey: true })); });
    act(() => { card.props.onKeyDown(keydown('Enter', { nativeEvent: { isComposing: true } })); });
    act(() => { card.props.onKeyDown(keydown('Enter', { keyCode: 229 })); });
    expect(onAllow).toHaveBeenCalledTimes(1);
  });

  it('ignores clicks and keys once the request is settled', () => {
    const onAllow = vi.fn();
    const onReject = vi.fn();
    let view!: ReactTestRenderer;
    act(() => {
      view = create(<ApprovalCard {...baseProps} status="cancelled" onAllow={onAllow} onReject={onReject} />);
    });
    const button = (label: string) => view.root.find((node) => node.type === 'button' && node.children.join('') === label);
    act(() => {
      button('允许一次').props.onClick();
      button('拒绝').props.onClick();
      view.root.findByProps({ 'data-approval-key': 'approval:7' }).props.onKeyDown(keydown('Enter'));
    });
    expect(onAllow).not.toHaveBeenCalled();
    expect(onReject).not.toHaveBeenCalled();
  });

  it('keeps details and no risk block when the caller supplies neither warning nor detail', () => {
    const html = render({ warning: undefined, subject: undefined, description: undefined, detail: 'write /etc/hosts' });
    expect(html).not.toContain('role="note"');
    expect(html).toContain('write /etc/hosts');
  });
});