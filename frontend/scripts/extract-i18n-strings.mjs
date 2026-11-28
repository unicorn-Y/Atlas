#!/usr/bin/env node
/**
 * Extract hardcoded Chinese copy from the renderer and report locale coverage.
 *
 * Usage:
 *   node scripts/extract-i18n-strings.mjs            # summary + JSON report
 *   node scripts/extract-i18n-strings.mjs --check    # exit 1 when user-visible copy is unwired
 *   node scripts/extract-i18n-strings.mjs --json out.json
 *
 * The report classifies every CJK-bearing literal:
 *   jsx-text   – text between JSX tags (always user visible)
 *   attribute  – aria-label / title / placeholder / alt (always user visible)
 *   toast      – argument of toast/notification/error/status style calls
 *   error      – thrown Error / user-facing error copy
 *   static     – literal inside a label/option/theme style table
 *   literal    – other string literal (reported, not necessarily user visible)
 *   log        – console/logger copy (excluded from UI coverage)
 *
 * Comments are ignored by construction (Babel AST), tests/fixtures and locale
 * catalogs are skipped, and URL / path-only strings are filtered out.
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import parser from '@babel/parser';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(scriptDir, '..');
const rendererRoot = path.join(frontendRoot, 'src/renderer');
const localesDir = path.join(rendererRoot, 'services/locales');

const args = process.argv.slice(2);
const checkMode = args.includes('--check');
const jsonFlag = args.indexOf('--json');
const jsonPath = jsonFlag >= 0 && args[jsonFlag + 1]
  ? path.resolve(process.cwd(), args[jsonFlag + 1])
  : path.join(frontendRoot, 'i18n-extraction.json');

const CJK = /[\u3400-\u9fff]/;
const BARE_SINGLE_CHAR = /^[\u3400-\u9fff]$/;
// Language names stay in their own script in every locale ("日本語", "한국어", …).
const LANGUAGE_ENDONYMS = new Set(['简体中文', '日本語', '한국어', 'Русский', 'English']);
const URL_LIKE = /^(?:https?|wss?|file|data|blob):|^(?:\.{0,2}\/|\/)[^\s]*$|^[\w.-]+\.(?:css|json|md|png|jpe?g|svg|gif|webp|woff2?|ttf)$/i;

const VISIBLE_ATTRIBUTES = new Set(['aria-label', 'title', 'placeholder', 'alt', 'aria-description', 'label', 'description', 'hint']);
const VISIBLE_CALLS = /(?:^|\.)(?:toast|notify|notification|alert|announce|speak|copy|set(?:Toast|Error|Notice|Message|Status|Hint|Label|Title|Description|Warning|Banner|Feedback))|showToast|onToast|showError|reportError|fail(?:ed)?|failure|detailMessage|copyText|warnUser|confirm/i;
const LOG_CALLS = /^(?:console|logger|log|debugLog|traceLog)\.|^(?:log|debug|warn|error|info)$/i;
const STATIC_TABLE_NAME = /(?:LABELS?|OPTIONS?|TABS?|THEMES?|CATEGOR(?:Y|IES)|COLORS?|STEPS?|PRESETS?|CHOICES?|MENU|TITLES?|HINTS?|DESCRIPTIONS?|COPY|TEXT|WORDS|PHRASES|SUGGESTIONS?|COMMANDS?|STATUS|MODES?|KINDS?|TYPES?|SECTIONS?|FIELDS?|ROLES?|LEVELS?|EVENTS?|PRIORIT(?:Y|IES)|SORTS?|FILTERS?|ACTIONS?|SHORTCUTS?|PROVIDERS?|MODELS?|AGENTS?|SKILLS?)$/;

const files = [];
function collect(directory) {
  for (const entry of fs.readdirSync(directory, { withFileTypes: true })) {
    const absolute = path.join(directory, entry.name);
    if (entry.isDirectory()) {
      if (['node_modules', '__snapshots__', '__fixtures__', 'locales'].includes(entry.name)) continue;
      collect(absolute);
      continue;
    }
    if (!/\.(?:ts|tsx)$/.test(entry.name)) continue;
    if (/\.(?:test|spec)\.(?:ts|tsx)$/.test(entry.name)) continue;
    if (/\.d\.ts$/.test(entry.name)) continue;
    files.push(absolute);
  }
}
collect(rendererRoot);

function hasCJK(value) {
  return CJK.test(value);
}

function normalize(value) {
  return value.replace(/\s+/g, ' ').trim();
}

function isUrlLike(value) {
  return URL_LIKE.test(value.trim());
}

function nodeText(node) {
  if (node.type === 'StringLiteral') return node.value;
  if (node.type === 'TemplateLiteral') {
    return node.quasis.map((quasi, index) => {
      const raw = quasi.value.cooked ?? quasi.value.raw;
      return index < node.expressions.length ? `${raw}__U26_SLOT_${index}__` : raw;
    }).join('');
  }
  return '';
}

function calleeName(node) {
  if (!node) return '';
  if (node.type === 'Identifier') return node.name;
  if (node.type === 'MemberExpression') {
    const object = calleeName(node.object);
    const property = node.computed ? '' : calleeName(node.property);
    return object && property ? `${object}.${property}` : object || property;
  }
  return '';
}

function ancestors(node, parents) {
  return parents;
}

function findAncestor(parents, type, predicate) {
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const parent = parents[index];
    if (parent.type === type && (!predicate || predicate(parent))) return parent;
  }
  return undefined;
}

function isWired(node, parents) {
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const parent = parents[index];
    if (parent.type !== 'CallExpression') continue;
    const name = calleeName(parent.callee);
    if (name === 't' || name === 'tr' || name === 'tn' || name === 'tnf' || name === 'tx' || name === 'useLocaleText' || name === 'localizeTable') return true;
    if (name.endsWith('.t') || name.endsWith('.tn')) return true;
    // Stop at an enclosing user-visible sink: t() must be an ancestor between
    // the literal and the sink for the occurrence to count as wired.
    if (VISIBLE_CALLS.test(name)) break;
  }
  return false;
}

function classify(node, parents) {
  const parent = parents[parents.length - 1];
  if (parent?.type === 'JSXAttribute') return 'attribute';
  if (parent?.type === 'JSXExpressionContainer' && parents[parents.length - 2]?.type === 'JSXAttribute') return 'attribute';

  // Direct argument of t()/tn()/tnf()/tx(): already wired user copy.
  let directCall;
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const ancestor = parents[index];
    if (ancestor.type === 'CallExpression') {
      if (ancestor.arguments.includes(node)) {
        const name = calleeName(ancestor.callee);
        if (name === 'localizeTable') return 'static';
        if (name === 't' || name === 'tr' || name === 'tn' || name === 'tnf' || name === 'tx' || name.endsWith('.t') || name.endsWith('.tn')) {
          directCall = ancestor;
        }
      }
      break;
    }
  }
  if (directCall) return 'wired';

  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const ancestor = parents[index];
    if (ancestor.type === 'CallExpression') {
      const name = calleeName(ancestor.callee);
      if (LOG_CALLS.test(name)) return 'log';
      if (VISIBLE_CALLS.test(name)) return 'toast';
    }
    if (ancestor.type === 'NewExpression' && calleeName(ancestor.callee) === 'Error') return 'error';
    if (ancestor.type === 'ThrowStatement') return 'error';
    if (ancestor.type === 'VariableDeclarator') {
      const name = calleeName(ancestor.id);
      if (STATIC_TABLE_NAME.test(name)) return 'static';
    }
    if (ancestor.type === 'ObjectProperty' && !ancestor.computed) {
      const key = ancestor.key?.type === 'Identifier' ? ancestor.key.name : ancestor.key?.value;
      if (typeof key === 'string' && /^(?:label|title|description|hint|message|placeholder|text|ariaLabel|confirmText|cancelText|emptyText|detail|body|header|subtitle|tooltip)$/i.test(key)) {
        return 'static';
      }
    }
  }
  return 'literal';
}

function slugify(value) {
  return value
    .toLowerCase()
    .replace(/&/g, ' and ')
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .split('-')
    .filter(Boolean)
    .slice(0, 8)
    .join('-');
}

function loadCatalog(file) {
  const source = fs.readFileSync(file, 'utf8');
  const messages = {};
  const ast = parser.parse(source, { sourceType: 'module', plugins: ['typescript'] });
  for (const statement of ast.program.body) {
    if (statement.type !== 'ExportNamedDeclaration' || !statement.declaration) continue;
    const declaration = statement.declaration;
    if (declaration.type !== 'VariableDeclaration') continue;
    for (const declarator of declaration.declarations) {
      if (declarator.id.type !== 'Identifier' || declarator.id.name !== 'messages' || !declarator.init) continue;
      if (declarator.init.type !== 'ObjectExpression') continue;
      for (const property of declarator.init.properties) {
        if (property.type !== 'ObjectProperty' || property.computed) continue;
        const key = property.key.type === 'Identifier' ? property.key.name : property.key.value;
        const value = property.value.type === 'StringLiteral' ? property.value.value : undefined;
        if (typeof key === 'string' && typeof value === 'string') messages[key] = value;
      }
    }
  }
  return messages;
}

const locales = {};
for (const name of ['zh-CN', 'en-US', 'ja-JP', 'ko-KR', 'ru-RU']) {
  const file = path.join(localesDir, `${name}.ts`);
  locales[name] = fs.existsSync(file) ? loadCatalog(file) : {};
}

const occurrences = [];
const texts = new Map(); // normalized text -> { first, files:Set }
const keyRegistry = new Map();

for (const file of files) {
  const relative = path.relative(rendererRoot, file).split(path.sep).join('/');
  const source = fs.readFileSync(file, 'utf8');
  let ast;
  try {
    ast = parser.parse(source, {
      sourceType: 'unambiguous',
      plugins: ['typescript', 'jsx', 'decorators-legacy'],
      errorRecovery: true,
    });
  } catch (error) {
    console.error(`parse failed: ${relative}: ${error.message}`);
    continue;
  }

  const stack = [];
  function visit(node, parents) {
    if (!node || typeof node.type !== 'string') return;
    if (node.type === 'JSXText') {
      const text = normalize(node.value);
      if (hasCJK(text) && !BARE_SINGLE_CHAR.test(text) && !LANGUAGE_ENDONYMS.has(text)) {
        record(node, 'jsx-text', text, parents);
      }
    } else if (node.type === 'StringLiteral') {
      const text = normalize(node.value);
      if (hasCJK(text) && !isUrlLike(text) && !BARE_SINGLE_CHAR.test(text) && !LANGUAGE_ENDONYMS.has(text)) {
        record(node, classify(node, parents), text, parents);
      }
    } else if (node.type === 'TemplateLiteral') {
      const text = normalize(nodeText(node));
      if (hasCJK(text) && !isUrlLike(text)) {
        record(node, classify(node, parents), text, parents);
      }
    }
    const keys = Object.keys(node).filter((key) => !['loc', 'start', 'end', 'extra', 'leadingComments', 'trailingComments', 'innerComments', 'comments', 'errors'].includes(key));
    for (const key of keys) {
      const child = node[key];
      if (Array.isArray(child)) {
        for (const item of child) {
          if (item && typeof item.type === 'string') {
            parents.push(node);
            visit(item, parents);
            parents.pop();
          }
        }
      } else if (child && typeof child.type === 'string') {
        parents.push(node);
        visit(child, parents);
        parents.pop();
      }
    }
  }

  function record(node, kind, text, parents) {
    const line = node.loc?.start.line ?? 0;
    const column = (node.loc?.start.column ?? 0) + 1;
    const wired = isWired(node, parents);
    const recordId = `${relative}:${line}:${column}`;
    if (!texts.has(text)) texts.set(text, { first: recordId, files: new Set() });
    texts.get(text).files.add(relative);
    occurrences.push({ id: recordId, file: relative, line, column, kind, text, wired });
  }

  visit(ast.program, stack);
}

// Stable, readable key per (file, text): <area>.<FileStem>.<english-slug|copy-N>
const usedKeys = new Set();
for (const occurrence of occurrences.sort((a, b) => a.file.localeCompare(b.file) || a.line - b.line || a.column - b.column)) {
  const fileKey = `${occurrence.file}\u0000${occurrence.text}`;
  if (keyRegistry.has(fileKey)) {
    occurrence.key = keyRegistry.get(fileKey);
    continue;
  }
  const segments = occurrence.file.replace(/\.(?:tsx?|ts)$/, '').split('/').filter(Boolean);
  const fileStem = segments.pop() ?? 'renderer';
  const area = segments.join('.') || 'renderer';
  const english = locales['en-US'][occurrence.text];
  const slug = english ? slugify(english) : '';
  let base = `${area}.${fileStem}.${slug || `copy-${occurrence.kind}`}`;
  let key = base;
  let suffix = 2;
  while (usedKeys.has(key)) key = `${base}-${suffix++}`;
  usedKeys.add(key);
  keyRegistry.set(fileKey, key);
  occurrence.key = key;
}

const uniqueTexts = [...texts.keys()];
const coverageFor = (locale) => uniqueTexts.filter((text) => locales[locale][text] !== undefined).length;

const byKind = {};
const byFile = new Map();
for (const occurrence of occurrences) {
  const bucket = byKind[occurrence.kind] ??= { occurrences: 0, unique: new Set(), wired: 0 };
  bucket.occurrences += 1;
  bucket.unique.add(occurrence.text);
  if (occurrence.wired) bucket.wired += 1;
  const file = byFile.get(occurrence.file) ?? { occurrences: 0, unique: new Set(), kinds: {} };
  file.occurrences += 1;
  file.unique.add(occurrence.text);
  file.kinds[occurrence.kind] = (file.kinds[occurrence.kind] ?? 0) + 1;
  byFile.set(occurrence.file, file);
}

const userVisibleKinds = new Set(['wired', 'jsx-text', 'attribute', 'toast', 'error', 'static']);
const userVisible = occurrences.filter((occurrence) => userVisibleKinds.has(occurrence.kind));
const userVisibleUnique = [...new Set(userVisible.map((occurrence) => occurrence.text))];
const unwired = userVisible.filter((occurrence) => !occurrence.wired);

const report = {
  generatedAt: new Date().toISOString(),
  rendererRoot: path.relative(frontendRoot, rendererRoot).split(path.sep).join('/'),
  filesScanned: files.length,
  filesWithChinese: byFile.size,
  occurrenceCount: occurrences.length,
  uniqueTexts: uniqueTexts.length,
  userVisible: {
    occurrences: userVisible.length,
    unique: userVisibleUnique.length,
    wiredOccurrences: userVisible.length - unwired.length,
    wiredUnique: userVisibleUnique.filter((text) => {
      const rows = userVisible.filter((occurrence) => occurrence.text === text);
      return rows.every((row) => row.wired);
    }).length,
  },
  kinds: Object.fromEntries(Object.entries(byKind).map(([kind, bucket]) => [kind, {
    occurrences: bucket.occurrences,
    unique: bucket.unique.size,
    wiredOccurrences: bucket.wired,
  }])),
  localeCoverage: {
    'zh-CN': coverageFor('zh-CN'),
    'en-US': coverageFor('en-US'),
    'ja-JP': coverageFor('ja-JP'),
    'ko-KR': coverageFor('ko-KR'),
    'ru-RU': coverageFor('ru-RU'),
    totalUniqueTexts: uniqueTexts.length,
  },
  topFiles: [...byFile.entries()]
    .sort((a, b) => b[1].occurrences - a[1].occurrences)
    .slice(0, 40)
    .map(([file, data]) => ({ file, occurrences: data.occurrences, unique: data.unique.size, kinds: data.kinds })),
  occurrences: occurrences.map((occurrence) => ({
    ...occurrence,
    en: locales['en-US'][occurrence.text] ?? null,
    ja: locales['ja-JP'][occurrence.text] ?? null,
    ko: locales['ko-KR'][occurrence.text] ?? null,
    ru: locales['ru-RU'][occurrence.text] ?? null,
  })),
};

fs.writeFileSync(jsonPath, `${JSON.stringify(report, null, 2)}\n`, 'utf8');

console.log(`I18N EXTRACTION`);
console.log(`  files scanned: ${report.filesScanned} (${report.filesWithChinese} with Chinese)`);
console.log(`  occurrences: ${report.occurrenceCount}; unique strings: ${report.uniqueTexts}`);
console.log(`  user-visible: ${report.userVisible.occurrences} occurrences / ${report.userVisible.unique} unique; wired ${report.userVisible.wiredOccurrences} occurrences`);
for (const [kind, bucket] of Object.entries(report.kinds)) {
  console.log(`    ${kind.padEnd(10)} ${String(bucket.occurrences).padStart(6)} occ  ${String(bucket.unique).padStart(5)} unique  wired ${bucket.wiredOccurrences}`);
}
console.log(`  locale coverage (unique strings found in catalog):`);
for (const [locale, count] of Object.entries(report.localeCoverage)) {
  if (locale === 'totalUniqueTexts') continue;
  console.log(`    ${locale}: ${count}/${report.localeCoverage.totalUniqueTexts}`);
}
console.log(`  top files:`);
for (const row of report.topFiles.slice(0, 15)) {
  console.log(`    ${String(row.occurrences).padStart(5)}  ${row.file}`);
}
console.log(`  report: ${path.relative(process.cwd(), jsonPath)}`);

if (checkMode && unwired.length > 0) {
  console.error(`\nI18N CHECK FAIL: ${unwired.length} user-visible Chinese occurrences are not wrapped in t()/tn()/useLocaleText`);
  for (const occurrence of unwired.slice(0, 80)) {
    console.error(`- ${occurrence.file}:${occurrence.line} [${occurrence.kind}] ${JSON.stringify(occurrence.text)}`);
  }
  process.exit(1);
}
if (checkMode) console.log('\nI18N CHECK PASS: all extracted user-visible Chinese copy is wired.');
