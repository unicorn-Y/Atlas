/** Document-wide input tracking shared by tooltip last-input and focus-ring policy. */
export const INPUT_MODALITY = { pointer: 'pointer', keyboard: 'keyboard' } as const;
export const INPUT_MODALITY_ATTRIBUTE = 'data-input-modality';

const FOCUS_NAVIGATION = new Set(['Tab', 'Home', 'End', 'PageUp', 'PageDown']);

type KeyboardLike = { key: string; isComposing?: boolean; keyCode?: number; nativeEvent?: { isComposing?: boolean; keyCode?: number } };

/** IME composition can report VK_PROCESSKEY (229) after compositionend. */
export function isImeComposing(event: KeyboardLike): boolean {
  return Boolean(event.isComposing || event.nativeEvent?.isComposing || event.keyCode === 229 || event.nativeEvent?.keyCode === 229);
}

/** True for an Enter that may submit; callers still apply their modifier policy. */
export function isSubmitEnter(event: KeyboardLike): boolean {
  return event.key === 'Enter' && !isImeComposing(event);
}

let pointer = false;
let pointerOwnsFocus = false;
let keyFocusOrigin: EventTarget | undefined;

function publish(): void {
  document.documentElement.setAttribute(INPUT_MODALITY_ATTRIBUTE, pointerOwnsFocus ? INPUT_MODALITY.pointer : INPUT_MODALITY.keyboard);
}

/** Whether the last input came from a pointer, independently of focus-ring ownership. */
export function pointerModality(): boolean {
  return pointer;
}

if (typeof window !== 'undefined') {
  window.addEventListener('pointerdown', () => {
    pointer = true;
    pointerOwnsFocus = true;
    keyFocusOrigin = undefined;
    publish();
  }, true);
  window.addEventListener('keydown', (event) => {
    pointer = false;
    if (event.isComposing) {
      keyFocusOrigin = undefined;
      return;
    }
    keyFocusOrigin = event.composedPath()[0];
    if (!FOCUS_NAVIGATION.has(event.key) && !event.key.startsWith('Arrow')) return;
    pointerOwnsFocus = false;
    publish();
  }, true);
  window.addEventListener('focusin', (event) => {
    if (keyFocusOrigin === undefined || event.composedPath()[0] === keyFocusOrigin) return;
    keyFocusOrigin = undefined;
    if (!pointerOwnsFocus) return;
    pointerOwnsFocus = false;
    publish();
  }, true);
  window.addEventListener('blur', () => { keyFocusOrigin = undefined; });
}
