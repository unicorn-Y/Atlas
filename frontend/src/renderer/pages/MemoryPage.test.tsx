import { describe, expect, it } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';
import MemoryPage from './MemoryPage';

const noop = () => undefined;

describe('MemoryPage', () => {
  it('renders the Atlas Cortex unified memory tabs and disconnected state', () => {
    const html = renderToStaticMarkup(<MemoryPage apiBaseUrl="http://x" connected onToast={noop} />);
    expect(html).toContain('aria-label="记忆分区"');
    expect(html).toContain('aria-label="搜索全部记忆"');
    for (const label of ['记忆日记', '每日流水', '完整会话', '我的习惯', '旧版档案']) {
      expect(html).toContain(label);
    }
    const offline = renderToStaticMarkup(<MemoryPage apiBaseUrl="http://x" connected={false} onToast={noop} />);
    expect(offline).toContain('记忆服务未连接');
  });
});
