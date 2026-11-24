import { describe, expect, it } from 'vitest';
import { ansiToSpans, stripAnsi, tailText } from './ansi';

describe('stripAnsi', () => {
  it('removes SGR, CSI, OSC titles and two-byte escapes', () => {
    const input = '\x1b[1;31mred\x1b[0m \x1b[?25l\x1b[2J\x1b]0;title\x07done\x1b(B';
    expect(stripAnsi(input)).toBe('red done');
  });

  it('normalises CRLF and drops bare carriage-return rewrites', () => {
    expect(stripAnsi('a\r\nb')).toBe('a\nb');
    expect(stripAnsi('progress 10%\rprogress 20%\n')).toBe('progress 10%progress 20%\n');
  });

  it('leaves plain text untouched', () => {
    expect(stripAnsi('hello\nworld')).toBe('hello\nworld');
  });
});

describe('ansiToSpans', () => {
  it('maps the 16 base colours and resets', () => {
    const spans = ansiToSpans('\x1b[31mred\x1b[0m plain');
    expect(spans).toEqual([
      { text: 'red', style: { fg: '#ff5f57' } },
      { text: ' plain', style: {} },
    ]);
  });

  it('keeps bold and bright foreground together', () => {
    const [span] = ansiToSpans('\x1b[1;92mok\x1b[0m');
    expect(span.text).toBe('ok');
    expect(span.style.bold).toBe(true);
    expect(span.style.fg).toBe('#7ee787');
  });

  it('supports 256-colour and truecolour foreground/background', () => {
    const indexed = ansiToSpans('\x1b[38;5;196mx')[0];
    expect(indexed.style.fg).toBe('rgb(255, 0, 0)');
    const rgb = ansiToSpans('\x1b[48;2;10;20;30mx')[0];
    expect(rgb.style.bg).toBe('rgb(10, 20, 30)');
    const defaulted = ansiToSpans('\x1b[31;39mx')[0];
    expect(defaulted.style.fg).toBeUndefined();
  });

  it('merges adjacent runs with identical style and ignores unknown SGR codes', () => {
    const spans = ansiToSpans('\x1b[31ma\x1b[31mb\x1b[53mc');
    expect(spans).toEqual([{ text: 'abc', style: { fg: '#ff5f57' } }]);
    const reset = ansiToSpans('\x1b[31ma\x1b[0mb');
    expect(reset.map((span) => span.text)).toEqual(['a', 'b']);
    expect(reset[1].style).toEqual({});
  });

  it('drops OSC and CSI without leaking escape text, and handles CRLF', () => {
    const spans = ansiToSpans('\x1b]0;t\x07\x1b[2Jline1\r\n\x1b[32mline2\x1b[0m');
    expect(spans.map((span) => span.text).join('')).toBe('line1\nline2');
    expect(spans[spans.length - 1].style.fg).toBe('#5fd35f');
  });

  it('applies underline/italic/dim/inverse', () => {
    const [span] = ansiToSpans('\x1b[3;4;2;7mstyled');
    expect(span.style).toMatchObject({ italic: true, underline: true, dim: true, inverse: true });
  });

  it('returns no spans for empty text', () => {
    expect(ansiToSpans('')).toEqual([]);
  });
});

describe('tailText', () => {
  it('strips and bounds the visible tail', () => {
    expect(tailText('\x1b[31mabcdef\x1b[0m', 3)).toBe('def');
  });
});