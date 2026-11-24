import { describe, expect, it } from 'vitest';
import {
  IDLE_PENDING_APPROVAL,
  IllegalApprovalTransition,
  PendingApproval,
  approvalWarningForRisk,
  beginPendingApproval,
  isPendingApproval,
  isSettledApproval,
  settlePendingComposer,
  type PendingApprovalSettlement,
} from './pendingApproval';

const request = {
  requestKey: 'approval:1',
  toolName: 'local_shell',
  callId: 'call-9',
  reason: '需要写入工作区外的文件',
};

const pending = beginPendingApproval(IDLE_PENDING_APPROVAL, request);

describe('pendingApproval state machine', () => {
  it('moves idle -> pending and refuses a second begin', () => {
    expect(pending).toEqual({ status: 'pending', request, settlement: null });
    expect(isPendingApproval(pending)).toBe(true);
    expect(isSettledApproval(pending)).toBe(false);
    expect(() => beginPendingApproval(pending, request)).toThrow(IllegalApprovalTransition);
  });

  it('maps every settlement to its status and preserves the request', () => {
    const cases: ReadonlyArray<readonly [PendingApprovalSettlement, string]> = [
      ['approved', 'approved'],
      ['denied', 'denied'],
      ['cancelled', 'cancelled'],
      ['expired', 'expired'],
    ];
    for (const [settlement, status] of cases) {
      const settled = settlePendingComposer(pending, settlement);
      expect(settled.status).toBe(status);
      expect(settled.settlement).toBe(settlement);
      expect(settled.request).toBe(request);
      expect(isPendingApproval(settled)).toBe(false);
      expect(isSettledApproval(settled)).toBe(true);
    }
  });

  it('is idempotent: repeated or conflicting settlements keep the first outcome', () => {
    const approved = settlePendingComposer(pending, 'approved');
    expect(settlePendingComposer(approved, 'denied')).toBe(approved);
    expect(settlePendingComposer(approved, 'cancelled')).toBe(approved);
    expect(settlePendingComposer(approved, 'expired')).toBe(approved);
    expect(approved.status).toBe('approved');
    expect(approved.settlement).toBe('approved');
  });

  it('refuses to settle idle and rejects settlements outside the vocabulary', () => {
    expect(() => settlePendingComposer(IDLE_PENDING_APPROVAL, 'approved')).toThrow(IllegalApprovalTransition);
    expect(() => settlePendingComposer(pending, 'maybe' as never)).toThrow(IllegalApprovalTransition);
  });

  it('requires stable request identities', () => {
    expect(() => beginPendingApproval(IDLE_PENDING_APPROVAL, { requestKey: ' ', toolName: 'shell' })).toThrow(TypeError);
    expect(() => beginPendingApproval(IDLE_PENDING_APPROVAL, { requestKey: 'key', toolName: '' })).toThrow(TypeError);
  });

  it('drives the same transitions through the PendingApproval controller', () => {
    const controller = new PendingApproval();
    expect(controller.status).toBe('idle');
    expect(controller.state).toBe(IDLE_PENDING_APPROVAL);

    controller.begin(request);
    expect(controller.status).toBe('pending');
    controller.settle('cancelled');
    expect(controller.status).toBe('cancelled');

    // A late approval after cancellation cannot rewrite the outcome.
    expect(controller.settle('approved')).toBe(controller.state);
    expect(controller.status).toBe('cancelled');
    expect(controller.cancel()).toBe(controller.state);
    expect(() => controller.begin(request)).toThrow(IllegalApprovalTransition);
  });

  it('expires through the controller without touching a second request', () => {
    const controller = new PendingApproval(pending);
    expect(controller.expire()).toEqual({ status: 'expired', request, settlement: 'expired' });
    expect(controller.expire().status).toBe('expired');
  });

  it('forces a warning for high and critical risk even without a description', () => {
    const high = approvalWarningForRisk('high');
    expect(high?.label).toBe('高风险');
    expect(high?.title).toContain('不可逆');
    expect(high?.detail).toContain('请确认目标');
    expect(approvalWarningForRisk('CRITICAL', '会修改系统凭据')).toMatchObject({
      label: '严重风险',
    });
    expect(approvalWarningForRisk('CRITICAL', '会修改系统凭据')?.detail).toContain('会修改系统凭据');
    expect(approvalWarningForRisk('medium')).toBeUndefined();
    expect(approvalWarningForRisk(undefined)).toBeUndefined();
  });
});