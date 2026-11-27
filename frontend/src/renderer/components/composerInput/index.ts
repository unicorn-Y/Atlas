/** Pure composer trigger and request-lifecycle helpers; draft and attachment data stay with their existing owners. */

export type ComposerTrigger = '@' | '#' | '$' | '/';

export interface ComposerTriggerHit {
  readonly trigger: ComposerTrigger;
  readonly query: string;
  readonly start: number;
  readonly end: number;
  readonly quoted: boolean;
  readonly position: 'leading' | 'inline';
}

const WORD_CHAR = /[\p{L}\p{N}_]/u;
const WHITESPACE = /\s/u;

function positionOf(draft: string, start: number): ComposerTriggerHit['position'] {
  return draft.search(/\S/u) === start ? 'leading' : 'inline';
}

/** Detect a trigger at the caret; composition updates are deliberately inert. */
export function detectComposerTrigger(draft: string, caret: number, composing = false): ComposerTriggerHit | null {
  if (composing || !Number.isInteger(caret) || caret < 0 || caret > draft.length) return null;
  const before = draft.slice(0, caret);
  const quotedAt = /(?:^|\s)(@"([^"]*))$/u.exec(before);
  if (quotedAt?.[1] !== undefined && quotedAt[2] !== undefined) {
    const start = caret - quotedAt[2].length - 2;
    return { trigger: '@', query: quotedAt[2], start, end: caret, quoted: true, position: positionOf(draft, start) };
  }

  // Full-width/yen signs are common IME output for the skill trigger. Treat
  // them as `$` only when they introduce a name, never when followed by a
  // currency amount (¥100 / 价格￥99).
  const yen = /(?:^|[\s\p{L}])([¥￥])([^\s@#$¥￥]*)$/u.exec(before);
  if (yen?.[1] !== undefined && yen[2] !== undefined) {
    const symbolIndex = caret - yen[2].length - 1;
    const next = draft.charAt(caret);
    if (!/\p{N}/u.test(yen[2][0] ?? '') && !/\p{N}/u.test(next)) {
      return { trigger: '$', query: yen[2], start: symbolIndex, end: caret, quoted: false, position: positionOf(draft, symbolIndex) };
    }
  }

  // `@` may directly follow a CJK letter (e.g. “请查找@文件”), while Latin
  // email/user-name text remains ordinary prose.
  const plain = /(?:^|\s)([@#$])([^\s@#$]*)$/u.exec(before);
  if (plain?.[1] !== undefined && plain[2] !== undefined) {
    const start = caret - plain[2].length - 1;
    return {
      trigger: plain[1] as '@' | '#' | '$', query: plain[2], start, end: caret,
      quoted: false, position: positionOf(draft, start),
    };
  }

  const adjacentAt = /([\p{Script=Han}])@([^\s@#$]*)$/u.exec(before);
  if (adjacentAt?.[1] !== undefined && adjacentAt[2] !== undefined) {
    const start = caret - adjacentAt[2].length - 1;
    return { trigger: '@', query: adjacentAt[2], start, end: caret, quoted: false, position: positionOf(draft, start) };
  }

  // Scan only the current token, just as DSH does, so a slash inside a URL
  // cannot hide an earlier leading command slash or become a command itself.
  for (let index = caret - 1; index >= 0; index--) {
    const char = draft.charAt(index);
    if (WHITESPACE.test(char)) break;
    if (char !== '/') continue;
    const previous = draft.charAt(index - 1);
    if (index > 0 && WORD_CHAR.test(previous)) continue;
    if (previous === '/' || previous === ':' && index >= 2 && !WHITESPACE.test(draft.charAt(index - 2))) continue;
    return {
      trigger: '/', query: draft.slice(index + 1, caret), start: index, end: caret,
      quoted: false, position: positionOf(draft, index),
    };
  }
  return null;
}

export type ComposerLookupResult<T> = { readonly status: 'current'; readonly value: T }
  | { readonly status: 'stale' };

/** One latest-wins async lookup owner for a Composer instance; no candidate store is created here. */
export class LatestComposerLookup {
  private active: AbortController | null = null;
  private disposed = false;

  async run<T>(lookup: (signal: AbortSignal) => Promise<T>): Promise<ComposerLookupResult<T>> {
    if (this.disposed) return { status: 'stale' };
    this.cancelCurrent();
    const controller = new AbortController();
    this.active = controller;
    try {
      const value = await lookup(controller.signal);
      if (this.disposed || controller.signal.aborted || this.active !== controller) return { status: 'stale' };
      return { status: 'current', value };
    } catch (error) {
      if (this.disposed || controller.signal.aborted || this.active !== controller) return { status: 'stale' };
      throw error;
    } finally {
      if (this.active === controller) this.active = null;
    }
  }

  cancel(): void {
    this.cancelCurrent();
  }

  dispose(): void {
    this.disposed = true;
    this.cancelCurrent();
  }

  private cancelCurrent(): void {
    this.active?.abort(new DOMException('Composer lookup superseded', 'AbortError'));
    this.active = null;
  }
}

export interface AttachmentReadHandle {
  readonly signal: AbortSignal;
  /** Release this operation after staging or failure. */
  finish(): void;
}

/** Cancellation registry for active reads only; staged bytes and attachment metadata remain in existing stores. */
export class AttachmentReadCancellation {
  private readonly active = new Map<string, Set<AbortController>>();
  private disposed = false;

  begin(key: string): AttachmentReadHandle {
    const controller = new AbortController();
    if (this.disposed) controller.abort(new DOMException('Composer attachment draft disposed', 'AbortError'));
    else {
      let group = this.active.get(key);
      if (!group) { group = new Set(); this.active.set(key, group); }
      group.add(controller);
    }
    let finished = false;
    return {
      signal: controller.signal,
      finish: () => {
        if (finished) return;
        finished = true;
        const group = this.active.get(key);
        group?.delete(controller);
        if (group?.size === 0) this.active.delete(key);
      },
    };
  }

  cancel(key: string): number {
    const group = this.active.get(key);
    if (!group) return 0;
    for (const controller of group) controller.abort(new DOMException('Composer attachment read cancelled', 'AbortError'));
    this.active.delete(key);
    return group.size;
  }

  cancelAll(): number {
    let count = 0;
    for (const key of [...this.active.keys()]) count += this.cancel(key);
    return count;
  }

  dispose(): void {
    this.disposed = true;
    this.cancelAll();
  }
}
