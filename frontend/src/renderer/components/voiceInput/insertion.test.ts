import { describe, expect, it } from 'vitest';
import {
  captureVoiceEditorSnapshot, insertVoiceTranscript, replaceSelectionWithTranscript,
} from './insertion';

describe('voice cursor insertion contract', () => {
  it('inserts a transcript at the captured caret, not at the end', () => {
    const snapshot = captureVoiceEditorSnapshot('hello world', 5, 5);
    const result = insertVoiceTranscript(snapshot, snapshot, 'there');
    expect(result.text).toBe('hello there world');
    expect(result.caret).toBe(11);
    expect(result.followedLiveCaret).toBe(false);
  });

  it('replaces the selection captured when recording started', () => {
    const snapshot = captureVoiceEditorSnapshot('hello old world', 6, 9);
    const result = insertVoiceTranscript(snapshot, snapshot, 'new');
    expect(result.text).toBe('hello new world');
    expect(result.caret).toBe(9);
  });

  it('follows the live caret when the user typed during recognition', () => {
    const snapshot = captureVoiceEditorSnapshot('hello', 5, 5);
    const current = captureVoiceEditorSnapshot('hello world', 11, 11);
    const result = insertVoiceTranscript(snapshot, current, 'voice');
    expect(result.text).toBe('hello world voice');
    expect(result.caret).toBe(17);
    expect(result.followedLiveCaret).toBe(true);
  });

  it('adds spaces around latin words but not around CJK or punctuation', () => {
    const snapshot = captureVoiceEditorSnapshot('hello', 5, 5);
    expect(insertVoiceTranscript(snapshot, snapshot, 'there').text).toBe('hello there');
    expect(insertVoiceTranscript(snapshot, snapshot, '。').text).toBe('hello。');
    expect(insertVoiceTranscript(captureVoiceEditorSnapshot('你好', 2, 2), captureVoiceEditorSnapshot('你好', 2, 2), '世界').text).toBe('你好世界');
  });

  it('ignores whitespace-only transcripts and clamps out-of-range selections', () => {
    const snapshot = captureVoiceEditorSnapshot('abc', 99, -3);
    expect(snapshot.selectionStart).toBe(3);
    expect(snapshot.selectionEnd).toBe(3);
    expect(insertVoiceTranscript(snapshot, snapshot, '   ').text).toBe('abc');
    expect(replaceSelectionWithTranscript('abc', 1, 2, 'X').text).toBe('aXc');
  });
});
