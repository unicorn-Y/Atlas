/** 后缀 → highlight.js 语言的推断，以及安全围栏的生成。 */
import { suffixOf } from '../document/suffix';

/**
 * 只有 lowlight common 集合里注册过的语言才会交给 rehype-highlight，
 * 避免它打印 "not registered" 警告；其余源码后缀走纯 `<pre>` 回退。
 */
const LANGUAGE_BY_SUFFIX: Readonly<Record<string, string>> = {
  js: 'javascript', mjs: 'javascript', cjs: 'javascript', jsx: 'javascript',
  ts: 'typescript', tsx: 'typescript', mts: 'typescript', cts: 'typescript',
  json: 'json', jsonc: 'json', json5: 'json',
  py: 'python', pyi: 'python',
  rb: 'ruby', rake: 'ruby', gemspec: 'ruby',
  rs: 'rust',
  go: 'go',
  java: 'java', scala: 'java',
  kt: 'kotlin', kts: 'kotlin',
  cs: 'csharp',
  c: 'c', h: 'c',
  cc: 'cpp', cpp: 'cpp', cxx: 'cpp', hpp: 'cpp', hh: 'cpp', hxx: 'cpp',
  m: 'objectivec', mm: 'objectivec',
  php: 'php',
  swift: 'swift',
  sh: 'bash', bash: 'bash', zsh: 'bash', ksh: 'bash', fish: 'bash',
  lua: 'lua',
  r: 'r',
  pl: 'perl', pm: 'perl',
  sql: 'sql',
  css: 'css', scss: 'scss', sass: 'scss', less: 'less',
  xml: 'xml', xsl: 'xml', xslt: 'xml',
  yml: 'yaml', yaml: 'yaml',
  toml: 'ini',
  graphql: 'graphql', gql: 'graphql',
  diff: 'diff', patch: 'diff',
  mk: 'makefile',
  vb: 'vbnet',
  ino: 'arduino',
  ps1: 'plaintext', bat: 'plaintext', cmd: 'plaintext',
  proto: 'plaintext', tf: 'plaintext', hcl: 'plaintext', nix: 'plaintext',
  ex: 'plaintext', exs: 'plaintext', erl: 'plaintext', hrl: 'plaintext',
  clj: 'plaintext', cljs: 'plaintext', cljc: 'plaintext', elm: 'plaintext',
  fs: 'plaintext', fsx: 'plaintext', dart: 'plaintext', vue: 'xml', svelte: 'xml',
  cmake: 'plaintext', gradle: 'plaintext', groovy: 'plaintext',
  jl: 'plaintext', nim: 'plaintext', zig: 'plaintext', v: 'plaintext', d: 'plaintext',
  hs: 'plaintext', lhs: 'plaintext', ml: 'plaintext', mli: 'plaintext',
  sol: 'plaintext', asm: 'plaintext', s: 'plaintext',
};

/** 可以交给语法高亮的源码后缀（即 {@link languageForPath} 有映射的那些）。 */
export const CODE_EXTENSIONS: readonly string[] = Object.keys(LANGUAGE_BY_SUFFIX);

/**
 * 从路径推断 highlight.js 语言名。
 * @param path - 解码后的文件名或路径。
 * @returns common 集合中的语言名；未识别时为 undefined。
 */
export function languageForPath(path: string): string | undefined {
  return LANGUAGE_BY_SUFFIX[suffixOf(path)];
}

/**
 * 生成比代码中最长反引号串更长的围栏。
 * @param code - 源码文本。
 * @returns 至少三个反引号组成的围栏。
 */
export function fenceFor(code: string): string {
  let longest = 0;
  for (const match of code.matchAll(/`+/gu)) longest = Math.max(longest, match[0].length);
  return '`'.repeat(Math.max(3, longest + 1));
}

/**
 * 把源码包成 Markdown 围栏，交给 react-markdown + rehype-highlight 渲染。
 * @param code - 源码文本。
 * @param language - highlight.js 语言名。
 * @returns 围栏 Markdown；内容里的任意反引号串都不会提前闭合。
 */
export function fencedCode(code: string, language?: string): string {
  const fence = fenceFor(code);
  return `${fence}${language ?? ''}\n${code}\n${fence}`;
}