import { describe, expect, it } from 'vitest';
import {
  BootManifestError,
  isLocalBuildUrl,
  parseBootManifest,
  planBootPhases,
  type BootErrorCode,
} from './manifest';

type RawManifest = Record<string, unknown>;

function manifest(overrides: RawManifest = {}): RawManifest {
  return {
    rev: 'rev-1',
    release: { version: '0.1.1', commit: 'abc123' },
    entries: [
      { id: 'shell', url: './assets/app.js', rev: 'rev-1' },
      { id: 'root', url: './assets/app.js', rev: 'rev-1', dependsOn: ['shell'], inject: ['style'] },
    ],
    batches: [
      { phase: 'bootstrap', url: './assets/app.css', rev: 'rev-1', entries: ['shell'] },
      { phase: 'application', url: './assets/app.js', rev: 'rev-1', entries: ['root'] },
    ],
    assets: ['./assets/app.js', './assets/app.css'],
    ...overrides,
  };
}


function captureError(run: () => unknown): BootManifestError | null {
  try {
    run();
    return null;
  } catch (error) {
    return error as BootManifestError;
  }
}

function expectCode(run: () => unknown, code: BootErrorCode): BootManifestError {
  const error = captureError(run);
  expect(error).toBeInstanceOf(BootManifestError);
  expect(error?.code).toBe(code);
  expect(error?.recoverable).toBe(true);
  expect(error?.path.startsWith('$')).toBe(true);
  return error!;
}

describe('parseBootManifest acceptance', () => {
  it('normalizes entries, plugins, release and drops unknown members', () => {
    const raw = manifest({
      extra: 'dropped',
      entries: [
        { id: 'shell', url: './assets/app.js', rev: 'rev-1', inject: ['style'], external: ['react'], extra: 1 },
        { id: 'root', url: './assets/app.js', rev: 'rev-1', dependsOn: ['shell'], immediately: true, initialUrl: './assets/app.js' },
      ],
      release: { version: '0.1.1', commit: 'abc123', channel: 'dropped' },
    });
    const parsed = parseBootManifest(raw);

    expect(parsed.rev).toBe('rev-1');
    expect(parsed.release).toEqual({ version: '0.1.1', commit: 'abc123' });
    expect(parsed.modules).toHaveLength(2);
    expect(parsed.modules[0]).toMatchObject({
      id: 'shell', url: './assets/app.js', rev: 'rev-1', inject: ['style'], external: ['react'], dependsOn: [], immediately: false,
      initialUrl: './assets/app.css',
    });
    expect(parsed.modules[1]).toMatchObject({
      id: 'root', dependsOn: ['shell'], immediately: true, initialUrl: './assets/app.js',
    });
    expect(parsed.plugins).toEqual([
      { id: 'shell', inject: ['style'], immediately: false },
      { id: 'root', inject: [], immediately: true },
    ]);
    expect(parsed.batches.map((batch) => batch.phase)).toEqual(['bootstrap', 'application']);
    expect(parsed.assets).toEqual(['./assets/app.js', './assets/app.css']);
  });

  it('defaults optional entry fields to empty arrays and false', () => {
    const parsed = parseBootManifest(manifest());
    expect(parsed.modules[0].inject).toEqual([]);
    expect(parsed.modules[0].external).toEqual([]);
    expect(parsed.modules[0].dependsOn).toEqual([]);
    expect(parsed.modules[0].immediately).toBe(false);
    expect(parsed.plugins.map((plugin) => plugin.id)).toEqual(['shell', 'root']);
    expect(parsed.plugins.every((plugin) => plugin.immediately === false)).toBe(true);
  });

  it('accepts a local relative build URL and rejects everything else', () => {
    for (const url of ['./assets/app.js', './assets/boot/app.css', './assets/app-abc123.js']) {
      expect(isLocalBuildUrl(url)).toBe(true);
    }
    for (const url of [
      'https://evil.example/app.js', 'http://127.0.0.1/app.js', '//evil.example/app.js',
      '/assets/app.js', 'assets/app.js', 'data:text/javascript,alert(1)', 'javascript:alert(1)',
      './assets/../secret.js', './assets//app.js', './assets/app.js?x=1', './assets/app.js#x',
      '.\\assets\\app.js', '', '.', './',
    ]) {
      expect(isLocalBuildUrl(url), url).toBe(false);
    }
  });
});

describe('parseBootManifest version and shape rejection', () => {
  it.each([
    ['null', null],
    ['array', []],
    ['string', 'manifest'],
  ])('rejects a non-object root (%s)', (_label, value) => {
    expectCode(() => parseBootManifest(value), 'MANIFEST_NOT_OBJECT');
  });

  it('requires rev to be a non-empty string', () => {
    expectCode(() => parseBootManifest(manifest({ rev: undefined })), 'INVALID_REV');
    expectCode(() => parseBootManifest(manifest({ rev: '  ' })), 'INVALID_REV');
    expectCode(() => parseBootManifest(manifest({ rev: 7 })), 'INVALID_REV');
  });

  it('validates release shape and drops unknown release members', () => {
    expectCode(() => parseBootManifest(manifest({ release: '1.0.0' })), 'INVALID_RELEASE');
    expectCode(() => parseBootManifest(manifest({ release: {} })), 'INVALID_RELEASE');
    expectCode(() => parseBootManifest(manifest({ release: { version: '1.0.0', commit: 4 } })), 'INVALID_RELEASE');
    const parsed = parseBootManifest(manifest({ release: { version: '2.0.0' } }));
    expect(parsed.release).toEqual({ version: '2.0.0' });
  });

  it('requires entries/batches to be arrays', () => {
    expectCode(() => parseBootManifest(manifest({ entries: {} })), 'INVALID_ENTRIES');
    expectCode(() => parseBootManifest(manifest({ batches: 'x' })), 'INVALID_BATCHES');
  });

  it('validates assets shape', () => {
    expectCode(() => parseBootManifest(manifest({ assets: 'x' })), 'INVALID_ASSETS');
    expectCode(() => parseBootManifest(manifest({ assets: ['./assets/app.js', './assets/app.js'] })), 'INVALID_ASSETS');
    expectCode(() => parseBootManifest(manifest({ assets: ['https://evil.example/app.js'] })), 'NON_LOCAL_URL');
  });
});

describe('parseBootManifest entry identity', () => {
  function withEntries(entries: unknown[]): RawManifest {
    return manifest({
      entries,
      batches: [{
        phase: 'bootstrap',
        url: './assets/app.css',
        rev: 'rev-1',
        entries: entries.map((entry) => (entry as { id?: string } | null)?.id ?? 'missing-id'),
      }],
      assets: ['./assets/app.js', './assets/app.css'],
    });
  }

  it('rejects malformed entries and missing id/url/rev', () => {
    expectCode(() => parseBootManifest(withEntries([null])), 'INVALID_ENTRY');
    expectCode(() => parseBootManifest(withEntries([{ url: './assets/app.js', rev: 'r' }])), 'INVALID_ENTRY');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', rev: 'r' }])), 'INVALID_ENTRY');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', url: './assets/app.js', rev: '' }])), 'INVALID_ENTRY');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', url: './assets/app.js', rev: 'r', immediately: 'yes' }])), 'INVALID_IMMEDIATELY');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', url: './assets/app.js', rev: 'r', inject: 'style' }])), 'INVALID_INJECT');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', url: './assets/app.js', rev: 'r', inject: [1] }])), 'INVALID_INJECT');
    expectCode(() => parseBootManifest(withEntries([{ id: 'a', url: './assets/app.js', rev: 'r', external: {} }])), 'INVALID_EXTERNAL');
  });

  it('rejects duplicate entry ids', () => {
    const error = expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r' },
      { id: 'a', url: './assets/app.js', rev: 'r' },
    ])), 'DUPLICATE_ENTRY_ID');
    expect(error.message).toContain('a');
  });

  it('rejects dependency shape, duplicates, self edges, unknown ids and cycles', () => {
    expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: 'b' },
    ])), 'INVALID_DEPENDS_ON');
    expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: ['b', 'b'] },
      { id: 'b', url: './assets/app.js', rev: 'r' },
    ])), 'DUPLICATE_DEPENDENCY');
    expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: ['a'] },
    ])), 'SELF_DEPENDENCY');
    expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: ['missing'] },
    ])), 'UNKNOWN_DEPENDENCY');
    expectCode(() => parseBootManifest(withEntries([
      { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: ['b'] },
      { id: 'b', url: './assets/app.js', rev: 'r', dependsOn: ['a'] },
    ])), 'DEPENDENCY_CYCLE');
  });

  it('rejects a bootstrap entry depending on an application entry', () => {
    const raw = manifest({
      entries: [
        { id: 'a', url: './assets/app.js', rev: 'r', dependsOn: ['later'] },
        { id: 'later', url: './assets/app.js', rev: 'r' },
      ],
      batches: [
        { phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['a'] },
        { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['later'] },
      ],
    });
    expectCode(() => parseBootManifest(raw), 'PHASE_ORDER_VIOLATION');
  });
});

describe('parseBootManifest batches', () => {
  it('rejects invalid phases, duplicate batch urls and empty/malformed entries', () => {
    const base = manifest();
    expectCode(() => parseBootManifest({ ...base, batches: [{ ...(base.batches as RawManifest[])[0], phase: 'boot' }] }), 'INVALID_BATCH_PHASE');
    expectCode(() => parseBootManifest({
      ...base,
      batches: [
        { phase: 'bootstrap', url: './assets/app.js', rev: 'r', entries: ['shell'] },
        { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['root'] },
      ],
    }), 'DUPLICATE_BATCH_URL');
    expectCode(() => parseBootManifest({ ...base, batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: [] }] }), 'INVALID_BATCH_ENTRIES');
    expectCode(() => parseBootManifest({ ...base, batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: [1] }] }), 'INVALID_BATCH_ENTRIES');
    expectCode(() => parseBootManifest({ ...base, batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: '', entries: ['shell'] }] }), 'INVALID_BATCH_REV');
    expectCode(() => parseBootManifest({ ...base, batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['shell', 'shell'] }] }), 'DUPLICATE_BATCH_ENTRY');
  });

  it('rejects unknown batch entries, entries in multiple batches and entries without a batch', () => {
    expectCode(() => parseBootManifest(manifest({
      batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['ghost'] }],
    })), 'UNKNOWN_BATCH_ENTRY');
    expectCode(() => parseBootManifest(manifest({
      batches: [
        { phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['shell', 'root'] },
        { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['root'] },
      ],
    })), 'ENTRY_IN_MULTIPLE_BATCHES');
    expectCode(() => parseBootManifest(manifest({
      batches: [{ phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['shell'] }],
    })), 'ENTRY_WITHOUT_BATCH');
  });

  it('rejects non-local entry and batch urls', () => {
    expectCode(() => parseBootManifest(manifest({
      entries: [
        { id: 'shell', url: 'https://evil.example/app.js', rev: 'r' },
        { id: 'root', url: './assets/app.js', rev: 'r' },
      ],
    })), 'NON_LOCAL_URL');
    expectCode(() => parseBootManifest(manifest({
      batches: [
        { phase: 'bootstrap', url: '//evil.example/app.css', rev: 'r', entries: ['shell'] },
        { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['root'] },
      ],
    })), 'NON_LOCAL_URL');
  });
});

describe('planBootPhases', () => {
  it('runs bootstrap before application and sorts dependencies inside a phase', () => {
    const parsed = parseBootManifest({
      rev: 'rev-1',
      release: { version: '0.1.1' },
      entries: [
        { id: 'theme', url: './assets/app.css', rev: 'r', dependsOn: ['styles'] },
        { id: 'fonts', url: './assets/app.css', rev: 'r' },
        { id: 'styles', url: './assets/app.css', rev: 'r' },
        { id: 'buildInfo', url: './assets/app.js', rev: 'r', dependsOn: ['root'] },
        { id: 'root', url: './assets/app.js', rev: 'r', dependsOn: ['theme', 'fonts'] },
      ],
      batches: [
        { phase: 'bootstrap', url: './assets/app.css', rev: 'r', entries: ['theme', 'fonts', 'styles'] },
        { phase: 'application', url: './assets/app.js', rev: 'r', entries: ['buildInfo', 'root'] },
      ],
      assets: ['./assets/app.js', './assets/app.css'],
    });
    const plans = planBootPhases(parsed);

    expect(plans.map((plan) => plan.phase)).toEqual(['bootstrap', 'application']);
    expect(plans[0].modules.map((module) => module.id)).toEqual(['styles', 'theme', 'fonts']);
    expect(plans[1].modules.map((module) => module.id)).toEqual(['root', 'buildInfo']);
  });

  it('merges multiple batches of the same phase and keeps independent declaration order', () => {
    const parsed = parseBootManifest({
      rev: 'r',
      entries: [
        { id: 'a', url: './assets/app.js', rev: 'r' },
        { id: 'b', url: './assets/app.js', rev: 'r' },
        { id: 'c', url: './assets/app.js', rev: 'r' },
      ],
      batches: [
        { phase: 'bootstrap', url: './assets/one.css', rev: 'r', entries: ['a'] },
        { phase: 'bootstrap', url: './assets/two.css', rev: 'r', entries: ['b', 'c'] },
      ],
      assets: ['./assets/app.js', './assets/one.css', './assets/two.css'],
    });
    const plans = planBootPhases(parsed);
    expect(plans).toHaveLength(1);
    expect(plans[0].modules.map((module) => module.id)).toEqual(['a', 'b', 'c']);
  });

  it('omits empty phases', () => {
    const parsed = parseBootManifest({
      rev: 'r',
      entries: [{ id: 'root', url: './assets/app.js', rev: 'r' }],
      batches: [{ phase: 'application', url: './assets/app.js', rev: 'r', entries: ['root'] }],
      assets: ['./assets/app.js'],
    });
    expect(planBootPhases(parsed).map((plan) => plan.phase)).toEqual(['application']);
  });

  it('does not treat an application entry depending on a bootstrap entry as a cycle', () => {
    const parsed = parseBootManifest(manifest({
      entries: [
        { id: 'shell', url: './assets/app.js', rev: 'r' },
        { id: 'root', url: './assets/app.js', rev: 'r', dependsOn: ['shell'] },
      ],
    }));
    expect(() => planBootPhases(parsed)).not.toThrow();
  });
});