// @vitest-environment happy-dom
import { act } from 'react';
import { describe, expect, it, vi, afterEach } from 'vitest';
import ConversationHost from './ConversationHost';
import { conversationSurfaceState, floatingConversationState } from './conversationHostState';
import { cleanup, click, mount } from '../components/primitives/testUtils';

const children = <div data-conversation-main><span>conversation body</span><div data-conversation-dock>composer</div></div>;
const props = { owner: 'task-1', title: 'Plan the release', onStateChange: vi.fn() };

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('ConversationHost', () => {
  it('keeps the normal docked layout unchanged', () => {
    const { container } = mount(<ConversationHost {...props} state={null}>{children}</ConversationHost>);
    expect(container.querySelector('[data-conversation-host="docked"]')).not.toBeNull();
    expect(container.textContent).toContain('conversation body');
    expect(container.querySelector('[data-conversation-dock]')).not.toBeNull();
  });

  it('offers full-width conversation controls and returns to docked', () => {
    const onStateChange = vi.fn();
    const { container } = mount(<ConversationHost {...props} state={conversationSurfaceState()} onStateChange={onStateChange}>{children}</ConversationHost>);
    expect(container.querySelector('[data-conversation-host="conversation"]')).not.toBeNull();
    expect(container.textContent).toContain('全宽对话');
    click(container.querySelector('[aria-label="缩为浮动输入条"]')!);
    expect(onStateChange).toHaveBeenCalledWith(floatingConversationState('collapsed'));
    click(container.querySelector('[aria-label="停靠对话"]')!);
    expect(onStateChange).toHaveBeenCalledWith(null);
  });

  it('moves between expanded, collapsed and minimized floating states', () => {
    const onStateChange = vi.fn();
    const { container, root } = mount(<ConversationHost {...props} state={floatingConversationState('expanded')} onStateChange={onStateChange}>{children}</ConversationHost>);
    expect(container.querySelector('[data-floating="expanded"]')).not.toBeNull();
    click(container.querySelector('[aria-label="收起为输入条"]')!);
    expect(onStateChange).toHaveBeenCalledWith(floatingConversationState('collapsed'));
    click(container.querySelector('[aria-label="最小化对话浮窗"]')!);
    expect(onStateChange).toHaveBeenCalledWith(floatingConversationState('minimized'));
    click(container.querySelector('[aria-label="全宽对话"]')!);
    expect(onStateChange).toHaveBeenCalledWith(conversationSurfaceState());

    rerender(root, floatingConversationState('collapsed'), onStateChange);
    expect(container.querySelector('[data-floating="collapsed"]')).not.toBeNull();
    click(container.querySelector('[aria-label="展开对话浮窗"]')!);
    expect(onStateChange).toHaveBeenCalledWith(floatingConversationState('expanded'));

    rerender(root, floatingConversationState('minimized'), onStateChange);
    click(container.querySelector('[aria-label="恢复对话浮窗"]')!);
    expect(onStateChange).toHaveBeenCalledWith(floatingConversationState('collapsed'));
  });
});

function rerender(root: ReturnType<typeof mount>['root'], state: ReturnType<typeof floatingConversationState>, onStateChange: (next: ReturnType<typeof floatingConversationState> | null) => void) {
  act(() => root.render(<ConversationHost {...props} state={state} onStateChange={onStateChange}>{children}</ConversationHost>));
}
