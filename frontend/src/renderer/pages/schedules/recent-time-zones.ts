/** 最近选择的 IANA 时区，存在浏览器 localStorage。 */

const STORAGE_KEY = 'atlas.schedules.recent-time-zones.v1';
const LIMIT = 5;

function defaults(system: string): readonly string[] {
  return [...new Set([system, 'UTC'])];
}

/**
 * 读取最多 5 个最近时区；首次使用返回“本机时区 + UTC”。
 * @param system 宿主 IANA 时区。
 */
export function loadRecentTimeZones(system: string): readonly string[] {
  if (typeof localStorage === 'undefined') return defaults(system);
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (raw === null) return defaults(system);
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return defaults(system);
    const zones = [...new Set(parsed.filter((value): value is string =>
      typeof value === 'string' && value !== ''))];
    return zones.length === 0 ? defaults(system) : zones.slice(0, LIMIT);
  } catch {
    return defaults(system);
  }
}

/**
 * 把一个时区提升到最近列表首位并持久化；存储不可用时仍返回新列表。
 * @param recent 当前列表（最近在前）。
 * @param zone 要提升的 IANA 时区。
 */
export function rememberTimeZone(recent: readonly string[], zone: string): readonly string[] {
  const next = [zone, ...recent.filter((value) => value !== zone)].slice(0, LIMIT);
  if (typeof localStorage !== 'undefined') {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
    } catch {
      // 隐私模式或配额满不能让编辑器失败。
    }
  }
  return next;
}