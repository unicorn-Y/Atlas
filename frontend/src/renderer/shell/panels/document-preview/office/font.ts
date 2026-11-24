/**
 * 缺失字体提示的判定。
 *
 * 浏览器只能可靠回答“这个字体现在是否可用”（`document.fonts.check`）。
 * 常见系统字体直接视为可用，避免误报；未知字体才去问字体集合。
 */

/** 视为一定可用的常见字体（忽略大小写）。 */
export const COMMON_OFFICE_FONTS: ReadonlySet<string> = new Set([
  'arial', 'arial black', 'calibri', 'cambria', 'candara', 'comic sans ms', 'consolas',
  'courier new', 'georgia', 'helvetica', 'lucida console', 'segoe ui', 'tahoma',
  'times new roman', 'trebuchet ms', 'verdana', 'aptos', 'dengxian', 'dengxian light',
  'microsoft yahei', 'microsoft jhenghei', 'simsun', 'nsimsun', 'simhei', 'kaiti', 'fangsong',
  '宋体', '黑体', '微软雅黑', '楷体', '仿宋', '等线',
  'liberation sans', 'liberation serif', 'noto sans', 'noto serif', 'noto sans cjk sc',
  'sans-serif', 'serif', 'monospace', 'system-ui',
]);

/** 字体可用性探针。 */
export type FontAvailability = (family: string) => boolean;

/**
 * 默认探针：优先问 `document.fonts.check`，环境不支持时视为可用（不误报）。
 * @param family - 字体族名。
 */
export function defaultFontAvailability(family: string): boolean {
  const fonts = typeof document === 'undefined' ? undefined : document.fonts;
  if (fonts === undefined || typeof fonts.check !== 'function') return true;
  try { return fonts.check(`12px "${family.replaceAll('"', '')}"`); }
  catch { return true; }
}

/**
 * 找出可能缺失的字体。
 * @param fonts - 文档声明的字体族。
 * @param available - 可用性探针。
 * @returns 去重、排序后的缺失字体；常见字体永不返回。
 */
export function missingOfficeFonts(fonts: readonly string[], available: FontAvailability = defaultFontAvailability): string[] {
  const missing = new Set<string>();
  for (const raw of fonts) {
    const family = raw.trim();
    if (family.length === 0 || family.startsWith('+')) continue;
    const key = family.toLowerCase();
    if (COMMON_OFFICE_FONTS.has(key)) continue;
    if (!available(family)) missing.add(family);
  }
  return [...missing].sort((left, right) => left.localeCompare(right));
}