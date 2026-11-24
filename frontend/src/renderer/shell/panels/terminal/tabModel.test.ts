import { describe, expect, it } from 'vitest';
import {
  activeTab, addTab, closeTab, createJobTab, createPtyTab, hasJobTab, nextPtyIndex,
  renameTab, type TerminalTabState,
} from './tabModel';

function state(...tabs: ReturnType<typeof createPtyTab>[]): TerminalTabState {
  return { tabs, activeId: tabs[tabs.length - 1]?.id ?? '' };
}

describe('terminal tab model', () => {
  it('creates numbered shells and job tabs with stable ids', () => {
    expect(createPtyTab(2)).toEqual({ id: 'terminal-2', title: 'PowerShell 2', kind: 'pty' });
    const job = createJobTab('job-7', '构建固件');
    expect(job).toMatchObject({ id: 'job-job-7', kind: 'job', jobId: 'job-7', title: '构建固件' });
    expect(createJobTab('job-8', '').title).toBe('作业 job-8');
  });

  it('adds a tab and activates it, without duplicating ids', () => {
    const first = createPtyTab(1);
    const second = createPtyTab(2);
    const added = addTab(state(first), second);
    expect(added.tabs.map((tab) => tab.id)).toEqual(['terminal-1', 'terminal-2']);
    expect(added.activeId).toBe('terminal-2');
    const duplicate = addTab(added, second);
    expect(duplicate.tabs).toHaveLength(2);
    expect(duplicate.activeId).toBe('terminal-2');
  });

  it('closes the active tab onto its successor, then the previous one', () => {
    const base = state(createPtyTab(1), createPtyTab(2), createPtyTab(3));
    const middleActive = { ...base, activeId: 'terminal-2' };
    const closed = closeTab(middleActive, 'terminal-2');
    expect(closed.tabs.map((tab) => tab.id)).toEqual(['terminal-1', 'terminal-3']);
    expect(closed.activeId).toBe('terminal-3');

    const lastClosed = closeTab({ ...base, activeId: 'terminal-3' }, 'terminal-3');
    expect(lastClosed.activeId).toBe('terminal-2');

    const only = { tabs: [createPtyTab(1)], activeId: 'terminal-1' };
    expect(closeTab(only, 'terminal-1').activeId).toBe('');
  });

  it('keeps the active selection when an inactive tab closes', () => {
    const base = { ...state(createPtyTab(1), createPtyTab(2)), activeId: 'terminal-1' };
    const closed = closeTab(base, 'terminal-2');
    expect(closed.activeId).toBe('terminal-1');
    expect(activeTab(closed)?.title).toBe('PowerShell 1');
  });

  it('closing an unknown id is a no-op', () => {
    const base = state(createPtyTab(1));
    expect(closeTab(base, 'nope')).toBe(base);
  });

  it('renames with trimming, collapsing and a length cap; empty input is ignored', () => {
    const base = state(createPtyTab(1));
    const renamed = renameTab(base, 'terminal-1', '  部署   前端   ');
    expect(renamed.tabs[0].title).toBe('部署 前端');
    expect(renameTab(base, 'terminal-1', '   ').tabs[0].title).toBe('PowerShell 1');
    expect(renameTab(base, 'terminal-1', 'x'.repeat(100)).tabs[0].title).toHaveLength(40);
    expect(renameTab(base, 'missing', 'x')).toBe(base);
  });

  it('detects duplicate job attachments and picks a free numeric suffix', () => {
    const job = createJobTab('job-7', '构建');
    const withJob = addTab(state(createPtyTab(1), createPtyTab(2)), job);
    expect(hasJobTab(withJob, 'job-7')).toBe(true);
    expect(hasJobTab(withJob, 'job-8')).toBe(false);
    // The workspace holds two shells plus the attached job, so the naive
    // next index is 4; force a collision to prove the probe increments.
    expect(nextPtyIndex(withJob)).toBe(4);
    expect(nextPtyIndex({ tabs: [createPtyTab(1), createPtyTab(3)], activeId: 'terminal-1' })).toBe(4);
  });
});