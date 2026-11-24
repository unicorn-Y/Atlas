import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import { canPreviewDocument, documentPreviewRenderer } from '../documentPreviewRegistry';
import {
  FILES_PANEL_TEXT_EXTENSIONS,
  FILES_PANEL_TEXT_PREVIEW_ID,
  registerFilesPanelTextPreviews,
} from './filesPanel';

describe('FilesPanel text preview integration', () => {
  it('claims source and text suffixes without touching markdown, images, or office formats', () => {
    const dispose = registerFilesPanelTextPreviews();
    try {
      expect(FILES_PANEL_TEXT_EXTENSIONS).toContain('ts');
      expect(FILES_PANEL_TEXT_EXTENSIONS).toContain('py');
      expect(FILES_PANEL_TEXT_EXTENSIONS).toContain('txt');
      expect(FILES_PANEL_TEXT_EXTENSIONS).not.toContain('md');
      expect(FILES_PANEL_TEXT_EXTENSIONS).not.toContain('png');
      expect(documentPreviewRenderer('src/main.ts')?.id).toBe(FILES_PANEL_TEXT_PREVIEW_ID);
      expect(documentPreviewRenderer('notes.TXT')?.id).toBe(FILES_PANEL_TEXT_PREVIEW_ID);
      expect(documentPreviewRenderer('notes.md')?.id).toBe('markdown');
      expect(documentPreviewRenderer('logo.png')?.id).toBe('image');
      expect(canPreviewDocument('main.py')).toBe(true);
    } finally {
      dispose();
    }
    expect(canPreviewDocument('src/main.ts')).toBe(false);
  });

  it('renders a selected text file through DocumentPreview', () => {
    const dispose = registerFilesPanelTextPreviews();
    try {
      const definition = documentPreviewRenderer('main.py');
      expect(definition).toBeDefined();
      if (definition === undefined) return;
      const html = renderToStaticMarkup(<definition.renderer
        file={{ path: 'main.py', content: 'print("hello")', truncated: false, binary: false }}
        workspace="C:/ws"
        fallback={<p>fallback</p>} />);
      expect(html).toContain('data-document-preview');
      expect(html).toContain('data-code-preview');
      expect(html).toContain('print');
    } finally {
      dispose();
    }
  });

  it('reference-counts registrations so two panels share one host renderer', () => {
    const first = registerFilesPanelTextPreviews();
    const second = registerFilesPanelTextPreviews();
    first();
    expect(canPreviewDocument('main.ts')).toBe(true);
    second();
    expect(canPreviewDocument('main.ts')).toBe(false);
  });
});