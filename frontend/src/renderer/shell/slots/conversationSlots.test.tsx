// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  ConversationSlotOutlet, conversationSlots, registerConversationSlot, unregisterConversationSlots,
} from './conversationSlots';
import { cleanup, mount } from '../../components/primitives/testUtils';

afterEach(() => {
  conversationSlots.clear();
  cleanup();
  vi.restoreAllMocks();
});

describe('ConversationSlotOutlet', () => {
  it('renders nothing until an extension registers a seat', () => {
    const { container } = mount(<ConversationSlotOutlet conversationId="c1" apiBaseUrl="http://x" connected />);
    expect(container.firstElementChild).toBeNull();
  });

  it('renders registered seats with the conversation context and cleans up by owner', () => {
    const disposeWidget = registerConversationSlot('ext.widget', {
      id: 'widget',
      label: '小部件',
      order: 20,
      render: (context) => <p data-widget>{context.conversationId}:{String(context.connected)}</p>,
    });
    const disposeFirst = registerConversationSlot('ext.first', {
      id: 'first',
      label: '第一',
      order: 10,
      render: () => <p data-first />,
    });
    const { container } = mount(<ConversationSlotOutlet conversationId="conv-9" apiBaseUrl="http://x" connected />);
    expect([...container.querySelectorAll('p')].map((node) => (node.hasAttribute('data-first') ? 'first' : 'widget')))
      .toEqual(['first', 'widget']);
    expect(container.textContent).toContain('conv-9:true');
    expect(container.querySelector('[data-slot-outlet]')!.getAttribute('aria-label')).toBe('对话流扩展插槽');

    act(() => { disposeWidget(); disposeFirst(); });
    expect(container.firstElementChild).toBeNull();
  });

  it('isolates a crashing seat and still renders the healthy one', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    registerConversationSlot('ext.good', { id: 'good', label: '好卡', render: () => <p>健康</p> });
    registerConversationSlot('ext.bad', { id: 'bad', label: '坏卡', render: () => { throw new Error('card exploded'); } });
    const { container } = mount(<ConversationSlotOutlet conversationId="c" apiBaseUrl="http://x" connected={false} />);
    expect(container.textContent).toContain('健康');
    const error = container.querySelector('[data-slot-error="坏卡"]')!;
    expect(error.textContent).toContain('card exploded');
  });

  it('refuses a second owner and can drop every seat of an owner at once', () => {
    registerConversationSlot('ext.a', { id: 'seat', label: 'A', render: () => <p>A</p> });
    expect(() => registerConversationSlot('ext.b', { id: 'seat', label: 'B', render: () => <p>B</p> }))
      .toThrow(/already owned by "ext.a"/);
    registerConversationSlot('ext.a', { id: 'seat-2', label: 'A2', render: () => <p>A2</p> });
    expect(unregisterConversationSlots('ext.a')).toBe(2);
    expect(conversationSlots.snapshot()).toHaveLength(0);
  });
});