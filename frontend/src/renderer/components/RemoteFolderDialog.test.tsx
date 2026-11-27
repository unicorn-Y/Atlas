// @vitest-environment happy-dom
import { act, type ButtonHTMLAttributes, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import RemoteFolderDialog from './RemoteFolderDialog';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const backend = vi.hoisted(() => ({ getSshHosts: vi.fn(async () => []), testSsh: vi.fn() }));
vi.mock('../store/useAtlasStore', () => ({ backend }));
vi.mock('../ui/Dialog', () => ({ Dialog: ({ children, open }: { children: ReactNode; open: boolean }) => open ? <div role="dialog">{children}</div> : null }));
vi.mock('../ui/Button', () => ({ Button: ({ children, ...props }: ButtonHTMLAttributes<HTMLButtonElement> & { variant?: string }) => <button {...props}>{children}</button> }));

let container: HTMLDivElement;
let root: Root;
beforeEach(() => {
  localStorage.clear(); backend.getSshHosts.mockResolvedValue([]);
  container = document.createElement('div'); document.body.append(container); root = createRoot(container);
});
afterEach(async () => { await act(async () => root.unmount()); container.remove(); });

describe('RemoteFolderDialog', () => {
  it('requires versioned boundary acknowledgement and persists it before selecting a WSL workspace', async () => {
    const onChoose = vi.fn();
    await act(async () => root.render(<RemoteFolderDialog open onClose={() => undefined} onChoose={onChoose} />));
    expect(container.textContent).toContain('远程工作区能力说明（版本 1）');
    const type = container.querySelector('select[aria-label="连接类型"]') as HTMLSelectElement;
    await act(async () => { Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')!.set!.call(type, 'wsl'); type.dispatchEvent(new Event('change', { bubbles: true })); });
    const host = container.querySelector('input[placeholder="例如 Ubuntu"]') as HTMLInputElement;
    const path = container.querySelector('input[placeholder="D:/Atlas 或 /home/me/project"]') as HTMLInputElement;
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(host, 'Ubuntu'); host.dispatchEvent(new Event('change', { bubbles: true }));
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(path, 'home/me/project'); path.dispatchEvent(new Event('change', { bubbles: true }));
    });
    const buttons = Array.from(container.querySelectorAll('button'));
    await act(async () => buttons.find((button) => button.textContent?.includes('我已了解'))!.click());
    expect(localStorage.getItem('atlas.remote-boundary-ack-version')).toBe('1');
    await act(async () => container.querySelector('form')!.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true })));
    expect(onChoose).not.toHaveBeenCalled();
    expect(container.textContent).toContain('尚未通过后端连接能力验证');
    expect(backend.testSsh).not.toHaveBeenCalled();
  });
});
