import type { ComponentProps } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../types/runtime';
import Inspector from './Inspector';
import { registerInspectorTab } from './inspectorTabs';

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

function stubBrowser() {
  vi.stubGlobal('window', { innerWidth: 1200 });
  vi.stubGlobal('localStorage', { getItem: () => null });
}

describe('inspector extension rendering', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('renders a contributed tab with conversation context and exposes dock controls', () => {
    stubBrowser();
    const dispose = registerInspectorTab({ id: 'parity:metrics', label: 'Metrics', render: ({ conversationId }) => <section>Metrics for {conversationId}</section> });
    try {
      const html = renderToStaticMarkup(<Inspector {...inspectorProps('parity:metrics')} />);
      expect(html).toContain('Metrics for session-a');
      expect(html).toContain('拆分任务面板');
      expect(html).toContain('浮动任务面板');
      expect(html).toContain('role="separator"');
    } finally { dispose(); }
  });

  it('publishes the new trajectory and plan tabs with token slot attributes', () => {
    stubBrowser();
    const html = renderToStaticMarkup(<Inspector {...inspectorProps('trajectory')} />);
    expect(html).toContain('data-atlas-inspector');
    expect(html).toContain('data-inspector-slot="trajectory"');
    expect(html).toContain('--inspector-accent');
    expect(html).toContain('>轨迹<');
    expect(html).toContain('>计划目标<');
    expect(html).toContain('这次还没有执行轨迹');
  });

  it('renders per-turn trajectory rows from real run events', () => {
    stubBrowser();
    const events: AgentEvent[] = [{
      id: 'e1', runId: 'run-1', sequence: 1, type: 'tool.started', timestamp: '2026-11-21T10:00:02.000Z',
      data: { tool_call_id: 'call-1', name: 'write_file', arguments: { path: 'src/auth.ts', line: 7 } },
    }, {
      id: 'e2', runId: 'run-1', sequence: 2, type: 'tool.completed', timestamp: '2026-11-21T10:00:05.000Z',
      data: { tool_call_id: 'call-1', name: 'write_file', result: 'saved' },
    }];
    const html = renderToStaticMarkup(<Inspector {...inspectorProps('trajectory')}
      run={{ id: 'run-1', conversationId: 'session-a', title: 't', status: 'completed', phase: 'final', startedAt: '2026-11-21T10:00:00.000Z', updatedAt: '2026-11-21T10:00:06.000Z', lastEventSequence: 2, events }} />);
    expect(html).toContain('第 1 轮');
    expect(html).toContain('完成工具 · write_file');
    expect(html).toContain('耗时 3 秒');
    expect(html).toContain('定位文件');
    expect(html).toContain('定位到聊天轮次');
  });
});