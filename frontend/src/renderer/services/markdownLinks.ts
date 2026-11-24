/**
 * Markdown 链接与图片的安全分类。
 *
 * 聊天正文（Streamdown）与文档预览各有自己的渲染管线，但“什么算可点击”必须
 * 只有一套判断。这里给出纯函数版本，供次级 Markdown 渲染器与测试共用：
 *
 * - 外链只接受绝对 HTTP(S)；`mailto:`、相对路径、`#片段` 都退化为纯文本。
 * - `javascript:` / `vbscript:` / `data:` / `blob:` / `file:` 与其他任意协议一律拒绝。
 * - 图片只接受绝对 HTTP(S)，与 DSH markdown 契约一致；损坏的图片由 ImagePreview 兜底。
 */

export type MarkdownLinkKind = 'external' | 'fragment' | 'rejected';

export interface ClassifiedMarkdownLink {
  readonly kind: MarkdownLinkKind;
  /** 规范化后的绝对地址；只有 `external` 才带。 */
  readonly href?: string;
}

interface ParsedDestination {
  /** 去掉可选 title 后的目标。 */
  readonly value: string;
  readonly title?: string;
}

/** Markdown 目标里的可选 title：`https://a/b "标题"`。 */
export function splitMarkdownDestination(raw: string): ParsedDestination {
  const text = raw.trim();
  const match = /^(\S+?)(?:\s+"([^"]*)")?$/.exec(text);
  if (!match) return { value: text };
  return { value: match[1], title: match[2] };
}

function absoluteUrl(value: string): URL | null {
  try {
    const url = new URL(value);
    // 无协议的相对地址在 URL 构造时会抛错；能到这里的一定是绝对地址。
    return url;
  } catch {
    return null;
  }
}

/**
 * 分类一个 Markdown 行内链接目标。
 * @param raw - 括号里的原始目标（可能带 title）。
 * @returns 分类结果；外链带规范化 href。
 */
export function classifyMarkdownLink(raw: string): ClassifiedMarkdownLink {
  const { value } = splitMarkdownDestination(raw);
  if (!value) return { kind: 'rejected' };
  // 片段（脚注、页内锚点）不是绝对地址：按纯文本渲染，避免出现无效的页内链接。
  if (value.startsWith('#')) return { kind: 'fragment' };

  const url = absoluteUrl(value);
  if (!url) return { kind: 'rejected' };
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return { kind: 'rejected' };
  // 带凭据的 URL 不渲染成可点击链接；浏览器也不该把 user:pass 带进地址栏。
  if (url.username || url.password) return { kind: 'rejected' };
  return { kind: 'external', href: url.href };
}

/**
 * 图片地址：只允许绝对 HTTP(S)。
 * @param raw - Markdown 图片目标。
 * @returns 可交给 <img>/ImagePreview 的地址；其他协议返回 null。
 */
export function safeMarkdownImageSource(raw: string): string | null {
  const classified = classifyMarkdownLink(raw);
  return classified.kind === 'external' ? classified.href ?? null : null;
}