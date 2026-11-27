// @vitest-environment happy-dom
import React, { createElement } from 'react';
import { act, create } from 'react-test-renderer';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { backend } from '../store/useAtlasStore';
import SideChat from './SideChat';

vi.mock('../ui/Dialog', () => ({ Dialog: ({ children }: { children: React.ReactNode }) => createElement('section', null, children) }));
vi.mock('../ui/Button', () => ({ Button: ({ children, ...props }: React.ButtonHTMLAttributes<HTMLButtonElement>) => createElement('button', props, children) }));
vi.mock('./ConversationMessage', () => ({ default: ({ role, content }: { role: string; content: string }) => createElement('span', { 'data-message-role': role }, content) }));
afterEach(() => vi.restoreAllMocks());

describe('SideChat tabs and annotations', () => {
  it('keeps separate chat tabs and sends all selected passages back together', async () => {
    vi.spyOn(backend, 'startRun').mockResolvedValue(undefined);
    const received: string[] = [];
    const listener = (event: Event) => received.push(String((event as CustomEvent<{ text: string }>).detail.text));
    window.addEventListener('atlas:add-selection-to-draft', listener);
    let view!: ReturnType<typeof create>;
    await act(async () => { view = create(<SideChat open onClose={() => undefined} model="test" />); });
    const findButton = (label: string) => view.root.findAllByType('button').find((node) => node.props['aria-label'] === label);
    const findButtonText = (label: string) => view.root.findAllByType('button').find((node) => node.children.join('') === label);
    await act(async () => { findButton('新建旁聊标签')?.props.onClick(); });
    expect(view.root.findAllByProps({ role: 'tab' })).toHaveLength(2);

    const input = (label: string) => view.root.findAllByType('input').find((node) => node.props['aria-label'] === label)!;
    await act(async () => { input('批注原文').props.onChange({ target: { value: 'first selection' } }); });
    await act(async () => { input('选区范围').props.onChange({ target: { value: '3:18' } }); });
    await act(async () => { input('批注评论').props.onChange({ target: { value: 'tighten wording' } }); });
    await act(async () => { findButtonText('添加')?.props.onClick(); });
    await act(async () => { input('批注原文').props.onChange({ target: { value: 'second selection' } }); });
    await act(async () => { input('选区范围').props.onChange({ target: { value: '31:47' } }); });
    await act(async () => { findButtonText('添加')?.props.onClick(); });
    await act(async () => { view.root.findAllByType('button').find((node) => node.children.join('').includes('汇总发回主会话'))?.props.onClick(); });
    expect(received).toHaveLength(1);
    expect(received[0]).toContain('first selection');
    expect(received[0]).toContain('second selection');
    expect(received[0]).toContain('tighten wording');
    act(() => view.unmount());
    window.removeEventListener('atlas:add-selection-to-draft', listener);
  });
});
