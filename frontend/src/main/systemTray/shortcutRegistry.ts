/**
 * Main-process global shortcut registry.
 *
 * Electron's `globalShortcut` is a flat OS-level table: registering the same
 * accelerator twice silently fails for the second caller, unregistering one
 * owner kills the key for everyone, and a bad accelerator string can throw.
 * This registry owns that table instead of scattering raw `globalShortcut`
 * calls across electron.ts:
 *
 *  - validates accelerator syntax (same grammar the app already exposes:
 *    CommandOrControl/Control/Alt/Shift/Super + key, max 3 modifiers);
 *  - rejects OS-reserved combinations (Alt+F4, Super+L, Command+Tab, ...) and
 *    reports a reason the Settings UI can show;
 *  - enforces mutual exclusion (one accelerator has exactly one owner), so a
 *    conflict is surfaced instead of silently failing at the OS;
 *  - makes rebinding atomic: the new accelerator is registered first and the
 *    old one is only unregistered after success, so a failed rebind keeps the
 *    previous working key;
 *  - unregisters everything on `dispose()`.
 *
 * The module is pure: registration is injected (`GlobalShortcutAdapter`), so
 * tests exercise the whole state machine without booting Electron.
 */

export type AcceleratorValidationCode =
  | 'empty'
  | 'too-long'
  | 'format'
  | 'modifier'
  | 'key'
  | 'reserved';

export type AcceleratorValidation =
  | { readonly ok: true; readonly accelerator: string; readonly signature: string }
  | { readonly ok: false; readonly error: string; readonly code: AcceleratorValidationCode };

export type ShortcutRegistrationStatus = 'registered' | 'invalid' | 'conflict' | 'unavailable';

export type ShortcutRegistrationResult = {
  readonly id: string;
  /** The accelerator this call attempted. */
  readonly accelerator: string | null;
  readonly status: ShortcutRegistrationStatus;
  /** Present for every non-registered status. */
  readonly error?: string;
  /** The accelerator that was registered before the call (null for a new id). */
  readonly previous: string | null;
  /** Set for conflicts: the id already owning the accelerator. */
  readonly conflictingId?: string;
};

export type GlobalShortcutAdapter = {
  /** `globalShortcut.register`; returns false when the OS refuses the key. */
  register(accelerator: string, handler: () => void): boolean;
  /** `globalShortcut.unregister`. */
  unregister(accelerator: string): void;
};

export type ShortcutRegistryOptions = {
  readonly adapter: GlobalShortcutAdapter;
  /** Defaults to `process.platform`; tests pin it. */
  readonly platform?: string;
  /** Extra accelerators that are off limits (merged with the built-in list). */
  readonly reserved?: readonly string[];
  readonly onError?: (error: unknown) => void;
};

export type ShortcutEntry = {
  readonly id: string;
  readonly accelerator: string;
  readonly registered: boolean;
};

type StoredEntry = {
  accelerator: string;
  signature: string;
  handler: () => void;
  registered: boolean;
};

const ALLOWED_MODIFIERS = new Set(['CommandOrControl', 'Control', 'Alt', 'Shift', 'Super']);

const NAMED_KEYS = new Set([
  'Space', 'Escape', 'Tab', 'Return', 'Backspace', 'Delete', 'Insert', 'Home', 'End',
  'PageUp', 'PageDown', 'Up', 'Down', 'Left', 'Right', 'Plus', 'Minus', 'Comma', 'Period',
]);

/** Application-level reserved accelerators (kept in sync with electron.ts). */
export const RESERVED_ACCELERATORS: readonly string[] = [
  'Alt+F4', 'Control+F4', 'CommandOrControl+Q', 'Control+Q', 'CommandOrControl+W', 'Control+W',
  'Super+L', 'Super+Tab', 'CommandOrControl+Alt+Delete',
];

/** Accelerators the OS itself owns; registering them always fails or is unsafe. */
export const PLATFORM_RESERVED_ACCELERATORS: Readonly<Record<string, readonly string[]>> = {
  darwin: [
    'Command+Tab', 'Command+Space', 'Command+Q', 'Command+W',
    'Control+Up', 'Control+Down', 'Control+Left', 'Control+Right',
    'Command+Control+F', 'Command+Shift+3', 'Command+Shift+4', 'Command+Shift+5',
  ],
  win32: [
    'Super+L', 'Super+Tab', 'Super+D', 'Super+E', 'Alt+Tab', 'Alt+F4',
    'Control+Shift+Escape', 'Control+Alt+Delete',
  ],
  linux: ['Super+L', 'Super+Tab', 'Alt+Tab', 'Control+Alt+Delete'],
};

const MODIFIER_CANONICAL: Readonly<Record<string, string>> = {
  commandorcontrol: 'CommandOrControl',
  cmdorctrl: 'CommandOrControl',
  commandorctrl: 'CommandOrControl',
  control: 'Control',
  ctrl: 'Control',
  alt: 'Alt',
  option: 'Alt',
  shift: 'Shift',
  super: 'Super',
  meta: 'Super',
  win: 'Super',
  cmd: 'CommandOrControl',
  command: 'CommandOrControl',
};

const MODIFIER_ORDER = ['COMMAND', 'CONTROL', 'ALT', 'SHIFT', 'SUPER'] as const;

function normalizeModifier(token: string, platform: string): string | null {
  switch (MODIFIER_CANONICAL[token.toLowerCase()]) {
    case 'CommandOrControl': return platform === 'darwin' ? 'COMMAND' : 'CONTROL';
    case 'Control': return 'CONTROL';
    case 'Alt': return 'ALT';
    case 'Shift': return 'SHIFT';
    case 'Super': return 'SUPER';
    default: return null;
  }
}

/**
 * Canonical comparison key. `CommandOrControl` is Ctrl on Windows/Linux and
 * Command on macOS; on Windows the two spellings are the same physical chord,
 * so they must collide, while on macOS they are distinct.
 */
export function acceleratorSignature(value: string, platform: string = process.platform): string {
  const parts = value.split('+').map((part) => part.trim()).filter(Boolean);
  if (parts.length < 2) return '';
  const modifiers: string[] = [];
  let key = '';
  for (const part of parts) {
    const normalized = normalizeModifier(part, platform);
    if (normalized !== null) {
      if (!modifiers.includes(normalized)) modifiers.push(normalized);
    } else {
      key = part.toUpperCase();
    }
  }
  if (!key) return '';
  modifiers.sort((left, right) => MODIFIER_ORDER.indexOf(left as (typeof MODIFIER_ORDER)[number])
    - MODIFIER_ORDER.indexOf(right as (typeof MODIFIER_ORDER)[number]));
  return [...modifiers, key].join('+');
}

function reservedSet(platform: string, extra: readonly string[]): Set<string> {
  const values = [...RESERVED_ACCELERATORS, ...(PLATFORM_RESERVED_ACCELERATORS[platform] ?? []), ...extra];
  return new Set(values.map((value) => acceleratorSignature(value, platform)).filter(Boolean));
}

/**
 * Validate one accelerator. Mirrors the grammar Settings already accepts,
 * but canonicalizes modifier casing and rejects platform-reserved chords.
 */
export function validateAccelerator(
  value: string,
  options: { platform?: string; reserved?: readonly string[] } = {},
): AcceleratorValidation {
  const platform = options.platform ?? process.platform;
  const accelerator = value.trim();
  if (!accelerator) return { ok: false, code: 'empty', error: '请填写快捷键。' };
  if (accelerator.length > 80) return { ok: false, code: 'too-long', error: '请填写长度不超过 80 个字符的快捷键。' };
  const rawParts = accelerator.split('+').map((part) => part.trim());
  const rawKey = rawParts.pop() ?? '';
  if (!rawKey || rawParts.length === 0 || rawParts.length > 3) {
    return { ok: false, code: 'format', error: '格式示例：CommandOrControl+Shift+Space。' };
  }
  const modifiers: string[] = [];
  for (const part of rawParts) {
    const canonical = MODIFIER_CANONICAL[part.toLowerCase()];
    if (canonical === undefined || !ALLOWED_MODIFIERS.has(canonical)) {
      return { ok: false, code: 'format', error: '格式示例：CommandOrControl+Shift+Space。' };
    }
    if (modifiers.includes(canonical)) {
      return { ok: false, code: 'format', error: '同一个修饰键不能重复。' };
    }
    modifiers.push(canonical);
  }
  if (!modifiers.some((modifier) => modifier !== 'Shift')) {
    return { ok: false, code: 'modifier', error: '快捷键必须有 Ctrl、Alt、CommandOrControl 或 Super 修饰键。' };
  }
  const key = rawKey;
  const validKey = /^[A-Z0-9]$/i.test(key)
    || /^F(?:[1-9]|1[0-9]|2[0-4])$/i.test(key)
    || [...NAMED_KEYS].some((candidate) => candidate.toLowerCase() === key.toLowerCase());
  if (!validKey) return { ok: false, code: 'key', error: '不支持这个按键名称。' };
  const canonicalKey = [...NAMED_KEYS].find((candidate) => candidate.toLowerCase() === key.toLowerCase())
    ?? key.toUpperCase();
  const canonical = [...modifiers, canonicalKey].join('+');
  const signature = acceleratorSignature(canonical, platform);
  if (!signature) return { ok: false, code: 'format', error: '格式示例：CommandOrControl+Shift+Space。' };
  if (reservedSet(platform, options.reserved ?? []).has(signature)) {
    return { ok: false, code: 'reserved', error: '这个快捷键保留给系统或应用，不能分配。' };
  }
  return { ok: true, accelerator: canonical, signature };
}

/**
 * One-writer registry for the OS global shortcut table.
 *
 * Handlers run in the main process and must not call `show()`/`focus()`:
 * a global shortcut should route an action, never steal focus. The registry
 * itself performs no window activation, which keeps the "no focus theft"
 * contract enforceable by review.
 */
export class ShortcutRegistry {
  private readonly adapter: GlobalShortcutAdapter;
  private readonly platform: string;
  private readonly reserved: readonly string[];
  private readonly onError: ((error: unknown) => void) | undefined;
  private readonly entries = new Map<string, StoredEntry>();
  private disposed = false;

  constructor(options: ShortcutRegistryOptions) {
    this.adapter = options.adapter;
    this.platform = options.platform ?? process.platform;
    this.reserved = options.reserved ?? [];
    this.onError = options.onError;
  }

  /** Register a new id; an existing id is rebound (keeps its old handler if none is passed). */
  register(id: string, accelerator: string | null, handler: () => void): ShortcutRegistrationResult {
    return this.rebind(id, accelerator, handler);
  }

  /**
   * Change one owner's accelerator.
   *
   * Ordering is register-new-then-unregister-old: a failed register leaves the
   * previous live key untouched. Re-passing the current accelerator only swaps
   * the handler and performs no OS call.
   */
  rebind(id: string, accelerator: string | null, handler?: () => void): ShortcutRegistrationResult {
    if (this.disposed) {
      return { id, accelerator, status: 'unavailable', error: '快捷键注册器已释放。', previous: null };
    }
    const existing = this.entries.get(id);
    const previous = existing?.accelerator ?? null;
    if (accelerator === null) {
      if (existing) this.unregisterInternal(id);
      return { id, accelerator: null, status: 'invalid', error: '请填写快捷键。', previous };
    }
    if (existing && !handler) handler = existing.handler;
    if (!handler) {
      return { id, accelerator, status: 'invalid', error: '缺少快捷键处理函数。', previous };
    }
    const validation = validateAccelerator(accelerator, { platform: this.platform, reserved: this.reserved });
    if (!validation.ok) {
      return { id, accelerator, status: 'invalid', error: validation.error, previous };
    }
    const conflictingId = this.conflictId(validation.signature, id);
    if (conflictingId !== null) {
      return {
        id, accelerator: validation.accelerator, status: 'conflict', previous, conflictingId,
        error: `快捷键已被「${conflictingId}」占用，请换一组按键。`,
      };
    }
    if (existing && existing.signature === validation.signature) {
      existing.handler = handler;
      return { id, accelerator: existing.accelerator, status: 'registered', previous };
    }
    let registered = false;
    try {
      registered = this.adapter.register(validation.accelerator, this.trampoline(id));
    } catch (error) {
      this.onError?.(error);
      return { id, accelerator: validation.accelerator, status: 'unavailable', error: '系统未能注册此快捷键。', previous };
    }
    if (!registered) {
      return {
        id, accelerator: validation.accelerator, status: 'unavailable', previous,
        error: '系统未能注册此快捷键，可能已被其他应用占用。',
      };
    }
    if (existing?.registered) this.safeUnregister(existing.accelerator);
    this.entries.set(id, {
      accelerator: validation.accelerator,
      signature: validation.signature,
      handler,
      registered: true,
    });
    return { id, accelerator: validation.accelerator, status: 'registered', previous };
  }

  /** Release one owner's accelerator. */
  unregister(id: string): boolean {
    if (this.disposed) return false;
    return this.unregisterInternal(id);
  }

  /** Apply a default binding set; ids without a current handler are skipped. */
  reset(bindings: readonly { id: string; accelerator: string | null }[]): ShortcutRegistrationResult[] {
    return bindings.map((binding) => this.rebind(binding.id, binding.accelerator));
  }

  /** The id that already owns this accelerator, or null. */
  conflictWith(accelerator: string, exceptId?: string): string | null {
    const validation = validateAccelerator(accelerator, { platform: this.platform, reserved: this.reserved });
    if (!validation.ok) return null;
    return this.conflictId(validation.signature, exceptId);
  }

  get(id: string): ShortcutEntry | null {
    const entry = this.entries.get(id);
    return entry ? { id, accelerator: entry.accelerator, registered: entry.registered } : null;
  }

  entriesSnapshot(): readonly ShortcutEntry[] {
    return [...this.entries].map(([id, entry]) => ({ id, accelerator: entry.accelerator, registered: entry.registered }));
  }

  /** Unregister every owned accelerator; idempotent. */
  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    for (const id of [...this.entries.keys()]) this.unregisterInternal(id);
    this.entries.clear();
  }

  private conflictId(signature: string, exceptId?: string): string | null {
    for (const [id, entry] of this.entries) {
      if (id === exceptId) continue;
      if (entry.signature === signature) return id;
    }
    return null;
  }

  /**
   * Stable OS handler: it resolves the current handler at invocation time, so
   * swapping a handler never requires re-registering (and never leaves the OS
   * pointing at a stale closure).
   */
  private trampoline(id: string): () => void {
    return () => {
      this.entries.get(id)?.handler();
    };
  }

  private unregisterInternal(id: string): boolean {
    const entry = this.entries.get(id);
    if (!entry) return false;
    if (entry.registered) this.safeUnregister(entry.accelerator);
    this.entries.delete(id);
    return true;
  }

  private safeUnregister(accelerator: string): void {
    try {
      this.adapter.unregister(accelerator);
    } catch (error) {
      this.onError?.(error);
    }
  }
}