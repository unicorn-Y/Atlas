#!/usr/bin/env node
/**
 * Fill the renderer locale catalogs from the extraction report.
 *
 * Source of truth: Chinese source copy. English is used as a pivot for
 * ja/ko/ru when an en-US translation already exists (context is usually
 * clearer), otherwise the Chinese source is translated directly.
 *
 * Usage: node scripts/sync-i18n-catalogs.mjs [--dry-run]
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import parser from '@babel/parser';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(scriptDir, '..');
const localesDir = path.join(frontendRoot, 'src/renderer/services/locales');
const reportPath = path.join(frontendRoot, 'i18n-extraction.json');
const dryRun = process.argv.includes('--dry-run');

const report = JSON.parse(fs.readFileSync(reportPath, 'utf8'));
const userVisibleKinds = new Set(['wired', 'jsx-text', 'attribute', 'toast', 'error', 'static']);
const targetTexts = [...new Set(report.occurrences.filter((row) => userVisibleKinds.has(row.kind)).map((row) => row.text))];
// Keep every existing English key so older panels do not regress.
const existingEnglish = new Set(Object.keys(loadCatalog('en-US')));
for (const text of existingEnglish) targetTexts.push(text);
const uniqueTargets = [...new Set(targetTexts)].filter((text) => /[\u3400-\u9fff]/.test(text));

function loadCatalog(locale) {
  const file = path.join(localesDir, `${locale}.ts`);
  const source = fs.readFileSync(file, 'utf8');
  const messages = {};
  const ast = parser.parse(source, { sourceType: 'module', plugins: ['typescript'] });
  for (const statement of ast.program.body) {
    if (statement.type !== 'ExportNamedDeclaration' || statement.declaration?.type !== 'VariableDeclaration') continue;
    for (const declarator of statement.declaration.declarations) {
      if (declarator.id.type !== 'Identifier' || declarator.id.name !== 'messages' || !declarator.init || declarator.init.type !== 'ObjectExpression') continue;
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

const catalogs = {
  'zh-CN': loadCatalog('zh-CN'),
  'en-US': loadCatalog('en-US'),
  'ja-JP': loadCatalog('ja-JP'),
  'ko-KR': loadCatalog('ko-KR'),
  'ru-RU': loadCatalog('ru-RU'),
};

const pending = {};
for (const locale of ['en-US', 'ja-JP', 'ko-KR', 'ru-RU']) {
  pending[locale] = uniqueTargets.filter((text) => catalogs[locale][text] === undefined);
}
for (const text of uniqueTargets) {
  if (catalogs['zh-CN'][text] === undefined) catalogs['zh-CN'][text] = text;
}

const BASE = 'https://translate.googleapis.com/translate_a/single?client=dict-chrome-ex&dt=t';
const SEP = '\n@@@\n';

function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }

async function translateBatch(texts, sourceLocale, targetLocale) {
  const joined = texts.join(SEP);
  const url = `${BASE}&sl=${encodeURIComponent(sourceLocale)}&tl=${encodeURIComponent(targetLocale)}&q=${encodeURIComponent(joined)}`;
  for (let attempt = 0; attempt < 4; attempt += 1) {
    try {
      const response = await fetch(url, { headers: { 'user-agent': 'Mozilla/5.0' } });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const data = await response.json();
      const translated = data[0].map((segment) => segment[0]).join('');
      const parts = translated.split(SEP);
      if (parts.length !== texts.length) {
        if (texts.length === 1) return [translated];
        // Fall back to individual requests when the service rewrites separators.
        return Promise.all(texts.map((text) => translateBatch([text], sourceLocale, targetLocale).then((rows) => rows[0])));
      }
      return parts;
    } catch (error) {
      if (attempt === 3) {
        console.warn(`  translate failed (${sourceLocale}->${targetLocale}, ${texts.length}): ${error.message}`);
        return texts.map(() => undefined);
      }
      await sleep(300 * (attempt + 1));
    }
  }
  return texts.map(() => undefined);
}

async function fillLocale(locale) {
  const missing = pending[locale];
  if (!missing.length) return 0;
  const batchSize = 20;
  const batches = [];
  for (let index = 0; index < missing.length; index += batchSize) batches.push(missing.slice(index, index + batchSize));
  let done = 0;
  let cursor = 0;
  const workers = Array.from({ length: 10 }, async () => {
    while (cursor < batches.length) {
      const batch = batches[cursor++];
      const pivot = locale !== 'en-US';
      const rows = await Promise.all(batch.map(async (text) => {
        const english = catalogs['en-US'][text];
        const source = pivot && english && english !== text ? english : text;
        const sourceLocale = pivot && english && english !== text ? 'en' : 'zh-CN';
        return { text, source, sourceLocale };
      }));
      // Split by pivot language so one request stays homogeneous.
      const groups = new Map();
      for (const row of rows) {
        const key = row.sourceLocale;
        const list = groups.get(key) ?? [];
        list.push(row);
        groups.set(key, list);
      }
      for (const [sourceLocale, group] of groups) {
        const translated = await translateBatch(group.map((row) => row.source), sourceLocale, locale);
        group.forEach((row, index) => {
          const value = translated[index];
          if (value && value.trim()) {
            catalogs[locale][row.text] = value;
            done += 1;
          }
        });
      }
      if (process.stdout.isTTY) process.stdout.write(`\r${locale}: ${done}/${missing.length}`);
    }
  });
  await Promise.all(workers);
  process.stdout.write(`\r${locale}: ${done}/${missing.length}\n`);
  return done;
}

function writeCatalog(locale) {
  const file = path.join(localesDir, `${locale}.ts`);
  const entries = Object.entries(catalogs[locale]).sort(([a], [b]) => a.localeCompare(b));
  const body = entries.map(([key, value]) => `  ${JSON.stringify(key)}: ${JSON.stringify(value)},`).join('\n');
  const header = locale === 'zh-CN'
    ? '/**\n * 中文源目录：键是中文原文，值是同一份中文原文。\n * `t()` 对中文仍会回退到源字符串，这份目录用于覆盖报告和显式查表。\n */\n'
    : '/**\n * 生成说明：键是 zh-CN 源文案（与 `t(source)` 使用的键一致），值是翻译。\n * 占位符 `__U26_SLOT_n__` 必须与原文保持相同位置。\n */\n';
  fs.writeFileSync(file, `${header}export const messages: Record<string, string> = {\n${body}\n};\n`, 'utf8');
}

for (const locale of ['en-US', 'ja-JP', 'ko-KR', 'ru-RU']) {
  console.log(`${locale}: ${pending[locale].length} missing`);
}
if (!dryRun) {
  for (const locale of ['en-US', 'ja-JP', 'ko-KR', 'ru-RU']) {
    await fillLocale(locale);
  }
  for (const locale of ['zh-CN', 'en-US', 'ja-JP', 'ko-KR', 'ru-RU']) writeCatalog(locale);
  console.log('catalogs written');
} else {
  console.log('dry run: no catalogs written');
}
