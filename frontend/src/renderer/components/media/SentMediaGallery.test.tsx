// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SentMediaGallery, { extractSentMedia, messageText, type SentMediaItem } from './SentMediaGallery.js';

const mocks = vi.hoisted(() => ({ loadStagedAttachment: vi.fn(), fetch: vi.fn() }));
vi.mock('../../services/attachmentStaging', () => ({ loadStagedAttachment: mocks.loadStagedAttachment }));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const mounted: Array<{ container: HTMLDivElement; root: Root }> = [];
function mount(element: React.ReactElement) {
  const container = document.createElement('div');
  document.body.append(container);
  const root = createRoot(container);
  mounted.push({ container, root });
  act(() => root.render(element));
  return container;
}
async function flush(rounds = 8) {
  await act(async () => {
    for (let round = 0; round < rounds; round += 1) await Promise.resolve();
  });
}
beforeEach(() => {
  // Every durable-ref test must choose its Host behaviour explicitly; the
  // default is "Host unreachable" so nothing reaches a real socket.
  mocks.fetch.mockReset();
  mocks.fetch.mockRejectedValue(new Error('host unavailable'));
  vi.stubGlobal('fetch', mocks.fetch);
});
afterEach(() => {
  for (const { container, root } of mounted.splice(0)) {
    act(() => root.unmount());
    container.remove();
  }
  mocks.loadStagedAttachment.mockReset();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  document.body.innerHTML = '';
});

const PNG = 'data:image/png;base64,iVBORw0KGgo=';
const VIDEO = 'data:video/mp4;base64,AAAA';
const DIGEST = 'a'.repeat(64);
const REF = `atlas-attachment://${DIGEST}`;

function apiResponse(contentType: string, ok = true) {
  return {
    ok,
    status: ok ? 200 : 404,
    headers: { get: (name: string) => name.toLowerCase() === 'content-type' ? contentType : null },
    body: null,
  };
}

function stubObjectUrl(url = 'blob:staged-copy') {
  vi.spyOn(URL, 'createObjectURL').mockReturnValue(url);
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => undefined);
  return url;
}

describe('extractSentMedia', () => {
  it('reads ordered image/video blocks from multipart content and metadata, without duplicating', () => {
    const items = extractSentMedia([
      { type: 'text', text: '看看这两张图' },
      { type: 'image_url', image_url: { url: PNG } },
      { type: 'image_url', image_url: { url: PNG } },
      { type: 'image_url', image_url: { url: REF } },
    ], {
      attachments: [
        { kind: 'video', url: VIDEO, name: 'C:/secret/clip.mp4' },
        { kind: 'file', url: 'C:/secret/report.pdf', name: 'report.pdf' },
      ],
    });
    expect(items.map((item) => [item.kind, item.url])).toEqual([
      ['image', PNG], ['image', REF], ['video', VIDEO],
    ]);
    expect(items[2].name).toBe('clip.mp4');
    expect(messageText([{ type: 'text', text: '看看这两张图' }, { type: 'image_url', image_url: { url: PNG } }])).toBe('看看这两张图');
  });

  it('drops unsafe and unknown entries but keeps PDF media identities', () => {
    expect(extractSentMedia([
      { type: 'image_url', image_url: { url: 'javascript:alert(1)' } },
      { type: 'input_file', file_data: 'data:application/pdf;base64,AAAA', filename: 'brief.pdf' },
      { type: 'text', text: 'no media' },
      { type: 'file', url: 'C:/secret/report.pdf' },
    ]).map(({ kind, url, name, mime }) => ({ kind, url, name, mime }))).toEqual([
      { kind: 'pdf', url: 'data:application/pdf;base64,AAAA', name: 'brief.pdf', mime: 'application/pdf' },
    ]);
  });

  it('reads persisted multimedia refs with their mime/name/size metadata', () => {
    const pdfRef = `atlas-attachment://${DIGEST}`;
    const items = extractSentMedia([
      { type: 'video_url', video_url: { url: `atlas-attachment://${'b'.repeat(64)}`, media_type: 'video/mp4', size: 12 } },
      { type: 'input_file', file_data: { url: pdfRef, media_type: 'application/pdf', name: 'report.pdf', size: 2048 }, filename: 'report.pdf' },
      { type: 'file', file: { filename: 'nested.pdf', file_data: { url: `atlas-attachment://${'c'.repeat(64)}`, media_type: 'application/pdf' } } },
    ]);
    expect(items.map((item) => [item.kind, item.name, item.size, item.mime])).toEqual([
      ['video', undefined, 12, 'video/mp4'],
      ['pdf', 'report.pdf', 2048, 'application/pdf'],
      ['pdf', 'nested.pdf', undefined, 'application/pdf'],
    ]);
  });
});

describe('SentMediaGallery', () => {
  it('renders an ordered thumbnail grid, a muted video first frame, and a safe remote placeholder', () => {
    const remote = 'https://example.com/secret-token/image.png';
    const container = mount(<SentMediaGallery items={[
      { id: 'image-1', kind: 'image', url: PNG },
      { id: 'video-1', kind: 'video', url: VIDEO },
      { id: 'remote-1', kind: 'image', url: remote },
    ]} />);
    const gallery = container.querySelector('[data-sent-media-gallery]')!;
    expect(gallery.getAttribute('aria-label')).toBe('已发送媒体（3）');
    expect(gallery.querySelectorAll('button')).toHaveLength(2);
    const image = gallery.querySelector('img')!;
    expect(image.getAttribute('src')).toBe(PNG);
    const video = gallery.querySelector('video')!;
    expect(video.muted).toBe(true);
    expect(video.hasAttribute('playsinline') || video.hasAttribute('playsInline')).toBe(true);
    expect(video.hasAttribute('controls')).toBe(false);
    const remoteCard = gallery.querySelector('[data-media-placeholder="unavailable"]')!;
    expect(remoteCard.textContent).toContain('远程媒体');
    expect(gallery.innerHTML).not.toContain(remote);
    expect(container.querySelector(`img[src="${remote}"]`)).toBeNull();
    // Neither inline media nor a stored remote URL is ever sent to the Host API.
    expect(mocks.fetch).not.toHaveBeenCalled();
  });

  it('renders a durable image through the Host API before local staging', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('image/png'));
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001/"
      items={[{ id: 'ref-1', kind: 'image', url: REF }]} />);
    await flush();
    const expected = `http://127.0.0.1:9001/api/attachments/${DIGEST}`;
    const image = container.querySelector('img')!;
    expect(image.getAttribute('src')).toBe(expected);
    expect(mocks.fetch).toHaveBeenCalledWith(expected, { headers: { Range: 'bytes=0-0' } });
    expect(mocks.loadStagedAttachment).not.toHaveBeenCalled();
    expect(container.innerHTML).not.toContain('atlas-attachment://');
  });

  it('uses the same Host route for a durable video', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('video/mp4'));
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001"
      items={[{ id: 'ref-1', kind: 'video', url: REF }]} />);
    await flush();
    const video = container.querySelector('video')!;
    expect(video.getAttribute('src')).toBe(`http://127.0.0.1:9001/api/attachments/${DIGEST}`);
    expect(video.muted).toBe(true);
    expect(mocks.loadStagedAttachment).not.toHaveBeenCalled();
  });

  it('renders a durable PDF as a clickable open card through the Host route', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('application/pdf'));
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001"
      items={[{ id: 'pdf-1', kind: 'pdf', url: REF, name: 'brief.pdf', size: 2048 }]} />);
    await flush();
    const card = container.querySelector('[data-media-kind="pdf"]') as HTMLAnchorElement;
    expect(card.getAttribute('href')).toBe(`http://127.0.0.1:9001/api/attachments/${DIGEST}`);
    expect(card.getAttribute('target')).toBe('_blank');
    expect(card.getAttribute('rel')).toContain('noopener');
    expect(card.textContent).toContain('打开 PDF');
    expect(card.getAttribute('title')).toContain('brief.pdf');
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('video')).toBeNull();
    expect(mocks.loadStagedAttachment).not.toHaveBeenCalled();
  });

  it('keeps an unreachable PDF as a safe placeholder instead of a broken link', async () => {
    mocks.loadStagedAttachment.mockResolvedValue(null);
    const container = mount(<SentMediaGallery items={[{ id: 'pdf-1', kind: 'pdf', url: REF }]} />);
    await flush();
    expect(container.querySelector('a[data-media-kind="pdf"]')).toBeNull();
    expect(container.querySelector('[data-media-placeholder="unavailable"]')!.textContent).toContain('本地附件不可用');
    expect(container.innerHTML).not.toContain('atlas-attachment://');
  });

  it('falls back to IndexedDB staging when the Host cannot serve the digest', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('', false));
    mocks.loadStagedAttachment.mockResolvedValue(new Blob([new Uint8Array([1, 2, 3])], { type: 'image/png' }));
    const objectUrl = stubObjectUrl();
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001"
      items={[{ id: 'ref-1', kind: 'image', url: REF }]} />);
    await flush();
    expect(container.querySelector('img')!.getAttribute('src')).toBe(objectUrl);
    expect(mocks.loadStagedAttachment).toHaveBeenCalledWith(`sha256:${DIGEST}`);
    expect(mocks.fetch).toHaveBeenCalledTimes(1);
  });

  it('refuses an API response whose media type cannot be the requested kind', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('application/octet-stream'));
    mocks.loadStagedAttachment.mockResolvedValue(null);
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001"
      items={[{ id: 'ref-1', kind: 'image', url: REF }]} />);
    await flush();
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[data-media-placeholder="unavailable"]')!.textContent).toContain('本地附件不可用');
  });

  it('keeps an unresolvable durable attachment as a honest placeholder, never a broken image', async () => {
    mocks.loadStagedAttachment.mockResolvedValue(null);
    const container = mount(<SentMediaGallery items={[{ id: 'ref-1', kind: 'image', url: REF }]} />);
    await flush();
    const placeholder = container.querySelector('[data-media-placeholder="unavailable"]')!;
    expect(placeholder.textContent).toContain('本地附件不可用');
    expect(container.querySelector('img')).toBeNull();
    expect(container.innerHTML).not.toContain('atlas-attachment://');
    // Default Host base when no prop/bridge value is supplied.
    expect(mocks.fetch).toHaveBeenCalledWith(
      `http://127.0.0.1:8765/api/attachments/${DIGEST}`,
      { headers: { Range: 'bytes=0-0' } },
    );
  });

  it('falls back to staging when an API-rendered image fails to load', async () => {
    mocks.fetch.mockResolvedValue(apiResponse('image/png'));
    mocks.loadStagedAttachment.mockResolvedValue(new Blob([new Uint8Array([9])], { type: 'image/png' }));
    const objectUrl = stubObjectUrl('blob:recovered');
    const container = mount(<SentMediaGallery apiBaseUrl="http://127.0.0.1:9001"
      items={[{ id: 'ref-1', kind: 'image', url: REF }]} />);
    await flush();
    const image = container.querySelector('img')!;
    expect(image.getAttribute('src')).toContain('/api/attachments/');
    act(() => { image.dispatchEvent(new Event('error', { bubbles: true })); });
    await flush();
    expect(container.querySelector('img')!.getAttribute('src')).toBe(objectUrl);
    expect(mocks.loadStagedAttachment).toHaveBeenCalledTimes(1);
  });

  it('opens a real dialog on click, cycles media, and closes with its button', () => {
    const container = mount(<SentMediaGallery items={[
      { id: 'image-1', kind: 'image', url: PNG, name: 'shot.png' },
      { id: 'image-2', kind: 'image', url: `${PNG}${'B'}` },
    ]} />);
    act(() => (container.querySelector('button') as HTMLButtonElement).click());
    const dialog = document.body.querySelector('[role="dialog"]')!;
    expect(dialog.getAttribute('aria-modal')).toBe('true');
    expect(dialog.querySelector('img')!.getAttribute('alt')).toBe('shot.png');
    expect(dialog.textContent).toContain('1 / 2');
    act(() => (dialog.querySelector('[aria-label="下一个媒体"]') as HTMLButtonElement).click());
    expect(document.body.querySelector('[role="dialog"]')!.textContent).toContain('2 / 2');
    act(() => (document.body.querySelector('[aria-label="关闭预览"]') as HTMLButtonElement).click());
    expect(document.body.querySelector('[role="dialog"]')).toBeNull();
  });

  it('falls back to a placeholder when an inline image fails to decode', () => {
    const container = mount(<SentMediaGallery items={[{ id: 'image-1', kind: 'image', url: PNG }]} />);
    const image = container.querySelector('img')!;
    act(() => { image.dispatchEvent(new Event('error', { bubbles: true })); });
    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('[data-media-placeholder="unavailable"]')!.textContent).toContain('图片无法预览');
  });

  it('renders nothing for a message with no media', () => {
    const container = mount(<SentMediaGallery items={[]} />);
    expect(container.innerHTML).toBe('');
  });
});

describe('messageText', () => {
  it('keeps plain string content and joins only visible text blocks', () => {
    expect(messageText('hello')).toBe('hello');
    expect(messageText([{ type: 'text', text: 'a' }, { type: 'input_text', text: 'b' }])).toBe('a\n\nb');
    expect(messageText([{ type: 'image_url', image_url: { url: PNG } }])).toBe('');
    expect(messageText(null)).toBe('');
  });
});

describe('SentMediaItem shape', () => {
  it('never exposes file paths in the display name', () => {
    const items: SentMediaItem[] = extractSentMedia({}, { images: [{ type: 'image', url: PNG, name: 'C:\\Users\\me\\shot.png' }] });
    expect(items[0].name).toBe('shot.png');
  });
});