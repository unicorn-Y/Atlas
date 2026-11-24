// @vitest-environment happy-dom
import { describe, expect, it, vi } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import type { ConversationSummary } from '@atlas/backend-adapter';
import Sidebar, { type SidebarProps } from './Sidebar';
import { TooltipProvider } from '../ui/Tooltip';

const conversation = (patch: Partial<ConversationSummary>): ConversationSummary => ({ id: 'c1', title: '会话', ...patch });

function props(patch: Partial<SidebarProps> = {}): SidebarProps {
  return {
    view: 'chat', onGo: vi.fn(), mini: false, onToggleMini: vi.fn(), zoom: 'default', onZoomChange: vi.fn(),
    userPages: [], selectedUserPageId: '', onSelectUserPage: vi.fn(), onCreateUserPage: vi.fn(), onRenameUserPage: vi.fn(),
    onDeleteUserPage: vi.fn(), onMoveUserPage: vi.fn(),
    conversations: [conversation({ id: 'c1', workspace: 'D:/Atlas' }), conversation({ id: 'c2', workspace: 'D:/Other' })],
    conversationsLoading: false, activeConversationId: 'c1', loadingConversationId: null,
    onOpenConversation: vi.fn(), onNewTask: vi.fn(), creating: false, onSearch: vi.fn(),
    username: 'User', subtitle: 'connected', theme: 'light', onToggleTheme: vi.fn(), onSettings: vi.fn(),
    pinned: [], archived: [], unread: [], running: [],
    onRename: vi.fn(), onDelete: vi.fn(), onDeleteMany: async () => [], onDeletedMany: vi.fn(),
    onTogglePinned: vi.fn(), onToggleArchived: vi.fn(), onExport: vi.fn(), onDuplicate: vi.fn(),
    ...patch,
  };
}

describe('Sidebar workspace surface', () => {
  it('shows the working directory, permission and sandbox badges plus the active-task bar', () => {
    const html = renderToStaticMarkup(<TooltipProvider><Sidebar {...props({ workspacePath: 'D:\\Atlas', permissionLabel: '完全访问', sandboxLabel: 'Docker 沙箱', onChooseWorkspace: vi.fn() })} /></TooltipProvider>);
    expect(html).toContain('当前工作目录：D:\\Atlas');
    expect(html).toContain('权限模式：完全访问');
    expect(html).toContain('沙箱：Docker 沙箱');
    expect(html).toContain('切换工作区');
    expect(html).toContain('全局活跃任务');
  });

  it('degrades the switcher to a read-only label when no workspace callback is available', () => {
    const html = renderToStaticMarkup(<TooltipProvider><Sidebar {...props({ workspacePath: 'D:/Atlas', permissionLabel: '完全访问' })} /></TooltipProvider>);
    expect(html).toContain('工作区切换不可用，只读展示');
    expect(html).not.toContain('切换工作区');
  });

  it('keeps the search box and the status/workspace filter control reachable', () => {
    const html = renderToStaticMarkup(<TooltipProvider><Sidebar {...props()} /></TooltipProvider>);
    expect(html).toContain('搜索会话');
    expect(html).toContain('筛选和分组');
  });
});