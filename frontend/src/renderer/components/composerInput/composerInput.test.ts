import { describe, expect, it } from 'vitest';
import { readFileBytes } from '../../services/attachmentStaging';
import { AttachmentReadCancellation, LatestComposerLookup, detectComposerTrigger } from './index.js';

describe('composer input triggers', () => {
  it('detects references at the caret and suppresses IME composition updates', () => {
    expect(detectComposerTrigger('compare @src/main.ts later', 20)).toMatchObject({
      trigger: '@', query: 'src/main.ts', start: 8, end: 20, quoted: false, position: 'inline',
    });
    expect(detectComposerTrigger('open @"folder with', 18)).toMatchObject({
      trigger: '@', query: 'folder with', start: 5, end: 18, quoted: true,
    });
    expect(detectComposerTrigger('@路径', 3, true)).toBeNull();
    expect(detectComposerTrigger('person@example.com', 8)).toBeNull();
  });

  it('keeps slash commands out of URLs and recognizes a caret-positioned command', () => {
    expect(detectComposerTrigger('/summarize extra', 5)).toMatchObject({ trigger: '/', query: 'summ', start: 0, end: 5, position: 'leading' });
    expect(detectComposerTrigger('https://example.test/a', 23)).toBeNull();
    expect(detectComposerTrigger('text /path/to/file', 18)).toMatchObject({ trigger: '/', query: 'path/to/file', position: 'inline' });
    expect(detectComposerTrigger('text! /help', 11)).toMatchObject({ trigger: '/', query: 'help', position: 'inline' });
  });
});

describe('composer asynchronous input lifecycle', () => {
  it('aborts a superseded lookup and drops its late response', async () => {
    const latest = new LatestComposerLookup();
    let resolveOld!: (value: string[]) => void;
    let oldSignal: AbortSignal | undefined;
    const old = latest.run((signal) => {
      oldSignal = signal;
      return new Promise<string[]>((resolve) => { resolveOld = resolve; });
    });
    const current = latest.run(async () => ['new candidates']);
    expect(oldSignal?.aborted).toBe(true);
    resolveOld(['stale candidates']);
    await expect(old).resolves.toEqual({ status: 'stale' });
    await expect(current).resolves.toEqual({ status: 'current', value: ['new candidates'] });
  });

  it('cancels attachment reads by draft key while retaining other reads', async () => {
    const cancellation = new AttachmentReadCancellation();
    const first = cancellation.begin('draft:file-a');
    const second = cancellation.begin('draft:file-b');
    const pendingRead = readFileBytes(new Blob([new Uint8Array(64 * 1024)]), first.signal, () => undefined);
    expect(cancellation.cancel('draft:file-a')).toBe(1);
    await expect(pendingRead).rejects.toMatchObject({ name: 'AbortError' });
    expect(first.signal.aborted).toBe(true);
    expect(second.signal.aborted).toBe(false);
    first.finish();
    expect(cancellation.cancelAll()).toBe(1);
    expect(second.signal.aborted).toBe(true);
    second.finish();
    cancellation.dispose();
    expect(cancellation.begin('late')).toMatchObject({ signal: { aborted: true } });
  });

  it('releases each attachment operation after success or failure', () => {
    const cancellation = new AttachmentReadCancellation();
    const first = cancellation.begin('file');
    first.finish();
    expect(cancellation.cancel('file')).toBe(0);
    const second = cancellation.begin('file');
    expect(cancellation.cancel('file')).toBe(1);
    second.finish();
    second.finish();
    expect(second.signal.aborted).toBe(true);
  });
});
