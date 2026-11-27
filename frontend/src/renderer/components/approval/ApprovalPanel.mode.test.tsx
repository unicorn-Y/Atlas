import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import { ApprovalPanel } from './ApprovalPanel';
import type { ApprovalPrompt } from './pendingApproval';

const approval: ApprovalPrompt = { requestKey: 'request-1', toolName: 'write_file', status: 'pending' };

describe('ApprovalPanel permission mode controls', () => {
  it('changes mode only from the explicit selector or checked remember option', () => {
    const change = vi.fn();
    let view!: ReactTestRenderer;
    act(() => {
      view = create(<ApprovalPanel approvals={[approval]} onAllow={() => undefined} onReject={() => undefined}
        permissionMode="ask_writes" onChangePermissionMode={change} />);
    });
    const selector = view.root.findByProps({ 'aria-label': '审批期间切换权限模式' });
    act(() => selector.props.onChange({ currentTarget: { value: 'read_only' } }));
    expect(change).toHaveBeenLastCalledWith('read_only', false);

    const remember = view.root.findByProps({ 'aria-label': '记住 Full Access' });
    act(() => remember.props.onChange({ currentTarget: { checked: true } }));
    expect(change).toHaveBeenLastCalledWith('full_access', true);
    act(() => remember.props.onChange({ currentTarget: { checked: false } }));
    expect(change).toHaveBeenCalledTimes(2);
  });
});
