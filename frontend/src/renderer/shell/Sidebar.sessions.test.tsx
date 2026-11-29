// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationSummary } from '@atlas/backend-adapter';
import Sidebar, { CUSTOM_GROUP_COLORS, type SidebarProps } from './Sidebar';
import { TooltipProvider } from '../ui/Tooltip';
import { cleanup, click, mount } from '../components/primitives/testUtils';
import {
  computeVirtualEntryWindow, effectiveGroupLimit, groupArchivedByWorkspace, nextGroupLimit,
  readSessionScroll, rememberSessionScroll, shouldVirtualizeSessionList, SESSION_GROUP_PAGE_SIZE, SESSION_ROW_HEIGHT,
} from './sidebar/sessionListWindow';

const conversation = (patch: Partial<ConversationSummary>): ConversationSummary => ({ id: 'c1', title: '会话', updated_at: '2026-11-28T10:00:00Z', ...patch });

function props(patch: Partial<SidebarProps> = {}): SidebarProps {
  return {
    view: 'chat', onGo: vi.fn(), mini: false, onToggleMini: vi.fn(), zoom: 'default', onZoomChange: vi.fn(),
    userPages: [], selectedUserPageId: '', onSelectUserPage: vi.fn(), onCreateUserPage: vi.fn(), onRenameUserPage: vi.fn(),
    onDeleteUserPage: vi.fn(), onMoveUserPage: vi.fn(),
    conversations: [], conversationsLoading: false, activeConversationId: '', loadingConversationId: null,
    onOpenConversation: vi.fn(), onNewTask: vi.fn(), creating: false, onSearch: vi.fn(),
    username: 'User', subtitle: 'connected', theme: 'light', onToggleTheme: vi.fn(), onSettings: vi.fn(),
    pinned: [], archived: [], unread: [], running: [],
    onRename: vi.fn(), onDelete: vi.fn(), onDeleteMany: async () => [], onDeletedMany: vi.fn(),
    onTogglePinned: vi.fn(), onToggleArchived: vi.fn(), onExport: vi.fn(), onDuplicate: vi.fn(),
    ...patch,
  };
}

const render = (patch: Partial<SidebarProps> = {}) => mount(<TooltipProvider><Sidebar {...props(patch)} /></TooltipProvider>);

beforeEach(() => {
  localStorage.clear();
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('offline')));
});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

describe('sidebar history window helpers', () => {
  it('only virtualizes long session lists and windows rows around the viewport', () => {
    expect(shouldVirtualizeSessionList(80)).toBe(false);
    expect(shouldVirtualizeSessionList(81)).toBe(true);
    const heights = Array.from({ length: 200 }, () => SESSION_ROW_HEIGHT);
    const window = computeVirtualEntryWindow(heights, 1600, 320);
    expect(window.start).toBeGreaterThan(30);
    expect(window.end).toBeLessThan(80);
    expect(window.end - window.start).toBeLessThan(60);
    expect(window.topSpacer).toBeGreaterThan(0);
    expect(window.bottomSpacer).toBeGreaterThan(0);
  });

  it('expands a group one page at a time and keeps the active session visible', () => {
    expect(nextGroupLimit(SESSION_GROUP_PAGE_SIZE, 12)).toBe(10);
    expect(nextGroupLimit(10, 12)).toBe(12);
    expect(effectiveGroupLimit(12, 5, 7)).toBe(8);
    expect(effectiveGroupLimit(12, 5, 7, true)).toBe(12);
  });

  it('groups archived sessions by workspace in a stable order', () => {
    const groups = groupArchivedByWorkspace([
      { id: 'a', workspace: 'D:/B' }, { id: 'b', workspace: 'D:/A' }, { id: 'c', workspace: 'D:/A' },
    ], (item) => item.workspace);
    expect(groups.map((group) => [group.label, group.items.length])).toEqual([['D:/A', 2], ['D:/B', 1]]);
  });

  it('remembers the history scroll offset across a remount', () => {
    rememberSessionScroll(240, 'test-scroll');
    expect(readSessionScroll('test-scroll')).toBe(240);
  });
});

describe('sidebar session list behaviour', () => {
  it('renders one page per group and reveals the next page on demand', () => {
    const conversations = Array.from({ length: 12 }, (_, index) => conversation({ id: `c${index}`, title: `会话 ${index}`, workspace: 'D:/Atlas' }));
    const { container } = render({ conversations, activeConversationId: 'c0' });
    expect(container.querySelectorAll('[data-session-row]')).toHaveLength(SESSION_GROUP_PAGE_SIZE);
    const more = container.querySelector('[data-session-show-more]')!;
    expect(more).not.toBeNull();
    expect(more.textContent).toContain('还有 7 条');
    click(more);
    expect(container.querySelectorAll('[data-session-row]')).toHaveLength(10);
    click(container.querySelector('[data-session-show-more]')!);
    expect(container.querySelectorAll('[data-session-row]')).toHaveLength(12);
    expect(container.querySelector('[data-session-show-more]')).toBeNull();
  });

  it('windows a fully expanded long list instead of mounting every session', () => {
    const conversations = Array.from({ length: 120 }, (_, index) => conversation({ id: `c${index}`, title: `会话 ${index}`, workspace: 'D:/Atlas' }));
    const { container } = render({ conversations });
    for (let page = 0; page < 25; page += 1) {
      const more = container.querySelector('[data-session-show-more]');
      if (!more) break;
      click(more);
    }
    const rows = container.querySelectorAll('[data-session-row]');
    expect(rows.length).toBeGreaterThan(5);
    expect(rows.length).toBeLessThan(80);
    expect(container.querySelector('[data-session-virtualized="true"]')).not.toBeNull();
  });

  it('renders a custom group color without touching conversation label colors', () => {
    localStorage.setItem('atlas.sidebar.arrange', JSON.stringify('custom'));
    localStorage.setItem('atlas.sidebar.custom-groups', JSON.stringify([{ id: 'g1', name: '发布组', color: CUSTOM_GROUP_COLORS[1] }]));
    localStorage.setItem('atlas.sidebar.custom-members', JSON.stringify({ c1: 'g1' }));
    const { container } = render({
      conversations: [conversation({ id: 'c1', title: '带标签会话', workspace: 'D:/Atlas' })],
      activeConversationId: 'c1',
    });
    const dot = container.querySelector('[data-group-color]');
    expect(dot).not.toBeNull();
    expect(dot?.getAttribute('data-group-color')).toBe(CUSTOM_GROUP_COLORS[1]);
    expect(container.textContent).toContain('发布组');
    expect(container.textContent).toContain('未分组');
  });

  it('groups archived rows by workspace while keeping restore and bulk controls', () => {
    const conversations = [
      conversation({ id: 'a1', title: '归档 A1', workspace: 'D:/A' }),
      conversation({ id: 'a2', title: '归档 A2', workspace: 'D:/A' }),
      conversation({ id: 'b1', title: '归档 B1', workspace: 'D:/B' }),
    ];
    const { container } = render({ conversations, archived: ['a1', 'a2', 'b1'] });
    const archiveToggle = [...container.querySelectorAll('button')].find((node) => node.textContent?.includes('已归档'))!;
    expect(archiveToggle).not.toBeNull();
    click(archiveToggle);
    expect(container.querySelectorAll('[data-archive-workspace]')).toHaveLength(2);
    expect(container.querySelector('[data-archive-workspace="D:/A"]')?.textContent).toContain('D:/A');
    expect(container.querySelector('[data-archive-workspace="D:/A"]')?.textContent).toContain('2');
    expect(container.querySelector('[data-archive-workspace="D:/B"]')?.textContent).toContain('D:/B');
    expect(container.querySelector('[data-session-row="a1"]')).not.toBeNull();
    expect(container.querySelector('[data-session-row="a2"]')).not.toBeNull();
    expect(container.querySelector('[data-session-row="b1"]')).not.toBeNull();
    expect(container.querySelector('[aria-label="恢复 D:/A 的 2 个归档会话"]')).not.toBeNull();
    expect(container.textContent).toContain('删除全部归档');
  });
});
