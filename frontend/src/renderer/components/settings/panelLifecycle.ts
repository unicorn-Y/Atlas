import { useEffect, useRef, type MutableRefObject } from 'react';

/**
 * Unmount guard shared by settings subpanels.
 *
 * Async loads, file reads, permission prompts, and timers in settings pages
 * outlive the panel when the user closes the sheet. Guards let a continuation
 * drop its result instead of writing state into an unmounted React tree.
 * The effect re-arms the flag so StrictMode's development replay stays valid.
 */
export function usePanelAlive(): MutableRefObject<boolean> {
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);
  return alive;
}