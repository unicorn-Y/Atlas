import { t } from '../../services/i18n';
import { ESCAPE_PRIORITY, registerEscapeHandler } from '../../ui/escapeLayers';
import { createContext, useContext, useEffect, useId, useRef, useState, type KeyboardEvent, type MouseEvent, type ReactNode, type SyntheticEvent } from 'react';
import { createPortal } from 'react-dom';
import { Clipboard, Download, ImagePlus, Minus, Pencil, Plus, RotateCcw, X } from 'lucide-react';
import ImageAnnotator from '../image-editor/ImageAnnotator';

type ImageSize = { width: number; height: number };

function safeImageSource(value: string | undefined): value is string {
  if (!value) return false;
  if (/^data:image\/(?:png|jpe?g|gif|webp|bmp|svg\+xml)(?:;|,)/i.test(value)) return true;
  try {
    // 服务端渲染时没有 window；绝对地址不依赖 base，仍然可以判定。
    const url = new URL(value, typeof window === 'undefined' ? undefined : window.location.href);
    return (url.protocol === 'http:' || url.protocol === 'https:') && !url.username && !url.password;
  } catch {
    return false;
  }
}

function imageFilename(src: string, alt: string): string {
  const safeAlt = alt.trim().replace(/[\\/:*?"<>|\u0000-\u001f]/g, '-').replace(/\s+/g, ' ').slice(0, 80);
  if (safeAlt && /\.[a-z\d]{2,8}$/i.test(safeAlt)) return safeAlt;
  try {
    const url = new URL(src, window.location.href);
    const name = decodeURIComponent(url.pathname.split('/').filter(Boolean).at(-1) ?? '');
    if (name && /\.[a-z\d]{2,8}$/i.test(name)) return name.replace(/[\\/:*?"<>|\u0000-\u001f]/g, '-');
  } catch { /* data URLs have no useful path */ }
  const mime = src.match(/^data:image\/([^;,]+)/i)?.[1]?.toLowerCase();
  const extension = mime === 'jpeg' ? 'jpg' : mime === 'svg+xml' ? 'svg' : mime || 'png';
  return `${safeAlt || 'image'}.${extension}`;
}

function downloadBlob(blob: Blob, filename: string): void {
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

function canvasPng(image: HTMLImageElement): Promise<Blob> {
  if (!image.naturalWidth || !image.naturalHeight) return Promise.reject(new Error(t("图片尚未加载完成")));
  const canvas = document.createElement('canvas');
  canvas.width = image.naturalWidth;
  canvas.height = image.naturalHeight;
  const context = canvas.getContext('2d');
  if (!context) return Promise.reject(new Error(t("浏览器无法创建图片画布")));
  context.drawImage(image, 0, 0);
  return new Promise((resolve, reject) => canvas.toBlob((blob) => blob ? resolve(blob) : reject(new Error(t("无法将图片转换为 PNG"))), 'image/png'));
}

function pngDataUrl(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => typeof reader.result === 'string' ? resolve(reader.result) : reject(new Error(t("图片编码失败")));
    reader.onerror = () => reject(new Error(t("图片编码失败")));
    reader.readAsDataURL(blob);
  });
}

export type AnnotatedImageAttachHandler = (pngDataUrl: string) => void | boolean;

const AnnotatedImageAttachContext = createContext<AnnotatedImageAttachHandler | null>(null);

/**
 * App-level fallback for every ImagePreview, including messages rendered from
 * the timeline extension registry where threading a prop through each node
 * would be brittle. An explicit prop still wins.
 */
export function AnnotatedImageAttachProvider({ handler, children }: {
  handler: AnnotatedImageAttachHandler;
  children: ReactNode;
}) {
  return <AnnotatedImageAttachContext.Provider value={handler}>{children}</AnnotatedImageAttachContext.Provider>;
}

export default function ImagePreview({ src, alt = '', title, onAttachAnnotatedImage }: {
  src?: string;
  alt?: string;
  title?: string;
  /** Adds the exported (annotation-composited by the caller) PNG to the originating composer. */
  onAttachAnnotatedImage?: AnnotatedImageAttachHandler;
}) {
  const attachedImage = onAttachAnnotatedImage ?? useContext(AnnotatedImageAttachContext) ?? undefined;
  const usable = safeImageSource(src);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const dialogRef = useRef<HTMLDivElement>(null);
  const imageRef = useRef<HTMLImageElement>(null);
  const titleId = useId();
  const [open, setOpen] = useState(false);
  const [zoom, setZoom] = useState(1);
  const [size, setSize] = useState<ImageSize | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [downloadError, setDownloadError] = useState('');
  const [downloading, setDownloading] = useState(false);
  const [copyStatus, setCopyStatus] = useState('');
  const [annotating, setAnnotating] = useState(false);

  useEffect(() => {
    if (!open) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    closeRef.current?.focus();
    const unregister = registerEscapeHandler(titleId, ESCAPE_PRIORITY.overlay, () => setOpen(false));
    return () => {
      unregister();
      if (triggerRef.current?.isConnected) triggerRef.current.focus();
      else previous?.focus();
    };
  }, [open, titleId]);

  const close = () => { setAnnotating(false); setOpen(false); };
  const onDialogKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key !== 'Tab') return;
    const controls = dialogRef.current?.querySelectorAll<HTMLElement>('button:not([disabled])');
    if (!controls?.length) return;
    const first = controls[0];
    const last = controls[controls.length - 1];
    if (event.shiftKey && (document.activeElement === first || !dialogRef.current?.contains(document.activeElement))) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && (document.activeElement === last || !dialogRef.current?.contains(document.activeElement))) {
      event.preventDefault();
      first.focus();
    }
  };

  const updateImageSize = (event: SyntheticEvent<HTMLImageElement>) => {
    const image = event.currentTarget;
    setSize({ width: image.naturalWidth, height: image.naturalHeight });
    setLoadFailed(false);
  };

  const download = async () => {
    if (!src || !usable) return;
    setDownloading(true);
    setDownloadError('');
    try {
      const response = await fetch(src);
      if (!response.ok) throw new Error('download failed');
      downloadBlob(await response.blob(), imageFilename(src, alt));
    } catch {
      // A direct browser download can succeed even when CORS blocks fetch/blob.
      try {
        const anchor = document.createElement('a');
        anchor.href = src;
        anchor.download = imageFilename(src, alt);
        anchor.rel = 'noopener noreferrer';
        anchor.referrerPolicy = 'no-referrer';
        document.body.append(anchor);
        anchor.click();
        anchor.remove();
        setDownloadError('浏览器已尝试直接下载；若未开始，请在图片上右键并选择“图片另存为”。');
      } catch {
        setDownloadError('无法直接下载此图片；请在图片上右键并选择“图片另存为”。');
      }
    } finally {
      setDownloading(false);
    }
  };

  const exportPng = async () => canvasPng(imageRef.current as HTMLImageElement);
  const copyPng = async () => {
    setCopyStatus('');
    try {
      if (!imageRef.current || !navigator.clipboard?.write || typeof ClipboardItem === 'undefined') throw new Error(t("此浏览器不支持图片剪贴板"));
      const png = await exportPng();
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': png })]);
      setCopyStatus('PNG 图片已复制到剪贴板。');
    } catch (error) {
      setCopyStatus(`复制图片失败：${error instanceof Error ? error.message : '请检查剪贴板权限后重试。'}`);
    }
  };
  const attachPng = async () => {
    try {
      const dataUrl = await pngDataUrl(await exportPng());
      const accepted = attachedImage?.(dataUrl);
      if (accepted === false) setCopyStatus('输入框暂时无法接收图片，请稍后重试。');
      else setCopyStatus('PNG 图片已添加到输入框。');
    } catch (error) {
      setCopyStatus(`添加图片失败：${error instanceof Error ? error.message : '图片尚未就绪。'}`);
    }
  };
  const saveAnnotated = (dataUrl: string): boolean => {
    if (attachedImage) {
      const accepted = attachedImage(dataUrl);
      if (accepted === false) {
        setCopyStatus('输入框暂时无法接收批注图片，请稍后重试。');
        return false;
      }
      setCopyStatus('批注图片已添加到输入框。');
      return true;
    }
    try {
      const anchor = document.createElement('a');
      anchor.href = dataUrl;
      anchor.download = imageFilename(src ?? '', alt).replace(/(\.[a-z\d]{2,8})$/i, '-annotated$1');
      anchor.rel = 'noopener';
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      setCopyStatus('批注图片已下载。');
      return true;
    } catch {
      setCopyStatus('无法保存批注图片，请检查浏览器下载权限。');
      return false;
    }
  };

  const closeOnBackdrop = (event: MouseEvent<HTMLDivElement>) => {
    if (event.target === event.currentTarget) close();
  };

  if (!usable || (loadFailed && !open)) {
    return <span role="img" aria-label={alt || '图片无法显示'} title={title} className="inline-flex rounded-md bg-sunken px-2 py-1 text-[12px] text-fg-3">
      {alt || t("图片无法显示")}
    </span>;
  }

  const fit = size
    ? Math.min(1, (window.innerWidth * 0.82) / size.width, (window.innerHeight * 0.78) / size.height)
    : 1;
  const zoomedWidth = size ? Math.max(1, Math.round(size.width * fit * zoom)) : undefined;
  const zoomedHeight = size ? Math.max(1, Math.round(size.height * fit * zoom)) : undefined;
  const overlay = open && typeof document !== 'undefined' ? createPortal(
    <div className="fixed inset-0 z-[100] grid place-items-center bg-black/90 p-4" onClick={closeOnBackdrop}>
      <div ref={dialogRef} role="dialog" aria-modal="true" aria-labelledby={titleId} onKeyDown={onDialogKeyDown}
        className="flex h-full max-h-[95vh] w-full max-w-[96vw] flex-col text-white">
        <div className="flex min-h-11 items-center justify-between gap-3">
          <h2 id={titleId} className="min-w-0 flex-1 truncate text-sm font-medium">{alt || t("图片预览")}</h2>
          <div className="flex shrink-0 items-center gap-1">
            <button type="button" aria-label={t("缩小图片")} title={t("缩小")} disabled={zoom <= 0.25} onClick={() => setZoom((value) => Math.max(0.25, Number((value / 1.25).toFixed(3))))}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white disabled:opacity-40"><Minus size={17} /></button>
            <button type="button" aria-label={t("重置图片缩放")} title={t(`重置缩放（${Math.round(zoom * 100)}%）`)} onClick={() => setZoom(1)}
              className="grid size-9 place-items-center rounded-lg px-2 text-[11px] hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"><RotateCcw size={15} /></button>
            <button type="button" aria-label={t("放大图片")} title={t("放大")} disabled={zoom >= 4} onClick={() => setZoom((value) => Math.min(4, Number((value * 1.25).toFixed(3))))}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white disabled:opacity-40"><Plus size={17} /></button>
            <span aria-live="polite" className="w-12 text-center text-xs text-white/75">{Math.round(zoom * 100)}%</span>
            <button type="button" aria-label={t("下载图片")} title={t("下载图片")} disabled={downloading} onClick={() => void download()}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white disabled:opacity-50"><Download size={16} /></button>
            <button type="button" aria-label={t("复制 PNG 图片")} title={t("复制为 PNG")} onClick={() => void copyPng()}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"><Clipboard size={16} /></button>
            <button type="button" aria-label={t("批注图片")} title={t("批注 / 编辑图片")} onClick={() => setAnnotating(true)}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"><Pencil size={16} /></button>
            {attachedImage && <button type="button" aria-label={t("将图片添加到输入框")} title={t("将图片添加到输入框")} onClick={() => void attachPng()}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"><ImagePlus size={16} /></button>}
            <button ref={closeRef} type="button" aria-label={t("关闭图片预览")} title={t("关闭")} onClick={close}
              className="grid size-9 place-items-center rounded-lg hover:bg-white/15 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"><X size={18} /></button>
          </div>
        </div>
        <div className="grid min-h-0 flex-1 place-items-center overflow-auto" onClick={closeOnBackdrop}>
          <img ref={imageRef} src={src} alt={alt || '放大预览'} onLoad={updateImageSize} onError={() => setLoadFailed(true)}
            className="block object-contain" style={size ? { width: zoomedWidth, height: zoomedHeight } : { maxWidth: '82vw', maxHeight: '78vh' }} />
        </div>
        {downloadError && <p role="status" className="mb-1 mt-2 text-center text-xs text-white/80">{downloadError}</p>}
        {copyStatus && <p role="status" className="mb-1 mt-1 text-center text-xs text-white/80">{copyStatus}</p>}
      </div>
    </div>, document.body,
  ) : null;

  return <>
    <button ref={triggerRef} type="button" aria-label={t(`放大图片${alt ? `：${alt}` : ''}`)} title={title || '点击放大图片'} onClick={() => { setZoom(1); setOpen(true); }}
      className="my-1 inline-block max-w-full cursor-zoom-in rounded-lg p-0 align-middle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-brand">
      <img src={src} alt={alt} onError={() => setLoadFailed(true)} className="max-h-[28rem] max-w-full rounded-lg object-contain" />
    </button>
    {overlay}
    <ImageAnnotator open={annotating && open} src={src} alt={alt} onClose={() => setAnnotating(false)} onSave={saveAnnotated} />
  </>;
}
