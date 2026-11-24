import { describe, expect, it } from 'vitest';
import { parseBootManifest, planBootPhases } from './manifest';
import { LOCAL_BOOT_MODULE_IDS } from './localModules';
import { bootRevision, createTrustedBootManifest } from './trustedManifest';

const input = {
  version: '0.1.1',
  commit: 'abc123',
  entryUrl: './assets/app-EntryHash.js',
  styleUrl: './assets/app-StyleHash.css',
};

describe('createTrustedBootManifest', () => {
  it('produces a manifest that passes the strict parser', () => {
    const parsed = parseBootManifest(createTrustedBootManifest(input));
    expect(parsed.rev).toMatch(/^atlas-boot-[0-9a-f]{8}$/);
    expect(parsed.release).toEqual({ version: '0.1.1', commit: 'abc123' });
    expect(parsed.assets).toEqual(['./assets/app-EntryHash.js', './assets/app-StyleHash.css']);
  });

  it('only references ids that are statically bundled in the renderer', () => {
    const parsed = parseBootManifest(createTrustedBootManifest(input));
    expect(parsed.modules.map((module) => module.id)).toEqual(
      expect.arrayContaining([...LOCAL_BOOT_MODULE_IDS]),
    );
    expect(parsed.modules).toHaveLength(LOCAL_BOOT_MODULE_IDS.length);
  });

  it('authoring order is intentionally unsorted; the plan sorts dependencies', () => {
    const manifest = createTrustedBootManifest(input);
    const bootstrap = manifest.batches.find((batch) => batch.phase === 'bootstrap')!;
    const application = manifest.batches.find((batch) => batch.phase === 'application')!;
    expect(bootstrap.entries).toEqual(['atlas.shell.theme', 'atlas.shell.fonts', 'atlas.shell.styles']);
    expect(application.entries).toEqual(['atlas.app.buildInfo', 'atlas.app.root']);

    const plans = planBootPhases(parseBootManifest(manifest));
    expect(plans.map((plan) => plan.phase)).toEqual(['bootstrap', 'application']);
    expect(plans[0].modules.map((module) => module.id))
      .toEqual(['atlas.shell.styles', 'atlas.shell.theme', 'atlas.shell.fonts']);
    expect(plans[1].modules.map((module) => module.id))
      .toEqual(['atlas.app.root', 'atlas.app.buildInfo']);
  });

  it('is deterministic for the same build inputs and changes with the build', () => {
    expect(createTrustedBootManifest(input).rev).toBe(createTrustedBootManifest({ ...input }).rev);
    expect(createTrustedBootManifest({ ...input, entryUrl: './assets/app-Other.js' }).rev)
      .not.toBe(createTrustedBootManifest(input).rev);
    expect(bootRevision('a')).toBe(bootRevision('a'));
    expect(bootRevision('a')).not.toBe(bootRevision('b'));
  });

  it('refuses non-local build paths at generation time', () => {
    expect(() => createTrustedBootManifest({ ...input, entryUrl: 'https://evil.example/app.js' })).toThrow();
    expect(() => createTrustedBootManifest({ ...input, styleUrl: './assets/../secret.css' })).toThrow();
    expect(() => createTrustedBootManifest({ ...input, version: ' ' })).toThrow();
  });
});