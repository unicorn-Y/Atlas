import { describe, expect, it } from 'vitest';
import {
  browserExportFileName,
  browserExportMimeType,
  exportDataUrlBody,
  inspectExportPayload,
  normalizeBrowserExportFormat,
  sanitizeBrowserExportFileName,
} from './browserPageExport.js';

describe('browser page export naming', () => {
  it('builds a host-based timestamped name', () => {
    const name = browserExportFileName('https://www.example.com/docs?q=1', 'png', new Date(2026, 10, 29, 9, 15, 0));
    expect(name).toBe('example.com-20261129-091500.png');
  });

  it('falls back to a neutral stem for non-web URLs', () => {
    expect(browserExportFileName('about:blank', 'pdf', new Date(2026, 0, 2, 3, 4, 5)))
      .toBe('browser-page-20260102-030405.pdf');
  });

  it('sanitises user file names and forces the clicked extension', () => {
    expect(sanitizeBrowserExportFileName('..\\evil/name?.png', 'pdf')).toBe('evil-name.pdf');
    expect(sanitizeBrowserExportFileName('CON', 'png')).toBeNull();
    expect(sanitizeBrowserExportFileName('', 'png')).toBeNull();
    expect(sanitizeBrowserExportFileName('report.final', 'pdf')).toBe('report.final.pdf');
  });

  it('only accepts png and pdf formats', () => {
    expect(normalizeBrowserExportFormat('png')).toBe('png');
    expect(normalizeBrowserExportFormat('PDF')).toBeNull();
    expect(normalizeBrowserExportFormat('webp')).toBeNull();
  });
});

describe('browser page export payloads', () => {
  it('extracts base64 bodies from data URLs', () => {
    expect(exportDataUrlBody('data:image/png;base64,AAAA')).toBe('AAAA');
    expect(exportDataUrlBody('https://example.com/x.png')).toBe('');
    expect(exportDataUrlBody(null)).toBe('');
  });

  it('rejects empty and oversized payloads', () => {
    expect(inspectExportPayload('', 'png')).toBeNull();
    const huge = 'A'.repeat(Math.ceil((26 * 1024 * 1024 * 4) / 3));
    expect(inspectExportPayload(huge, 'png')).toBeNull();
    expect(inspectExportPayload('AAAA', 'png')?.format).toBe('png');
  });

  it('maps mime types', () => {
    expect(browserExportMimeType('png')).toBe('image/png');
    expect(browserExportMimeType('pdf')).toBe('application/pdf');
  });
});
