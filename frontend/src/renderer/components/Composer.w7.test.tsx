// @vitest-environment happy-dom
import { useState } from 'react';
import { act } from 'react-dom/test-utils';
import { createRoot, type Root } from 'react-dom/client';
import { Simulate } from 'react-dom/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Composer, { findWorkspaceFileMentions, type MentionItem, type SlashCommand } from './Composer';
import { TooltipProvider } from '../ui/Tooltip';
import { backend } from '../store/useAtlasStore';
import { api } from '../services/api';

vi.mock('../services/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../services/api')>()),
  api: vi.fn(async () => ({})),
}));
vi.mock('./settings/ExpertModePanel', () => ({
  useExpertMode: () => [false, vi.fn()],
  ExpertModeToggle: () => null,
}));

const files: MentionItem[] = [
  { kind: 'file', id: 'src/components/App.tsx', label: 'App.tsx', hint: 'src/components/App.tsx' },
  { kind: 'file', id: 'src/services/main.ts', label: 'main.ts', hint: 'src/services/main.ts' },
];
const commands: SlashCommand[] = [
  { id: 'new', label: '/new', run: vi.fn() },
  { id: 'export', label: '/export', run: vi.fn() },
];

let container: HTMLDivElement;
let root: Root;

function Harness({ findMentions, onAdd, onCommand, workspaceRoot }: {
  findMentions?: (trigger: '@' | '#', query: string) => Promise<MentionItem[]>;
  onAdd: (item: MentionItem) => void;
  onCommand?: (label: string) => void;
  workspaceRoot?: string;
}) {
  const [value, setValue] = useState('');
  return <Composer value={value} onChange={setValue} onSubmit={vi.fn()} placeholder="Message"
    attachments={[]} onRemoveAttachment={vi.fn()} onPickImages={vi.fn()} listening={false} onToggleMic={vi.fn()}
    models={[]} model="test" onSelectModel={vi.fn()} onManageModels={vi.fn()} status=""
    findMentions={findMentions} workspaceRoot={workspaceRoot} mentions={[]} onAddMention={onAdd}
    commands={commands.map((command) => ({ ...command, run: () => onCommand?.(command.label) }))} />;
}

function render(findMentions: ((trigger: '@' | '#', query: string) => Promise<MentionItem[]>) | undefined, onAdd: (item: MentionItem) => void, onCommand?: (label: string) => void, workspaceRoot?: string) {
  act(() => {
    root.render(<TooltipProvider><Harness findMentions={findMentions} onAdd={onAdd} onCommand={onCommand} workspaceRoot={workspaceRoot} /></TooltipProvider>);
  });
  return container.querySelector('textarea')!;
}

const typeText = (textarea: HTMLTextAreaElement, value: string) => {
  const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!;
  setter.call(textarea, value);
  act(() => { Simulate.change(textarea, { target: { value } as unknown as EventTarget }); });
};

const keyDown = (textarea: HTMLTextAreaElement, key: string) => {
  act(() => { Simulate.keyDown(textarea, { key }); });
};

const settle = async () => {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 160)); });
};

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  vi.mocked(api).mockResolvedValue({});
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('Composer @file completion', () => {
  it('loads workspace files, moves with arrow keys, and inserts the selected file on Enter', async () => {
    const added: MentionItem[] = [];
    const finder = vi.fn(async () => files);
    const textarea = render(finder, (item) => added.push(item));

    typeText(textarea, '@sr');
    await settle();
    expect(finder).toHaveBeenCalledWith('@', 'sr', expect.objectContaining({ aborted: false }));
    const listbox = container.querySelector('[role="listbox"]')!;
    expect(listbox).toBeTruthy();
    expect(listbox.querySelectorAll('[role="option"]')).toHaveLength(2);

    keyDown(textarea, 'ArrowDown');
    expect(container.querySelectorAll('[role="option"]')[1].getAttribute('aria-selected')).toBe('true');
    keyDown(textarea, 'Enter');

    expect(added).toEqual([files[1]]);
    expect(textarea.value).toBe('');
  });

  it('accepts the highlighted file with Tab and cancels the popup with Escape without deleting the draft', async () => {
    const added: MentionItem[] = [];
    const textarea = render(vi.fn(async () => files), (item) => added.push(item));

    typeText(textarea, '@src');
    await settle();
    keyDown(textarea, 'Tab');
    expect(added).toEqual([files[0]]);
    expect(textarea.value).toBe('');

    typeText(textarea, '@src/m');
    await settle();
    expect(container.querySelector('[role="listbox"]')).toBeTruthy();
    keyDown(textarea, 'Escape');
    expect(container.querySelector('[role="listbox"]')).toBeNull();
    expect(textarea.value).toBe('@src/m');
  });

  it('fills a bare @ with real workspace files when the host finder only returns conversations', async () => {
    vi.mocked(api).mockImplementation(async (_base, path) => path.startsWith('/api/workspace/tree')
      ? { entries: [{ name: 'README.md', path: 'README.md', type: 'file' }] }
      : {});
    const host = vi.fn(async (): Promise<MentionItem[]> => [{ kind: 'conversation', id: 'conv-1', label: '设计讨论' }]);
    const textarea = render(host, vi.fn(), undefined, 'D:/work');
    typeText(textarea, '@');
    await settle();
    expect(host).toHaveBeenCalledWith('@', '', expect.objectContaining({ aborted: false }));
    const options = Array.from(container.querySelectorAll('[role="option"]'));
    expect(options).toHaveLength(2);
    expect(options[0].textContent).toContain('README.md');
    expect(options[1].textContent).toContain('设计讨论');
  });

  it('fills a bare @ from the real workspace tree endpoint and deduplicates search hits', async () => {
    vi.mocked(api).mockResolvedValueOnce({ entries: [
      { name: 'README.md', path: 'README.md', type: 'file' },
      { name: 'src', path: 'src', type: 'dir' },
      { name: 'package.json', path: 'package.json', type: 'file' },
    ] });
    expect(await findWorkspaceFileMentions('D:/work', '')).toEqual([
      { kind: 'file', id: 'README.md', label: 'README.md', hint: 'README.md' },
      { kind: 'file', id: 'package.json', label: 'package.json', hint: 'package.json' },
    ]);
    expect(api).toHaveBeenCalledWith(expect.any(String), '/api/workspace/tree?root=D%3A%2Fwork&path=', { signal: undefined });

    vi.spyOn(backend, 'searchWorkspace').mockResolvedValue([
      { path: 'src/app.ts', name: 'app.ts', type: 'file' },
      { path: 'src/app.ts', name: 'app.ts', type: 'file' },
    ]);
    expect(await findWorkspaceFileMentions('D:/work', 'app')).toEqual([
      { kind: 'file', id: 'src/app.ts', label: 'app.ts', hint: 'src/app.ts' },
    ]);
  });
});

describe('Composer slash command menu', () => {
  it('navigates commands with arrow keys and completes the selected command with Tab', () => {
    const textarea = render(vi.fn(async () => []), vi.fn(), vi.fn());
    typeText(textarea, '/');
    expect(container.querySelectorAll('[role="option"]')).toHaveLength(2);

    keyDown(textarea, 'ArrowDown');
    expect(container.querySelectorAll('[role="option"]')[1].getAttribute('aria-selected')).toBe('true');
    keyDown(textarea, 'Tab');
    expect(textarea.value).toBe('/export');
  });

  it('runs the highlighted command on Enter and closes the menu on Escape without clearing the draft', () => {
    const command = vi.fn();
    const textarea = render(vi.fn(async () => []), vi.fn(), command);
    typeText(textarea, '/ex');
    keyDown(textarea, 'Enter');
    expect(command).toHaveBeenCalledWith('/export');
    expect(textarea.value).toBe('');

    typeText(textarea, '/');
    expect(container.querySelector('[role="listbox"]')).toBeTruthy();
    keyDown(textarea, 'Escape');
    expect(container.querySelector('[role="listbox"]')).toBeNull();
    expect(textarea.value).toBe('/');
  });
});