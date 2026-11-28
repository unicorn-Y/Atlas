/// <reference lib="webworker" />
/**
 * Atlas Web offline shell.
 *
 * The web build is served from the same origin as the API, so this worker
 * deliberately never touches `/api/`, `/ws/` or `/web-config.js`: API keys,
 * session cookies and conversations are network-only and must not be replayed
 * from a cache.  It only keeps the app shell alive offline:
 *
 * - install: fetch `/web.html`, parse the hashed `assets/` it references, and
 *   cache the shell plus those assets;
 * - navigation: network-first, falling back to the cached shell;
 * - hashed assets: cache-first (Vite names them immutably);
 * - updates: a new worker waits until the page posts `SKIP_WAITING`, so the
 *   running tab is never swapped underneath the user without a reload prompt.
 */

declare const __ATLAS_WEB_VERSION__: string;

const sw = self as unknown as ServiceWorkerGlobalScope;

const VERSION = __ATLAS_WEB_VERSION__;
const SHELL_CACHE = `atlas-web-shell-${VERSION}`;
const RUNTIME_CACHE = `atlas-web-runtime-${VERSION}`;
const SHELL_URL = '/web.html';
const CONFIG_URL = '/web-config.js';
const MANIFEST_URL = '/web-manifest.json';
const ICON_URL = '/web-icon-512.png';
const PRECACHE_URLS = [SHELL_URL, MANIFEST_URL, ICON_URL];
const ASSET_PATTERN = /(?:src|href)=["']([^"']+)["']/g;

function isPrivatePath(pathname: string): boolean {
  return (
    pathname.startsWith('/api/')
    || pathname.startsWith('/ws/')
    || pathname === CONFIG_URL
  );
}

function isCacheableAsset(pathname: string): boolean {
  return (
    pathname.startsWith('/assets/')
    || pathname.startsWith('/pdfjs/')
    || pathname === MANIFEST_URL
    || pathname === ICON_URL
    || pathname === '/favicon.ico'
    || pathname === '/favicon.svg'
  );
}

function extractShellAssets(html: string): string[] {
  const urls = new Set<string>();
  for (const match of html.matchAll(ASSET_PATTERN)) {
    const raw = match[1];
    if (!raw || raw.startsWith('data:') || raw.startsWith('http') || raw === CONFIG_URL) continue;
    try {
      const resolved = new URL(raw, `${sw.location.origin}${SHELL_URL}`);
      if (resolved.origin !== sw.location.origin) continue;
      if (isPrivatePath(resolved.pathname)) continue;
      urls.add(`${resolved.pathname}${resolved.search}`);
    } catch {
      // Ignore malformed markup.
    }
  }
  return [...urls];
}

async function precache(): Promise<void> {
  const cache = await caches.open(SHELL_CACHE);
  for (const url of PRECACHE_URLS) {
    if (url === SHELL_URL) continue;
    try {
      const response = await fetch(url, { cache: 'reload' });
      if (response.ok) await cache.put(url, response);
    } catch {
      // A missing optional file must not fail the whole install.
    }
  }
  try {
    const shell = await fetch(SHELL_URL, { cache: 'reload' });
    if (!shell.ok) return;
    const html = await shell.clone().text();
    await cache.put(SHELL_URL, shell);
    for (const asset of extractShellAssets(html)) {
      try {
        const response = await fetch(asset, { cache: 'reload' });
        if (response.ok) await cache.put(asset, response);
      } catch {
        // Keep installing; a later navigation can refill the cache.
      }
    }
  } catch {
    // Offline installation will fall back to the network on next visit.
  }
}

sw.addEventListener('install', (event) => {
  event.waitUntil((async () => {
    await precache();
    // First install: take over immediately so this visit already works offline.
    // Updates keep waiting for the page's SKIP_WAITING message.
    if (!sw.registration.active) await sw.skipWaiting();
  })());
});

sw.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys
      .filter((key) => key.startsWith('atlas-web-') && key !== SHELL_CACHE && key !== RUNTIME_CACHE)
      .map((key) => caches.delete(key)));
    await sw.clients.claim();
  })());
});

sw.addEventListener('message', (event) => {
  const data = event.data as { type?: string } | string | null;
  if (data === 'SKIP_WAITING' || (data && typeof data === 'object' && data.type === 'SKIP_WAITING')) {
    void sw.skipWaiting();
  }
});

async function cacheFirst(request: Request): Promise<Response> {
  const cache = await caches.open(RUNTIME_CACHE);
  const cached = await cache.match(request);
  if (cached) return cached;
  const response = await fetch(request);
  if (response.ok) await cache.put(request, response.clone());
  return response;
}

function offlineShell(): Response {
  return new Response(
    '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1">'
    + '<title>Atlas Web · 离线</title>'
    + '<style>body{font:15px system-ui,Segoe UI,sans-serif;margin:0;background:#10141c;color:#e5e7eb}'
    + 'main{max-width:560px;margin:16vh auto;padding:0 20px;line-height:1.7}'
    + 'p{color:#a4afbd}</style>'
    + '<main><h1>Atlas Web 暂时离线</h1>'
    + '<p>离线壳还没有缓存完成，或后端已经停止。请恢复网络/启动 <code>atlas web</code> 后刷新页面。</p>'
    + '</main></html>',
    {
      status: 503,
      headers: { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' },
    },
  );
}

async function handleNavigation(request: Request): Promise<Response> {
  const url = new URL(request.url);
  try {
    const response = await fetch(request);
    const isShell = url.pathname === '/' || url.pathname === SHELL_URL;
    if (response.ok && isShell) {
      const cache = await caches.open(SHELL_CACHE);
      await cache.put(SHELL_URL, response.clone());
    }
    return response;
  } catch {
    const cache = await caches.open(SHELL_CACHE);
    const cached = (await cache.match(SHELL_URL)) ?? (await cache.match('/'));
    return cached ?? offlineShell();
  }
}

sw.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;
  const url = new URL(request.url);
  if (url.origin !== sw.location.origin) return;
  if (isPrivatePath(url.pathname)) return; // API responses and the token-bearing config are network-only.
  if (request.mode === 'navigate') {
    event.respondWith(handleNavigation(request));
    return;
  }
  if (isCacheableAsset(url.pathname)) {
    event.respondWith(cacheFirst(request));
  }
});