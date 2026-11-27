import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  clearGuidedTerminalDelivery,
  GUIDED_DELIVERY_TTL_MS,
  queueGuidedTerminalDelivery,
  registerGuidedTerminal,
} from './guidedTerminalDelivery';

describe('guided terminal delivery', () => {
  afterEach(() => {
    clearGuidedTerminalDelivery('workspace:tab');
    vi.restoreAllMocks();
  });

  it('queues by terminal identity until the PTY is ready, then writes in order', () => {
    const send = vi.fn();
    expect(queueGuidedTerminalDelivery('workspace:tab', 'one\r', 100)).toBe(true);
    expect(queueGuidedTerminalDelivery('workspace:tab', 'two\r', 100)).toBe(true);
    expect(send).not.toHaveBeenCalled();

    const unregister = registerGuidedTerminal('workspace:tab', send, 200);
    expect(send.mock.calls).toEqual([['one\r'], ['two\r']]);
    unregister();
  });

  it('expires commands after 15 seconds and ignores empty input', () => {
    const send = vi.fn();
    expect(queueGuidedTerminalDelivery('workspace:tab', 'stale\r', 100)).toBe(true);
    expect(queueGuidedTerminalDelivery('workspace:tab', '   ', 100)).toBe(false);
    const unregister = registerGuidedTerminal('workspace:tab', send, 100 + GUIDED_DELIVERY_TTL_MS);
    expect(send).not.toHaveBeenCalled();
    unregister();
  });

  it('sends immediately when the target PTY is already ready', () => {
    const send = vi.fn();
    const unregister = registerGuidedTerminal('workspace:tab', send);
    queueGuidedTerminalDelivery('workspace:tab', 'echo ready\r');
    expect(send).toHaveBeenCalledWith('echo ready\r');
    unregister();
  });
});
