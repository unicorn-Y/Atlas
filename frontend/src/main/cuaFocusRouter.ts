/**
 * Cross-window focus routing for the CUA PiP / indicator.
 *
 * The PiP preview and the operation indicator are separate always-on-top
 * surfaces; clicking either must return the user to the Atlas window that owns
 * the active CUA session without guessing between multiple chat windows. This
 * module owns the ordering (exact session → exact conversation → latest active
 * session → fallback) and stays free of Electron so it can be tested.
 */

import { CUA_FOCUS_SESSION_CHANNEL } from '../shared/ipc.js';

export { CUA_FOCUS_SESSION_CHANNEL };

export interface CuaFocusTarget {
  sessionId?: string;
  conversationId?: string;
  updatedAt: number;
}

export interface CuaFocusWindowLike {
  isDestroyed(): boolean;
  isMinimized?(): boolean;
  restore?(): void;
  show?(): void;
  focus?(): void;
  webContents?: { send(channel: string, payload: unknown): void };
}

export interface CuaFocusRequest {
  sessionId?: string;
  conversationId?: string;
}

export interface CuaFocusResult {
  routed: boolean;
  sessionId?: string;
  conversationId?: string;
  reason: 'session' | 'conversation' | 'latest' | 'fallback' | 'none';
}

type FocusCallback = (request: CuaFocusRequest) => boolean;

/** A single registered target: at most one active CUA session per window. */
export class CuaFocusRouter {
  private readonly targets = new Map<CuaFocusWindowLike, CuaFocusTarget>();
  private focusCallback: FocusCallback | null = null;
  private readonly now: () => number;

  constructor(now: () => number = Date.now) {
    this.now = now;
  }

  setFocusCallback(callback: FocusCallback | null): void {
    this.focusCallback = callback;
  }

  register(window: CuaFocusWindowLike, target: Omit<CuaFocusTarget, 'updatedAt'> = {}): void {
    this.targets.set(window, { ...target, updatedAt: this.now() });
  }

  update(request: CuaFocusRequest): CuaFocusTarget | null {
    const target = this.findWindowTarget(request.sessionId, request.conversationId);
    if (!target) return null;
    const next: CuaFocusTarget = {
      ...target,
      ...(request.sessionId ? { sessionId: request.sessionId } : {}),
      ...(request.conversationId ? { conversationId: request.conversationId } : {}),
      updatedAt: this.now(),
    };
    this.targets.set(target.window, next);
    return { ...next };
  }

  unregister(window: CuaFocusWindowLike): void {
    this.targets.delete(window);
  }

  /** Focus and notify the best window; returns the routing decision. */
  route(request: CuaFocusRequest = {}): CuaFocusResult {
    this.prune();
    const match = this.pick(request);
    if (!match) {
      if (this.focusCallback?.(request)) return { routed: true, ...request, reason: 'fallback' };
      return { routed: false, reason: 'none' };
    }
    const { window, target, reason } = match;
    if (window.isDestroyed()) {
      this.targets.delete(window);
      if (this.focusCallback?.(request)) return { routed: true, ...request, reason: 'fallback' };
      return { routed: false, reason: 'none' };
    }
    if (window.isMinimized?.()) window.restore?.();
    window.show?.();
    window.focus?.();
    try {
      window.webContents?.send(CUA_FOCUS_SESSION_CHANNEL, {
        ...request,
        sessionId: request.sessionId ?? target.sessionId,
        conversationId: request.conversationId ?? target.conversationId,
      });
    } catch {
      /* A window can disappear between the focus and the send. */
    }
    return {
      routed: true,
      sessionId: target.sessionId,
      conversationId: target.conversationId,
      reason,
    };
  }

  size(): number {
    return this.targets.size;
  }

  private prune(): void {
    for (const window of this.targets.keys()) {
      if (window.isDestroyed()) this.targets.delete(window);
    }
  }

  private pick(request: CuaFocusRequest): {
    window: CuaFocusWindowLike; target: CuaFocusTarget;
    reason: CuaFocusResult['reason'];
  } | null {
    const alive = [...this.targets.entries()].filter(([window]) => !window.isDestroyed());
    if (request.sessionId) {
      const exact = alive.find(([, target]) => target.sessionId === request.sessionId);
      if (exact) return { window: exact[0], target: exact[1], reason: 'session' };
    }
    if (request.conversationId) {
      const conversation = alive.find(([, target]) => target.conversationId === request.conversationId);
      if (conversation) return { window: conversation[0], target: conversation[1], reason: 'conversation' };
    }
    const active = alive
      .filter(([, target]) => Boolean(target.sessionId))
      .sort((left, right) => right[1].updatedAt - left[1].updatedAt)[0];
    if (active) {
      return { window: active[0], target: active[1], reason: 'latest' };
    }
    const fallback = alive.sort((left, right) => right[1].updatedAt - left[1].updatedAt)[0];
    return fallback ? { window: fallback[0], target: fallback[1], reason: 'fallback' } : null;
  }

  private findWindowTarget(sessionId?: string, conversationId?: string): {
    window: CuaFocusWindowLike; target: CuaFocusTarget;
  } | null {
    if (!sessionId && !conversationId) return null;
    const alive = [...this.targets.entries()].filter(([window]) => !window.isDestroyed());
    const match = alive.find(([, target]) => (
      (sessionId && target.sessionId === sessionId)
      || (conversationId && target.conversationId === conversationId)
    ));
    return match ? { window: match[0], target: match[1] } : null;
  }
}