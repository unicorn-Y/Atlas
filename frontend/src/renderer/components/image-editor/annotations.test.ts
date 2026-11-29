import { describe, expect, it, vi } from 'vitest';
import {
  beginBox, beginPen, drawAnnotations, extendBox, extendPen, isDegenerate,
  shapeInRect, textShape,
} from './annotations';

function fakeContext() {
  return {
    save: vi.fn(), restore: vi.fn(), beginPath: vi.fn(), moveTo: vi.fn(),
    lineTo: vi.fn(), stroke: vi.fn(), fill: vi.fn(), rect: vi.fn(), ellipse: vi.fn(),
    closePath: vi.fn(), fillText: vi.fn(), strokeText: vi.fn(),
    set strokeStyle(_value: string) {}, set fillStyle(_value: string) {},
    set lineCap(_value: string) {}, set lineJoin(_value: string) {},
    set lineWidth(_value: number) {}, set font(_value: string) {}, set textBaseline(_value: string) {},
  };
}

describe('image annotation model', () => {
  it('keeps pen points and rejects a one-point stroke', () => {
    const pen = beginPen({ x: 1, y: 2 }, '#f00', 4);
    expect(isDegenerate(pen)).toBe(true);
    const extended = extendPen(pen, { x: 5, y: 6 });
    expect(extended.points).toHaveLength(2);
    expect(isDegenerate(extended)).toBe(false);
  });

  it('rejects a click-only rectangle but keeps a dragged box', () => {
    const box = beginBox('rect', { x: 10, y: 10 }, '#0f0', 3);
    expect(isDegenerate(box)).toBe(true);
    expect(isDegenerate(extendBox(box, { x: 40, y: 50 }))).toBe(false);
  });

  it('draws every tool with the expected path primitives', () => {
    const context = fakeContext();
    const shapes = [
      extendPen(beginPen({ x: 0, y: 0 }, '#f00', 2), { x: 8, y: 8 }),
      extendBox(beginBox('rect', { x: 1, y: 1 }, '#0f0', 2), { x: 20, y: 20 }),
      extendBox(beginBox('ellipse', { x: 1, y: 1 }, '#00f', 2), { x: 20, y: 20 }),
      extendBox(beginBox('arrow', { x: 1, y: 1 }, '#ff0', 2), { x: 40, y: 40 }),
      textShape({ x: 4, y: 4 }, 'hello', '#fff', 18),
    ];
    drawAnnotations(context as unknown as CanvasRenderingContext2D, shapes);
    expect(context.stroke).toHaveBeenCalled();
    expect(context.rect).toHaveBeenCalled();
    expect(context.ellipse).toHaveBeenCalled();
    expect(context.fillText).toHaveBeenCalledWith('hello', 4, 4);
    expect(context.save).toHaveBeenCalledTimes(shapes.length);
    expect(context.restore).toHaveBeenCalledTimes(shapes.length);
  });

  it('hit-tests shapes inside a selection rectangle', () => {
    const pen = extendPen(beginPen({ x: 10, y: 10 }, '#f00', 2), { x: 30, y: 30 });
    expect(shapeInRect(pen, { x: 5, y: 5 }, { x: 20, y: 20 })).toBe(true);
    expect(shapeInRect(pen, { x: 40, y: 40 }, { x: 60, y: 60 })).toBe(false);
    const text = textShape({ x: 50, y: 50 }, 'x', '#fff', 16);
    expect(shapeInRect(text, { x: 45, y: 45 }, { x: 60, y: 60 })).toBe(true);
  });
});