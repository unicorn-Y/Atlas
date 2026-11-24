import { describe, expect, it } from 'vitest';
import {
  PermissionGate,
  type MediaKind,
  type MediaPermissionRequest,
  type PermissionAuditEvent,
  type PermissionPlatformAdapter,
  type PermissionStatus,
} from './permissionGate.js';

type Harness = {
  gate: PermissionGate;
  statuses: Map<MediaKind, PermissionStatus>;
  prompts: MediaKind[];
  queries: MediaKind[];
  events: PermissionAuditEvent[];
  adapter: PermissionPlatformAdapter;
};

function makeGate(options: {
  platform?: string;
  statuses?: Partial<Record<MediaKind, PermissionStatus>>;
  answer?: () => Promise<boolean>;
  ask?: boolean;
  now?: () => number;
} = {}): Harness {
  const statuses = new Map<MediaKind, PermissionStatus>([
    ['microphone', 'not-required'],
    ['camera', 'not-required'],
    ['screen', 'not-required'],
  ]);
  for (const [kind, status] of Object.entries(options.statuses ?? {})) {
    statuses.set(kind as MediaKind, status);
  }
  const prompts: MediaKind[] = [];
  const queries: MediaKind[] = [];
  const events: PermissionAuditEvent[] = [];
  const adapter: PermissionPlatformAdapter = {
    platform: options.platform ?? 'win32',
    getMediaAccessStatus: (kind) => {
      queries.push(kind);
      return statuses.get(kind) ?? 'unknown';
    },
  };
  if (options.ask === true) {
    adapter.requestMediaAccess = async (kind) => {
      prompts.push(kind);
      return options.answer ? options.answer() : true;
    };
  }
  const gate = new PermissionGate({
    adapter,
    isTrustedPage: (url) => url.startsWith('file:///atlas/') || url.startsWith('http://127.0.0.1:5173/'),
    now: options.now ?? (() => 1_000),
    onAudit: (event) => { events.push(event); },
  });
  return { gate, statuses, prompts, queries, events, adapter };
}

function mediaRequest(overrides: Partial<MediaPermissionRequest> = {}): MediaPermissionRequest {
  return {
    permission: 'media',
    mediaTypes: ['audio'],
    requestingUrl: 'http://127.0.0.1:5173/index.html',
    isMainFrame: true,
    isPrimaryWindow: true,
    ...overrides,
  };
}

describe('PermissionGate requestAccess', () => {
  it('denies non-explicit (background) requests without prompting, fail-closed', async () => {
    const harness = makeGate({ ask: true });
    const result = await harness.gate.requestAccess({ kind: 'microphone', explicit: false, foreground: true });
    expect(result).toMatchObject({ granted: false, reason: 'not-granted' });
    expect(harness.prompts).toHaveLength(0);
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('deny');
  });

  it('denies an explicit request from a background window without prompting', async () => {
    const harness = makeGate({ ask: true });
    const result = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: false });
    expect(result).toMatchObject({ granted: false, reason: 'background' });
    expect(harness.prompts).toHaveLength(0);
    expect(harness.gate.hasGrant('microphone')).toBe(false);
  });

  it('grants after an explicit foreground request, then allows capture without re-prompting', async () => {
    const harness = makeGate({ ask: true, statuses: { microphone: 'not-determined' } });
    const first = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(first).toEqual({ granted: true, status: 'granted' });
    expect(harness.prompts).toEqual(['microphone']);
    expect(harness.gate.hasGrant('microphone')).toBe(true);
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('allow');

    const second = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(second.granted).toBe(true);
    expect(harness.prompts).toEqual(['microphone']);
  });

  it('shares one OS prompt between concurrent explicit requests', async () => {
    let resolvePrompt: ((value: boolean) => void) | undefined;
    const harness = makeGate({
      ask: true,
      statuses: { microphone: 'not-determined' },
      answer: () => new Promise<boolean>((resolve) => { resolvePrompt = resolve; }),
    });
    const first = harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    const second = harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(harness.prompts).toEqual(['microphone']);
    expect(resolvePrompt).toBeTypeOf('function');
    resolvePrompt?.(true);
    const results = await Promise.all([first, second]);
    expect(results.every((result) => result.granted)).toBe(true);
    expect(harness.prompts).toHaveLength(1);
  });

  it('caches an OS denial and refuses to re-prompt during the cooldown', async () => {
    let now = 1_000;
    const harness = makeGate({
      ask: true,
      statuses: { microphone: 'not-determined' },
      answer: async () => false,
      now: () => now,
    });
    const denied = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(denied).toMatchObject({ granted: false, reason: 'os-denied' });
    now += 5_000;
    const retry = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(retry).toMatchObject({ granted: false, reason: 'cooldown' });
    expect(harness.prompts).toHaveLength(1);

    now += 60_000;
    const later = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(later.granted).toBe(false);
    expect(harness.prompts).toHaveLength(2);
  });

  it('denies immediately when the OS status is already denied', async () => {
    const harness = makeGate({ ask: true, statuses: { microphone: 'denied' } });
    const result = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(result).toMatchObject({ granted: false, reason: 'os-denied', status: 'denied' });
    expect(harness.prompts).toHaveLength(0);
  });

  it('treats a foreground explicit request as consent when the platform has no prompt API', async () => {
    const harness = makeGate({ statuses: { microphone: 'not-required' } });
    const result = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(result.granted).toBe(true);
    expect(harness.prompts).toHaveLength(0);
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('allow');
  });

  it('revoke drops the app grant and the cached status; the next check denies', async () => {
    const harness = makeGate();
    await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('allow');
    harness.gate.revoke('microphone');
    expect(harness.gate.hasGrant('microphone')).toBe(false);
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('deny');
    // A fresh explicit request is allowed again (no cooldown after revoke).
    const again = await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(again.granted).toBe(true);
  });

  it('invalidate re-queries the OS status on the next access', async () => {
    let now = 1_000;
    const harness = makeGate({ statuses: { microphone: 'granted' }, now: () => now });
    expect(harness.gate.status('microphone')).toBe('granted');
    harness.statuses.set('microphone', 'denied');
    expect(harness.gate.status('microphone')).toBe('granted');
    harness.gate.invalidate('microphone');
    expect(harness.gate.status('microphone')).toBe('denied');
    now += 30_000;
    harness.statuses.set('microphone', 'granted');
    expect(harness.gate.status('microphone')).toBe('granted');
  });
});

describe('PermissionGate request decisions', () => {
  it('delegates non-media permissions and denies ineligible media requests', async () => {
    const harness = makeGate();
    await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });

    expect(harness.gate.checkMediaRequest(mediaRequest({ permission: 'notifications' }))).toBe('delegate');
    expect(harness.gate.checkMediaRequest(mediaRequest({ mediaTypes: ['audio', 'video'] }))).toBe('deny');
    expect(harness.gate.checkMediaRequest(mediaRequest({ mediaTypes: ['video'] }))).toBe('deny');
    expect(harness.gate.checkMediaRequest(mediaRequest({ isMainFrame: false }))).toBe('deny');
    expect(harness.gate.checkMediaRequest(mediaRequest({ isPrimaryWindow: false }))).toBe('deny');
    expect(harness.gate.checkMediaRequest(mediaRequest({ requestingUrl: 'https://evil.example/' }))).toBe('deny');
    expect(harness.gate.checkMediaRequest(mediaRequest({ mediaTypes: ['AUDIO'] }))).toBe('allow');
  });

  it('denies media checks before the explicit grant even when the OS already allows it', async () => {
    const harness = makeGate({ statuses: { microphone: 'granted' } });
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('deny');
  });

  it('does not re-prompt through the request handler path', async () => {
    const harness = makeGate({ ask: true, statuses: { microphone: 'not-determined' } });
    expect(harness.gate.decideMediaRequest(mediaRequest())).toBe('deny');
    expect(harness.prompts).toHaveLength(0);
  });

  it('screen access has no prompt API and requires the OS setting', async () => {
    const denied = makeGate({ statuses: { screen: 'denied' } });
    const refused = await denied.gate.requestAccess({ kind: 'screen', explicit: true, foreground: true });
    expect(refused).toMatchObject({ granted: false, reason: 'os-denied' });
    expect(denied.prompts).toHaveLength(0);

    const allowed = makeGate({ statuses: { screen: 'granted' } });
    const granted = await allowed.gate.requestAccess({ kind: 'screen', explicit: true, foreground: true });
    expect(granted.granted).toBe(true);
  });
});

describe('PermissionGate lifecycle and audit', () => {
  it('records an audit trail for query/request/grant/deny', async () => {
    const harness = makeGate({ ask: true, statuses: { microphone: 'not-determined' } });
    await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    expect(harness.events.map((event) => event.action)).toContain('request');
    expect(harness.events.map((event) => event.action)).toContain('grant');
    expect(harness.events.some((event) => event.action === 'deny')).toBe(false);
  });

  it('fails closed after dispose', async () => {
    const harness = makeGate();
    await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true });
    harness.gate.dispose();
    expect(harness.gate.status('microphone')).toBe('unknown');
    expect(harness.gate.hasGrant('microphone')).toBe(false);
    expect(harness.gate.checkMediaRequest(mediaRequest())).toBe('deny');
    expect(await harness.gate.requestAccess({ kind: 'microphone', explicit: true, foreground: true }))
      .toMatchObject({ granted: false, reason: 'disposed' });
  });
});