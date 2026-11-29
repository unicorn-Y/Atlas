import { describe, expect, it } from 'vitest';
import {
  conversationHostKey,
  conversationHostMode,
  conversationSurfaceState,
  floatingConversationState,
  normalizeConversationHost,
  readConversationHost,
  setConversationHostFloating,
  setConversationHostSurface,
  toggleConversationHost,
  writeConversationHost,
  type ConversationHostStorage,
} from './conversationHostState';

function memoryStorage(): ConversationHostStorage & { values: Map<string, string> } {
  const values = new Map<string, string>();
  return {
    values,
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => { values.set(key, value); },
    removeItem: (key) => { values.delete(key); },
  };
}

describe('conversation host state', () => {
  it('models docked, full-width conversation and three floating states', () => {
    expect(conversationHostMode(null)).toBe('docked');
    expect(conversationHostMode(conversationSurfaceState())).toBe('conversation');
    expect(conversationHostMode(floatingConversationState('collapsed'))).toBe('floating');
    expect(toggleConversationHost(null)).toEqual(floatingConversationState('collapsed'));
    expect(toggleConversationHost(conversationSurfaceState())).toBeNull();
    expect(setConversationHostFloating(floatingConversationState('expanded'), 'minimized')).toEqual(floatingConversationState('minimized'));
    expect(setConversationHostSurface(floatingConversationState('expanded'), 'conversation')).toEqual(conversationSurfaceState());
  });

  it('keeps view memory per workspace and owner, including the blank draft', () => {
    const storage = memoryStorage();
    writeConversationHost('D:/Atlas', 'task-1', conversationSurfaceState(), storage);
    writeConversationHost('D:/Atlas', 'task-2', floatingConversationState('minimized'), storage);
    writeConversationHost('D:/Atlas', '__draft__', floatingConversationState('collapsed'), storage);
    expect(readConversationHost('D:/Atlas', 'task-1', storage)).toEqual(conversationSurfaceState());
    expect(readConversationHost('D:/Atlas', 'task-2', storage)).toEqual(floatingConversationState('minimized'));
    expect(readConversationHost('D:/Atlas', '__draft__', storage)).toEqual(floatingConversationState('collapsed'));
    expect(readConversationHost('D:/Other', 'task-1', storage)).toBeNull();
    expect(conversationHostKey('D:/Atlas', 'task-1')).toContain(encodeURIComponent('D:/Atlas'));
  });

  it('normalizes bad persisted values and clears when docked', () => {
    expect(normalizeConversationHost(null)).toBeNull();
    expect(normalizeConversationHost({ surface: 'unknown' })).toBeNull();
    expect(normalizeConversationHost({ surface: 'floating', floating: 'nonsense' })).toEqual(floatingConversationState('collapsed'));
    expect(normalizeConversationHost({ surface: 'conversation', floating: 'expanded' })).toEqual(conversationSurfaceState());
    const storage = memoryStorage();
    writeConversationHost('D:/Atlas', 'task-1', floatingConversationState('expanded'), storage);
    writeConversationHost('D:/Atlas', 'task-1', null, storage);
    expect(readConversationHost('D:/Atlas', 'task-1', storage)).toBeNull();
    expect(storage.values.has(conversationHostKey('D:/Atlas', 'task-1'))).toBe(false);
  });
});
