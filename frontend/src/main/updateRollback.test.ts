import { describe, expect, it } from 'vitest';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { createUpdateRollbackJournal } from './updateRollback.js';

function userData(): string {
  return mkdtempSync(path.join(tmpdir(), 'atlas-rollback-'));
}

const PREVIOUS = {
  version: '1.0.0',
  installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-1.0.0-Setup.exe'),
};

describe('update rollback journal', () => {
  it('records a handoff and asks for a rollback after the startup budget', () => {
    const dir = userData();
    const journal = createUpdateRollbackJournal(dir, { maxAttempts: 2 });
    const record = journal.recordHandoff({
      version: '2.0.0',
      installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-2.0.0-Setup.exe'),
      previousVersion: PREVIOUS.version,
      previousInstallerPath: PREVIOUS.installerPath,
    });
    expect(record.attempts).toBe(0);

    expect(journal.evaluateStartup('2.0.0')).toEqual({
      action: 'pending', version: '2.0.0', attempts: 1, remaining: 1,
    });
    expect(journal.evaluateStartup('2.0.0')).toEqual({
      action: 'rollback',
      version: '2.0.0',
      previousVersion: '1.0.0',
      previousInstallerPath: PREVIOUS.installerPath,
    });
    // A different running version never triggers the pending rollback.
    expect(journal.evaluateStartup('1.0.0')).toEqual({ action: 'none' });
  });

  it('a healthy start clears the journal and a late evaluate cannot roll back', () => {
    const dir = userData();
    const journal = createUpdateRollbackJournal(dir, { maxAttempts: 2 });
    journal.recordHandoff({
      version: '2.0.0',
      installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-2.0.0-Setup.exe'),
      previousVersion: '1.0.0',
      previousInstallerPath: PREVIOUS.installerPath,
    });
    expect(journal.markHealthy('2.0.0')).toBe(true);
    expect(journal.peek()).toBeNull();
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });
    expect(journal.markHealthy('2.0.0')).toBe(false);
  });

  it('completeRollback removes the journal so a later start cannot replay it', () => {
    const dir = userData();
    const journal = createUpdateRollbackJournal(dir, { maxAttempts: 1 });
    journal.recordHandoff({
      version: '2.0.0',
      installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-2.0.0-Setup.exe'),
      previousVersion: '1.0.0',
      previousInstallerPath: PREVIOUS.installerPath,
    });
    expect(journal.evaluateStartup('2.0.0').action).toBe('rollback');
    journal.completeRollback();
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });
  });

  it('without a previous release stays pending instead of guessing a rollback', () => {
    const dir = userData();
    const journal = createUpdateRollbackJournal(dir, { maxAttempts: 1 });
    journal.recordHandoff({
      version: '2.0.0',
      installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-2.0.0-Setup.exe'),
    });
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });
  });

  it('a malformed or oversized journal fails closed and is never executed', () => {
    const dir = userData();
    const file = path.join(dir, 'update-rollback', 'pending-install.json');
    const journal = createUpdateRollbackJournal(dir);
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });

    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, '{"version": 2}', 'utf8');
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });

    writeFileSync(file, 'x'.repeat(32 * 1024), 'utf8');
    expect(journal.evaluateStartup('2.0.0')).toEqual({ action: 'none' });
  });

  it('records atomically and survives a reread', () => {
    const dir = userData();
    const journal = createUpdateRollbackJournal(dir);
    journal.recordHandoff({
      version: '2.0.0',
      installerPath: path.resolve(tmpdir(), 'updates', 'Atlas-2.0.0-Setup.exe'),
      previousVersion: '1.0.0',
      previousInstallerPath: PREVIOUS.installerPath,
    });
    const file = path.join(dir, 'update-rollback', 'pending-install.json');
    expect(existsSync(file)).toBe(true);
    const parsed = JSON.parse(readFileSync(file, 'utf8'));
    expect(parsed.version).toBe('2.0.0');
    expect(parsed.attempts).toBe(0);
  });

  it('refuses a relative userData directory', () => {
    expect(() => createUpdateRollbackJournal('relative/dir')).toThrow('绝对路径');
  });
});