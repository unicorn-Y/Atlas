// @vitest-environment happy-dom
import { act } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import WhiteboardPane from './WhiteboardPane';
import { createWhiteboardStroke } from './whiteboardModel';
import { useWhiteboardStore } from './whiteboardStore';
import { cleanup, click, mount, press } from '../primitives/testUtils';

const WS = 'C:\\work';
const fakeContext = {
  save: vi.fn(), restore: vi.fn(), setTransform: vi.fn(), clearRect: vi.fn(), fillRect: vi.fn(),
  beginPath: vi.fn(), arc: vi.fn(), fill: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), stroke: vi.fn(),
  strokeStyle: '', fillStyle: '', lineWidth: 1, lineCap: '', lineJoin: '', globalCompositeOperation: '',
};

function seedBoard(withStroke = true) {
  useWhiteboardStore.setState({ workspaces: {} });
  localStorage.clear();
  const board = useWhiteboardStore.getState().createBoard({ workspacePath: WS, defaultNamePrefix: '白板' });
  if (withStroke) {
    useWhiteboardStore.getState().addStroke({
      workspacePath: WS,
      boardId: board.id,
      stroke: createWhiteboardStroke({ tool: 'pen', color: '#111827', width: 5, points: [{ x: 10, y: 10 }, { x: 20, y: 20 }] }),
    });
  }
  return board;
}

function button(container: HTMLElement, label: string): HTMLButtonElement {
  const found = Array.from(container.querySelectorAll('button')).find((item) => item.getAttribute('aria-label') === label || item.title === label);
  if (!found) throw new Error(`button not found: ${label}`);
  return found as HTMLButtonElement;
}

beforeEach(() => {
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(fakeContext as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toDataURL').mockReturnValue('data:image/png;base64,' + 'A'.repeat(1200));
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); });

describe('WhiteboardPane', () => {
  it('renders the saved board with its name and stroke count', () => {
    const board = seedBoard();
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
    const name = container.querySelector('input[aria-label="白板名称"]') as HTMLInputElement;
    expect(name.value).toBe('白板 1');
    expect(container.textContent).toContain('1 笔');
    expect(container.querySelector('canvas')?.getAttribute('aria-label')).toBe('白板画布');
  });

  it('renames through the name field and clears the drawing', () => {
    const board = seedBoard();
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
    const name = container.querySelector('input[aria-label="白板名称"]') as HTMLInputElement;
    act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(name, '架构草图');
      name.dispatchEvent(new Event('input', { bubbles: true }));
    });
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.name).toBe('架构草图');

    click(button(container, '清空白板'));
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toEqual([]);
  });

  it('undoes and redoes strokes from the toolbar', () => {
    const board = seedBoard();
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
    click(button(container, '撤销'));
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(0);
    click(button(container, '重做'));
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(1);
  });

  it('adds a keyboard mark when Space is pressed on the canvas', () => {
    const board = seedBoard(false);
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
    const canvas = container.querySelector('canvas') as HTMLCanvasElement;
    press(canvas, 'ArrowRight');
    press(canvas, ' ');
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(1);
  });

  it('attaches the PNG through the host callback', async () => {
    const board = seedBoard();
    const onAttachImage = vi.fn((_dataUrl: string, _board: unknown) => true);
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} onAttachImage={onAttachImage} />);
    click(button(container, '附加到消息'));
    await act(async () => { await Promise.resolve(); });
    expect(onAttachImage).toHaveBeenCalledTimes(1);
    expect(onAttachImage.mock.calls[0][0]).toMatch(/^data:image\/png;base64,/);
    expect(container.textContent).toContain('白板已作为图片附加到当前消息');
  });

  it('reports a rejected attachment without losing the drawing', async () => {
    const board = seedBoard();
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} onAttachImage={() => false} />);
    click(button(container, '附加到消息'));
    await act(async () => { await Promise.resolve(); });
    expect(container.textContent).toContain('白板没有附加');
    expect(useWhiteboardStore.getState().getBoard({ workspacePath: WS, boardId: board.id })?.strokes).toHaveLength(1);
  });

  it('dispatches the attach event for the App image pipeline when no callback is given', async () => {
    const board = seedBoard();
    const handler = vi.fn((event: Event) => event.preventDefault());
    window.addEventListener('atlas:whiteboard-attach', handler);
    try {
      const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
      click(button(container, '附加到消息'));
      await act(async () => { await Promise.resolve(); });
      expect(handler).toHaveBeenCalledTimes(1);
      const detail = (handler.mock.calls[0][0] as CustomEvent<{ dataUrl: string; boardId: string }>).detail;
      expect(detail.boardId).toBe(board.id);
      expect(detail.dataUrl).toMatch(/^data:image\/png;base64,/);
      expect(container.textContent).toContain('白板已作为图片附加到当前消息');
    } finally {
      window.removeEventListener('atlas:whiteboard-attach', handler);
    }
  });

  it('exports the board as PNG', () => {
    const board = seedBoard();
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined);
    const { container } = mount(<WhiteboardPane workspacePath={WS} boardId={board.id} />);
    click(button(container, '导出 PNG'));
    expect(HTMLCanvasElement.prototype.toDataURL).toHaveBeenCalled();
    expect(anchorClick).toHaveBeenCalled();
  });
});
