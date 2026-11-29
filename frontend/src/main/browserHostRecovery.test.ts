import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import {
  MAX_BROWSER_HOST_SHELLS,
  loadBrowserHostShells,
  saveBrowserHostShells,
} from './browserHostRecovery.js';

const dirs: string[] = [];

function tempFile(): string {
  const dir = mkdtempSync(join(tmpdir(), 'atlas-browser-host-'));
  dirs.push(dir);
  return join(dir, 'nested', 'tabs.json');
}

afterEach(() => {
  for (const dir of dirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('browser host shell recovery', () => {
  it('round-trips HTTP(S) shells and the active marker', () => {
    const file = tempFile();
    saveBrowserHostShells(file, [
      { url: 'https://one.example.test/', title: 'One', active: true },
      { url: 'https://two.example.test/' },
    ]);
    expect(loadBrowserHostShells(file)).toEqual([
      { url: 'https://one.example.test/', title: 'One', active: true },
      { url: 'https://two.example.test/' },
    ]);
    expect(JSON.parse(readFileSync(file, 'utf8'))).toHaveLength(2);
  });

  it('drops non-http(s), malformed and duplicate-active shells and caps the list', () => {
    const file = tempFile();
    saveBrowserHostShells(file, [
      { url: 'file:///C:/secret.txt' },
      { url: 'javascript:alert(1)' },
      { url: 'https://a.example.test/', active: true },
      { url: 'https://b.example.test/', active: true },
      ...Array.from({ length: 40 }, (_, index) => ({ url: `https://site-${index}.example.test/` })),
    ]);
    const shells = loadBrowserHostShells(file);
    expect(shells).toHaveLength(MAX_BROWSER_HOST_SHELLS);
    expect(shells[0]).toMatchObject({ url: 'https://a.example.test/', active: true });
    expect(shells.filter((shell) => shell.active)).toHaveLength(1);
  });

  it('fails open on missing and corrupt files', () => {
    const file = tempFile();
    expect(loadBrowserHostShells(file)).toEqual([]);
    mkdirSync(dirname(file), { recursive: true });
    writeFileSync(file, '{broken', 'utf8');
    expect(loadBrowserHostShells(file)).toEqual([]);
    expect(() => saveBrowserHostShells('', [])).not.toThrow();
  });
});
