// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ConversationMessage as ConversationMessageData } from '@atlas/backend-adapter';
import type { AgentEvent, AgentRun } from '../../types/runtime';
import {
  MAX_PROMPT_INLINE_MEDIA_CHARS,
  MAX_PROMPT_MEDIA_ITEMS,
  backend,
  buildPromptMedia,
  slimPrompt,
  useAtlasStore,
  type Outgoing,
} from '../store/useAtlasStore';
import MessageThread from './MessageThread';

vi.mock('react-virtuoso', () => ({
  Virtuoso: ({ data, itemContent }: { data: unknown[]; itemContent: (index: number, row: unknown) => unknown }) =>
    <div>{data.map((row, index) => <section key={index}>{itemContent(index, row) as never}</section>)}</div>,
}));
vi.mock('./ConversationActivity', () => ({ TimelineRow: () => null }));
vi.mock('./ComputerUseTrail', () => ({ default: () => null }));
vi.mock('./conversation-search/ConversationSearch', () => ({
  ConversationSearch: () => null, clearConversationHighlights: vi.fn(),
  findConversationMatches: () => [], highlightConversationRow: vi.fn(),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const PNG = 'data:image/png;base64,iVBORw0KGgo=';
const REF = `atlas-attachment://${'a'.repeat(64)}`;
const PROMPT = '看这张图';
let container: HTMLDivElement;
let root: Root;

function runStarted(runId: string, content = PROMPT): AgentEvent {
  return { id: `${runId}-started`, runId, sequence: 1, type: 'run.started', timestamp: '2026-11-27T10:00:00Z', data: { content } };
}

function liveRun(status: AgentRun['status'] = 'running'): AgentRun {
  return {
    id: 'r1', conversationId: 'c1', title: PROMPT, status, phase: 'execution',
    startedAt: '2026-11-27T10:00:00Z', updatedAt: '2026-11-27T10:00:00Z',
    lastEventSequence: 1, events: [runStarted('r1')],
  };
}

function render(history: ConversationMessageData[] = []) {
  act(() => root.render(<MessageThread history={history} username="User" historyActions={() => null}
    emptyState={null} footerNote={null} threadRef={{ current: null }} setTab={vi.fn()} />));
}

beforeEach(() => {
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  useAtlasStore.setState({
    activeConversationId: 'c1', activeRunId: null, runs: [], runPrompts: {}, busy: false, paused: false,
    conversationMessages: {}, messagesHasEarlier: {}, loadingEarlierConversationId: null,
    loadingMessagesConversationId: null, answers: {}, profiles: [], conversations: [],
  });
});
afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

describe('live user media', () => {
  it('renders the sent gallery on the running user row immediately', () => {
    useAtlasStore.setState({
      activeRunId: 'r1', runs: [liveRun()], busy: true,
      runPrompts: { r1: { content: PROMPT, attachments: [], files: [], media: [{ kind: 'image', url: PNG, mime: 'image/png' }] } },
    });
    render();
    const galleries = container.querySelectorAll('[data-sent-media-gallery]');
    expect(galleries).toHaveLength(1);
    expect(galleries[0].getAttribute('aria-label')).toBe('已发送媒体（1）');
    expect(galleries[0].querySelector('img')!.getAttribute('src')).toBe(PNG);
    expect(container.textContent).toContain(PROMPT);
  });

  it('keeps exactly one gallery after the run completes and then reloads from stored history', () => {
    useAtlasStore.setState({
      activeRunId: 'r1', runs: [liveRun('completed')], busy: false,
      runPrompts: { r1: { content: PROMPT, attachments: [], files: [], media: [{ kind: 'image', url: PNG, mime: 'image/png' }] } },
    });
    render();
    expect(container.querySelectorAll('[data-sent-media-gallery]')).toHaveLength(1);

    // Reload: history now carries the stored turn (App cuts live rows once activeRunId is gone).
    const history = [{
      id: 'm-1', conversation_id: 'c1', role: 'user', created_at: '',
      content: [{ type: 'text', text: PROMPT }, { type: 'image_url', image_url: { url: PNG } }],
    }] as unknown as ConversationMessageData[];
    act(() => { useAtlasStore.setState({ activeRunId: null, runs: [], runPrompts: {}, busy: false }); });
    render(history);
    expect(container.querySelectorAll('[data-sent-media-gallery]')).toHaveLength(1);
    expect(container.querySelectorAll('[data-sent-media-gallery] img')).toHaveLength(1);
    expect(container.textContent?.match(/看这张图/g)).toHaveLength(1);
  });

  it('renders no gallery container when the live prompt has no media', () => {
    useAtlasStore.setState({
      activeRunId: 'r1', runs: [liveRun()], busy: true,
      runPrompts: { r1: { content: PROMPT, attachments: [], files: [] } },
    });
    render();
    expect(container.querySelector('[data-sent-media-gallery]')).toBeNull();
    expect(container.textContent).not.toContain('已发送媒体');
  });
});

describe('runPrompts media budget', () => {
  it('slimPrompt keeps small data URLs and atlas-attachment refs but drops oversized inline payloads', () => {
    const small = 'data:image/png;base64,AAAA';
    const oversized = `data:image/png;base64,${'A'.repeat(MAX_PROMPT_INLINE_MEDIA_CHARS)}`;
    const prompt: Outgoing = {
      content: PROMPT,
      attachments: [small],
      files: [{ name: 'shot.png', mime: 'image/png', data_base64: 'AAAA' }],
      media: [
        { kind: 'image', url: small, mime: 'image/png' },
        { kind: 'image', url: REF, mime: 'image/png' },
        { kind: 'image', url: oversized, mime: 'image/png' },
      ],
    };
    const slimmed = slimPrompt(prompt);
    expect(slimmed.attachments).toEqual([]);
    expect(slimmed.files).toEqual([{ name: 'shot.png', mime: 'image/png', data_base64: '' }]);
    expect(slimmed.media).toEqual([
      { kind: 'image', url: small, mime: 'image/png' },
      { kind: 'image', url: REF, mime: 'image/png' },
    ]);
  });

  it('clamps media to the item cap and never duplicates a reference', () => {
    const media = Array.from({ length: MAX_PROMPT_MEDIA_ITEMS + 2 }, (_, index) => ({
      kind: 'image' as const,
      url: `data:image/png;base64,${'A'.repeat(8)}${index}`,
    }));
    const slimmed = slimPrompt({ content: PROMPT, attachments: [], files: [], media: [...media, media[0]] });
    expect(slimmed.media).toHaveLength(MAX_PROMPT_MEDIA_ITEMS);
    expect(new Set(slimmed.media?.map((item) => item.url)).size).toBe(MAX_PROMPT_MEDIA_ITEMS);
  });

  it('buildPromptMedia keeps inline images and reuses refs when a retried prompt has no payload left', async () => {
    const built = await buildPromptMedia([PNG], []);
    expect(built).toEqual([{ kind: 'image', url: PNG, mime: 'image/png' }]);
    const retried = await buildPromptMedia([], [], built);
    expect(retried).toEqual(built);
  });

  it('buildPromptMedia replaces an oversized inline image with its content-addressed ref', async () => {
    const payload = 'A'.repeat(MAX_PROMPT_INLINE_MEDIA_CHARS);
    const oversized = `data:image/png;base64,${payload}`;
    const built = await buildPromptMedia([oversized], []);
    expect(built).toHaveLength(1);
    expect(built[0].url).toMatch(/^atlas-attachment:\/\/[0-9a-f]{64}$/);
    expect(built[0].url.length).toBeLessThan(oversized.length);
    const bytes = Uint8Array.from(atob(payload), (char) => char.charCodeAt(0));
    const digest = await crypto.subtle.digest('SHA-256', bytes);
    const hex = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
    expect(built[0].url).toBe(`atlas-attachment://${hex}`);
  });

  it('sending an image captures it in runPrompts for the live row', async () => {
    vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    await useAtlasStore.getState().sendMessage(PROMPT, [PNG]);
    const state = useAtlasStore.getState();
    const run = state.runs[0];
    expect(run).toBeDefined();
    expect(state.runPrompts[run.id]?.media).toEqual([{ kind: 'image', url: PNG, mime: 'image/png' }]);
  });
});