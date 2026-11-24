// @vitest-environment happy-dom
import { act, create, type ReactTestRenderer } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ToolFailureDiagnosis, { parseToolDiagnosis, REQUEST_APPROVAL_EVENT, type SandboxEscalationRequest } from './ToolFailureDiagnosis';
import type { Step } from '../timeline';

const step = (result: string, extra: Partial<Step> = {}): Step => ({
  id: 'call-1', toolName: 'local_shell', category: 'shell', verb: '运行命令',
  state: 'failed', startedAt: '2026-11-21T00:00:00Z', output: '', result, ...extra,
});

const nested = JSON.stringify({
  error: 'write outside the workspace',
  sandbox_denied: true,
  sandbox_permissions: 'read-only',
  sandbox_diagnosis: {
    category: 'policy_denial',
    blocked_path: 'D:/Atlas/data/memory/事/Atlas.md',
    can_escalate: true,
    suggested_fix: 'retry this exact operation once with sandbox_permissions=workspace-write',
    detail: 'read-only sandbox cannot write outside the workspace',
    mode: 'read-only',
    escalation_target: 'workspace-write',
  },
});

let view: ReactTestRenderer | undefined;
afterEach(() => { if (view) act(() => view!.unmount()); view = undefined; vi.restoreAllMocks(); });

describe('parseToolDiagnosis', () => {
  it('reads the nested sandbox_diagnosis payload emitted by tool_node.py', () => {
    expect(parseToolDiagnosis(nested)).toEqual({
      category: 'policy_denial',
      blockedPath: 'D:/Atlas/data/memory/事/Atlas.md',
      canEscalate: true,
      escalationTarget: 'workspace-write',
      detail: 'read-only sandbox cannot write outside the workspace',
      suggestedFix: 'retry this exact operation once with sandbox_permissions=workspace-write',
      mode: 'read-only',
    });
  });

  it('reads a flattened refusal and keeps an unknown category readable', () => {
    const flattened = JSON.stringify({
      sandbox_denied: true, category: 'acl_prep_failure', blocked_path: 'D:/Atlas/.tmp',
      can_escalate: false, detail: 'ACL grants could not be prepared', sandbox_permissions: 'workspace-write',
    });
    expect(parseToolDiagnosis(flattened)).toMatchObject({
      category: 'acl_prep_failure', blockedPath: 'D:/Atlas/.tmp', canEscalate: false, mode: 'workspace-write',
    });
    expect(parseToolDiagnosis('', '沙箱策略拒绝写入')).toMatchObject({ category: 'policy_denial', canEscalate: false });
    expect(parseToolDiagnosis('plain failure', 'connection reset')).toBeNull();
  });
});

describe('ToolFailureDiagnosis card', () => {
  it('shows category, blocked path, readable reason and requests approval through the documented event', () => {
    const received: SandboxEscalationRequest[] = [];
    const listener = (event: Event) => received.push((event as CustomEvent<SandboxEscalationRequest>).detail);
    window.addEventListener(REQUEST_APPROVAL_EVENT, listener);
    act(() => { view = create(<ToolFailureDiagnosis step={step(nested)} runId="run-7" />); });
    const text = view!.root.findAllByType('section')[0];
    expect(text.props['aria-label']).toBe('工具失败诊断');
    const markup = JSON.stringify(view!.toJSON());
    expect(markup).toContain('沙箱策略拒绝');
    expect(markup).toContain('D:/Atlas/data/memory/事/Atlas.md');
    expect(markup).toContain('read-only sandbox cannot write outside the workspace');
    expect(markup).toContain('workspace-write');

    const button = view!.root.findAllByType('button').find((item) => item.children.join('').includes('申请授权重试'))!;
    act(() => button.props.onClick());
    expect(received).toEqual([expect.objectContaining({
      kind: 'sandbox-escalation',
      category: 'policy_denial',
      blockedPath: 'D:/Atlas/data/memory/事/Atlas.md',
      escalationTarget: 'workspace-write',
      toolName: 'local_shell',
      toolCallId: 'call-1',
      runId: 'run-7',
    })]);
    expect(JSON.stringify(view!.toJSON())).toContain('已发出授权申请');
    window.removeEventListener(REQUEST_APPROVAL_EVENT, listener);
  });

  it('explains non-escalatable failures without offering a retry', () => {
    const flattened = JSON.stringify({ sandbox_denied: true, category: 'acl_prep_failure', can_escalate: false, detail: 'ACL grants could not be prepared' });
    act(() => { view = create(<ToolFailureDiagnosis step={step(flattened)} />); });
    const buttons = view!.root.findAllByType('button');
    expect(buttons.some((item) => item.children.join('').includes('申请授权重试'))).toBe(false);
    expect(JSON.stringify(view!.toJSON())).toContain('沙箱权限准备失败');
  });

  it('renders nothing for ordinary tool errors', () => {
    act(() => { view = create(<ToolFailureDiagnosis step={step('{"error":"ENOENT"}')} />); });
    expect(view!.toJSON()).toBeNull();
  });
});