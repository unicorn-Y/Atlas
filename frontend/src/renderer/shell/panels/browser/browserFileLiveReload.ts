/**
 * Local HTML live reload.
 *
 * ZCode watches a `file://` document and its local resources (max 200 resources
 * across 16 directories, non-recursive, 300ms debounce), refreshes the hidden tab
 * and restores scroll.  Atlas previews local HTML from a blob URL, so the panel
 * additionally needs the source path: the helper below discovers which sibling
 * files a document depends on and a debounced scheduler decides when to reload.
 */

export const BROWSER_LIVE_RELOAD_MAX_RESOURCES = 200;
export const BROWSER_LIVE_RELOAD_MAX_DIRS = 16;
export const BROWSER_LIVE_RELOAD_DEBOUNCE_MS = 300;
export const BROWSER_LIVE_RELOAD_SCROLL_MARKER = 'atlas-live-reload-scroll';

/**
 * Inject the scroll-preservation bridge into a local HTML document.
 *
 * The preview iframe is sandboxed without `allow-same-origin`, so the parent
 * cannot read its scroll position.  A tiny inline script posts scroll updates
 * through `postMessage` and restores the last position when the reloaded
 * document receives the restore message.  It is idempotent.
 */
export function injectLiveReloadScrollBridge(html: string): string {
  if (typeof html !== 'string' || !html) return html;
  if (html.includes(BROWSER_LIVE_RELOAD_SCROLL_MARKER)) return html;
  const script = `<script data-atlas-live-reload="1">(function(){
  var marker = '${BROWSER_LIVE_RELOAD_SCROLL_MARKER}';
  window.addEventListener('message', function (event) {
    var data = event && event.data;
    if (!data || data.type !== marker + ':restore') return;
    var y = Number(data.y);
    if (isFinite(y) && y >= 0) window.scrollTo(0, y);
  });
  window.addEventListener('scroll', function () {
    try { parent.postMessage({ type: marker, y: window.scrollY || 0 }, '*'); } catch (error) {}
  }, { passive: true });
})();</script>`;
  if (/<\/body\s*>/i.test(html)) {
    return html.replace(/<\/body\s*>/i, `${script}</body>`);
  }
  return `${html}${script}`;
}

export interface DiscoverLocalResourcesOptions {
  maxResources?: number;
  maxDirs?: number;
}

const ATTRIBUTE_RE = /(?:src|href|srcset|poster)\s*=\s*["']([^"']+)["']/gi;
const SKIP_SCHEME_RE = /^(?:[a-z][a-z0-9+.-]*:|\/\/|#)/i;

function dirnameOf(path: string): string {
  const normalized = path.replace(/\\/g, '/');
  const index = normalized.lastIndexOf('/');
  return index >= 0 ? normalized.slice(0, index) : '';
}

export function normalizeLocalPath(path: string): string {
  const normalized = path.replace(/\\/g, '/');
  const absolute = normalized.startsWith('/') || /^[A-Za-z]:\//.test(normalized);
  const segments: string[] = [];
  for (const segment of normalized.split('/')) {
    if (!segment || segment === '.') continue;
    if (segment === '..') {
      if (segments.length && segments[segments.length - 1] !== '..') segments.pop();
      else if (!absolute) segments.push('..');
      continue;
    }
    segments.push(segment);
  }
  const joined = segments.join('/');
  if (normalized.startsWith('/')) return `/${joined}`;
  if (/^[A-Za-z]:\//.test(normalized)) return `${normalized.slice(0, 2)}/${joined.slice(3)}`;
  return joined;
}

function resolveAgainst(baseDir: string, reference: string): string | null {
  const clean = reference.split('#')[0].split('?')[0].trim();
  if (!clean || SKIP_SCHEME_RE.test(clean)) return null;
  // Only same-directory (or child-directory) local resources are watched; a
  // non-recursive watcher cannot observe arbitrary parents.
  if (clean.startsWith('../') || clean.includes('/../')) return null;
  const decoded = (() => { try { return decodeURIComponent(clean); } catch { return clean; } })();
  return normalizeLocalPath(`${baseDir}/${decoded}`);
}

export interface LocalResourceDiscovery {
  paths: string[];
  truncated: boolean;
  dirs: number;
}

/** Discover local resource paths referenced by an HTML document. */
export function discoverLocalFileResources(
  html: string,
  documentPath: string,
  options: DiscoverLocalResourcesOptions = {},
): LocalResourceDiscovery {
  const maxResources = Math.max(1, options.maxResources ?? BROWSER_LIVE_RELOAD_MAX_RESOURCES);
  const maxDirs = Math.max(1, options.maxDirs ?? BROWSER_LIVE_RELOAD_MAX_DIRS);
  const baseDir = dirnameOf(documentPath);
  const dirs = new Set<string>([normalizeLocalPath(baseDir)]);
  const paths: string[] = [];
  const seen = new Set<string>();
  const add = (candidate: string | null) => {
    if (!candidate || seen.has(candidate) || paths.length >= maxResources) return;
    const dir = dirnameOf(candidate);
    if (!dirs.has(dir)) {
      if (dirs.size >= maxDirs) return;
      dirs.add(dir);
    }
    seen.add(candidate);
    paths.push(candidate);
  };
  if (documentPath) add(normalizeLocalPath(documentPath));
  if (typeof html === 'string') {
    for (const match of html.matchAll(ATTRIBUTE_RE)) {
      const raw = match[1];
      // srcset may contain several comma-separated candidates.
      for (const part of raw.split(',')) add(resolveAgainst(baseDir, part.trim().split(/\s+/)[0] ?? ''));
      if (paths.length >= maxResources) break;
    }
  }
  return { paths, truncated: paths.length >= maxResources, dirs: dirs.size };
}

export interface LiveReloadSchedulerOptions {
  debounceMs?: number;
  onReload: (changedPaths: string[]) => void;
  setTimeoutFn?: (callback: () => void, ms: number) => unknown;
  clearTimeoutFn?: (handle: unknown) => void;
}

/** Coalesce a burst of file-change events into one reload. */
export class LiveReloadScheduler {
  private readonly debounceMs: number;
  private readonly onReload: (changedPaths: string[]) => void;
  private readonly setTimer: (callback: () => void, ms: number) => unknown;
  private readonly clearTimer: (handle: unknown) => void;
  private timer: unknown = null;
  private changed = new Set<string>();
  private disposedFlag = false;

  constructor(options: LiveReloadSchedulerOptions) {
    this.debounceMs = Math.max(50, options.debounceMs ?? BROWSER_LIVE_RELOAD_DEBOUNCE_MS);
    this.onReload = options.onReload;
    this.setTimer = options.setTimeoutFn ?? ((callback, ms) => setTimeout(callback, ms));
    this.clearTimer = options.clearTimeoutFn ?? ((handle) => clearTimeout(handle as ReturnType<typeof setTimeout>));
  }

  notify(paths: string | string[]): void {
    if (this.disposedFlag) return;
    for (const path of Array.isArray(paths) ? paths : [paths]) {
      if (typeof path === 'string' && path) this.changed.add(path);
    }
    if (!this.changed.size) return;
    if (this.timer !== null) this.clearTimer(this.timer);
    this.timer = this.setTimer(() => {
      this.timer = null;
      const changed = [...this.changed];
      this.changed.clear();
      if (!this.disposedFlag) this.onReload(changed);
    }, this.debounceMs);
  }

  isDisposed(): boolean {
    return this.disposedFlag;
  }

  dispose(): void {
    this.disposedFlag = true;
    if (this.timer !== null) { this.clearTimer(this.timer); this.timer = null; }
    this.changed.clear();
  }
}
