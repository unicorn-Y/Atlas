import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ChangesPanel from './ChangesPanel';

afterEach(() => vi.unstubAllGlobals());

describe('ChangesPanel review composer integration', () => {
  it('renders the queue/publish composer inside the diff panel', () => {
    vi.stubGlobal('window', {});
    const html = renderToStaticMarkup(<ChangesPanel apiBaseUrl="http://127.0.0.1:8765" connected={false}
      onToast={vi.fn()} onAsk={vi.fn()} />);
    expect(html).toContain('data-review-composer');
    expect(html).toContain('代码评审评论');
    expect(html).toContain('排队');
    expect(html).toContain('立即发布');
    expect(html).toContain('后端未连接，评注暂时不能发布。');
  });

  it('explains when the conversation cannot send review comments', () => {
    vi.stubGlobal('window', {});
    const html = renderToStaticMarkup(<ChangesPanel apiBaseUrl="http://127.0.0.1:8765" connected
      onToast={vi.fn()} />);
    expect(html).toContain('当前会话不支持把评注发送给 Atlas。');
  });
});