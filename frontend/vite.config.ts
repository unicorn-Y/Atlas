import { defineConfig, type Plugin } from 'vite';
import { resolve, join, dirname } from 'node:path';
import { createRequire } from 'node:module';
import { createReadStream, cpSync, existsSync, readFileSync, rmSync, statSync } from 'node:fs';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

/**
 * pdf.js reads CJK CMaps and the standard fonts from their own URLs rather than
 * from the JS bundle. They must be real files next to the app: keep them out of
 * the main chunk, copy them on build, and serve the same URLs in dev.
 */
const PDFJS_ASSET_DIRS = ['cmaps', 'standard_fonts'] as const;
const PDFJS_PUBLIC_PREFIX = '/pdfjs';

function pdfjsPackageRoot(): string {
  const require = createRequire(import.meta.url);
  return dirname(require.resolve('pdfjs-dist/package.json'));
}

function pdfjsStaticAssets(): Plugin {
  const sourceRoot = pdfjsPackageRoot();
  let projectRoot = '.';
  let outDir = 'dist';
  return {
    name: 'atlas-pdfjs-static-assets',
    configResolved(config) {
      projectRoot = config.root;
      outDir = config.build.outDir;
    },
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const pathname = (request.url ?? '').split('?', 1)[0];
        if (!pathname.startsWith(`${PDFJS_PUBLIC_PREFIX}/`)) return next();
        const relative = decodeURIComponent(pathname.slice(PDFJS_PUBLIC_PREFIX.length + 1));
        const [dir, ...rest] = relative.split('/');
        const kind = PDFJS_ASSET_DIRS.find((candidate) => candidate === dir);
        if (kind === undefined || rest.length === 0 || rest.some((part) => part === '..' || part === '' || part.includes('\\'))) {
          return next();
        }
        const file = resolve(sourceRoot, kind, ...rest);
        if (!file.startsWith(resolve(sourceRoot, kind))) return next();
        if (!existsSync(file) || !statSync(file).isFile()) {
          response.statusCode = 404;
          response.end('not found');
          return;
        }
        response.setHeader('Cache-Control', 'public, max-age=3600');
        response.setHeader('Content-Type', 'application/octet-stream');
        createReadStream(file).pipe(response);
      });
    },
    closeBundle() {
      // Runs after emptyOutDir/writeBundle, so the copy is never wiped.
      for (const kind of PDFJS_ASSET_DIRS) {
        const source = join(sourceRoot, kind);
        const target = join(projectRoot, outDir, 'pdfjs', kind);
        rmSync(target, { recursive: true, force: true });
        cpSync(source, target, { recursive: true });
      }
    },
  };
}

export default defineConfig({
  define: { __APP_VERSION__: JSON.stringify(JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8')).version) },
  plugins: [react(), tailwindcss(), pdfjsStaticAssets()],
  root: '.',
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: {
      input: {
        app: resolve(import.meta.dirname, 'index.html'),
        'voice-hud': resolve(import.meta.dirname, 'voice-hud.html'),
        'task-hud': resolve(import.meta.dirname, 'task-hud.html'),
        'floating-composer': resolve(import.meta.dirname, 'floating-composer.html'),
        dashboard: resolve(import.meta.dirname, 'dashboard.html'),
        'pet-overlay': resolve(import.meta.dirname, 'pet-overlay.html'),
      },
    },
  },
  server: { host: '127.0.0.1', port: 5173, strictPort: true },
});