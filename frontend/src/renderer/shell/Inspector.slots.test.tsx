// @vitest-environment happy-dom
import type { ComponentProps } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Inspector from './Inspector';
import { registerInspectorTabScoped } from './inspectorTabs';
import { cleanup, click, mount } from '../components/primitives/testUtils';

const noop = vi.fn();

function inspectorProps(tab: string): ComponentProps<typeof Inspector> {
  return {
    tab, onTab: noop, onClose: noop, canvasEvents: [], artifacts: [], modelName: 'test',
    tools: [], skills: [], activeSkills: [], capabilities: [], apiBaseUrl: 'http://127.0.0.1:8876', connected: false,
    onToast: noop, workspace: null, onChooseWorkspace: noop, browserUrl: '', onBrowserUrl: noop,
    browserSuggestions: [], onPick: noop, terminalCommand: null, onSendToAtlas: noop, onPreview: noop,
    conversationId: 'session-a', worktree: null, onWorktreeChanged: noop, onAsk: noop,
  };
}

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('Inspector extension slot boundary', () => {
  it('contains a crashing extension panel and offers 重载插槽 without blanking the Inspector', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const dispose = registerInspectorTabScoped('ext.crash', {
      id: 'extension:crash', label: '崩溃面板',
      render: () => { throw new Error('panel exploded'); },
    });
    try {
      const { container } = mount(<Inspector {...inspectorProps('extension:crash')} />);
      const card = container.querySelector('[data-slot-error="崩溃面板"]')!;
      expect(card).not.toBeNull();
      expect(card.textContent).toContain('panel exploded');
      expect(card.textContent).toContain('重载插槽');
      // The Inspector shell and tab strip survive the crashed panel.
      expect(container.textContent).toContain('任务概览');
      expect(container.querySelector('[aria-label="收起任务面板"]')).not.toBeNull();
    } finally { dispose(); }
  });

  it('recovers the slot after 重载插槽 remounts it', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    let recovered = false;
    const dispose = registerInspectorTabScoped('ext.recover', {
      id: 'extension:recover', label: '恢复面板',
      render: () => {
        if (!recovered) throw new Error('first render dies');
        return <p data-recovered>第二次渲染成功</p>;
      },
    });
    try {
      const { container } = mount(<Inspector {...inspectorProps('extension:recover')} />);
      expect(container.querySelector('[role="alert"]')).not.toBeNull();
      const reload = [...container.querySelectorAll('button')].find((node) => node.textContent?.includes('重载插槽'))!;
      recovered = true;
      click(reload);
      expect(container.querySelector('[data-recovered]')?.textContent).toBe('第二次渲染成功');
      expect(container.querySelector('[data-slot-error]')).toBeNull();
    } finally { dispose(); }
  });

  it('isolates a crashing extension from the dock controls', () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    const dispose = registerInspectorTabScoped('ext.split', {
      id: 'extension:split', label: '分屏崩溃',
      render: () => { throw new Error('split exploded'); },
    });
    try {
      const { container } = mount(<Inspector {...inspectorProps('extension:split')} />);
      // The crash card is scoped to the panel; the header still offers dock controls.
      expect(container.querySelector('[data-slot-error="分屏崩溃"]')).not.toBeNull();
      expect(container.querySelector('[aria-label="拆分任务面板"]')).not.toBeNull();
    } finally { dispose(); }
  });
});