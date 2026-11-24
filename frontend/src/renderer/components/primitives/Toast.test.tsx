// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Toast } from './Toast';
import { cleanup, click, mount } from './testUtils';

afterEach(() => { cleanup(); vi.useRealTimers(); });

describe('Toast', () => {
  it('announces as alert, holds, then reports done once', () => {
    vi.useFakeTimers();
    const onDone = vi.fn();
    mount(<Toast text="已记录反馈" tone="success" holdMs={100} fadeMs={50} onDone={onDone} />);
    const alert = document.body.querySelector('[role="alert"]')!;
    expect(alert.textContent).toContain('已记录反馈');
    expect(alert.getAttribute('aria-live')).toBe('polite');
    act(() => { vi.advanceTimersByTime(149); });
    expect(onDone).not.toHaveBeenCalled();
    act(() => { vi.advanceTimersByTime(1); });
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('dismisses early from the close button, Escape and an inline action', () => {
    const onDone = vi.fn();
    const onUndo = vi.fn();
    mount(<Toast text="已删除" onDone={onDone} dismissLabel="关闭删除通知"
      actions={[{ label: '撤销', prefix: '或', onClick: onUndo }]} />);
    const close = document.body.querySelector<HTMLButtonElement>('[aria-label="关闭删除通知"]')!;
    expect(close).not.toBeNull();
    click(close);
    expect(onDone).toHaveBeenCalledTimes(1);

    const action = [...document.body.querySelectorAll('button')].find((node) => node.textContent === '撤销')!;
    click(action);
    expect(onUndo).toHaveBeenCalledTimes(1);
    expect(document.body.textContent).toContain('或');

    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(onDone.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});