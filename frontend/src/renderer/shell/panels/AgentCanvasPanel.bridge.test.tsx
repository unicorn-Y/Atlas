import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import AgentCanvasPanel from './AgentCanvasPanel';
import type { AgentEvent } from '../../../types/runtime';
import { parsePptxSlideXml } from './document-preview/office/extract';
import { formatDocumentCitation } from './document-preview/document/citation';

const event: AgentEvent = {
  id: 'canvas-1', runId: 'run-1', sequence: 1, type: 'canvas.update', timestamp: '',
  data: { widget_id: 'w1', format: 'html', content: '<!doctype html><html><body><button>Click</button></body></html>' },
};

describe('Agent canvas sandbox bridge', () => {
  it('enables scripts in an opaque origin sandbox and injects the state/follow-up bridge', () => {
    const markup = renderToStaticMarkup(<AgentCanvasPanel events={[event]} />);
    expect(markup).toContain('sandbox="allow-scripts"');
    expect(markup).not.toContain('allow-same-origin');
    expect(markup).toContain('atlasWidget');
    expect(markup).toContain('setWidgetState');
    expect(markup).toContain('sendFollowUpMessage');
  });

  it('creates PPTX element citations tied to a slide and content fingerprint', () => {
    const slide = parsePptxSlideXml('<p:sld xmlns:p="p" xmlns:a="a"><p:cSld><p:sp><p:nvSpPr><p:cNvPr id="17" name="Title"/></p:nvSpPr><p:txBody><a:p><a:r><a:t>Quarterly results</a:t></a:r></a:p></p:txBody></p:sp></p:cSld></p:sld>', 3);
    expect(slide.elements).toHaveLength(1);
    expect(slide.elements[0]).toMatchObject({ id: '17', text: 'Quarterly results', fingerprint: expect.stringMatching(/^fnv1a32:/) });
    const citation = formatDocumentCitation({ kind: 'office-slide', path: 'deck.pptx', page: 3,
      slideElementId: slide.elements[0].id, fingerprint: slide.elements[0].fingerprint, selection: slide.elements[0].text });
    expect(citation).toContain('第 3 张幻灯片 · 元素 17');
    expect(citation).toContain(slide.elements[0].fingerprint);
  });
});
