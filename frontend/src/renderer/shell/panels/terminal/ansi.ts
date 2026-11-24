/**
 * A small ANSI (SGR) reader for the Jobs attachment view.
 *
 * The PTY tabs render with xterm, which already understands the full escape
 * vocabulary. Background-job output is plain text captured by the JobEngine,
 * so it only needs SGR colours — and it must not dump `\x1b[32m` into the UI.
 * This parser keeps the 16 base colours, 256-colour cube, 24-bit truecolour,
 * bold/dim/italic/underline/inverse, and drops every other control sequence.
 */

export interface AnsiStyle {
  fg?: string;
  bg?: string;
  bold?: boolean;
  dim?: boolean;
  italic?: boolean;
  underline?: boolean;
  inverse?: boolean;
}

export interface AnsiSpan {
  text: string;
  style: AnsiStyle;
}

const NORMAL = [
  '#1c1c1e', '#ff5f57', '#5fd35f', '#e5c07b',
  '#61afef', '#c678dd', '#56b6c2', '#e4e4e7',
] as const;

const BRIGHT = [
  '#7d7d85', '#ff7b72', '#7ee787', '#f2cc60',
  '#79c0ff', '#d2a8ff', '#76e3ea', '#ffffff',
] as const;

function paletteColor(index: number): string | undefined {
  if (index < 0) return undefined;
  if (index < 8) return NORMAL[index];
  if (index < 16) return BRIGHT[index - 8];
  if (index < 232) {
    const value = index - 16;
    const steps = [Math.floor(value / 36), Math.floor(value / 6) % 6, value % 6];
    const levels = [0, 95, 135, 175, 215, 255];
    return `rgb(${levels[steps[0]]}, ${levels[steps[1]]}, ${levels[steps[2]]})`;
  }
  if (index < 256) {
    const grey = 8 + (index - 232) * 10;
    return `rgb(${grey}, ${grey}, ${grey})`;
  }
  return undefined;
}

function readable(code: number): boolean {
  return Number.isInteger(code) && code > 0;
}

function parseExtended(params: number[], start: number): { color?: string; consumed: number } {
  // 38/48;5;n  → 256-colour;  38/48;2;r;g;b → truecolour
  if (params[start] === 5) {
    const index = params[start + 1];
    return { color: paletteColor(index), consumed: 2 };
  }
  if (params[start] === 2) {
    const [r, g, b] = [params[start + 1], params[start + 2], params[start + 3]];
    if ([r, g, b].every(readable)) return { color: `rgb(${r}, ${g}, ${b})`, consumed: 4 };
    return { consumed: 4 };
  }
  return { consumed: 1 };
}

function applySgr(style: AnsiStyle, params: number[]): AnsiStyle {
  if (!params.length) style = {};
  for (let index = 0; index < params.length; index += 1) {
    const code = params[index];
    if (code === 0) style = {};
    else if (code === 1) style.bold = true;
    else if (code === 2) style.dim = true;
    else if (code === 3) style.italic = true;
    else if (code === 4) style.underline = true;
    else if (code === 7) style.inverse = true;
    else if (code === 22) { style.bold = false; style.dim = false; }
    else if (code === 23) style.italic = false;
    else if (code === 24) style.underline = false;
    else if (code === 27) style.inverse = false;
    else if (code >= 30 && code <= 37) style.fg = NORMAL[code - 30];
    else if (code === 39) style.fg = undefined;
    else if (code >= 40 && code <= 47) style.bg = NORMAL[code - 40];
    else if (code === 49) style.bg = undefined;
    else if (code >= 90 && code <= 97) style.fg = BRIGHT[code - 90];
    else if (code >= 100 && code <= 107) style.bg = BRIGHT[code - 100];
    else if (code === 38 || code === 48) {
      const extended = parseExtended(params, index + 1);
      if (extended.color) {
        if (code === 38) style.fg = extended.color;
        else style.bg = extended.color;
      }
      index += extended.consumed;
    }
    // Every other SGR parameter is ignored deliberately.
  }
  return style;
}

/** Drop OSC titles/hyperlinks, CSI sequences and lone carriage returns. */
export function stripAnsi(text: string): string {
  return text
    // OSC ... terminated by BEL or ST
    .replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, '')
    // CSI (all final bytes 0x40-0x7e)
    .replace(/\x1b\[[0-9;:?<=>]*[\x40-\x7e]/g, '')
    // Two-byte escape sequences
    .replace(/\x1b[()][A-Za-z0-9]|\x1b[=><78]/g, '')
    // A bare ESC that survived the patterns above
    .replace(/\x1b/g, '')
    // CRLF then progress-line carriage returns
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '');
}

function styleKey(style: AnsiStyle): string {
  return [style.fg ?? '', style.bg ?? '', style.bold ? 1 : 0, style.dim ? 1 : 0,
    style.italic ? 1 : 0, style.underline ? 1 : 0, style.inverse ? 1 : 0].join('\u0000');
}

/** Tokenise text into styled runs. Adjacent runs with identical style merge. */
export function ansiToSpans(text: string): AnsiSpan[] {
  const spans: AnsiSpan[] = [];
  let style: AnsiStyle = {};
  let buffer = '';
  let index = 0;

  const push = (): void => {
    if (!buffer) return;
    const previous = spans[spans.length - 1];
    if (previous && styleKey(previous.style) === styleKey(style)) previous.text += buffer;
    else spans.push({ text: buffer, style: { ...style } });
    buffer = '';
  };

  while (index < text.length) {
    const char = text[index];
    if (char === '\x1b') {
      const rest = text.slice(index);
      const sgr = /^\x1b\[([0-9;:]*)m/.exec(rest);
      if (sgr) {
        push();
        const params = sgr[1]
          .replace(/:/g, ';')
          .split(';')
          .filter((part) => part !== '')
          .map(Number)
          .filter((value) => Number.isFinite(value));
        style = applySgr(style, params);
        index += sgr[0].length;
        continue;
      }
      const osc = /^\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/.exec(rest);
      if (osc) {
        index += osc[0].length;
        continue;
      }
      const csi = /^\x1b\[[0-9;:?<=>]*[\x40-\x7e]/.exec(rest);
      if (csi) {
        index += csi[0].length;
        continue;
      }
      index += 1; // lone/unknown escape: drop the ESC, keep what follows
      continue;
    }
    if (char === '\r') {
      // CRLF is a normal newline; a bare CR rewrites the current line (progress
      // output), so dropping it avoids duplicated, interleaved lines.
      if (text[index + 1] === '\n') {
        buffer += '\n';
        index += 2;
      } else {
        index += 1;
      }
      continue;
    }
    buffer += char;
    index += 1;
  }
  push();
  return spans;
}

/** Convenience for the job header: the last N visible characters. */
export function tailText(text: string, limit = 20_000): string {
  const cleaned = stripAnsi(text);
  return cleaned.length > limit ? cleaned.slice(-limit) : cleaned;
}