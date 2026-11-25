// @vitest-environment happy-dom
import { afterEach, describe, expect, it } from 'vitest';
import { Terminal } from '@xterm/xterm';
import { restoreSnapshot, serializeBufferLine } from './PtyTerminalView';

let terminal: Terminal | undefined;
afterEach(() => { terminal?.dispose(); terminal = undefined; document.body.replaceChildren(); });

describe('native xterm revive buffer', () => {
  it('reads real xterm buffer cells and restores ANSI colors and wrapped rows', async () => {
    const host = document.createElement('div');
    host.style.width = '640px'; host.style.height = '480px';
    document.body.append(host);
    terminal = new Terminal({ cols: 80, rows: 24 });
    terminal.open(host);
    await new Promise<void>((resolve) => terminal!.write('\x1b[31mred\x1b[0m wide 漢', resolve));
    const buffer = terminal.buffer.active;
    const line = buffer.getLine(0);
    expect(line?.translateToString(true)).toContain('red');
    const serialized = serializeBufferLine(line!, terminal.cols);
    expect(serialized).toContain('\x1b[0;31m');
    expect(restoreSnapshot({ lines: [serialized, 'next'], wrapped: [false, true] }))
      .toContain(`${serialized}next\r\n`);
    const sanitized = restoreSnapshot({ lines: ['a\x1b]0;unsafe title\x07b\x1b[2Jc\x1b[31md'] });
    expect(sanitized).toContain('abc\x1b[31md');
    expect(sanitized).not.toContain('unsafe title');
    expect(sanitized).not.toContain('\x1b[2J');
  });
});
