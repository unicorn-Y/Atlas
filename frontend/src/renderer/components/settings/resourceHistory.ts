/** Bounded in-memory time-series samples for the resource manager cards. */

export const RESOURCE_HISTORY_LIMIT = 60;

export interface ResourceHistorySample {
  /** Epoch milliseconds when the sample was taken. */
  readonly at: number;
  readonly systemCpu: number | null;
  readonly atlasCpu: number | null;
  readonly memoryShare: number | null;
  readonly processCount: number;
}

export interface NetworkHistorySample {
  readonly at: number;
  readonly recvBytesPerSec: number | null;
  readonly sendBytesPerSec: number | null;
}

/** Append one sample and keep only the newest ``limit`` entries. */
export function appendResourceHistory<T>(
  samples: readonly T[],
  sample: T,
  limit = RESOURCE_HISTORY_LIMIT,
): T[] {
  const bounded = Math.max(1, Math.floor(limit));
  const next = [...samples, sample];
  return next.length > bounded ? next.slice(next.length - bounded) : next;
}

function finite(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

/**
 * SVG polyline coordinates for one series. Null samples carry the previous
 * finite value forward (and leading nulls use the first finite value), so a
 * failed sample leaves a flat segment instead of a hole. Fewer than two finite
 * samples cannot form a line and return an empty string.
 */
export function sparklinePoints(
  values: readonly (number | null)[],
  { width = 100, height = 28, padding = 2 }: { width?: number; height?: number; padding?: number } = {},
): string {
  const finiteValues = values.filter(finite);
  if (finiteValues.length < 2 || values.length < 2) return '';
  let fallback = finiteValues[0];
  const filled = values.map((value) => {
    if (finite(value)) {
      fallback = value;
      return value;
    }
    return fallback;
  });
  const minimum = Math.min(...filled);
  const maximum = Math.max(...filled);
  const spread = maximum - minimum;
  const innerHeight = Math.max(0, height - padding * 2);
  const step = width / (filled.length - 1);
  return filled.map((value, index) => {
    const x = Math.round(index * step * 10) / 10;
    const ratio = spread === 0 ? 0.5 : (value - minimum) / spread;
    const y = Math.round((padding + innerHeight * (1 - ratio)) * 10) / 10;
    return `${x},${y}`;
  }).join(' ');
}

/** Start/end/latest for card captions; null when no sample is usable. */
export function seriesExtent(
  values: readonly (number | null)[],
): { readonly min: number; readonly max: number; readonly latest: number } | null {
  const usable = values.filter(finite);
  if (usable.length === 0) return null;
  return {
    min: Math.min(...usable),
    max: Math.max(...usable),
    latest: usable[usable.length - 1],
  };
}