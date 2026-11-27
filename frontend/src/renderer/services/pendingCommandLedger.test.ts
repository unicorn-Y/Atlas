import { afterEach, describe, expect, it, vi } from 'vitest';
import { clearPendingCommands, listPendingCommands, recordPendingCommand, settlePendingCommand } from './pendingCommandLedger';

function memoryStorage() {
  const values = new Map<string, string>();
  return { getItem: (key: string) => values.get(key) ?? null, setItem: (key: string, value: string) => values.set(key, value), removeItem: (key: string) => values.delete(key), clear: () => values.clear(), key: (index: number) => [...values.keys()][index] ?? null, get length() { return values.size; } };
}

describe('pending command ledger', () => {
  afterEach(() => { vi.unstubAllGlobals(); });

  it('isolates commands by workspace and settles only the acknowledged command', () => {
    vi.stubGlobal('localStorage', memoryStorage());
    recordPendingCommand({ commandId: 'a', workspace: 'C:/one', kind: 'input', summary: 'hello', payload: { content: 'hello' }, createdAt: 1 });
    recordPendingCommand({ commandId: 'b', workspace: 'C:/two', kind: 'input', summary: 'world', payload: { content: 'world' }, createdAt: 2 });
    settlePendingCommand('C:/one', 'a');
    expect(listPendingCommands('C:/one')).toEqual([]);
    expect(listPendingCommands('C:/two')).toHaveLength(1);
  });

  it('keeps approval summaries without replayable payloads', () => {
    vi.stubGlobal('localStorage', memoryStorage());
    recordPendingCommand({ commandId: 'approve-1', workspace: 'C:/safe', kind: 'approval', summary: 'approved write', payload: { choice: 'allow_once' } });
    expect(listPendingCommands('C:/safe')[0]).toMatchObject({ commandId: 'approve-1', summary: 'approved write' });
    expect(listPendingCommands('C:/safe')[0]).not.toHaveProperty('payload');
    clearPendingCommands('C:/safe');
    expect(listPendingCommands('C:/safe')).toEqual([]);
  });
});
