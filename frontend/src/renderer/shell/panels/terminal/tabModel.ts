import { t } from '../../../services/i18n';
/**
 * Pure tab state for the terminal workspace.
 *
 * Kept free of React and xterm so create/close/rename/activate are unit-tested
 * without a DOM. Ids are opaque; `ptyCounter` only drives the human title.
 */

export type TerminalTabKind = 'pty' | 'job';

export interface TerminalTab {
  id: string;
  title: string;
  kind: TerminalTabKind;
  /** Set for `job` tabs: the JobEngine record this tab is attached to. */
  jobId?: string;
}

export interface TerminalTabState {
  tabs: TerminalTab[];
  activeId: string;
}

export function createPtyTab(index: number): TerminalTab {
  return {
    id: `terminal-${index}`,
    title: `PowerShell ${index}`,
    kind: 'pty',
  };
}

export function createJobTab(jobId: string, title: string): TerminalTab {
  return {
    id: `job-${jobId}`,
    title: title || t(`作业 ${jobId}`),
    kind: 'job',
    jobId,
  };
}

export function activeTab(state: TerminalTabState): TerminalTab | null {
  return state.tabs.find((tab) => tab.id === state.activeId) ?? state.tabs[0] ?? null;
}

export function addTab(
  state: TerminalTabState,
  tab: TerminalTab,
): TerminalTabState {
  if (state.tabs.some((candidate) => candidate.id === tab.id)) {
    return { ...state, activeId: tab.id };
  }
  return { tabs: [...state.tabs, tab], activeId: tab.id };
}

/**
 * Remove a tab and choose its neighbour.
 *
 * The active tab's successor is the tab at the same index (the one that slid
 * into its place), else the previous one, matching how code editors behave.
 * Closing an inactive tab leaves the active selection alone.
 */
export function closeTab(state: TerminalTabState, id: string): TerminalTabState {
  const index = state.tabs.findIndex((tab) => tab.id === id);
  if (index < 0) return state;
  const tabs = state.tabs.filter((tab) => tab.id !== id);
  if (state.activeId !== id) return { tabs, activeId: state.activeId };
  const next = tabs[Math.min(index, tabs.length - 1)];
  return { tabs, activeId: next?.id ?? '' };
}

/** Trim, collapse whitespace, cap length, and ignore an empty rename. */
export function renameTab(state: TerminalTabState, id: string, title: string): TerminalTabState {
  const cleaned = title.replace(/\s+/g, ' ').trim().slice(0, 40);
  if (!cleaned || !state.tabs.some((tab) => tab.id === id)) return state;
  return {
    ...state,
    tabs: state.tabs.map((tab) => (tab.id === id ? { ...tab, title: cleaned } : tab)),
  };
}

export function hasJobTab(state: TerminalTabState, jobId: string): boolean {
  return state.tabs.some((tab) => tab.kind === 'job' && tab.jobId === jobId);
}

/** Next numeric suffix that is not already in use (survives renames). */
export function nextPtyIndex(state: TerminalTabState): number {
  let index = state.tabs.length + 1;
  const used = new Set(state.tabs.map((tab) => tab.id));
  while (used.has(`terminal-${index}`)) index += 1;
  return index;
}