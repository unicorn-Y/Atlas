// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import ImagePreview from './ImagePreview';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const PNG = 'data:image/png;base64,iVBORw0KGgo=';

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  document.body.innerHTML = '';
});

describe('ImagePreview annotation entry', () => {
  it('opens the preview and exposes the annotation editor', async () => {
    await act(async () => {
      root.render(<ImagePreview src={PNG} alt="chart" onAttachAnnotatedImage={() => true} />);
    });
    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label^="放大图片"]');
    expect(trigger).not.toBeNull();
    await act(async () => { trigger!.click(); });
    const annotate = document.querySelector<HTMLButtonElement>('button[aria-label="批注图片"]');
    expect(annotate).not.toBeNull();
    await act(async () => { annotate!.click(); });
    expect(document.querySelector('[role="dialog"][aria-label="图片批注编辑"]')).not.toBeNull();
  });

  it('keeps the direct add-to-composer action', async () => {
    await act(async () => {
      root.render(<ImagePreview src={PNG} onAttachAnnotatedImage={() => true} />);
    });
    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label^="放大图片"]');
    await act(async () => { trigger!.click(); });
    expect(document.querySelector('button[aria-label="将图片添加到输入框"]')).not.toBeNull();
  });
});