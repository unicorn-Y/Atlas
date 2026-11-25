// @vitest-environment happy-dom
import type { ComponentProps } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Inspector from './Inspector';
import { cleanup, mount } from '../components/primitives/testUtils';

const noop = vi.fn();

function inspectorProps(tab: string): ComponentProps<typeof Inspector> {
  return {
    tab, onTab: noop, onClose: noop, canvasEvents: [], artifacts: [], modelName: 'test',
    tools: [], skills: [], activeSkills: [], capabilities: [], apiBaseUrl: 'http://127.0.0.1:8876', connected: false,
    onToast: noop, workspace: null, onChooseWorkspace: noop, browserUrl: '', onBrowserUrl: noop,
    browserSuggestions: [], onPick: noop, terminalCommand: null, onSendToAtlas: noop, onPreview: noop,
    conversationId: 'session-inspector', worktree: null, onWorktreeChanged: noop, onAsk: noop, username: 'Ada',
  };
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('Inspector session inspector tab', () => {
  it('renders the session inspector with usage, timeline, and history views', () => {
    const { container } = mount(<Inspector {...inspectorProps('history')} />);
    expect(container.querySelector('[data-session-inspector]')).not.toBeNull();
    expect(container.querySelector('[aria-label="会话检查器"]')).not.toBeNull();
    expect(container.textContent).toContain('轮次 / 步骤');
    expect(container.textContent).toContain('消息 / 事件');
    expect(container.textContent).toContain('会话轨迹');
    expect(container.textContent).toContain('历史消息');
    expect(container.querySelector('[data-session-timeline]')).not.toBeNull();
  });

  it('opens the session inspector from the tab overview', () => {
    const { container } = mount(<Inspector {...inspectorProps('tabs')} />);
    const card = [...container.querySelectorAll('button')].find((node) => node.textContent?.startsWith('会话检查'));
    expect(card).not.toBeNull();
    (card as HTMLButtonElement).click();
    expect(noop).toHaveBeenCalledWith('history');
  });
});