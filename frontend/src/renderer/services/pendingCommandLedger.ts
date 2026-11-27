export type PendingCommandKind = 'input' | 'compression' | 'retention' | 'approval';

export interface PendingCommand {
  commandId: string;
  workspace: string;
  kind: PendingCommandKind;
  createdAt: number;
  summary: string;
  /** Only replayable user commands retain a payload. Approval decisions are never replayed. */
  payload?: Record<string, unknown>;
}

const STORAGE_PREFIX = 'atlas.pending-command-ledger.v1.';
const REPLAYABLE = new Set<PendingCommandKind>(['input', 'compression', 'retention']);

function storage(): Storage | undefined {
  try { return typeof localStorage === 'undefined' ? undefined : localStorage; } catch { return undefined; }
}

function key(workspace: string): string { return STORAGE_PREFIX + encodeURIComponent(workspace.trim()); }

function read(workspace: string): PendingCommand[] {
  try {
    const value: unknown = JSON.parse(storage()?.getItem(key(workspace)) ?? '[]');
    return Array.isArray(value) ? value.filter((item): item is PendingCommand => Boolean(item && typeof item === 'object' && typeof item.commandId === 'string')) : [];
  } catch { return []; }
}

function write(workspace: string, entries: PendingCommand[]): void {
  try {
    const target = storage();
    if (!target) return;
    const storageKey = key(workspace);
    if (entries.length) target.setItem(storageKey, JSON.stringify(entries.slice(-100)));
    else target.removeItem(storageKey);
    if (typeof window !== 'undefined') window.dispatchEvent(new Event('atlas:pending-command-ledger-updated'));
  } catch { /* ledger is best-effort and must never block sending */ }
}

export function recordPendingCommand(input: Omit<PendingCommand, 'createdAt' | 'workspace'> & { workspace: string; createdAt?: number }): void {
  const workspace = input.workspace.trim();
  if (!workspace) return;
  const safe: PendingCommand = {
    commandId: input.commandId, workspace, kind: input.kind, createdAt: input.createdAt ?? Date.now(), summary: input.summary.slice(0, 240),
    ...(REPLAYABLE.has(input.kind) && input.payload ? { payload: input.payload } : {}),
  };
  write(workspace, [...read(workspace).filter((entry) => entry.commandId !== safe.commandId), safe]);
}

export function listPendingCommands(workspace: string): PendingCommand[] { return read(workspace); }

export function settlePendingCommand(workspace: string, commandId: string): void {
  write(workspace, read(workspace).filter((entry) => entry.commandId !== commandId));
}

export function clearPendingCommands(workspace: string): void { write(workspace, []); }
