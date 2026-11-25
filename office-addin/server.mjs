import https from 'node:https';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.dirname(fileURLToPath(import.meta.url));
const port = Number(process.env.ATLAS_OFFICE_PORT || 3000);
const atlasPort = Number(process.env.ATLAS_PORT || 8765);
const mime = { '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8', '.png': 'image/png', '.svg': 'image/svg+xml', '.json': 'application/json; charset=utf-8', '.xml': 'application/xml; charset=utf-8' };

// Static serving is a closed allowlist of the task-pane's own assets. The private
// TLS key (certs/localhost-key.pem), this server's source, package metadata, and
// any future file dropped into the directory are not servable at all.
const STATIC_FILES = new Set(['taskpane.html', 'taskpane.js', 'taskpane.css', 'icon-32.png', 'icon-80.png', 'manifest.xml']);
const STATIC_EXTENSIONS = new Set(['.html', '.js', '.css', '.png', '.svg', '.json', '.xml']);
const PRIVATE_KEY_EXTENSIONS = new Set(['.pem', '.key', '.pfx', '.p12', '.crt', '.cer', '.der', '.p8']);
const PRIVATE_DIRECTORIES = new Set(['certs', 'cert', 'private', 'keys']);
const WINDOWS_DEVICE_NAMES = /^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$/u;

/**
 * Resolve one static request path against the add-in directory.
 * Returns `{ status: 200, file }` or `{ status: 403|404 }`; it never touches disk
 * before the path and extension checks pass. `rawPath` is the still-encoded
 * `URL.pathname`, so every bypass class (percent encoding, mixed case, trailing
 * slash, dot segments, Windows trailing dots/spaces, alternate data streams,
 * symlinks) is decided here.
 */
export function resolveStaticRequest(rawPath) {
  let relative;
  try { relative = decodeURIComponent(rawPath === '/' ? '/taskpane.html' : rawPath); }
  catch { return { status: 400 }; }
  if (!relative.startsWith('/') || relative.includes('\\') || relative.includes('\0')) return { status: 404 };
  const segments = relative.split('/').filter(Boolean);
  if (segments.length === 0) return { status: 404 };
  for (const segment of segments) {
    // Windows strips trailing dots and spaces when resolving a name, so classify
    // the normalized segment as well: "certs." addresses the certs directory.
    const normalized = segment.replace(/[. ]+$/u, '');
    if (segment === '.' || segment === '..' || segment.includes(':') || normalized === '') return { status: 404 };
    // 8.3 short names alias a real directory (CERT~1 -> certs); refuse them.
    if (/~[0-9]/u.test(segment)) return { status: 404 };
    if (PRIVATE_DIRECTORIES.has(normalized.toLowerCase())) return { status: 403 };
    if (WINDOWS_DEVICE_NAMES.test(normalized)) return { status: 404 };
  }
  const extension = path.posix.extname(segments.at(-1)).toLowerCase();
  if (PRIVATE_KEY_EXTENSIONS.has(extension)) return { status: 403 };
  if (!STATIC_EXTENSIONS.has(extension)) return { status: 404 };
  // Only the exact task-pane assets at the add-in root are public.
  if (segments.length !== 1 || !STATIC_FILES.has(segments.at(-1).toLowerCase())) return { status: 404 };
  const file = path.resolve(root, `.${relative}`);
  if (!file.startsWith(`${root}${path.sep}`)) return { status: 404 };
  let real;
  try { real = fs.realpathSync(file); } catch { return { status: 404 }; }
  const realRoot = fs.realpathSync(root);
  if (real !== realRoot && !real.startsWith(`${realRoot}${path.sep}`)) return { status: 404 };
  return { status: 200, file: real };
}

function send(response, status, type, body) {
  response.writeHead(status, {
    'Content-Type': type,
    'Content-Security-Policy': "default-src 'self'; script-src 'self' https://appsforoffice.microsoft.com; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors https://*.office.com https://*.officeapps.live.com https://*.microsoft365.com https://localhost https://localhost:3000",
    'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
    'Cache-Control': 'no-store',
  });
  response.end(body);
}

function start() {
  const certificate = process.env.ATLAS_OFFICE_CERT_FILE || path.join(root, 'certs', 'localhost.pem');
  const privateKey = process.env.ATLAS_OFFICE_KEY_FILE || path.join(root, 'certs', 'localhost-key.pem');
  if (!fs.existsSync(certificate) || !fs.existsSync(privateKey)) {
    process.stderr.write('TLS certificate not found. Generate a trusted localhost certificate with mkcert; see README.md.\n');
    process.exit(1);
  }
  https.createServer({ cert: fs.readFileSync(certificate), key: fs.readFileSync(privateKey) }, async (request, response) => {
    const host = String(request.headers.host || '').split(':')[0].toLowerCase();
    if (host !== 'localhost' && host !== '127.0.0.1') return send(response, 403, 'text/plain', 'Loopback host only');
    const target = new URL(request.url || '/', 'https://localhost');
    if (target.pathname.startsWith('/api/office/')) {
      if (!['GET', 'POST', 'DELETE'].includes(request.method || '')) return send(response, 405, 'application/json', JSON.stringify({ detail: 'Method not allowed' }));
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 220_000) return send(response, 413, 'application/json', JSON.stringify({ detail: 'Request too large' }));
        chunks.push(chunk);
      }
      try {
        const upstream = await fetch(`http://127.0.0.1:${atlasPort}${target.pathname}${target.search}`, {
          method: request.method,
          headers: {
            ...(request.headers['content-type'] ? { 'content-type': request.headers['content-type'] } : {}),
            ...(request.headers['x-atlas-office-token'] ? { 'x-atlas-office-token': request.headers['x-atlas-office-token'] } : {}),
          },
          ...(request.method === 'POST' ? { body: Buffer.concat(chunks) } : {}),
          signal: AbortSignal.timeout(5000),
        });
        const body = Buffer.from(await upstream.arrayBuffer());
        return send(response, upstream.status, upstream.headers.get('content-type') || 'application/json', body);
      } catch (error) {
        const message = error instanceof Error && error.name === 'TimeoutError' ? 'Atlas backend request timed out' : 'Atlas backend is unavailable';
        return send(response, 503, 'application/json', JSON.stringify({ detail: message }));
      }
    }
    const resolved = resolveStaticRequest(target.pathname);
    if (resolved.status !== 200) {
      return send(response, resolved.status, 'text/plain', resolved.status === 403 ? 'Forbidden' : resolved.status === 400 ? 'Bad request' : 'Not found');
    }
    try { return send(response, 200, mime[path.extname(resolved.file)] || 'application/octet-stream', fs.readFileSync(resolved.file)); }
    catch { return send(response, 404, 'text/plain', 'Not found'); }
  }).listen(port, '127.0.0.1', () => process.stdout.write(`Atlas Office Add-in: https://localhost:${port}/taskpane.html\n`));
}

// Importing this module (scripts, smoke checks) must not start a listener or exit
// when certificates are absent; only a direct `node server.mjs` run does.
const entry = process.argv[1] ? path.resolve(process.argv[1]).toLowerCase() : '';
if (entry !== '' && entry === fileURLToPath(import.meta.url).toLowerCase()) start();
