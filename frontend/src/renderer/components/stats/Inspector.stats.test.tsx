import type { ComponentProps } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import Inspector from '../../shell/Inspector';

describe('Inspector stats integration', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('renders the stats tab as an empty-state view with no session data', () => {
    vi.stubGlobal('window', { innerWidth: 1200 });
    vi.stubGlobal('localStorage', { getItem: () => null });
    const noop = vi.fn();
    const props: ComponentProps<typeof Inspector> = {
      tab: 'stats', onTab: noop, onClose: noop, canvasEvents: [], artifacts: [], modelName: 'test',
      tools: [], skills: [], activeSkills: [], capabilities: [], apiBaseUrl: 'http://127.0.0.1:8876', connected: false,
      onToast: noop, workspace: null, onChooseWorkspace: noop, browserUrl: '', onBrowserUrl: noop,
      browserSuggestions: [], onPick: noop, terminalCommand: null, onSendToAtlas: noop, onPreview: noop,
      conversationId: 'stats-session', worktree: null, onWorktreeChanged: noop, onAsk: noop,
    };
    const html = renderToStaticMarkup(<Inspector {...props} />);
    expect(html).toContain('统计');
    expect(html).toContain('还没有可统计的数据');
  });
});