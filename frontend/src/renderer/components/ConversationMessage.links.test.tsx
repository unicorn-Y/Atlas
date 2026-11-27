import { describe, expect, it } from 'vitest';
import { parseLocalFileTarget } from './ConversationMessage';

describe('markdown file link line ranges', () => {
  it('preserves the existing single line and column syntax', () => {
    expect(parseLocalFileTarget('src/app.py:10:4')).toMatchObject({ file: 'src/app.py', line: 10, column: 4, ranges: [{ start: 10, end: 10 }] });
    expect(parseLocalFileTarget('src/app.py#L12')).toMatchObject({ file: 'src/app.py', line: 12, ranges: [{ start: 12, end: 12 }] });
  });

  it('parses a fragment range and multiple colon ranges', () => {
    expect(parseLocalFileTarget('src/app.py#L10-L25')).toMatchObject({ file: 'src/app.py', line: 10, ranges: [{ start: 10, end: 25 }] });
    expect(parseLocalFileTarget('src/app.py:10-15,30-35')).toMatchObject({ file: 'src/app.py', line: 10, ranges: [{ start: 10, end: 15 }, { start: 30, end: 35 }] });
  });

  it('rejects remote and parent traversal links', () => {
    expect(parseLocalFileTarget('https://example.com/a#L2-L3')).toBeNull();
    expect(parseLocalFileTarget('../secret.txt:2-3')).toBeNull();
  });
});
