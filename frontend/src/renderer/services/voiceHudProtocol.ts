import { t } from './i18n';
export type HudStatus = 'idle' | 'connecting' | 'preparing' | 'listening' | 'finishing' | 'review' | 'error';
export interface HudState { status: HudStatus; detail: string; transcript: string; partialTranscript: string; committedTranscript: string }
export interface HudMessage { type?: string; text?: string; detail?: string; progress?: number }

export const initialHudState = (): HudState => ({ status: 'idle', detail: t("点击麦克风开始听写"), transcript: '', partialTranscript: '', committedTranscript: '' });

/** Insert recognized text at the current selection without replacing the rest of a draft. */
export function insertTextAtSelection(value: string, text: string, selectionStart: number, selectionEnd = selectionStart) {
  const start = Math.max(0, Math.min(value.length, Math.trunc(selectionStart)));
  const end = Math.max(start, Math.min(value.length, Math.trunc(selectionEnd)));
  const inserted = text.trim();
  const nextValue = value.slice(0, start) + inserted + value.slice(end);
  const caret = start + inserted.length;
  return { value: nextValue, selectionStart: caret, selectionEnd: caret };
}

export function reduceHudMessage(state: HudState, message: HudMessage): HudState {
  if (message.type === 'preparing') return { ...state, status: 'preparing', detail: message.detail || t("正在准备本地语音模型…") };
  if (message.type === 'progress') return { ...state, status: 'preparing', detail: t(`正在准备语音模型 ${Math.round((message.progress ?? 0) * 100)}%`) };
  if (message.type === 'ready') return { ...state, status: 'listening', detail: t("正在聆听") };
  if (message.type === 'partial') {
    const partialTranscript = message.text?.trim() ?? '';
    return { ...state, partialTranscript, transcript: [state.committedTranscript, partialTranscript].filter(Boolean).join(' ') };
  }
  if (message.type === 'final' && message.text?.trim()) {
    const committedTranscript = `${state.committedTranscript}${state.committedTranscript ? ' ' : ''}${message.text.trim()}`.slice(-12000);
    return { ...state, committedTranscript, partialTranscript: '', transcript: committedTranscript };
  }
  if (message.type === 'error') return { ...state, status: 'error', detail: message.detail || t("语音识别失败") };
  return state;
}
