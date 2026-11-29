/**
 * Voice-to-composer insertion contract.
 *
 * VoiceInputPanel only produces a transcript string. The composer owns the
 * editor state, so this module describes how a transcript should be merged
 * without moving the caret unexpectedly:
 *
 * - the insertion point is captured when recording starts;
 * - a transcript is inserted there, replacing the snapshot selection;
 * - if the user typed while recognition was running, their current caret wins
 *   ("user typing takes over") and the transcript lands where the caret is now.
 */

export interface VoiceEditorSnapshot {
  readonly text: string;
  readonly selectionStart: number;
  readonly selectionEnd: number;
}

export interface VoiceInsertionResult {
  readonly text: string;
  readonly caret: number;
  /** Characters actually inserted after spacing heuristics. */
  readonly inserted: string;
  /** True when the selection snapshot no longer matched and the live caret was used. */
  readonly followedLiveCaret: boolean;
}

function clamp(value: number, min: number, max: number): number {
  if (!Number.isFinite(value)) return max;
  return Math.min(Math.max(Math.floor(value), min), max);
}

/** Snapshot the editor when the microphone session begins. */
export function captureVoiceEditorSnapshot(
  text: string,
  selectionStart: number,
  selectionEnd: number,
): VoiceEditorSnapshot {
  const length = text.length;
  const start = clamp(selectionStart, 0, length);
  const end = clamp(selectionEnd, start, length);
  return { text, selectionStart: start, selectionEnd: end };
}

const CJK = /[\u3400-\u9fff\uf900-\ufaff]/;
const SENTENCE_BREAK = /[。！？.!?；;：:]/;

function needsSpaceBefore(previous: string, transcript: string): boolean {
  if (!previous || !transcript) return false;
  const left = previous.slice(-1);
  const right = transcript[0];
  if (/\s/.test(left) || /\s/.test(right)) return false;
  if (SENTENCE_BREAK.test(left) || SENTENCE_BREAK.test(right)) return false;
  if (CJK.test(left) || CJK.test(right)) return false;
  return true;
}

function needsSpaceAfter(next: string, transcript: string): boolean {
  if (!next || !transcript) return false;
  const left = transcript.slice(-1);
  const right = next[0];
  if (/\s/.test(left) || /\s/.test(right)) return false;
  if (SENTENCE_BREAK.test(left) || SENTENCE_BREAK.test(right)) return false;
  if (CJK.test(left) || CJK.test(right)) return false;
  return true;
}

/**
 * Merge one final transcript into the editor.
 *
 * @param snapshot - editor state captured when recording started.
 * @param current - the live editor state at transcript time.
 * @param transcript - final ASR text; whitespace-only input is a no-op.
 * @param liveSelection - current selection; defaults to the end of `current.text`.
 */
export function insertVoiceTranscript(
  snapshot: VoiceEditorSnapshot,
  current: VoiceEditorSnapshot,
  transcript: string,
  liveSelection?: { readonly start: number; readonly end: number },
): VoiceInsertionResult {
  const clean = transcript.replace(/\s+/g, ' ').trim();
  if (!clean) {
    return { text: current.text, caret: current.selectionStart, inserted: '', followedLiveCaret: false };
  }
  const sameAsSnapshot = current.text === snapshot.text;
  const useSnapshot = sameAsSnapshot && !liveSelection;
  const length = current.text.length;
  const rawStart = liveSelection ? liveSelection.start : useSnapshot ? snapshot.selectionStart : current.selectionStart;
  const rawEnd = liveSelection ? liveSelection.end : useSnapshot ? snapshot.selectionEnd : current.selectionEnd;
  const start = clamp(rawStart, 0, length);
  const end = clamp(rawEnd, start, length);
  const before = current.text.slice(0, start);
  const after = current.text.slice(end);
  // Boundary spacing only applies to a collapsed caret; an explicit selection
  // replacement keeps the user's surrounding punctuation intact.
  const collapsed = start === end;
  const lead = collapsed && needsSpaceBefore(before, clean) ? ' ' : '';
  const trail = collapsed && needsSpaceAfter(after, clean) ? ' ' : '';
  const inserted = `${lead}${clean}${trail}`;
  const text = `${before}${inserted}${after}`;
  return {
    text,
    caret: start + lead.length + clean.length,
    inserted,
    followedLiveCaret: !useSnapshot || start !== snapshot.selectionStart || end !== snapshot.selectionEnd,
  };
}

/** Replace a range with the transcript (used by "confirm" flows without a snapshot). */
export function replaceSelectionWithTranscript(
  value: string,
  selectionStart: number,
  selectionEnd: number,
  transcript: string,
): VoiceInsertionResult {
  const snapshot = captureVoiceEditorSnapshot(value, selectionStart, selectionEnd);
  return insertVoiceTranscript(snapshot, snapshot, transcript, { start: selectionStart, end: selectionEnd });
}
