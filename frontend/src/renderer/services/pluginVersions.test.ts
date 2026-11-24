import { describe, expect, it } from 'vitest';
import { isPrereleaseVersion, isSemverVersion, parseRegistryList } from './pluginVersions';

describe('plugin version helpers', () => {
  it('parses registry lists without duplicates or empty entries', () => {
    expect(parseRegistryList('http://127.0.0.1:1/, http://127.0.0.1:2/\nhttp://127.0.0.1:1/')).toEqual([
      'http://127.0.0.1:1/', 'http://127.0.0.1:2/',
    ]);
    expect(parseRegistryList('   ,\n ')).toEqual([]);
  });

  it('accepts the npm semver subset the backend compares', () => {
    expect(isSemverVersion('1.0.0')).toBe(true);
    expect(isSemverVersion('v2.0.0')).toBe(true);
    expect(isSemverVersion('1.1.0-beta.1')).toBe(true);
    expect(isSemverVersion('1.0.0+build.5')).toBe(true);
    expect(isSemverVersion('01.0.0')).toBe(false);
    expect(isSemverVersion('1.0')).toBe(false);
    expect(isSemverVersion('local-build')).toBe(false);
  });

  it('distinguishes prereleases from stable versions', () => {
    expect(isPrereleaseVersion('1.1.0-beta.1')).toBe(true);
    expect(isPrereleaseVersion('2.0.0-rc.1+build')).toBe(true);
    expect(isPrereleaseVersion('1.1.0')).toBe(false);
    expect(isPrereleaseVersion('1.0.0+build.1')).toBe(false);
  });
});