import { describe, expect, it } from 'vitest';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  createAppTrustPolicy,
  devServerOrigin,
  isAllowedExternalNavigation,
  isAllowedGuestUrl,
  isAllowedWebviewAttachSrc,
  isSafePageFile,
  isTrustedAppUrl,
  isTrustedAuxiliaryPageUrl,
  isTrustedSenderUrl,
} from './policy.js';

const rendererRoot = path.resolve('atlas-test-fixture', 'dist');
const packagedAppUrl = pathToFileURL(path.join(rendererRoot, 'index.html')).href;
const packagedPetUrl = pathToFileURL(path.join(rendererRoot, 'pet-overlay.html')).href;
const packagedPolicy = createAppTrustPolicy({ rendererRoot });
const devPolicy = createAppTrustPolicy({ devServerUrl: 'http://127.0.0.1:5173', rendererRoot });

describe('app page URL trust (fail closed)', () => {
  it('accepts only the packaged app entry file, with optional query and hash', () => {
    expect(isTrustedAppUrl(packagedAppUrl, packagedPolicy)).toBe(true);
    expect(isTrustedAppUrl(`${packagedAppUrl}?conversationId=abc`, packagedPolicy)).toBe(true);
    expect(isTrustedAppUrl(`${packagedAppUrl}#/c/abc/t/2`, packagedPolicy)).toBe(true);
  });

  it.each([
    ['about:blank'],
    ['javascript:alert(1)'],
    ['data:text/html,<script>alert(1)</script>'],
    ['blob:https://example.com/00000000-0000-0000-0000-000000000000'],
    ['https://example.com/'],
    ['http://127.0.0.1:5173/'],
    ['file:///C:/Windows/System32/win.ini'],
  ])('rejects %s', (url) => {
    expect(isTrustedAppUrl(url, packagedPolicy)).toBe(false);
  });

  it('rejects a sibling page, an encoded traversal and a traversal segment', () => {
    expect(isTrustedAppUrl(packagedPetUrl, packagedPolicy)).toBe(false);
    expect(isTrustedAppUrl(`${packagedAppUrl}%2f..%2f..%2fevil.html`, packagedPolicy)).toBe(false);
    expect(isTrustedAppUrl(`${pathToFileURL(rendererRoot).href}/index.html/../evil.html`, packagedPolicy)).toBe(false);
  });

  it('never trusts packaged files while a dev server is configured', () => {
    expect(isTrustedAppUrl(packagedAppUrl, devPolicy)).toBe(false);
    expect(isTrustedAppUrl('http://127.0.0.1:5173/settings', devPolicy)).toBe(true);
  });

  it('does not confuse userinfo, ports or lookalike hosts with the dev origin', () => {
    expect(isTrustedAppUrl('http://127.0.0.1:5173@evil.example/', devPolicy)).toBe(false);
    expect(isTrustedAppUrl('http://127.0.0.1:5174/', devPolicy)).toBe(false);
    expect(isTrustedAppUrl('https://127.0.0.1:5173/', devPolicy)).toBe(false);
    expect(isTrustedAppUrl('http://localhost:5173/', devPolicy)).toBe(false);
  });

  it('exposes the same verdict for IPC senders', () => {
    expect(isTrustedSenderUrl(packagedAppUrl, packagedPolicy)).toBe(true);
    expect(isTrustedAuxiliaryPageUrl(packagedPetUrl, 'pet-overlay.html', packagedPolicy)).toBe(true);
    expect(isTrustedSenderUrl(packagedPetUrl, packagedPolicy)).toBe(false);
  });
});

describe('auxiliary page URL trust', () => {
  it('accepts only the window own page', () => {
    expect(isTrustedAuxiliaryPageUrl(packagedPetUrl, 'pet-overlay.html', packagedPolicy)).toBe(true);
    expect(isTrustedAuxiliaryPageUrl(`${packagedPetUrl}?x=1`, 'pet-overlay.html', packagedPolicy)).toBe(true);
    expect(isTrustedAuxiliaryPageUrl(packagedAppUrl, 'pet-overlay.html', packagedPolicy)).toBe(false);
    expect(isTrustedAuxiliaryPageUrl(packagedAppUrl, 'index.html', packagedPolicy)).toBe(true);
  });

  it('rejects unsafe page-file names instead of resolving them', () => {
    expect(isTrustedAuxiliaryPageUrl(packagedAppUrl, '../index.html', packagedPolicy)).toBe(false);
    expect(isTrustedAuxiliaryPageUrl(packagedAppUrl, 'nested/index.html', packagedPolicy)).toBe(false);
    expect(isTrustedAuxiliaryPageUrl(packagedAppUrl, 'index.htm', packagedPolicy)).toBe(false);
    expect(isSafePageFile('task-hud.html')).toBe(true);
    expect(isSafePageFile('a/b.html')).toBe(false);
  });

  it('requires the exact dev-server path for auxiliary pages', () => {
    expect(isTrustedAuxiliaryPageUrl('http://127.0.0.1:5173/task-hud.html', 'task-hud.html', devPolicy)).toBe(true);
    expect(isTrustedAuxiliaryPageUrl('http://127.0.0.1:5173/task-hud.html?x=1', 'task-hud.html', devPolicy)).toBe(true);
    expect(isTrustedAuxiliaryPageUrl('http://127.0.0.1:5173/', 'task-hud.html', devPolicy)).toBe(false);
    expect(isTrustedAuxiliaryPageUrl('http://127.0.0.1:5173/task-hud.html/', 'task-hud.html', devPolicy)).toBe(false);
    expect(isTrustedAuxiliaryPageUrl('http://127.0.0.1:5173@evil.example/task-hud.html', 'task-hud.html', devPolicy)).toBe(false);
  });
});

describe('dev server origin validation', () => {
  it('accepts loopback http(s) dev servers only', () => {
    expect(devServerOrigin('http://127.0.0.1:5173')).toBe('http://127.0.0.1:5173');
    expect(devServerOrigin('http://localhost:5173/')).toBe('http://localhost:5173');
    expect(devServerOrigin('https://127.0.0.1:5173/')).toBe('https://127.0.0.1:5173');
    expect(devServerOrigin('https://evil.example:5173')).toBeNull();
    expect(devServerOrigin('file:///C:/atlas/dist/index.html')).toBeNull();
    expect(devServerOrigin('http://user:pass@127.0.0.1:5173')).toBeNull();
    expect(devServerOrigin('')).toBeNull();
    expect(devServerOrigin(undefined)).toBeNull();
  });
});

describe('guest (webview) URL protocol allowlist', () => {
  it.each([
    ['file:///C:/Windows/System32/config/SAM'],
    ['file:///etc/passwd'],
    ['javascript:alert(1)'],
    ['data:text/html,<script>alert(1)</script>'],
    ['blob:https://example.com/00000000-0000-0000-0000-000000000000'],
    ['ws://127.0.0.1:8765/ws'],
  ])('rejects %s', (url) => {
    expect(isAllowedGuestUrl(url)).toBe(false);
    expect(isAllowedWebviewAttachSrc(url)).toBe(false);
  });

  it('allows ordinary http(s) pages', () => {
    expect(isAllowedGuestUrl('https://example.com/page')).toBe(true);
    expect(isAllowedGuestUrl('http://127.0.0.1:3000/')).toBe(true);
    expect(isAllowedGuestUrl('https://user:pass@example.com/')).toBe(false);
    expect(isAllowedWebviewAttachSrc('about:blank')).toBe(true);
  });
});

describe('external link policy', () => {
  it('only hands plain HTTPS links to the system browser', () => {
    expect(isAllowedExternalNavigation('https://example.com/path?x=1#y')).toBe(true);
    expect(isAllowedExternalNavigation('http://example.com/')).toBe(false);
    expect(isAllowedExternalNavigation('https://user:pass@example.com/')).toBe(false);
    expect(isAllowedExternalNavigation('file:///C:/Windows/System32/calc.exe')).toBe(false);
    expect(isAllowedExternalNavigation('javascript:alert(1)')).toBe(false);
    expect(isAllowedExternalNavigation('atlas://settings/privacy')).toBe(false);
    expect(isAllowedExternalNavigation('not a url')).toBe(false);
  });
});