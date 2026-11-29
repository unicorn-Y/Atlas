/**
 * Durable post-install health journal for the desktop updater.
 *
 * Handing off to a new version is only safe if the app can learn that the new
 * version never became healthy. `recordHandoff` writes the version being
 * installed plus the last known-good release; every later start of the same
 * version increments `attempts`. When the attempt budget is exhausted the next
 * start receives `action: 'rollback'` with the previous release, and a healthy
 * start (`markHealthy`) clears the journal. The journal is local-only, atomic,
 * and a malformed/absent file never requests a rollback.
 *
 * The coordinator owns installation; this module owns the durable record so a
 * rollback survives process death and is not decided by renderer state.
 */

import {
  closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync, renameSync,
  rmSync, statSync, writeFileSync,
} from 'node:fs';
import path from 'node:path';
import { randomUUID } from 'node:crypto';

export interface RollbackHandoff {
  version: string;
  installerPath: string;
  previousVersion?: string;
  previousInstallerPath?: string;
}

export interface RollbackJournalRecord {
  version: string;
  installerPath: string;
  previousVersion?: string;
  previousInstallerPath?: string;
  attempts: number;
  updatedAt: string;
}

export type StartupVerdict =
  | { action: 'none' }
  | { action: 'pending'; version: string; attempts: number; remaining: number }
  | {
    action: 'rollback';
    version: string;
    previousVersion: string;
    previousInstallerPath: string;
  };

const DEFAULT_MAX_ATTEMPTS = 2;

function journalPath(userData: string): string {
  return path.join(userData, 'update-rollback', 'pending-install.json');
}

function validRecord(value: unknown): RollbackJournalRecord | null {
  if (!value || typeof value !== 'object') return null;
  const record = value as Record<string, unknown>;
  if (typeof record.version !== 'string' || !record.version.trim()) return null;
  if (typeof record.installerPath !== 'string' || !record.installerPath) return null;
  if (!Number.isSafeInteger(record.attempts) || Number(record.attempts) < 0) return null;
  if (typeof record.updatedAt !== 'string' || !record.updatedAt) return null;
  return {
    version: record.version,
    installerPath: record.installerPath,
    ...(typeof record.previousVersion === 'string' ? { previousVersion: record.previousVersion } : {}),
    ...(typeof record.previousInstallerPath === 'string' ? { previousInstallerPath: record.previousInstallerPath } : {}),
    attempts: Number(record.attempts),
    updatedAt: record.updatedAt,
  };
}

function readJournal(file: string): RollbackJournalRecord | null {
  if (!existsSync(file)) return null;
  try {
    const stat = statSync(file);
    // A planted link or oversized "journal" must never drive an installer run.
    if (!stat.isFile() || stat.size > 16 * 1024) return null;
    return validRecord(JSON.parse(readFileSync(file, 'utf8')));
  } catch {
    return null;
  }
}

function writeJournal(file: string, record: RollbackJournalRecord): void {
  const directory = path.dirname(file);
  mkdirSync(directory, { recursive: true });
  const temporary = path.join(directory, `.pending-install-${process.pid}-${randomUUID()}.tmp`);
  try {
    const descriptor = openSync(temporary, 'wx', 0o600);
    try {
      writeFileSync(descriptor, `${JSON.stringify(record)}\n`, 'utf8');
      fsyncSync(descriptor);
    } finally {
      closeSync(descriptor);
    }
    renameSync(temporary, file);
  } finally {
    try { rmSync(temporary, { force: true }); } catch { /* temporary already renamed */ }
  }
}

function clearJournal(file: string): void {
  try { rmSync(file, { force: true }); } catch { /* already gone */ }
}

export function createUpdateRollbackJournal(
  userData: string,
  options: { maxAttempts?: number } = {},
) {
  if (typeof userData !== 'string' || !userData || !path.isAbsolute(userData)) {
    throw new Error('更新回滚日志目录必须是绝对路径。');
  }
  const file = journalPath(userData);
  const maxAttempts = Math.max(1, Math.min(10, Math.trunc(options.maxAttempts ?? DEFAULT_MAX_ATTEMPTS)));
  return {
    /** Record the release being handed off; clears any previous attempt count. */
    recordHandoff(handoff: RollbackHandoff): RollbackJournalRecord {
      if (!handoff || typeof handoff.version !== 'string' || !handoff.version.trim()) {
        throw new Error('回滚日志缺少目标版本。');
      }
      if (typeof handoff.installerPath !== 'string' || !path.isAbsolute(handoff.installerPath)) {
        throw new Error('回滚日志的安装包路径无效。');
      }
      const record: RollbackJournalRecord = {
        version: handoff.version,
        installerPath: handoff.installerPath,
        ...(handoff.previousVersion ? { previousVersion: handoff.previousVersion } : {}),
        ...(handoff.previousInstallerPath && path.isAbsolute(handoff.previousInstallerPath)
          ? { previousInstallerPath: handoff.previousInstallerPath } : {}),
        attempts: 0,
        updatedAt: new Date().toISOString(),
      };
      writeJournal(file, record);
      return record;
    },

    /**
     * Called once per start. A version that matches the pending handoff and has
     * exceeded the attempt budget requests a rollback to the recorded previous
     * release; without a complete previous pair it stays pending (no guessing).
     */
    evaluateStartup(currentVersion: string): StartupVerdict {
      const record = readJournal(file);
      if (!record || record.version !== currentVersion) return { action: 'none' };
      const attempts = record.attempts + 1;
      if (attempts >= maxAttempts) {
        if (record.previousVersion && record.previousInstallerPath) {
          return {
            action: 'rollback',
            version: record.version,
            previousVersion: record.previousVersion,
            previousInstallerPath: record.previousInstallerPath,
          };
        }
        return { action: 'none' };
      }
      writeJournal(file, { ...record, attempts, updatedAt: new Date().toISOString() });
      return {
        action: 'pending', version: record.version, attempts, remaining: maxAttempts - attempts,
      };
    },

    /** The running version reached a healthy state; the journal is no longer needed. */
    markHealthy(currentVersion: string): boolean {
      const record = readJournal(file);
      if (!record || record.version !== currentVersion) return false;
      clearJournal(file);
      return true;
    },

    /** A rollback finished (or was abandoned); stale state must not replay. */
    completeRollback(): void {
      clearJournal(file);
    },

    peek(): RollbackJournalRecord | null {
      return readJournal(file);
    },
  };
}