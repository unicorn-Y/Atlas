import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type {
  PackLimits,
  PackResult,
  PreviewSourcePolicy,
  VfsEntryCollection,
  VfsEntryPair,
  WorkerFactory,
  WorkerInboundMessage,
  WorkerPort,
  WorkerRuntime,
  WorkerRuntimeOptions,
} from './types';
import { PreviewGuardError, VfsPackError, WorkerRuntimeError } from './errors';
import {
  DEFAULT_PACK_LIMITS,
  PACK_ALGORITHM,
  PACK_FORMAT,
  PACK_VERSION,
  canonicalManifestBody,
  inspectVfsPath,
  packVfsSnapshot,
  resolvePackLimits,
} from './vfsPacker';
import {
  DEFAULT_PREVIEW_POLICY,
  resolvePreviewPolicy,
  validatePackedManifest,
  validatePreviewSource,
  validatePreviewUrl,
} from './previewGuard';
import {
  createWorkerRuntime,
  parseWorkerOutboundMessage,
} from './workerRuntime';
import { buildPackedWorkerSource, createWorkerObjectUrl } from './workerSource';
import { bytesToBase64, sha256Hex } from './codec';
import { createWebWorkerRunner } from './index';

const SOURCE_URL = 'blob:https://app.local/worker-1';

const encode = (value: string): Uint8Array => new TextEncoder().encode(value);
const decode = (bytes: Uint8Array): string => new TextDecoder().decode(bytes);
const pairs = (...entries: VfsEntryPair[]): VfsEntryPair[] => entries;

interface CapturedPost {
  readonly message: WorkerInboundMessage;
  readonly transfer: readonly Transferable[] | undefined;
}

class FakeWorker implements WorkerPort {
  static created: FakeWorker[] = [];

  readonly url: string;
  readonly posted: CapturedPost[] = [];
  terminateCount = 0;
  throwOnPost = false;
  private readonly messageHandlers: Array<(data: unknown) => void> = [];
  private readonly errorHandlers: Array<(error: Error) => void> = [];

  constructor(url: string) {
    this.url = url;
    FakeWorker.created.push(this);
  }

  postMessage(message: unknown, transfer?: readonly Transferable[]): void {
    if (this.throwOnPost) throw new Error('fake port is closed');
    this.posted.push({ message: message as WorkerInboundMessage, transfer });
  }

  onMessage(handler: (data: unknown) => void): void {
    this.messageHandlers.push(handler);
  }

  onError(handler: (error: Error) => void): void {
    this.errorHandlers.push(handler);
  }

  terminate(): void {
    this.terminateCount += 1;
  }

  emit(data: unknown): void {
    for (const handler of [...this.messageHandlers]) handler(data);
  }

  fail(error: Error): void {
    for (const handler of [...this.errorHandlers]) handler(error);
  }

  types(): string[] {
    return this.posted.map((entry) => entry.message.type);
  }
}

const fakeFactory: WorkerFactory = (url) => new FakeWorker(url);

function lastWorker(): FakeWorker {
  const worker = FakeWorker.created[FakeWorker.created.length - 1];
  if (worker === undefined) throw new Error('the fake factory created no worker');
  return worker;
}

function makeRuntime(overrides: Partial<WorkerRuntimeOptions> = {}): WorkerRuntime {
  return createWorkerRuntime({
    sourceUrl: SOURCE_URL,
    factory: fakeFactory,
    timeoutMs: 5_000,
    ...overrides,
  });
}

function captureError(action: () => unknown): unknown {
  try {
    action();
  } catch (error) {
    return error;
  }
  throw new Error('expected the action to throw');
}

async function captureAsyncError(action: () => Promise<unknown>): Promise<unknown> {
  try {
    await action();
  } catch (error) {
    return error;
  }
  throw new Error('expected the action to reject');
}

async function samplePack(): Promise<PackResult> {
  return packVfsSnapshot({
    entries: {
      'a.txt': encode('alpha'),
      'b.bin': new Uint8Array([0, 1, 2]),
    },
  });
}

beforeEach(() => {
  FakeWorker.created.length = 0;
});

describe('vfsPacker', () => {
  it('produces an identical digest and canonical order regardless of collection order', async () => {
    const first = await packVfsSnapshot({ entries: { 'b.txt': encode('bravo'), 'a.js': encode('alpha') } });
    const second = await packVfsSnapshot({
      entries: new Map<string, Uint8Array>([['a.js', encode('alpha')], ['b.txt', encode('bravo')]]),
    });

    expect(first.digest).toBe(second.digest);
    expect(first.manifest).toEqual(second.manifest);
    expect(first.files.map((file) => file.path)).toEqual(['a.js', 'b.txt']);
    expect(first.manifest.entries.map((entry) => entry.path)).toEqual(['a.js', 'b.txt']);
    expect(first.bytes).toBe(10);
    expect(first.manifest.fileCount).toBe(2);
    expect(first.manifest.format).toBe(PACK_FORMAT);
    expect(first.manifest.version).toBe(PACK_VERSION);
    expect(first.manifest.algorithm).toBe(PACK_ALGORITHM);
    expect(first.manifest.entries.every((entry) => /^[0-9a-f]{64}$/u.test(entry.digest))).toBe(true);
    expect(await sha256Hex(canonicalManifestBody(first.manifest))).toBe(first.digest);
    expect(await sha256Hex(encode('alpha'))).toBe(first.files[0]?.digest);
  });

  it('applies overlays in order, lets later writes win, and records explicit deletions', async () => {
    const result = await packVfsSnapshot(
      {
        entries: {
          'keep.txt': encode('keep'),
          'replace.txt': encode('old'),
          'drop.txt': encode('drop'),
        },
      },
      [
        {
          label: 'first',
          entries: pairs(
            ['replace.txt', encode('new-1')],
            ['drop.txt', null],
            ['missing.txt', null],
          ),
        },
        {
          label: 'second',
          entries: pairs(
            ['replace.txt', encode('new-2')],
            ['added.txt', encode('add')],
            ['replace.txt', encode('new-3')],
          ),
        },
      ],
    );

    expect(result.files.map((file) => file.path)).toEqual(['added.txt', 'keep.txt', 'replace.txt']);
    const replaced = result.files.find((file) => file.path === 'replace.txt');
    expect(replaced === undefined ? '' : decode(replaced.bytes)).toBe('new-3');
    expect(result.deletions).toEqual(['drop.txt']);
    expect(result.layers).toEqual(['first', 'second']);
    expect(result.warnings).toEqual([
      expect.objectContaining({ code: 'delete-missing', path: 'missing.txt' }),
      expect.objectContaining({ code: 'duplicate-entry', path: 'replace.txt' }),
    ]);
  });

  it('removes a deletion from the manifest when a later overlay re-adds the path', async () => {
    const result = await packVfsSnapshot(
      { entries: { 'drop.txt': encode('original') } },
      [
        { entries: pairs(['drop.txt', null]) },
        { entries: pairs(['drop.txt', encode('restored')]) },
      ],
    );

    expect(result.deletions).toEqual([]);
    expect(result.files.map((file) => file.path)).toEqual(['drop.txt']);
    expect(decode(result.files[0]?.bytes ?? new Uint8Array())).toBe('restored');
    expect(result.manifest.deletions).toEqual([]);
  });

  it('enforces every size limit strictly and accepts values equal to a limit', async () => {
    await expect(packVfsSnapshot(
      { entries: { 'a.txt': encode('12345') } },
      [],
      { limits: { maxFileBytes: 4 } },
    )).rejects.toMatchObject({ code: 'file-size-limit' });

    await expect(packVfsSnapshot(
      { entries: { 'a.txt': encode('1'), 'b.txt': encode('2'), 'c.txt': encode('3') } },
      [],
      { limits: { maxFiles: 2 } },
    )).rejects.toMatchObject({ code: 'file-count-limit' });

    await expect(packVfsSnapshot(
      { entries: { 'a.txt': encode('123'), 'b.txt': encode('456') } },
      [],
      { limits: { maxTotalBytes: 5 } },
    )).rejects.toMatchObject({ code: 'total-size-limit' });

    const boundary = await packVfsSnapshot(
      { entries: { 'a.txt': encode('12345') } },
      [],
      { limits: { maxFiles: 1, maxFileBytes: 5, maxTotalBytes: 5 } },
    );
    expect(boundary.bytes).toBe(5);

    await expect(packVfsSnapshot(
      { entries: { 'a.txt': encode('1') } },
      [],
      { limits: { maxFiles: 0 } },
    )).rejects.toMatchObject({ code: 'invalid-limit' });

    expect(resolvePackLimits()).toEqual(DEFAULT_PACK_LIMITS);
  });

  const invalidPaths = [
    '',
    '..',
    '../secret.txt',
    'a/../b',
    '/etc/passwd',
    'a\\b.txt',
    'a\u0000b.txt',
    'C:/x.txt',
    'a//b.txt',
    './a',
    'a/./b',
    'a/',
    'CON',
    'con.txt',
    'nul.log',
    'a/COM1.js',
    'a ',
    'a.',
    'a:b',
  ];

  it.each(invalidPaths)('rejects the non-canonical path %j', async (path) => {
    await expect(packVfsSnapshot({ entries: new Map<string, Uint8Array>([[path, encode('x')]]) }))
      .rejects.toMatchObject({ code: 'invalid-path' });
  });

  it('classifies the traversal and reserved-name path problems', () => {
    expect(inspectVfsPath('ok/file.txt')).toBeNull();
    expect(inspectVfsPath('../x')).toMatchObject({ code: 'traversal', segment: '..' });
    expect(inspectVfsPath('/x')).toMatchObject({ code: 'absolute' });
    expect(inspectVfsPath('C:/x')).toMatchObject({ code: 'drive-letter' });
    expect(inspectVfsPath('a\\b')).toMatchObject({ code: 'backslash' });
    expect(inspectVfsPath('con.txt')).toMatchObject({ code: 'reserved-name' });
    expect(inspectVfsPath('a\u0000b')).toMatchObject({ code: 'nul-byte' });
  });

  it('rejects deletions in the base snapshot and non-byte entries', async () => {
    await expect(packVfsSnapshot({
      entries: new Map<string, Uint8Array | null>([['a.txt', null]]),
    })).rejects.toMatchObject({ code: 'invalid-entry' });

    await expect(packVfsSnapshot({
      entries: new Map<string, Uint8Array>([['a.txt', 'not bytes' as unknown as Uint8Array]]),
    })).rejects.toMatchObject({ code: 'invalid-bytes' });

    await expect(packVfsSnapshot({
      entries: 42 as unknown as VfsEntryCollection,
    })).rejects.toMatchObject({ code: 'invalid-entry' });

    await expect(packVfsSnapshot({
      entries: [['only-one-segment'] as unknown as VfsEntryPair],
    })).rejects.toMatchObject({ code: 'invalid-entry' });
  });

  it('validates UTF-8 only for text extensions and warns about a BOM', async () => {
    const invalidUtf8 = new Uint8Array([0x61, 0xff, 0xfe]);
    await expect(packVfsSnapshot({ entries: { 'bad.txt': invalidUtf8 } }))
      .rejects.toMatchObject({ code: 'invalid-utf8' });

    const binary = await packVfsSnapshot({ entries: { 'bad.bin': invalidUtf8 } });
    expect(binary.files[0]?.text).toBe(false);

    const withBom = await packVfsSnapshot({
      entries: { 'bom.txt': new Uint8Array([0xef, 0xbb, 0xbf, 0x61]) },
    });
    expect(withBom.warnings).toEqual([expect.objectContaining({ code: 'utf8-bom', path: 'bom.txt' })]);
    expect(withBom.files[0]?.text).toBe(true);
  });

  it('throws typed VfsPackError instances on every limit failure', async () => {
    const error = await captureAsyncError(() => packVfsSnapshot(
      { entries: { 'a.txt': encode('12345') } },
      [],
      { limits: { maxFileBytes: 1 } as PackLimits },
    ));
    expect(error).toBeInstanceOf(VfsPackError);
    expect(error).toMatchObject({ code: 'file-size-limit' });
  });
});

describe('previewGuard: URL matrix', () => {
  it('accepts a local blob URL and reports its embedded origin', () => {
    expect(validatePreviewUrl({ url: SOURCE_URL })).toMatchObject({
      ok: true,
      scheme: 'blob:',
      origin: 'https://app.local',
      warnings: [],
    });
  });

  it('accepts a locally minted opaque blob by default but allows a strict opt-out', () => {
    expect(validatePreviewUrl({ url: 'blob:null/abc' })).toMatchObject({
      ok: true,
      warnings: ['blob-opaque-origin'],
    });
    expect(validatePreviewUrl({
      url: 'blob:null/abc',
      policy: { allowOpaqueBlobOrigins: false },
    })).toMatchObject({ ok: false, code: 'blob-origin-missing' });
    expect(validatePreviewUrl({
      url: 'blob:null/abc',
      policy: { allowedOrigins: ['https://app.local'] },
    })).toMatchObject({ ok: false, code: 'origin-not-allowed' });
  });

  it('applies the origin allow-list to blob URLs', () => {
    const policy: PreviewSourcePolicy = { allowedOrigins: ['https://app.local'] };
    expect(validatePreviewUrl({ url: SOURCE_URL, policy })).toMatchObject({ ok: true });
    expect(validatePreviewUrl({ url: 'blob:https://evil.local/x', policy })).toMatchObject({
      ok: false,
      code: 'origin-not-allowed',
    });
  });

  it('rejects http(s) by default and requires an explicit origin allow-list', () => {
    expect(validatePreviewUrl({ url: 'https://app.local/worker.js' })).toMatchObject({
      ok: false,
      code: 'scheme-not-allowed',
    });
    expect(validatePreviewUrl({
      url: 'https://app.local/worker.js',
      policy: { allowedSchemes: ['https:'] },
    })).toMatchObject({ ok: false, code: 'origin-required' });
    expect(validatePreviewUrl({
      url: 'https://app.local/worker.js',
      policy: { allowedSchemes: ['https'], allowedOrigins: ['https://app.local/'] },
    })).toMatchObject({ ok: true, scheme: 'https:', origin: 'https://app.local' });
    expect(validatePreviewUrl({
      url: 'https://evil.local/worker.js',
      policy: { allowedSchemes: ['https:'], allowedOrigins: ['https://app.local'] },
    })).toMatchObject({ ok: false, code: 'origin-not-allowed' });
    expect(validatePreviewUrl({
      url: 'https://user:pass@app.local/worker.js',
      policy: { allowedSchemes: ['https:'], allowedOrigins: ['https://app.local'] },
    })).toMatchObject({ ok: false, code: 'url-credentials' });
  });

  it('rejects file: and app: unless the injected policy names them', () => {
    expect(validatePreviewUrl({ url: 'file:///C:/tmp/worker.js' })).toMatchObject({
      ok: false,
      code: 'scheme-not-allowed',
    });
    expect(validatePreviewUrl({
      url: 'file:///C:/tmp/worker.js',
      policy: { allowedSchemes: ['file:'] },
    })).toMatchObject({ ok: true, scheme: 'file:' });
    expect(validatePreviewUrl({
      url: 'file://server/share/worker.js',
      policy: { allowedSchemes: ['file:'] },
    })).toMatchObject({ ok: false, code: 'file-remote-host' });

    expect(validatePreviewUrl({ url: 'app://atlas/worker.js' })).toMatchObject({
      ok: false,
      code: 'scheme-not-allowed',
    });
    expect(validatePreviewUrl({
      url: 'app://atlas/worker.js',
      policy: { allowedSchemes: ['app:'] },
    })).toMatchObject({ ok: true, scheme: 'app:', origin: 'app://atlas' });
    expect(validatePreviewUrl({
      url: 'app://atlas/worker.js',
      policy: { allowedSchemes: ['app:'], allowedOrigins: ['app://other'] },
    })).toMatchObject({ ok: false, code: 'origin-not-allowed' });
  });

  it('never allows executable or embedding schemes, even when whitelisted', () => {
    const permissive: PreviewSourcePolicy = { allowedSchemes: ['javascript:', 'data:', 'vbscript:'] };
    for (const url of ['javascript:alert(1)', 'data:text/javascript,alert(1)', 'vbscript:msgbox(1)']) {
      expect(validatePreviewUrl({ url, policy: permissive })).toMatchObject({
        ok: false,
        code: 'dangerous-scheme',
      });
    }
  });

  it('rejects URLs that could reach a preload bridge, including encoded spellings', () => {
    for (const url of [
      'blob:https://app.local/preload.js',
      'blob:https://app.local/nodeIntegration.js',
      'blob:https://app.local/require.js',
      'blob:https://app.local/process.binding.js',
      'blob:https://app.local/webPreferences.js',
      'blob:https://app.local/%70reload.js',
    ]) {
      expect(validatePreviewUrl({ url })).toMatchObject({ ok: false, code: 'forbidden-token' });
    }
  });

  it('rejects parent-directory segments, including percent-encoded dots', () => {
    expect(validatePreviewUrl({ url: 'blob:https://app.local/../secret.js' })).toMatchObject({
      ok: false,
      code: 'path-traversal',
    });
    expect(validatePreviewUrl({
      url: 'file:///C:/secret/%2e%2e/x.js',
      policy: { allowedSchemes: ['file:'] },
    })).toMatchObject({ ok: false, code: 'path-traversal' });
  });

  it('rejects malformed, oversized, and control-character URLs', () => {
    expect(validatePreviewUrl({ url: '' })).toMatchObject({ code: 'url-empty' });
    expect(validatePreviewUrl({ url: '  blob:https://app.local/x' })).toMatchObject({ code: 'url-whitespace' });
    expect(validatePreviewUrl({ url: 'blob:https://app.local/a\u0000b' })).toMatchObject({ code: 'url-control-character' });
    expect(validatePreviewUrl({ url: 'blob:https://app.local/a\\b' })).toMatchObject({ code: 'url-backslash' });
    expect(validatePreviewUrl({ url: 'blob:https://app.local/%zz' })).toMatchObject({ code: 'url-invalid' });
    expect(validatePreviewUrl({ url: 'not a url' })).toMatchObject({ code: 'url-invalid' });
    expect(validatePreviewUrl({ url: `blob:https://app.local/${'x'.repeat(5000)}` })).toMatchObject({
      code: 'url-too-long',
    });
    expect(validatePreviewUrl({ url: 42 as unknown as string })).toMatchObject({ code: 'url-not-string' });
  });

  it('rejects an invalid policy instead of silently widening it', () => {
    expect(validatePreviewUrl({
      url: SOURCE_URL,
      policy: { allowedSchemes: 'blob' as unknown as string[] },
    })).toMatchObject({ ok: false, code: 'invalid-policy' });
    expect(validatePreviewUrl({
      url: SOURCE_URL,
      policy: { maxUrlLength: 0 },
    })).toMatchObject({ ok: false, code: 'invalid-policy' });
    expect(captureError(() => resolvePreviewPolicy({ maxUrlLength: -1 }))).toBeInstanceOf(PreviewGuardError);
    expect(resolvePreviewPolicy({ allowedSchemes: ['BLOB'], allowedOrigins: ['HTTPS://App.Local/'] }))
      .toMatchObject({ allowedSchemes: ['blob:'], allowedOrigins: ['https://app.local'] });
    expect(DEFAULT_PREVIEW_POLICY).toMatchObject({ allowedSchemes: ['blob:'], allowedOrigins: [] });
  });
});

describe('previewGuard: manifest integrity', () => {
  it('accepts a valid manifest and re-verifies every supplied file body', async () => {
    const pack = await samplePack();
    const result = await validatePackedManifest(
      pack.manifest,
      { files: new Map(pack.files.map((file) => [file.path, file.bytes] as const)) },
    );
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.manifest).toEqual(pack.manifest);
  });

  it('rejects a manifest whose digest does not cover its body', async () => {
    const pack = await samplePack();
    expect(await validatePackedManifest({ ...pack.manifest, digest: '0'.repeat(64) })).toMatchObject({
      ok: false,
      code: 'manifest-digest-mismatch',
    });
  });

  it('rejects count, byte-total, ordering, and deletion-overlap inconsistencies', async () => {
    const pack = await samplePack();
    expect(await validatePackedManifest({ ...pack.manifest, fileCount: 9 })).toMatchObject({
      ok: false,
      code: 'manifest-entry-count',
    });
    expect(await validatePackedManifest({ ...pack.manifest, bytes: 999 })).toMatchObject({
      ok: false,
      code: 'manifest-size-mismatch',
    });
    expect(await validatePackedManifest({
      ...pack.manifest,
      entries: [...pack.manifest.entries].reverse(),
    })).toMatchObject({ ok: false, code: 'manifest-invalid' });
    expect(await validatePackedManifest({
      ...pack.manifest,
      deletions: ['a.txt'],
    })).toMatchObject({ ok: false, code: 'manifest-invalid' });
  });

  it('rejects traversal and preload-shaped manifest paths', async () => {
    const pack = await samplePack();
    const traversalEntries = pack.manifest.entries.map((entry) => ({ ...entry }));
    traversalEntries[0] = { ...traversalEntries[0], path: '../evil.txt' };
    expect(await validatePackedManifest({ ...pack.manifest, entries: traversalEntries })).toMatchObject({
      ok: false,
      code: 'manifest-path-invalid',
    });

    const preloadEntries = pack.manifest.entries.map((entry) => ({ ...entry }));
    preloadEntries[0] = { ...preloadEntries[0], path: 'preload.js' };
    expect(await validatePackedManifest({ ...pack.manifest, entries: preloadEntries })).toMatchObject({
      ok: false,
      code: 'manifest-forbidden-path',
    });

    const nativeEntries = pack.manifest.entries.map((entry) => ({ ...entry }));
    nativeEntries[0] = { ...nativeEntries[0], path: 'addon.node' };
    expect(await validatePackedManifest({ ...pack.manifest, entries: nativeEntries })).toMatchObject({
      ok: false,
      code: 'manifest-forbidden-path',
    });

    const requireEntries = pack.manifest.entries.map((entry) => ({ ...entry }));
    requireEntries[0] = { ...requireEntries[0], path: 'require.js' };
    expect(await validatePackedManifest({ ...pack.manifest, entries: requireEntries })).toMatchObject({
      ok: false,
      code: 'manifest-forbidden-path',
    });
  });

  it('enforces the guard limits on a manifest', async () => {
    const pack = await samplePack();
    expect(await validatePackedManifest(pack.manifest, { limits: { maxFiles: 1 } })).toMatchObject({
      ok: false,
      code: 'manifest-limit-exceeded',
    });
    expect(await validatePackedManifest(pack.manifest, { limits: { maxTotalBytes: 1 } })).toMatchObject({
      ok: false,
      code: 'manifest-limit-exceeded',
    });
  });

  it('rejects supplied file bodies that do not match the manifest', async () => {
    const pack = await samplePack();
    const tampered = new Map(pack.files.map((file) => [file.path, new Uint8Array(file.bytes)] as const));
    tampered.set('a.txt', new Uint8Array([0x99]));
    expect(await validatePackedManifest(pack.manifest, { files: tampered })).toMatchObject({
      ok: false,
      code: 'manifest-file-mismatch',
    });

    const missing = new Map(pack.files.filter((file) => file.path !== 'a.txt')
      .map((file) => [file.path, file.bytes] as const));
    expect(await validatePackedManifest(pack.manifest, { files: missing })).toMatchObject({
      ok: false,
      code: 'manifest-file-mismatch',
    });

    const extra = new Map(pack.files.map((file) => [file.path, file.bytes] as const));
    extra.set('extra.txt', encode('extra'));
    expect(await validatePackedManifest(pack.manifest, { files: extra })).toMatchObject({
      ok: false,
      code: 'manifest-file-mismatch',
    });
  });

  it('combines URL and manifest checks and honours an expected digest', async () => {
    const pack = await samplePack();
    const accepted = await validatePreviewSource({
      url: SOURCE_URL,
      manifest: pack.manifest,
      files: new Map(pack.files.map((file) => [file.path, file.bytes] as const)),
      expectedDigest: pack.digest,
    });
    expect(accepted.ok).toBe(true);
    if (accepted.ok) expect(accepted.manifest?.digest).toBe(pack.digest);

    expect(await validatePreviewSource({
      url: SOURCE_URL,
      manifest: pack.manifest,
      expectedDigest: 'f'.repeat(64),
    })).toMatchObject({ ok: false, code: 'manifest-digest-mismatch' });

    expect(await validatePreviewSource({
      url: 'https://evil.local/worker.js',
      manifest: pack.manifest,
    })).toMatchObject({ ok: false, code: 'scheme-not-allowed' });

    expect(await validatePreviewSource({
      url: SOURCE_URL,
      expectedDigest: pack.digest,
    })).toMatchObject({ ok: false, code: 'manifest-invalid' });
  });
});

describe('workerRuntime protocol', () => {
  it('drives run -> progress -> result and terminates exactly once', async () => {
    const progress: number[] = [];
    const runtime = makeRuntime({ onProgress: (frame) => progress.push(frame.completed) });
    const promise = runtime.run({ path: 'a.txt' });

    const worker = lastWorker();
    expect(worker.url).toBe(SOURCE_URL);
    expect(worker.posted).toHaveLength(1);
    expect(worker.posted[0]?.message).toEqual({ type: 'run', id: 'run-1', payload: { path: 'a.txt' } });
    expect(runtime.state).toBe('running');

    worker.emit({ type: 'progress', id: 'run-1', completed: 1, total: 2 });
    worker.emit({ type: 'progress', id: 'run-1', completed: 2, total: 2, message: 'done' });
    expect(progress).toEqual([1, 2]);

    worker.emit({ type: 'result', id: 'run-1', value: { digest: 'abc' } });
    const result = await promise;
    expect(result).toEqual({
      id: 'run-1',
      value: { digest: 'abc' },
      progress: [
        { type: 'progress', id: 'run-1', completed: 1, total: 2 },
        { type: 'progress', id: 'run-1', completed: 2, total: 2, message: 'done' },
      ],
    });
    expect(runtime.state).toBe('terminated');
    expect(worker.terminateCount).toBe(1);

    worker.emit({ type: 'progress', id: 'run-1', completed: 3 });
    expect(progress).toEqual([1, 2]);
    runtime.dispose();
    expect(worker.terminateCount).toBe(1);
  });

  it('sends cancel and terminates on timeout, ignoring the late result', async () => {
    vi.useFakeTimers();
    try {
      const runtime = makeRuntime({ timeoutMs: 250 });
      const promise = runtime.run({});
      const assertion = expect(promise).rejects.toMatchObject({ code: 'timeout' });
      const worker = lastWorker();

      await vi.advanceTimersByTimeAsync(249);
      expect(worker.terminateCount).toBe(0);
      await vi.advanceTimersByTimeAsync(1);
      await assertion;

      expect(worker.types()).toEqual(['run', 'cancel']);
      expect(worker.terminateCount).toBe(1);
      worker.emit({ type: 'result', id: 'run-1', value: 'late' });
      expect(worker.terminateCount).toBe(1);
      runtime.dispose();
      expect(worker.terminateCount).toBe(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('sends cancel before terminating on an explicit cancel', async () => {
    const runtime = makeRuntime();
    const promise = runtime.run({});
    const assertion = expect(promise).rejects.toMatchObject({ code: 'cancelled' });
    const worker = lastWorker();

    expect(runtime.cancel()).toBe(true);
    await assertion;
    expect(worker.types()).toEqual(['run', 'cancel']);
    expect(worker.terminateCount).toBe(1);
    expect(runtime.cancel()).toBe(false);
    expect(worker.terminateCount).toBe(1);
    expect(worker.types()).toEqual(['run', 'cancel']);
  });

  it('aborts an in-flight run through its AbortSignal', async () => {
    const controller = new AbortController();
    const runtime = makeRuntime();
    const promise = runtime.run({}, { signal: controller.signal });
    const assertion = expect(promise).rejects.toMatchObject({ code: 'cancelled' });
    const worker = lastWorker();

    controller.abort();
    await assertion;
    expect(worker.types()).toEqual(['run', 'cancel']);
    expect(worker.terminateCount).toBe(1);
  });

  it('refuses an already-aborted run without touching the worker', async () => {
    const controller = new AbortController();
    controller.abort();
    const runtime = makeRuntime();
    const worker = lastWorker();

    await expect(runtime.run({}, { signal: controller.signal })).rejects.toMatchObject({ code: 'cancelled' });
    expect(worker.posted).toHaveLength(0);
    expect(worker.terminateCount).toBe(0);
    expect(runtime.state).toBe('idle');
    runtime.dispose();
  });

  it('refuses a second run while one is in flight without terminating the first', async () => {
    const runtime = makeRuntime();
    const first = runtime.run({});
    const worker = lastWorker();

    await expect(runtime.run({})).rejects.toMatchObject({ code: 'busy' });
    expect(worker.posted).toHaveLength(1);
    expect(worker.terminateCount).toBe(0);

    worker.emit({ type: 'result', id: 'run-1', value: 'first' });
    await expect(first).resolves.toMatchObject({ value: 'first' });
  });

  it('maps a worker error frame to a typed worker-error and terminates', async () => {
    const runtime = makeRuntime();
    const promise = runtime.run({});
    const assertion = expect(promise).rejects.toMatchObject({ code: 'worker-error', workerCode: 'bad-entry' });
    const worker = lastWorker();

    worker.emit({ type: 'error', id: 'run-1', code: 'bad-entry', message: 'no such entry' });
    await assertion;
    expect(worker.terminateCount).toBe(1);
    expect(worker.types()).toEqual(['run']);
  });

  it('maps a port error event to worker-error and terminates', async () => {
    const runtime = makeRuntime();
    const promise = runtime.run({});
    const assertion = expect(promise).rejects.toMatchObject({ code: 'worker-error' });
    const worker = lastWorker();

    worker.fail(new Error('crashed'));
    await assertion;
    expect(worker.terminateCount).toBe(1);
  });

  it('ignores malformed frames and frames for other request ids', async () => {
    const protocolErrors: string[] = [];
    const runtime = makeRuntime({ onProtocolError: (message) => protocolErrors.push(message) });
    const promise = runtime.run({});
    const worker = lastWorker();

    worker.emit(null);
    worker.emit({ type: 'progress', id: 'run-1' });
    worker.emit({ type: 'result', id: 'other', value: 1 });
    worker.emit({ type: 'unknown', id: 'run-1' });
    expect(protocolErrors).toHaveLength(3);
    expect(runtime.state).toBe('running');

    worker.emit({ type: 'result', id: 'run-1', value: 'ok' });
    await expect(promise).resolves.toMatchObject({ value: 'ok' });
  });

  it('disposes idempotently, cancelling the active run and terminating once', async () => {
    const runtime = makeRuntime();
    const promise = runtime.run({});
    const assertion = expect(promise).rejects.toMatchObject({ code: 'disposed' });
    const worker = lastWorker();

    runtime.dispose();
    runtime.dispose();
    await assertion;
    expect(worker.types()).toEqual(['run', 'cancel']);
    expect(worker.terminateCount).toBe(1);
    expect(runtime.disposed).toBe(true);
    await expect(runtime.run({})).rejects.toMatchObject({ code: 'disposed' });
  });

  it('terminates an idle worker on dispose and then refuses runs', async () => {
    const runtime = makeRuntime();
    const worker = lastWorker();

    runtime.dispose();
    expect(worker.terminateCount).toBe(1);
    runtime.dispose();
    expect(worker.terminateCount).toBe(1);
    expect(runtime.state).toBe('disposed');
    await expect(runtime.run({})).rejects.toMatchObject({ code: 'disposed' });
  });

  it('refuses a run after a completed run terminated the worker', async () => {
    const runtime = makeRuntime();
    const first = runtime.run({});
    const worker = lastWorker();
    worker.emit({ type: 'result', id: 'run-1', value: 1 });
    await first;

    await expect(runtime.run({})).rejects.toMatchObject({ code: 'run-after-terminate' });
    expect(worker.posted).toHaveLength(1);
  });

  it('rejects a source outside the policy before calling the factory', () => {
    const error = captureError(() => createWorkerRuntime({
      sourceUrl: 'https://evil.local/worker.js',
      factory: fakeFactory,
    }));
    expect(error).toBeInstanceOf(WorkerRuntimeError);
    expect(error).toMatchObject({ code: 'source-rejected' });
    expect(FakeWorker.created).toHaveLength(0);
  });

  it('wraps a throwing factory as factory-failed', () => {
    const error = captureError(() => createWorkerRuntime({
      sourceUrl: SOURCE_URL,
      factory: () => { throw new Error('no worker here'); },
    }));
    expect(error).toMatchObject({ code: 'factory-failed' });
  });

  it('rejects an invalid timeout without posting or terminating', async () => {
    const runtime = makeRuntime();
    const worker = lastWorker();

    await expect(runtime.run({}, { timeoutMs: 0 })).rejects.toMatchObject({ code: 'invalid-timeout' });
    expect(worker.posted).toHaveLength(0);
    expect(worker.terminateCount).toBe(0);
    runtime.dispose();
  });

  it('terminates when the port refuses the run frame', async () => {
    const runtime = makeRuntime();
    const worker = lastWorker();
    worker.throwOnPost = true;

    await expect(runtime.run({})).rejects.toMatchObject({ code: 'worker-error' });
    expect(worker.terminateCount).toBe(1);
    expect(worker.posted).toHaveLength(0);
  });

  it('validates outbound frames strictly', () => {
    expect(parseWorkerOutboundMessage({ type: 'progress', id: 'r', completed: 1 }))
      .toEqual({ type: 'progress', id: 'r', completed: 1 });
    expect(parseWorkerOutboundMessage({ type: 'result', id: 'r', value: undefined }))
      .toEqual({ type: 'result', id: 'r', value: undefined });
    expect(parseWorkerOutboundMessage({ type: 'error', id: 'r', code: 'c', message: 'm' }))
      .toEqual({ type: 'error', id: 'r', code: 'c', message: 'm' });
    expect(parseWorkerOutboundMessage({ type: 'progress', id: 'r', completed: -1 })).toBeNull();
    expect(parseWorkerOutboundMessage({ type: 'progress', id: 'r', completed: 1, total: -1 })).toBeNull();
    expect(parseWorkerOutboundMessage({ type: 'progress', id: '', completed: 1 })).toBeNull();
    expect(parseWorkerOutboundMessage({ type: 'error', id: 'r', code: '', message: 'm' })).toBeNull();
    expect(parseWorkerOutboundMessage({ type: 'result', id: 7, value: 1 })).toBeNull();
    expect(parseWorkerOutboundMessage('nope')).toBeNull();
  });
});

describe('workerSource', () => {
  it('generates a deterministic bootstrap that embeds the manifest and file bytes', async () => {
    const pack = await samplePack();
    const first = buildPackedWorkerSource(pack);
    const second = buildPackedWorkerSource(pack);

    expect(first).toEqual(second);
    expect(first.digest).toBe(pack.digest);
    expect(first.bytes).toBe(pack.bytes);
    expect(first.fileCount).toBe(pack.manifest.fileCount);
    expect(first.code).toContain(pack.digest);
    expect(first.code).toContain(bytesToBase64(encode('alpha')));
    expect(first.code).toContain('"cancel"');
    expect(first.code).not.toContain('eval(');
    expect(first.code).not.toContain('new Function');
  });

  it('creates the object URL with the generated source and revokes once', async () => {
    const pack = await samplePack();
    const source = buildPackedWorkerSource(pack);
    const created: Blob[] = [];
    const revoked: string[] = [];

    const handle = createWorkerObjectUrl(source, {
      createObjectUrl: (blob) => { created.push(blob); return 'blob:https://app.local/generated'; },
      revokeObjectUrl: (url) => { revoked.push(url); },
    });

    expect(handle.url).toBe('blob:https://app.local/generated');
    expect(handle.source).toBe(source);
    expect(created[0]).toBeInstanceOf(Blob);
    handle.revoke();
    handle.revoke();
    expect(revoked).toEqual(['blob:https://app.local/generated']);
  });

  it('wraps object-URL creation failures and empty URLs', async () => {
    const pack = await samplePack();
    const source = buildPackedWorkerSource(pack);

    const thrown = captureError(() => createWorkerObjectUrl(source, {
      createObjectUrl: () => { throw new Error('blob registry is full'); },
    }));
    expect(thrown).toBeInstanceOf(WorkerRuntimeError);
    expect(thrown).toMatchObject({ code: 'object-url-unavailable' });

    expect(captureError(() => createWorkerObjectUrl(source, {
      createObjectUrl: () => '',
    }))).toMatchObject({ code: 'object-url-unavailable' });
  });
});

describe('createWebWorkerRunner orchestration', () => {
  it('packs, guards, and drives a fake worker end to end', async () => {
    const created: Blob[] = [];
    const revoked: string[] = [];
    const runner = await createWebWorkerRunner({
      base: { entries: { 'a.txt': encode('alpha') } },
      overlays: [{ label: 'overlay', entries: pairs(['b.txt', encode('beta')]) }],
      factory: fakeFactory,
      timeoutMs: 1_000,
      createObjectUrl: (blob) => {
        created.push(blob);
        return 'blob:https://app.local/runner-1';
      },
      revokeObjectUrl: (url) => { revoked.push(url); },
    });

    expect(runner.digest).toMatch(/^[0-9a-f]{64}$/u);
    expect(runner.files.map((file) => file.path)).toEqual(['a.txt', 'b.txt']);
    expect(runner.bytes).toBe(9);
    expect(created).toHaveLength(1);
    expect(runner.sourceUrl).toBe('blob:https://app.local/runner-1');

    const worker = lastWorker();
    expect(worker.url).toBe(runner.sourceUrl);

    const promise = runner.run({ path: 'a.txt' });
    worker.emit({ type: 'progress', id: 'run-1', completed: 1, total: 1 });
    worker.emit({ type: 'result', id: 'run-1', value: { checked: true } });
    await expect(promise).resolves.toMatchObject({ value: { checked: true } });
    expect(runner.state).toBe('terminated');

    runner.dispose();
    runner.dispose();
    expect(worker.terminateCount).toBe(1);
    expect(revoked).toEqual(['blob:https://app.local/runner-1']);
    await expect(runner.run({})).rejects.toMatchObject({ code: 'disposed' });
  });

  it('revokes the object URL and creates no worker when the policy rejects the source', async () => {
    const revoked: string[] = [];
    const error = await captureAsyncError(() => createWebWorkerRunner({
      base: { entries: { 'a.txt': encode('alpha') } },
      policy: { allowedSchemes: ['app:'] },
      factory: fakeFactory,
      createObjectUrl: () => 'blob:https://app.local/blocked',
      revokeObjectUrl: (url) => { revoked.push(url); },
    }));

    expect(error).toBeInstanceOf(PreviewGuardError);
    expect(error).toMatchObject({ code: 'scheme-not-allowed' });
    expect(FakeWorker.created).toHaveLength(0);
    expect(revoked).toEqual(['blob:https://app.local/blocked']);
  });

  it('propagates a pack failure before creating any object URL', async () => {
    const error = await captureAsyncError(() => createWebWorkerRunner({
      base: { entries: new Map<string, Uint8Array>([['../evil.txt', encode('x')]]) },
      factory: fakeFactory,
      createObjectUrl: () => 'blob:https://app.local/never',
      revokeObjectUrl: () => undefined,
    }));
    expect(error).toBeInstanceOf(VfsPackError);
    expect(error).toMatchObject({ code: 'invalid-path' });
    expect(FakeWorker.created).toHaveLength(0);
  });
});

afterEach(() => {
  vi.useRealTimers();
});