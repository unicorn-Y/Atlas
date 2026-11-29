// @vitest-environment happy-dom
import { useState } from 'react';
import { act } from 'react-dom/test-utils';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Composer, { type ComposerToolItem } from './Composer';
import { TooltipProvider } from '../ui/Tooltip';
import { api } from '../services/api';

vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  api: vi.fn(async () => ({})),
}));
vi.mock('./settings/ExpertModePanel', () => ({
  useExpertMode: () => [false, vi.fn()],
  ExpertModeToggle: () => null,
}));

const toolItems: ComposerToolItem[] = [
  { id: 'permission', priority: 100, pinned: true, label: '权限', node: <button type="button">权限</button> },
  { id: 'workspace', priority: 90, label: '工作区', node: <button type="button">工作区</button> },
  { id: 'computer', priority: 10, label: '电脑操控', node: <button type="button">电脑操控</button> },
];

function Harness() {
  const [value, setValue] = useState('');
  return <Composer value={value} onChange={setValue} onSubmit={vi.fn()} placeholder="Message"
    attachments={[]} onRemoveAttachment={vi.fn()} onPickImages={vi.fn()} listening={false} onToggleMic={vi.fn()}
    models={[]} model="test" onSelectModel={vi.fn()} onManageModels={vi.fn()} status="" toolItems={toolItems} />;
}

let container: HTMLDivElement;
let root: Root;
const originalOffset = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetWidth');
const originalClient = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  vi.mocked(api).mockResolvedValue({});
  Object.defineProperty(HTMLElement.prototype, 'offsetWidth', {
    configurable: true,
    get(this: HTMLElement) {
      const id = this.getAttribute('data-composer-tool-id');
      return id === 'permission' ? 80 : id === 'workspace' ? 100 : id === 'computer' ? 90 : 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
    configurable: true,
    get(this: HTMLElement) { return this.getAttribute('data-composer-tool-id') ? 0 : 220; },
  });
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  if (originalOffset) Object.defineProperty(HTMLElement.prototype, 'offsetWidth', originalOffset);
  if (originalClient) Object.defineProperty(HTMLElement.prototype, 'clientWidth', originalClient);
  vi.clearAllMocks();
});

describe('composer toolbar overflow rendering', () => {
  it('keeps pinned permission and the higher-priority workspace inline and moves the rest into the overflow menu', async () => {
    await act(async () => {
      root.render(<TooltipProvider><Harness /></TooltipProvider>);
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    const row = container.querySelector('[data-composer-tool-id="permission"]')?.parentElement;
    expect(row?.textContent).toContain('权限');
    expect(row?.textContent).toContain('工作区');
    expect(row?.textContent).not.toContain('电脑操控');
    const overflow = container.querySelector('button[aria-label="更多工具"]');
    expect(overflow).not.toBeNull();
    act(() => { overflow?.dispatchEvent(new MouseEvent('click', { bubbles: true })); });
    expect(container.querySelector('[role="menu"][aria-label="更多工具"]')?.textContent).toContain('电脑操控');
  });
});
