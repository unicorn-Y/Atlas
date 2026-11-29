import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef } from 'react';
import type { GenUiWidgetState } from './genUiClient';

export interface GenUiTweakControl {
  id: string;
  label: string;
  type: 'slider' | 'color' | 'toggle' | 'select';
  value: string | number | boolean;
  min?: number;
  max?: number;
  step?: number;
  unit?: string;
  options?: Array<string | { label: string; value: string }>;
}

export interface GenUiTweakGroup {
  title: string;
  controls: GenUiTweakControl[];
}

export interface GenUiFrameHandle {
  requestImage(): Promise<string>;
  applyTweaks(values: Record<string, string | number | boolean>): void;
  setState(state: GenUiWidgetState): void;
}

export interface GenUiFrameMessage {
  source?: string;
  type: string;
  payload?: {
    height?: number;
    message?: string;
    dataUrl?: string;
    prompt?: string;
    title?: string;
    href?: string;
    groups?: GenUiTweakGroup[];
    [key: string]: unknown;
  } | null;
}

/**
 * The sandboxed surface for one Gen UI fragment.
 *
 * `allow-scripts` without `allow-same-origin` gives the document a unique
 * opaque origin: scripts run, but the frame cannot reach the host DOM, cookies
 * or storage. All communication crosses the explicit `postMessage` bridge.
 */
const GenUiFrame = forwardRef<GenUiFrameHandle, {
  sandboxHtml: string;
  title: string;
  height: number | string;
  className?: string;
  onHeight?: (height: number) => void;
  onReady?: () => void;
  onState?: (state: GenUiWidgetState) => void;
  onFollowUp?: (prompt: string, title?: string) => void;
  onTweaks?: (groups: GenUiTweakGroup[]) => void;
  onOpenExternal?: (href: string) => void;
  onError?: (message: string) => void;
}>(function GenUiFrame({ sandboxHtml, title, height, className, onHeight, onReady, onState, onFollowUp, onTweaks, onOpenExternal, onError }, ref) {
  const iframeRef = useRef<HTMLIFrameElement>(null);
  const pendingImage = useRef<{ resolve: (value: string) => void; reject: (reason: Error) => void } | null>(null);

  useEffect(() => () => {
    pendingImage.current?.reject(new Error('可视化卡片已关闭'));
    pendingImage.current = null;
  }, []);

  useImperativeHandle(ref, () => ({
    requestImage: () => new Promise<string>((resolve, reject) => {
      const frame = iframeRef.current?.contentWindow;
      if (!frame) { reject(new Error('可视化尚未加载')); return; }
      pendingImage.current?.reject(new Error('新的截图请求已开始'));
      pendingImage.current = { resolve, reject };
      frame.postMessage({ source: 'atlas-genui-host', type: 'capture-image' }, '*');
    }),
    applyTweaks: (values) => {
      iframeRef.current?.contentWindow?.postMessage({ source: 'atlas-genui-host', type: 'apply-tweaks', payload: values }, '*');
    },
    setState: (state) => {
      iframeRef.current?.contentWindow?.postMessage({ source: 'atlas-genui-host', type: 'set-state', payload: state }, '*');
    },
  }), []);

  const handleMessage = useCallback((event: MessageEvent) => {
    const frame = iframeRef.current?.contentWindow;
    if (!frame || event.source !== frame) return;
    const data = event.data as GenUiFrameMessage | undefined;
    if (!data || data.source !== 'atlas-genui') return;
    const payload = data.payload ?? {};
    switch (data.type) {
      case 'ready':
        onReady?.();
        break;
      case 'height':
        if (typeof payload.height === 'number' && Number.isFinite(payload.height)) onHeight?.(payload.height);
        break;
      case 'state':
        if (payload && typeof payload === 'object') {
          onState?.({
            modelContent: (payload as GenUiWidgetState).modelContent ?? null,
            privateContent: (payload as GenUiWidgetState).privateContent ?? null,
          });
        }
        break;
      case 'followup':
        if (typeof payload.prompt === 'string' && payload.prompt.trim()) {
          onFollowUp?.(payload.prompt.trim().slice(0, 64 * 1024), typeof payload.title === 'string' ? payload.title.slice(0, 250) : undefined);
        }
        break;
      case 'tweaks':
        if (Array.isArray(payload.groups)) onTweaks?.(payload.groups as GenUiTweakGroup[]);
        break;
      case 'open-external':
        if (typeof payload.href === 'string') onOpenExternal?.(payload.href);
        break;
      case 'image':
        if (pendingImage.current && typeof payload.dataUrl === 'string') {
          pendingImage.current.resolve(payload.dataUrl);
          pendingImage.current = null;
        }
        break;
      case 'error':
        if (pendingImage.current) {
          pendingImage.current.reject(new Error(typeof payload.message === 'string' ? payload.message : '可视化截图失败'));
          pendingImage.current = null;
        } else if (typeof payload.message === 'string') {
          onError?.(payload.message);
        }
        break;
      default:
        break;
    }
  }, [onError, onFollowUp, onHeight, onOpenExternal, onReady, onState, onTweaks]);

  useEffect(() => {
    window.addEventListener('message', handleMessage);
    return () => window.removeEventListener('message', handleMessage);
  }, [handleMessage]);

  return <iframe
    ref={iframeRef}
    title={title}
    sandbox="allow-scripts allow-popups allow-downloads"
    referrerPolicy="no-referrer"
    srcDoc={sandboxHtml}
    className={className}
    style={{ width: '100%', height, border: 0, display: 'block', background: 'transparent' }}
  />;
});

export default GenUiFrame;
