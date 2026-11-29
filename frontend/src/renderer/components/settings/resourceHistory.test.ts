import { describe, expect, it } from 'vitest';
import {
  RESOURCE_HISTORY_LIMIT, appendResourceHistory, seriesExtent, sparklinePoints,
} from './resourceHistory';

describe('resource history', () => {
  it('keeps samples in order and caps the buffer at the newest entries', () => {
    const samples = Array.from({ length: RESOURCE_HISTORY_LIMIT }, (_, index) => index);
    const next = appendResourceHistory(samples, RESOURCE_HISTORY_LIMIT);
    expect(next).toHaveLength(RESOURCE_HISTORY_LIMIT);
    expect(next[0]).toBe(1);
    expect(next[next.length - 1]).toBe(RESOURCE_HISTORY_LIMIT);
  });

  it('supports a custom bound without mutating the input', () => {
    const samples = [1, 2];
    const next = appendResourceHistory(samples, 3, 2);
    expect(next).toEqual([2, 3]);
    expect(samples).toEqual([1, 2]);
  });

  it('turns numeric series into an SVG polyline with x and y coordinates', () => {
    const points = sparklinePoints([10, 20, 30]);
    const coordinates = points.split(' ').map((pair) => pair.split(',').map(Number));
    expect(coordinates).toHaveLength(3);
    expect(coordinates.map(([x]) => x)).toEqual([0, 50, 100]);
    // A higher value maps to a smaller y coordinate.
    expect(coordinates[0][1]).toBeGreaterThan(coordinates[2][1]);
  });

  it('draws a flat midline for a constant series', () => {
    expect(sparklinePoints([4, 4, 4])).toBe('0,14 50,14 100,14');
  });

  it('carries the previous value through a failed sample and rejects too few points', () => {
    const points = sparklinePoints([5, null, 9]);
    const yValues = points.split(' ').map((pair) => Number(pair.split(',')[1]));
    expect(yValues).toHaveLength(3);
    // The failed sample sits on the first value's row, not at the baseline.
    expect(yValues[0]).toBe(yValues[1]);
    expect(sparklinePoints([])).toBe('');
    expect(sparklinePoints([null, null])).toBe('');
    expect(sparklinePoints([7, null])).toBe('');
  });

  it('reports the min, max and latest finite sample', () => {
    expect(seriesExtent([null, 3, 1, null, 2])).toEqual({ min: 1, max: 3, latest: 2 });
    expect(seriesExtent([null, null])).toBeNull();
  });
});