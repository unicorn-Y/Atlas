import { describe, expect, it } from 'vitest';
import { detectComposerTrigger } from './index.js';

describe('Chinese IME composer triggers', () => {
  it.each(['¥summarize', '￥summarize'])('recognizes %s as a skill query', (value) => {
    expect(detectComposerTrigger(value, value.length)).toMatchObject({ trigger: '$', query: 'summarize', start: 0 });
  });

  it.each(['¥100', '价格￥99'])('leaves currency text untouched: %s', (value) => {
    expect(detectComposerTrigger(value, value.length)).toBeNull();
  });

  it('recognizes an @ reference immediately after Chinese text', () => {
    expect(detectComposerTrigger('请查找@配置', 6)).toMatchObject({ trigger: '@', query: '配置', start: 3 });
  });

  it('keeps composition updates inert and does not turn email addresses into mentions', () => {
    expect(detectComposerTrigger('请查找@配置', 6, true)).toBeNull();
    expect(detectComposerTrigger('person@example.com', 8)).toBeNull();
  });
});
