import { defineConfig, type Plugin } from 'vite';
import { resolve, join, dirname } from 'node:path';
import { createRequire } from 'node:module';
import {
  copyFileSync, createReadStream, cpSync, existsSync, readFileSync, rmSync, statSync, writeFileSync,
} from 'node:fs';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { build as esbuildBuild } from 'esbuild';
import { createTrustedBootManifest, type TrustedBootWire } from './src/renderer/boot/trustedManifest';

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

/**
 * B-F03-RENDER-08: emit the trusted renderer boot manifest from the actual
 * Vite build output. The manifest is injected into the built index.html before
 * the module entry runs and is also written to dist/boot-manifest.json for
 * release inspection. Only local emitted assets are ever referenced.
 */
function atlasBootManifestPlugin(): Plugin {
  let manifest: TrustedBootWire | undefined;
  let outDirFile: string | undefined;

  return {
    name: 'atlas-boot-manifest',
    apply: 'build',
    configResolved(config) {
      outDirFile = resolve(config.root, config.build.outDir, 'boot-manifest.json');
    },
    transformIndexHtml: {
      order: 'post',
      handler(html, context) {
        if (!/(^|[\\/])index\.html$/.test(context.filename)) return html;
        const bundle = context.bundle;
        if (!bundle) throw new Error('[atlas-boot-manifest] build bundle is unavailable');
        const entry = Object.values(bundle).find(
          (output): output is import('vite').OutputChunk => output.type === 'chunk' && output.isEntry && output.name === 'app',
        );
        if (!entry) throw new Error('[atlas-boot-manifest] app entry chunk not found in Vite bundle');
        const style = Object.values(bundle).find(
          (output): output is import('vite').OutputAsset => output.type === 'asset' && /(^|[\\/])app-[^/\\]*\.css$/.test(output.fileName),
        );
        if (!style) throw new Error('[atlas-boot-manifest] app stylesheet not found in Vite bundle');
        const packageVersion = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8')).version as string;
        manifest = createTrustedBootManifest({
          version: packageVersion,
          commit: process.env.ATLAS_BUILD_COMMIT,
          entryUrl: `./${entry.fileName}`,
          styleUrl: `./${style.fileName}`,
        });
        const serialized = JSON.stringify(manifest)
          .replace(/</g, '\\u003c')
          .replace(/\u2028/g, '\\u2028')
          .replace(/\u2029/g, '\\u2029');
        console.log(
          `[atlas-boot-manifest] rev=${manifest.rev} entry=./${entry.fileName} styles=./${style.fileName} entries=${manifest.entries.length}`,
        );
        return {
          html,
          tags: [{
            tag: 'script',
            attrs: { 'data-atlas-boot-manifest': '' },
            children: `window.__ATLAS_BOOT_MANIFEST__=${serialized};`,
            injectTo: 'head-prepend',
          }],
        };
      },
    },
    closeBundle() {
      if (!manifest || !outDirFile) return;
      writeFileSync(outDirFile, `${JSON.stringify(manifest, null, 2)}\n`, 'utf8');
    },
  };
}

/**
 * `atlas web` ships a PWA shell. The manifest lives in `public/` and Vite
 * copies it verbatim, but the service worker is TypeScript and must land at
 * the root of the build to get root scope without a Service-Worker-Allowed
 * header. Compile it with esbuild after `emptyOutDir`, and copy the 512px app
 * icon next to it (the manifest references a root-level URL so the browser can
 * install the app from any entry).
 */
function atlasWebPwaAssets(): Plugin {
  let projectRoot = '.';
  let outDir = 'dist';
  return {
    name: 'atlas-web-pwa-assets',
    apply: 'build',
    configResolved(config) {
      projectRoot = config.root;
      outDir = config.build.outDir;
    },
    async closeBundle() {
      const version = JSON.parse(
        readFileSync(new URL('./package.json', import.meta.url), 'utf8'),
      ).version as string;
      await esbuildBuild({
        entryPoints: [resolve(projectRoot, 'src/web/service-worker.ts')],
        outfile: resolve(projectRoot, outDir, 'service-worker.js'),
        bundle: true,
        format: 'iife',
        target: ['es2022'],
        minify: true,
        sourcemap: false,
        define: { __ATLAS_WEB_VERSION__: JSON.stringify(version) },
        logLevel: 'silent',
      });
      const iconSource = resolve(projectRoot, 'assets/icon/icon.png');
      if (existsSync(iconSource)) {
        copyFileSync(iconSource, resolve(projectRoot, outDir, 'web-icon-512.png'));
      }
      console.log(`[atlas-web-pwa] version=${version} emitted service-worker.js + web-icon-512.png`);
    },
  };
}

export default defineConfig({
  define: { __APP_VERSION__: JSON.stringify(JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8')).version) },
  plugins: [react(), tailwindcss(), pdfjsStaticAssets(), atlasWebPwaAssets(), atlasBootManifestPlugin()],
  root: '.',
  base: './',
  resolve: {
    // npm links the `file:../backend-adapter` workspace dependency here. Resolve
    // the sibling source explicitly so a stale installed copy (or a checkout
    // whose node_modules still points at another working tree) can never shadow
    // the adapter that ships with this commit.
    alias: { '@atlas/backend-adapter': resolve(import.meta.dirname, '../backend-adapter/src/index.ts') },
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    rollupOptions: {
      input: {
        app: resolve(import.meta.dirname, 'index.html'),
        // `atlas web` serves this entry from an HTTP origin; it mounts the same
        // renderer with the browser bridge instead of the Electron preload.
        web: resolve(import.meta.dirname, 'web.html'),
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