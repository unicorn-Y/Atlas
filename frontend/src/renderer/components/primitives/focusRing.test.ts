// @vitest-environment happy-dom
import { describe, expect, it } from 'vitest';
import { focusWithoutRing, isEditableTarget, isMobileDevice, isRovingKey, rovingIndex } from './focusRing';

describe('rovingIndex', () => {
  it('wraps arrows in both directions and handles a single item', () => {
    expect(rovingIndex(3, 0, 'ArrowRight')).toBe(1);
    expect(rovingIndex(3, 2, 'ArrowRight')).toBe(0);
    expect(rovingIndex(3, 0, 'ArrowLeft')).toBe(2);
    expect(rovingIndex(3, 0, 'ArrowDown')).toBe(1);
    expect(rovingIndex(1, 0, 'ArrowRight')).toBe(0);
    expect(rovingIndex(0, 0, 'ArrowRight')).toBe(-1);
  });

  it('Home and End pick enabled ends and arrows skip disabled items', () => {
    const enabled = (index: number) => index !== 1;
    expect(rovingIndex(4, 2, 'Home', enabled)).toBe(0);
    expect(rovingIndex(4, 0, 'End', enabled)).toBe(3);
    expect(rovingIndex(4, 0, 'ArrowRight', enabled)).toBe(2);
    expect(rovingIndex(4, 3, 'ArrowRight', enabled)).toBe(0);
    expect(rovingIndex(4, 0, 'ArrowLeft', enabled)).toBe(3);
  });

  it('stays inside the group when every item is disabled or the start is unknown', () => {
    expect(rovingIndex(3, 1, 'ArrowRight', () => false)).toBe(1);
    expect(rovingIndex(3, 9, 'ArrowRight')).toBe(1);
    expect(isRovingKey('Enter')).toBe(false);
    expect(isRovingKey('Home')).toBe(true);
  });
});

describe('focus policy helpers', () => {
  it('marks text-entry surfaces so global shortcuts can leave them alone', () => {
    const input = document.createElement('input');
    const area = document.createElement('textarea');
    const button = document.createElement('button');
    const content = document.createElement('div');
    content.setAttribute('contenteditable', 'true');
    expect(isEditableTarget(input)).toBe(true);
    expect(isEditableTarget(area)).toBe(true);
    expect(isEditableTarget(content)).toBe(true);
    expect(isEditableTarget(button)).toBe(false);
    expect(isEditableTarget(null)).toBe(false);
  });

  it('focusWithoutRing tags programmatic focus and releases the tag on navigation', () => {
    const button = document.createElement('button');
    document.body.append(button);
    focusWithoutRing(button);
    expect(document.activeElement).toBe(button);
    expect(button.hasAttribute('data-dsh-automatic-focus')).toBe(true);
    button.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true }));
    expect(button.hasAttribute('data-dsh-automatic-focus')).toBe(false);
    button.remove();
  });

  it('isMobileDevice is memoized and false for a desktop UA', () => {
    expect(isMobileDevice()).toBe(false);
    expect(isMobileDevice()).toBe(false);
  });
});