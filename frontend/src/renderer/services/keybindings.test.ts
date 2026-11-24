import { describe, expect, it } from 'vitest';
import {
  createHttpKeybindingsTransport,
  effectiveKeybindings,
  KeybindingsConflictError,
  KeybindingsReplayConflictError,
  KeybindingsSync,
  normalizeKeybindingsDocument,
  type KeybindingsDocument,
  type KeybindingsMap,
  type KeybindingsTransport,
} from './keybindings';

/** Small stateful stand-in for the FastAPI keybindings routes (content-revision CAS). */
class FakeKeybindingsServer {
  bindings: KeybindingsMap | null = null;
  revision: string | null = null;
  updated_at = -1;
  writes: Array<{ bindings: KeybindingsMap; expected: string | null }> = [];
  reads = 0;
  private version = 0;

  constructor(initial?: KeybindingsMap) {
    if (initial) {
      this.bindings = JSON.parse(JSON.stringify(initial)) as KeybindingsMap;
      this.revision = this.nextRevision();
      this.updated_at = this.version;
    }
  }

  private nextRevision(): string {
    this.version += 1;
    return `rev-${this.version}`;
  }

  read(): KeybindingsDocument {
    this.reads += 1;
    return this.snapshot();
  }

  private snapshot(): KeybindingsDocument {
    return {
      bindings: this.bindings ? JSON.parse(JSON.stringify(this.bindings)) as KeybindingsMap : {},
      updated_at: this.updated_at,
      revision: this.revision,
    };
  }

  write(bindings: KeybindingsMap, expected: string | null): KeybindingsDocument {
    this.writes.push({ bindings, expected });
    if (expected !== this.revision) throw new KeybindingsConflictError();
    this.bindings = JSON.parse(JSON.stringify(bindings)) as KeybindingsMap;
    this.revision = this.nextRevision();
    this.updated_at = this.version;
    return this.snapshot();
  }

  /** A different window's successful save. */
  remoteWrite(bindings: KeybindingsMap): KeybindingsDocument {
    this.bindings = JSON.parse(JSON.stringify(bindings)) as KeybindingsMap;
    this.revision = this.nextRevision();
    this.updated_at = this.version;
    return this.snapshot();
  }
}

function transportFor(server: FakeKeybindingsServer): KeybindingsTransport {
  return {
    read: async () => server.read(),
    write: async (bindings, expected) => server.write(bindings, expected),
  };
}

/** The visible defaults the panel passes into KeybindingsSync. */
const DEFAULTS: KeybindingsMap = {
  palette: ['Ctrl+K'],
  newTask: ['Ctrl+N'],
  settings: ['Ctrl+,'],
};

describe('effectiveKeybindings', () => {
  it('prefers explicit file values including an explicit empty array, and falls back to defaults for missing keys', () => {
    expect(effectiveKeybindings({ newTask: [] }, DEFAULTS)).toEqual({
      palette: ['Ctrl+K'],
      newTask: [],
      settings: ['Ctrl+,'],
    });
  });
});

describe('KeybindingsSync compare-and-swap', () => {
  it('rejects the second writer that started from the same revision and keeps the winner', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'] });
    const first = new KeybindingsSync(transportFor(server));
    const second = new KeybindingsSync(transportFor(server));
    await first.refresh();
    await second.refresh();
    const baseline = server.revision;

    await first.save({ palette: ['Ctrl+P'] });
    await expect(second.save({ palette: ['Ctrl+O'] })).rejects.toBeInstanceOf(KeybindingsConflictError);

    expect(server.writes).toHaveLength(2);
    expect(server.writes[0].expected).toBe(baseline);
    expect(server.writes[1].expected).toBe(baseline);
    expect(server.bindings).toEqual({ palette: ['Ctrl+P'] });
    expect(second.needsReload).toBe(true);
  });

  it('replays only this window intent on top of the latest file, preserving other actions', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    // Passing defaults must not change existing-file replay semantics.
    const defaults: KeybindingsMap = { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] };
    const first = new KeybindingsSync(transportFor(server), defaults);
    const second = new KeybindingsSync(transportFor(server), defaults);
    await first.refresh();
    await second.refresh();

    await first.save({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });
    second.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    await expect(second.save({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] }))
      .rejects.toBeInstanceOf(KeybindingsConflictError);

    const retried = await second.retry();

    expect(server.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(retried.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(retried.revision).toBe(server.revision);
    expect(second.needsReload).toBe(false);
  });

  it('retries without a prior refresh: reads latest, replays the local intent, keeps untouched remote edits', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    server.remoteWrite({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });

    sync.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    await expect(sync.save({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] }))
      .rejects.toBeInstanceOf(KeybindingsConflictError);
    const latest = server.read();

    const retried = await sync.retry();
    expect(retried.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(server.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(server.writes.at(-1)?.expected).toBe(latest.revision);
  });

  it('treats an empty binding list as unbind and replays it as an empty array', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'delete', action: 'palette' });
    // Another window edits an unrelated action while this one was conflicted.
    server.remoteWrite({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: [], newTask: ['Ctrl+Alt+N'] });
  });

  it('replays a restored default value for one action', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'reset', action: 'palette', bindings: ['Ctrl+K'] });
    server.remoteWrite({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] });
  });

  it('replays reset-all for every default action and keeps untouched file keys', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+Alt+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({
      kind: 'reset-all',
      defaults: { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] },
    });
    server.remoteWrite({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+Alt+N'], settings: ['Ctrl+Shift+,'] });

    await sync.retry();

    expect(server.bindings).toEqual({
      palette: ['Ctrl+K'],
      newTask: ['Ctrl+N'],
      settings: ['Ctrl+Shift+,'],
    });
  });

  it('reports a conflict for an action reset-all would revert over a remote edit', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({
      kind: 'reset-all',
      defaults: { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] },
    });
    server.remoteWrite({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });

    let conflict: KeybindingsReplayConflictError | undefined;
    try {
      await sync.retry();
    } catch (error) {
      conflict = error as KeybindingsReplayConflictError;
    }
    expect(conflict).toBeInstanceOf(KeybindingsReplayConflictError);
    expect(conflict?.conflicts).toEqual([{
      action: 'palette',
      kind: 'reset',
      local: ['Ctrl+K'],
      file: ['Ctrl+P'],
      baseline: ['Ctrl+K'],
    }]);

    const saved = await sync.retry({ palette: 'file' });
    expect(saved.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });
    expect(server.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });
  });

  it('coalesces set then delete of one action to delete', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    sync.record({ kind: 'delete', action: 'palette' });
    server.remoteWrite({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: [], newTask: ['Ctrl+Alt+N'] });
  });

  it('coalesces delete then set of one action to set', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'delete', action: 'palette' });
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    server.remoteWrite({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });
  });

  it('coalesces reset then edit of one action to the edit', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'reset', action: 'palette', bindings: ['Ctrl+K'] });
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    server.remoteWrite({ palette: ['Ctrl+Alt+K'], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });
  });

  it('reports a per-action conflict when the file changed the same action since the baseline', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    server.remoteWrite({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });

    let conflict: unknown;
    try {
      await sync.retry();
    } catch (error) {
      conflict = error;
    }
    expect(conflict).toBeInstanceOf(KeybindingsReplayConflictError);
    const details = (conflict as KeybindingsReplayConflictError).conflicts;
    expect(details).toEqual([{
      action: 'palette',
      kind: 'set',
      local: ['Ctrl+Alt+U'],
      file: ['Ctrl+P'],
      baseline: ['Ctrl+K'],
    }]);
    // Nothing was overwritten while the user has not chosen an action.
    expect(server.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });
    expect(sync.needsReload).toBe(true);

    await sync.retry({ palette: 'local' });
    expect(server.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+N'] });
  });

  it('keeps the file value for a conflicted action when the user chooses file', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    sync.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    const remote = server.remoteWrite({ palette: ['Ctrl+P'], newTask: ['Ctrl+N'] });

    await expect(sync.retry()).rejects.toBeInstanceOf(KeybindingsReplayConflictError);
    const writesBefore = server.writes.length;
    const saved = await sync.retry({ palette: 'file' });

    // newTask still replays; palette keeps the other window's value.
    expect(server.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(saved.bindings).toEqual({ palette: ['Ctrl+P'], newTask: ['Ctrl+Alt+N'] });
    expect(server.writes.at(-1)?.expected).toBe(remote.revision);
    expect(server.writes.length).toBe(writesBefore + 1);
  });

  it('does not conflict when both windows changed an action to the same value', async () => {
    const server = new FakeKeybindingsServer({ palette: ['Ctrl+K'], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server));
    await sync.refresh();
    sync.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    server.remoteWrite({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });

    const saved = await sync.retry();

    expect(saved.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });
    expect(server.bindings).toEqual({ palette: ['Ctrl+Alt+U'], newTask: ['Ctrl+Alt+N'] });
  });

  it('sends expected_revision null for the first create', async () => {
    const server = new FakeKeybindingsServer();
    const sync = new KeybindingsSync(transportFor(server));

    await sync.save({ palette: ['Ctrl+K'] });

    expect(server.reads).toBe(1);
    expect(server.writes).toEqual([{ bindings: { palette: ['Ctrl+K'] }, expected: null }]);
    expect(sync.currentRevision).toBe(server.revision);
  });

  it('uses the visible defaults as the conflict baseline when the file does not exist yet', async () => {
    const server = new FakeKeybindingsServer();
    const first = new KeybindingsSync(transportFor(server), DEFAULTS);
    const second = new KeybindingsSync(transportFor(server), DEFAULTS);
    expect((await first.refresh()).revision).toBeNull();
    expect((await second.refresh()).revision).toBeNull();

    // Window 1 creates the file with the defaults plus its one edit.
    first.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    await first.save({ ...DEFAULTS, palette: ['Ctrl+Alt+U'] });
    expect(server.writes[0].expected).toBeNull();

    // Window 2's unrelated edit races the create and gets a 409.
    second.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    await expect(second.save({ ...DEFAULTS, newTask: ['Ctrl+Alt+N'] }))
      .rejects.toBeInstanceOf(KeybindingsConflictError);

    // The file's untouched default actions equal window 2's visible baseline,
    // so replay must not ask about them and must not overwrite window 1.
    const saved = await second.retry();
    expect(saved.bindings).toEqual({
      palette: ['Ctrl+Alt+U'],
      newTask: ['Ctrl+Alt+N'],
      settings: ['Ctrl+,'],
    });
    expect(server.bindings).toEqual({
      palette: ['Ctrl+Alt+U'],
      newTask: ['Ctrl+Alt+N'],
      settings: ['Ctrl+,'],
    });
  });

  it('keeps an explicit unbind distinct from a missing default key during replay', async () => {
    const defaults: KeybindingsMap = { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] };
    const server = new FakeKeybindingsServer({ palette: [], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server), defaults);
    await sync.refresh();
    sync.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    server.remoteWrite({ palette: [], newTask: ['Ctrl+N'] });

    const saved = await sync.retry();

    // The explicit [] survives the merge and is not folded back to the default.
    expect(saved.bindings).toEqual({ palette: [], newTask: ['Ctrl+Alt+N'] });
    expect(server.bindings).toEqual({ palette: [], newTask: ['Ctrl+Alt+N'] });
  });

  it('does not treat a missing file key as an empty binding while replaying', async () => {
    const defaults: KeybindingsMap = { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] };
    const server = new FakeKeybindingsServer({ newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server), defaults);
    await sync.refresh();
    sync.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    server.remoteWrite({ newTask: ['Ctrl+N'], settings: ['Ctrl+,'] });

    await sync.retry();

    expect(server.bindings).toEqual({ newTask: ['Ctrl+Alt+N'], settings: ['Ctrl+,'] });
    // The untouched action stays absent (= visible default), not materialized as [].
    expect(Object.prototype.hasOwnProperty.call(server.bindings, 'palette')).toBe(false);
  });

  it('replays a reset to the default over an explicit unbind', async () => {
    const defaults: KeybindingsMap = { palette: ['Ctrl+K'], newTask: ['Ctrl+N'] };
    const server = new FakeKeybindingsServer({ palette: [], newTask: ['Ctrl+N'] });
    const sync = new KeybindingsSync(transportFor(server), defaults);
    await sync.refresh();
    sync.record({ kind: 'reset', action: 'palette', bindings: ['Ctrl+K'] });
    server.remoteWrite({ palette: [], newTask: ['Ctrl+Alt+N'] });

    await sync.retry();

    expect(server.bindings).toEqual({ palette: ['Ctrl+K'], newTask: ['Ctrl+Alt+N'] });
  });

  it('replays an explicit unbind when another window only wrote defaults during the first create', async () => {
    const server = new FakeKeybindingsServer();
    const first = new KeybindingsSync(transportFor(server), DEFAULTS);
    const second = new KeybindingsSync(transportFor(server), DEFAULTS);
    await first.refresh();
    await second.refresh();

    first.record({ kind: 'set', action: 'newTask', bindings: ['Ctrl+Alt+N'] });
    await first.save({ ...DEFAULTS, newTask: ['Ctrl+Alt+N'] });

    second.record({ kind: 'delete', action: 'palette' });
    await expect(second.save({ ...DEFAULTS, palette: [] }))
      .rejects.toBeInstanceOf(KeybindingsConflictError);
    await second.retry();

    expect(server.bindings).toEqual({
      palette: [],
      newTask: ['Ctrl+Alt+N'],
      settings: ['Ctrl+,'],
    });
  });

  it('still reports a same-action conflict after a first-create race and keeps the file until resolved', async () => {
    const server = new FakeKeybindingsServer();
    const first = new KeybindingsSync(transportFor(server), DEFAULTS);
    const second = new KeybindingsSync(transportFor(server), DEFAULTS);
    await first.refresh();
    await second.refresh();

    first.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+U'] });
    await first.save({ ...DEFAULTS, palette: ['Ctrl+Alt+U'] });

    second.record({ kind: 'set', action: 'palette', bindings: ['Ctrl+Alt+O'] });
    await expect(second.save({ ...DEFAULTS, palette: ['Ctrl+Alt+O'] }))
      .rejects.toBeInstanceOf(KeybindingsConflictError);

    let conflict: KeybindingsReplayConflictError | undefined;
    try {
      await second.retry();
    } catch (error) {
      conflict = error as KeybindingsReplayConflictError;
    }
    expect(conflict).toBeInstanceOf(KeybindingsReplayConflictError);
    expect(conflict?.conflicts).toEqual([{
      action: 'palette',
      kind: 'set',
      local: ['Ctrl+Alt+O'],
      file: ['Ctrl+Alt+U'],
      baseline: ['Ctrl+K'],
    }]);
    // Nothing is silently overwritten before the user chooses.
    expect(server.bindings).toEqual({ ...DEFAULTS, palette: ['Ctrl+Alt+U'] });

    await second.retry({ palette: 'local' });
    expect(server.bindings).toEqual({ ...DEFAULTS, palette: ['Ctrl+Alt+O'] });
  });

  it('reads a legacy document without a revision field and treats it as the null baseline', async () => {
    const legacy = normalizeKeybindingsDocument({
      bindings: { palette: ['Ctrl+Shift+K'], newTask: [] },
      updated_at: 123,
    });
    expect(legacy).toEqual({
      bindings: { palette: ['Ctrl+Shift+K'], newTask: [] },
      updated_at: 123,
      revision: null,
    });

    const expectations: Array<string | null> = [];
    const sync = new KeybindingsSync({
      read: async () => legacy,
      write: async (bindings, expected) => {
        expectations.push(expected);
        return { bindings, updated_at: 124, revision: 'rev-new' };
      },
    });

    const read = await sync.refresh();
    expect(read.bindings).toEqual({ palette: ['Ctrl+Shift+K'], newTask: [] });
    await sync.save({ palette: ['Ctrl+Alt+K'] });
    expect(expectations).toEqual([null]);
  });
});

describe('HTTP keybindings transport', () => {
  it('PUTs bindings together with the expected revision and maps 409 to a conflict error', async () => {
    const calls: Array<{ input: string; init?: RequestInit }> = [];
    const fetchImpl = async (input: string, init?: RequestInit): Promise<Response> => {
      calls.push({ input, init });
      if (!init) {
        return new Response(JSON.stringify({
          bindings: { palette: ['Ctrl+K'] }, updated_at: 7, revision: 'rev-1',
        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
      }
      return new Response(JSON.stringify({ detail: 'keybindings.json 已被其他窗口修改，请重新加载后再保存' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      });
    };
    const transport = createHttpKeybindingsTransport('http://127.0.0.1:8765', fetchImpl);

    const document = await transport.read();
    expect(document.revision).toBe('rev-1');
    await expect(transport.write({ palette: ['Ctrl+P'] }, 'rev-1')).rejects.toBeInstanceOf(KeybindingsConflictError);

    const put = calls[1];
    expect(put?.input).toBe('http://127.0.0.1:8765/api/u6/keybindings');
    expect(put?.init?.method).toBe('PUT');
    expect(JSON.parse(String(put?.init?.body))).toEqual({
      bindings: { palette: ['Ctrl+P'] },
      expected_revision: 'rev-1',
    });
  });
});