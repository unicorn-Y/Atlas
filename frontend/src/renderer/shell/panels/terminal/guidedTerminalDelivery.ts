/** Keeps guided terminal input until the matching PTY has accepted writes. */
export const GUIDED_DELIVERY_TTL_MS = 15_000;

interface PendingDelivery {
  text: string;
  expiresAt: number;
}

type Sender = (text: string) => void;

const pending = new Map<string, PendingDelivery[]>();
const readySenders = new Map<string, Sender>();
const expiryTimers = new Map<string, ReturnType<typeof setTimeout>>();

function scheduleExpiry(key: string): void {
  const oldTimer = expiryTimers.get(key);
  if (oldTimer) clearTimeout(oldTimer);
  const queue = pending.get(key);
  if (!queue?.length) {
    expiryTimers.delete(key);
    return;
  }
  const delay = Math.max(0, Math.min(...queue.map((item) => item.expiresAt)) - Date.now());
  expiryTimers.set(key, setTimeout(() => {
    const now = Date.now();
    const remaining = (pending.get(key) ?? []).filter((item) => item.expiresAt > now);
    if (remaining.length) pending.set(key, remaining);
    else pending.delete(key);
    expiryTimers.delete(key);
    scheduleExpiry(key);
  }, delay));
}

function drain(key: string, now = Date.now()): void {
  const sender = readySenders.get(key);
  const queue = pending.get(key);
  if (!sender || !queue?.length) return;
  pending.delete(key);
  const timer = expiryTimers.get(key);
  if (timer) clearTimeout(timer);
  expiryTimers.delete(key);
  for (const item of queue) {
    if (item.expiresAt > now) sender(item.text);
  }
}

/** Queue a command for a terminal tab; ready tabs receive it immediately. */
export function queueGuidedTerminalDelivery(
  key: string,
  text: string,
  now = Date.now(),
  ttlMs = GUIDED_DELIVERY_TTL_MS,
): boolean {
  if (!key || !text.trim() || ttlMs <= 0) return false;
  if (readySenders.has(key)) {
    readySenders.get(key)?.(text);
    return true;
  }
  const queue = (pending.get(key) ?? []).filter((item) => item.expiresAt > now);
  queue.push({ text, expiresAt: now + ttlMs });
  pending.set(key, queue);
  scheduleExpiry(key);
  return true;
}

/** Register the PTY input channel and deliver unexpired commands in order. */
export function registerGuidedTerminal(key: string, send: Sender, now = Date.now()): () => void {
  readySenders.set(key, send);
  drain(key, now);
  return () => {
    if (readySenders.get(key) === send) readySenders.delete(key);
  };
}

/** Remove pending input when its terminal tab is closed or its workspace leaves. */
export function clearGuidedTerminalDelivery(key: string): void {
  pending.delete(key);
  readySenders.delete(key);
  const timer = expiryTimers.get(key);
  if (timer) clearTimeout(timer);
  expiryTimers.delete(key);
}
