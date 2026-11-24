import { describe, expect, it, vi } from 'vitest';
import {
  BootRuntimeError,
  BOOT_SUMMARY_GLOBAL,
  runBootManifest,
  type BootModuleContext,
  type LocalBootModule,
  type LocalBootModuleTable,
} from './runtime';

function fakeDocument(): Document {
  return { documentElement: { dataset: {} } } as unknown as Document;
}

function fakeWindow(): Window {
  return {} as Window;
}

function validManifest(overrides: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    rev: 'rev-1',
    release: { version: '0.1.1' },
    entries: [
      { id: 'styles', url: './assets/app.css', rev: 'r', inject: ['style'] },
      { id: 'theme', url: './assets/app.css', rev: 'r', dependsOn: ['styles'] },
      { id: 'fonts', url: './assets/app.css', rev: 'r' },
      { id: 'root', url: './assets/app.js', rev: 'r', dependsOn: ['theme', 'fonts'] },
      { id: 'buildInfo', url: './assets/app.js', rev: 'r', dependsOn: ['root'] },
    ],
    batches: [
      { phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['theme', 'fonts', 'styles'] },
      { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['buildInfo', 'root'] },
    ],
    assets: ['./assets/app.css', './assets/app.js'],
    ...overrides,
  };
}

function module(id: string, run: (context: BootModuleContext) => void | Promise<void>): LocalBootModule {
  return { id, description: `test ${id}`, init: run };
}

function fullTable(calls: string[]): LocalBootModuleTable {
  return {
    styles: module('styles', () => { calls.push('styles'); }),
    theme: module('theme', () => { calls.push('theme'); }),
    fonts: module('fonts', () => { calls.push('fonts'); }),
    root: module('root', (context) => { calls.push('root'); context.mount(); }),
    buildInfo: module('buildInfo', () => { calls.push('buildInfo'); }),
  };
}

async function run(
  raw: unknown,
  table: LocalBootModuleTable,
  options: Partial<{ requireMount: boolean; mount: () => void; mountModuleId: string }> = {},
) {
  const document = fakeDocument();
  const window = fakeWindow();
  const mount = options.mount ?? vi.fn();
  const result = await runBootManifest(raw, {
    modules: table,
    mount,
    window,
    document,
    requireMount: options.requireMount,
    mountModuleId: options.mountModuleId ?? 'root',
  });
  return { result, document, window, mount, root: document.documentElement.dataset };
}

describe('runBootManifest phase assembly', () => {
  it('executes bootstrap before application and dependencies before dependents', async () => {
    const calls: string[] = [];
    const mount = vi.fn();
    const { result, window, root } = await run(validManifest(), fullTable(calls), { mount });

    expect(result.ok).toBe(true);
    expect(result.mounted).toBe(true);
    expect(mount).toHaveBeenCalledTimes(1);
    expect(calls).toEqual(['styles', 'theme', 'fonts', 'root', 'buildInfo']);
    expect(result.summary.phases.map((phase) => phase.phase)).toEqual(['bootstrap', 'application']);
    expect(result.summary.phases[0].modules.map((record) => record.id)).toEqual(['styles', 'theme', 'fonts']);
    expect(result.summary.phases[1].modules.map((record) => record.id)).toEqual(['root', 'buildInfo']);
    expect(result.summary.phases.flatMap((phase) => phase.modules).every((record) => record.status === 'ok')).toBe(true);
    expect(root.atlasBoot).toBe('ready');
    expect(root.atlasBootRev).toBe('rev-1');
    expect((window as unknown as Record<string, unknown>)[BOOT_SUMMARY_GLOBAL]).toBe(result.summary);
  });

  it('mounts at most once even if the root module calls mount twice', async () => {
    const mounts = vi.fn();
    const table = {
      ...fullTable([]),
      root: module('root', (context) => { context.mount(); context.mount(); }),
      buildInfo: module('buildInfo', () => undefined),
    };
    const { result } = await run(validManifest(), table, { mount: mounts });
    expect(result.ok).toBe(true);
    expect(mounts).toHaveBeenCalledTimes(1);
  });

  it('accepts manifests without an assets list (hand-written or test manifests)', async () => {
    const calls: string[] = [];
    const { result } = await run(validManifest({ assets: undefined }), fullTable(calls), {});
    expect(result.ok).toBe(true);
    expect(calls).toContain('root');
  });
});

describe('runBootManifest resource and module gates', () => {
  it('rejects a module id that is not in the locally bundled table', async () => {
    const calls: string[] = [];
    const mount = vi.fn();
    const { result, root, window } = await run(validManifest(), {
      ...fullTable(calls),
      root: undefined as unknown as LocalBootModule,
    }, { mount });

    expect(result.ok).toBe(false);
    expect(result.mounted).toBe(false);
    expect(result.error?.code).toBe('MISSING_LOCAL_MODULE');
    expect(result.error?.recoverable).toBe(true);
    expect(mount).not.toHaveBeenCalled();
    expect(root.atlasBoot).toBe('failed');
    expect(root.atlasBootError).toBe('MISSING_LOCAL_MODULE');
    expect((window as unknown as Record<string, unknown>)[BOOT_SUMMARY_GLOBAL]).toBe(result.summary);
    expect(result.summary.phases[1].modules.at(-1)?.error?.code).toBe('MISSING_LOCAL_MODULE');
  });

  it('rejects a referenced local URL missing from the generated asset list', async () => {
    const calls: string[] = [];
    const { result } = await run(validManifest({ assets: ['./assets/app.css'] }), fullTable(calls), {});
    expect(result.ok).toBe(false);
    expect(result.error?.code).toBe('MISSING_LOCAL_ASSET');
    expect(calls).toEqual([]);
  });

  it('rejects non-local URLs during parsing before executing anything', async () => {
    const calls: string[] = [];
    const raw = validManifest();
    const entries = raw.entries as Array<Record<string, unknown>>;
    entries[3] = { ...entries[3], url: 'https://evil.example/app.js' };
    const { result } = await run(raw, fullTable(calls), {});
    expect(result.ok).toBe(false);
    expect(result.error?.code).toBe('NON_LOCAL_URL');
    expect(calls).toEqual([]);
  });

  it('returns a recoverable diagnostic for a malformed manifest', async () => {
    const calls: string[] = [];
    const { result } = await run({ entries: 'nope' }, fullTable(calls), {});
    expect(result.ok).toBe(false);
    expect(result.error?.code).toBe('INVALID_REV');
    expect(calls).toEqual([]);
  });

  it('requires the root module when requireMount is enabled', async () => {
    const raw = validManifest({
      entries: [{ id: 'styles', url: './assets/app.css', rev: 'r' }],
      batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['styles'] }],
    });
    const { result } = await run(raw, fullTable([]), {});
    expect(result.ok).toBe(false);
    expect(result.error?.code).toBe('MISSING_ROOT_MODULE');
  });

  it('reports MOUNT_NOT_REACHED when the root module never mounts', async () => {
    const table = {
      ...fullTable([]),
      root: module('root', () => undefined),
    };
    const { result } = await run(validManifest(), table, {});
    expect(result.ok).toBe(false);
    expect(result.error?.code).toBe('MOUNT_NOT_REACHED');
  });
});

describe('runBootManifest failures', () => {
  it('wraps module errors and keeps prior phase records', async () => {
    const calls: string[] = [];
    const table = {
      ...fullTable(calls),
      root: module('root', () => {
        calls.push('root');
        throw new Error('renderer exploded');
      }),
    };
    const { result } = await run(validManifest(), table, {});
    expect(result.ok).toBe(false);
    expect(result.mounted).toBe(false);
    expect(result.error?.code).toBe('MODULE_INIT_FAILED');
    expect(result.error?.message).toContain('renderer exploded');
    expect(result.summary.phases[0].modules.map((record) => record.id)).toEqual(['styles', 'theme', 'fonts']);
    expect(result.summary.phases[1].modules.at(-1)?.error?.code).toBe('MODULE_INIT_FAILED');
    expect(calls).toEqual(['styles', 'theme', 'fonts', 'root']);
  });

  it('preserves a BootRuntimeError thrown by a module', async () => {
    const table = {
      ...fullTable([]),
      root: module('root', () => {
        throw new BootRuntimeError('MODULE_INIT_FAILED', 'custom.path', 'custom failure');
      }),
    };
    const { result } = await run(validManifest(), table, {});
    expect(result.error?.path).toBe('custom.path');
    expect(result.error?.message).toBe('custom failure');
  });

  it('reports mounted=true if the failure happens after the root mounted', async () => {
    const table = {
      ...fullTable([]),
      buildInfo: module('buildInfo', () => { throw new Error('after mount'); }),
    };
    const { result, root } = await run(validManifest(), table, {});
    expect(result.ok).toBe(false);
    expect(result.mounted).toBe(true);
    expect(root.atlasBoot).toBe('failed');
  });

  it('allows tests and embedders to skip the root requirement', async () => {
    const raw = validManifest({
      entries: [{ id: 'styles', url: './assets/app.css', rev: 'r' }],
      batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['styles'] }],
    });
    const { result } = await run(raw, fullTable([]), { requireMount: false });
    expect(result.ok).toBe(true);
    expect(result.mounted).toBe(false);
  });
});