import { describe, expect, it, vi } from 'vitest';
import { parseInjectedBaseline, RemoteAccessState } from './remoteAccess';

describe('remote access client snapshot', () => {
  it('treats the owner as allowed everywhere and runs whenAccess synchronously', () => {
    const state = new RemoteAccessState({ type: 'baseline', owner: true });
    expect(state.owner).toBe(true);
    expect(state.global('conversations/create').getSnapshot()).toBe(true);
    expect(state.resource('session', 'anything', 'conversations/read').getSnapshot()).toBe(true);
    const dispose = vi.fn();
    const setup = vi.fn(() => dispose);
    const stop = state.whenAccess('conversations/create', setup);
    expect(setup).toHaveBeenCalledTimes(1);
    stop();
    expect(dispose).toHaveBeenCalledTimes(1);
  });

  it('answers per resource and follows upsert/remove frames', () => {
    const state = new RemoteAccessState({
      type: 'baseline', owner: false,
      grants: [{ resource: { kind: 'session', id: 'a' }, actions: ['conversations/read'] }],
    });
    expect(state.resource('session', 'a', 'conversations/read').getSnapshot()).toBe(true);
    expect(state.resource('session', 'b', 'conversations/read').getSnapshot()).toBe(false);
    expect(state.global('conversations/create').getSnapshot()).toBe(false);

    state.update({ type: 'upsert', grant: { resource: { kind: 'session', id: 'b' }, actions: ['conversations/read'] } });
    expect(state.resource('session', 'b', 'conversations/read').getSnapshot()).toBe(true);
    state.update({ type: 'remove', resource: { kind: 'session', id: 'b' } });
    expect(state.resource('session', 'b', 'conversations/read').getSnapshot()).toBe(false);
  });

  it('mounts, disposes, and remounts whenAccess effects across access changes', () => {
    const state = new RemoteAccessState({ type: 'baseline', owner: false, grants: [] });
    const mounted = vi.fn();
    const disposed = vi.fn();
    const stop = state.whenAccess('conversations/create', () => {
      mounted();
      return disposed;
    });
    expect(mounted).not.toHaveBeenCalled();

    state.update({ type: 'upsert', grant: { resource: { kind: 'global' }, actions: ['conversations/create'] } });
    expect(mounted).toHaveBeenCalledTimes(1);

    state.update({ type: 'remove', resource: { kind: 'global' } });
    expect(disposed).toHaveBeenCalledTimes(1);

    state.update({ type: 'upsert', grant: { resource: { kind: 'global' }, actions: ['conversations/create'] } });
    expect(mounted).toHaveBeenCalledTimes(2);
    stop();
    expect(disposed).toHaveBeenCalledTimes(2);
  });

  it('disposes effects and closes answers when a non-owner stream fails', () => {
    const state = new RemoteAccessState({
      type: 'baseline', owner: false,
      grants: [{ resource: { kind: 'session', id: 'a' }, actions: ['conversations/read'] }],
    });
    const disposed = vi.fn();
    state.whenResourceAccess('session', 'a', 'conversations/read', () => disposed);
    state.unavailable();
    expect(disposed).toHaveBeenCalledTimes(1);
    expect(state.resource('session', 'a', 'conversations/read').getSnapshot()).toBe(false);
  });

  it('validates an injected baseline', () => {
    expect(parseInjectedBaseline(undefined)).toBeUndefined();
    expect(parseInjectedBaseline({ type: 'baseline', owner: true })).toEqual({ type: 'baseline', owner: true });
    expect(() => parseInjectedBaseline({ type: 'upsert' })).toThrow(TypeError);
    expect(() => parseInjectedBaseline({
      type: 'baseline', owner: false, grants: [{ resource: { kind: 'session' }, actions: ['x'] }],
    })).toThrow(TypeError);
  });
});