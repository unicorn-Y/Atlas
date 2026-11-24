/**
 * Device-level keybindings persisted to data/keybindings.json.
 *
 * The backend exposes a content-hash `revision` (sha256 of the file bytes) and
 * accepts `expected_revision` on PUT. Passing the revision that was read makes
 * the write compare-and-swap: another window that saved in between gets a 409
 * instead of silently replacing the newer file. A null revision means the file
 * does not exist yet, so the first save must send null.
 *
 * localStorage stays the local cache; this module only owns the file contract.
 */
export type KeybindingsMap = Record<string, string[]>;

export type KeybindingsDocument = {
  bindings: KeybindingsMap;
  updated_at: number;
  revision: string | null;
};

export const KEYBINDINGS_CONFLICT_MESSAGE = 'keybindings.json 已被其他窗口修改，请重新加载后再保存';

export class KeybindingsConflictError extends Error {
  constructor(message = KEYBINDINGS_CONFLICT_MESSAGE) {
    super(message);
    this.name = 'KeybindingsConflictError';
  }
}

export class KeybindingsRequestError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'KeybindingsRequestError';
    this.status = status;
  }
}

export interface KeybindingsTransport {
  read(): Promise<KeybindingsDocument>;
  write(bindings: KeybindingsMap, expectedRevision: string | null): Promise<KeybindingsDocument>;
}

/** Keeps only action id -> string[] entries so a malformed document cannot break the UI. */
export function normalizeKeybindings(value: unknown): KeybindingsMap {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  const bindings: KeybindingsMap = {};
  for (const [action, combos] of Object.entries(value)) {
    if (Array.isArray(combos) && combos.every((combo) => typeof combo === 'string')) {
      bindings[action] = [...combos];
    }
  }
  return bindings;
}

/** Accepts current responses and legacy responses that predate the revision field. */
export function normalizeKeybindingsDocument(value: unknown): KeybindingsDocument {
  const source = value && typeof value === 'object' && !Array.isArray(value)
    ? value as Record<string, unknown>
    : {};
  return {
    bindings: normalizeKeybindings(source.bindings),
    updated_at: typeof source.updated_at === 'number' ? source.updated_at : -1,
    revision: typeof source.revision === 'string' && source.revision ? source.revision : null,
  };
}

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

async function parseKeybindingsResponse(response: Response): Promise<KeybindingsDocument> {
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json() as { detail?: unknown };
      detail = typeof body?.detail === 'string' ? body.detail : JSON.stringify(body?.detail ?? body);
    } catch { /* non-JSON error */ }
    if (response.status === 409) throw new KeybindingsConflictError(detail || KEYBINDINGS_CONFLICT_MESSAGE);
    throw new KeybindingsRequestError(
      response.status,
      detail ? `HTTP ${response.status}：${detail}` : `HTTP ${response.status}`,
    );
  }
  return normalizeKeybindingsDocument(await response.json());
}

export function createHttpKeybindingsTransport(
  apiBaseUrl: string,
  fetchImpl: FetchLike = fetch,
): KeybindingsTransport {
  const url = `${apiBaseUrl}/api/u6/keybindings`;
  return {
    read: async () => parseKeybindingsResponse(await fetchImpl(url)),
    write: async (bindings, expectedRevision) => parseKeybindingsResponse(await fetchImpl(url, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ bindings, expected_revision: expectedRevision }),
    })),
  };
}

/**
 * One user edit of the file. `reset-all` expands into a reset for every action
 * supplied in `defaults`, so later edits of a single action still win.
 */
export type KeybindingsEdit =
  | { kind: 'set'; action: string; bindings: string[] }
  | { kind: 'delete'; action: string }
  | { kind: 'reset'; action: string; bindings: string[] }
  | { kind: 'reset-all'; defaults: KeybindingsMap };

export type KeybindingsActionIntent = {
  kind: 'set' | 'delete' | 'reset';
  value: string[];
};

export type KeybindingsResolution = 'local' | 'file';

export type KeybindingsConflictDetail = {
  action: string;
  kind: KeybindingsActionIntent['kind'];
  /** Value this window wants the action to have. */
  local: string[];
  /** Value the latest keybindings.json currently has. */
  file: string[];
  /** Value this window last read from the file before editing. */
  baseline: string[];
};

export class KeybindingsReplayConflictError extends Error {
  readonly conflicts: KeybindingsConflictDetail[];

  constructor(conflicts: KeybindingsConflictDetail[]) {
    super(`keybindings.json 中有 ${conflicts.length} 项快捷键与本机改动冲突，请逐项选择保留本机或采用文件`);
    this.name = 'KeybindingsReplayConflictError';
    this.conflicts = conflicts;
  }
}

function cloneBindings(bindings: KeybindingsMap): KeybindingsMap {
  const copy: KeybindingsMap = {};
  for (const [action, combos] of Object.entries(bindings)) copy[action] = [...combos];
  return copy;
}

function sameValue(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((combo, index) => combo === right[index]);
}

/**
 * The values a window actually sees for a file: an action present in the file
 * wins, including an explicit empty array (= the user unbound it); an action
 * missing from the file falls back to the effective default. Absence and `[]`
 * are deliberately kept distinct: `[]` is an explicit unbind, a missing key is
 * "never customized, so the default applies".
 *
 * A missing keybindings.json (revision null) resolves every action to its
 * default. That is the baseline the first window saw, so a later file that
 * contains the defaults plus someone else's edit must not look like a
 * concurrent edit of the default actions.
 */
export function effectiveKeybindings(bindings: KeybindingsMap, defaults: KeybindingsMap): KeybindingsMap {
  const effective: KeybindingsMap = {};
  for (const action of new Set([...Object.keys(defaults), ...Object.keys(bindings)])) {
    effective[action] = Object.prototype.hasOwnProperty.call(bindings, action)
      ? [...bindings[action]]
      : [...(defaults[action] ?? [])];
  }
  return effective;
}

type PendingIntent = KeybindingsActionIntent & { version: number };

/**
 * Serialized compare-and-swap writer for one renderer window.
 *
 * Saves are queued so rapid edits cannot race each other with the same
 * revision. Besides the revision, the instance remembers which actions this
 * window actually edited (per-action intents, coalesced to the latest edit)
 * and the effective bindings it last read from the file (the baseline).
 * "Effective" resolves actions missing from keybindings.json to the supplied
 * defaults, so the first create (file missing, revision null) compares against
 * the defaults the user saw instead of an empty table; an explicit `[]` in the
 * file stays an explicit unbind.
 *
 * A 409 marks the instance as needing a reload; all following automatic saves
 * refuse until either `refresh()` adopts the file or `retry()` replays the
 * recorded intents on top of the latest file. Replay only rewrites actions
 * this window touched, and reports per-action conflicts when the file changed
 * the same action relative to the baseline, so untouched remote edits survive.
 */
export class KeybindingsSync {
  private revision: string | null | undefined;
  private baseline: KeybindingsMap | null = null;
  private stale = false;
  private queue: Promise<unknown> = Promise.resolve();
  private pending = new Map<string, PendingIntent>();
  private versionCounter = 0;

  constructor(
    private readonly transport: KeybindingsTransport,
    /** Defaults shown for actions that keybindings.json does not mention. */
    private readonly defaults: KeybindingsMap = {},
  ) {}

  /** undefined = never read; null = file missing at last read. */
  get currentRevision(): string | null | undefined { return this.revision; }

  get needsReload(): boolean { return this.stale; }

  /** Actions with an uncommitted local edit, newest value wins. */
  get pendingActions(): string[] { return [...this.pending.keys()]; }

  private enqueue<T>(task: () => Promise<T>): Promise<T> {
    const result = this.queue.then(task, task);
    this.queue = result.then(() => undefined, () => undefined);
    return result;
  }

  private putIntent(action: string, kind: PendingIntent['kind'], bindings: readonly string[]): void {
    const value = [...bindings];
    this.pending.set(action, { kind, value, version: ++this.versionCounter });
  }

  /** Records the actual intent of one UI edit; rapid edits of an action replace each other. */
  record(edit: KeybindingsEdit): void {
    if (edit.kind === 'reset-all') {
      for (const [action, bindings] of Object.entries(edit.defaults)) this.putIntent(action, 'reset', bindings);
      return;
    }
    if (edit.kind === 'delete') {
      this.putIntent(edit.action, 'delete', []);
      return;
    }
    if (edit.kind === 'reset') {
      this.putIntent(edit.action, 'reset', edit.bindings);
      return;
    }
    this.putIntent(edit.action, edit.bindings.length ? 'set' : 'delete', edit.bindings);
  }

  private pendingVersions(): Map<string, number> {
    return new Map([...this.pending].map(([action, intent]) => [action, intent.version]));
  }

  private clearPendingUpTo(versions: Map<string, number>): void {
    for (const [action, version] of versions) {
      if (this.pending.get(action)?.version === version) this.pending.delete(action);
    }
  }

  /** Reads the file and adopts its revision; pending local intents are discarded. */
  refresh(): Promise<KeybindingsDocument> {
    return this.enqueue(async () => {
      const document = await this.transport.read();
      this.revision = document.revision;
      this.baseline = effectiveKeybindings(document.bindings, this.defaults);
      this.pending.clear();
      this.stale = false;
      return document;
    });
  }

  /** PUT with the revision read earlier. First create sends null. */
  save(bindings: KeybindingsMap): Promise<KeybindingsDocument> {
    // Snapshot before queueing: a later edit recorded while this PUT is in
    // flight belongs to the next save and must stay pending if this one fails.
    const savedIntents = this.pendingVersions();
    return this.enqueue(async () => {
      if (this.stale) throw new KeybindingsConflictError();
      if (this.revision === undefined) {
        const loaded = await this.transport.read();
        this.revision = loaded.revision;
        this.baseline = effectiveKeybindings(loaded.bindings, this.defaults);
      }
      try {
        const document = await this.transport.write(bindings, this.revision ?? null);
        this.revision = document.revision;
        this.baseline = effectiveKeybindings(document.bindings, this.defaults);
        this.clearPendingUpTo(savedIntents);
        return document;
      } catch (error) {
        if (error instanceof KeybindingsConflictError) this.stale = true;
        throw error;
      }
    });
  }

  /**
   * Explicit user-approved retry after a 409. Reads the latest file, applies
   * only this window's recorded intents on top of it, and writes with the
   * latest revision. Untouched actions keep the file's (possibly remote) value.
   *
   * If the file also changed an action this window edited relative to the
   * baseline, that action is reported as a conflict unless the caller passed
   * an explicit resolution for it ('local' overwrites, 'file' keeps the file).
   */
  retry(resolutions: Record<string, KeybindingsResolution> = {}): Promise<KeybindingsDocument> {
    return this.enqueue(async () => {
      if (this.pending.size === 0) {
        // Nothing local to replay: adopt the file instead of writing a no-op.
        const latest = await this.transport.read();
        this.revision = latest.revision;
        this.baseline = effectiveKeybindings(latest.bindings, this.defaults);
        this.stale = false;
        return latest;
      }
      const latest = await this.transport.read();
      const latestEffective = effectiveKeybindings(latest.bindings, this.defaults);
      const baseline = this.baseline ?? latestEffective;
      const merged = cloneBindings(latest.bindings);
      const conflicts: KeybindingsConflictDetail[] = [];
      let changes = 0;

      for (const [action, intent] of this.pending) {
        // Effective values: an absent key means the default, an explicit `[]`
        // means the user unbound this action. Both compare differently.
        const latestValue = latestEffective[action] ?? [];
        const baselineValue = baseline[action] ?? [];
        const intended = [...intent.value];
        // The file already has the intended value: no write needed, no prompt.
        if (sameValue(latestValue, intended)) continue;
        const remoteChanged = !sameValue(latestValue, baselineValue);
        if (remoteChanged && !sameValue(latestValue, intended)) {
          const resolution = resolutions[action];
          if (!resolution) {
            conflicts.push({ action, kind: intent.kind, local: intended, file: latestValue, baseline: baselineValue });
            continue;
          }
          if (resolution === 'file') continue;
        }
        if (!sameValue(latestValue, intended)) {
          merged[action] = intended;
          changes += 1;
        }
      }

      if (conflicts.length > 0) {
        // Keep the original baseline so a second pass still sees the conflict;
        // adopt only the revision we just read so a resolved retry can PUT.
        this.revision = latest.revision;
        this.stale = true;
        throw new KeybindingsReplayConflictError(conflicts);
      }
      if (changes === 0) {
        this.revision = latest.revision;
        this.baseline = effectiveKeybindings(latest.bindings, this.defaults);
        this.stale = false;
        this.pending.clear();
        return latest;
      }
      try {
        const document = await this.transport.write(merged, latest.revision);
        this.revision = document.revision;
        this.baseline = effectiveKeybindings(document.bindings, this.defaults);
        this.stale = false;
        this.pending.clear();
        return document;
      } catch (error) {
        if (error instanceof KeybindingsConflictError) {
          this.revision = latest.revision;
          this.stale = true;
        }
        throw error;
      }
    });
  }
}