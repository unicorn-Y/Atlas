#!/usr/bin/env node
/**
 * Codemod: wrap user-visible Chinese copy in the renderer with t().
 *
 * Scope is intentionally conservative:
 *   - JSX text nodes with CJK (skipping text glued to `{expression}` siblings)
 *   - aria-label / title / placeholder / alt / description attributes
 *   - string and template literals passed to toast/notification/error sinks
 *   - thrown / constructed Error copy
 *   - literal values inside label/hint/description style object properties
 *
 * Comments, log calls, tests and locale catalogs are untouched.
 *
 * Usage:
 *   node scripts/localize-renderer.mjs --dry-run src/renderer/pages/UsagePanel.tsx
 *   node scripts/localize-renderer.mjs src/renderer/App.tsx
 *   node scripts/localize-renderer.mjs --root src/renderer/pages
 */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import parser from '@babel/parser';

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(scriptDir, '..');
const rendererRoot = path.join(frontendRoot, 'src/renderer');

const args = process.argv.slice(2);
const dryRun = args.includes('--dry-run');
const rootFlag = args.indexOf('--root');
const targets = args.filter((arg) => !arg.startsWith('--') && arg !== (rootFlag >= 0 ? args[rootFlag + 1] : undefined));

const CJK = /[\u3400-\u9fff]/;
const BARE_SINGLE_CHAR = /^[\u3400-\u9fff]$/;
const URL_LIKE = /^(?:https?|wss?|file|data|blob):|^(?:\.{0,2}\/|\/)[^\s]*$/i;
const VISIBLE_ATTRIBUTES = new Set(['aria-label', 'title', 'placeholder', 'alt', 'aria-description', 'label', 'description', 'hint', 'tooltip', 'caption', 'subtitle', 'emptyText', 'confirmText', 'cancelText', 'actionLabel', 'value', 'body', 'action', 'submitLabel', 'busyLabel', 'copyLabel', 'allowLabel', 'rejectLabel', 'confirm', 'name', 'reason', 'detail']);
const VISIBLE_CALLS = /(?:^|\.)(?:toast|notify|notification|alert|announce|speak|copy|set(?:Toast|Error|Notice|Message|Status|Hint|Label|Title|Description|Warning|Banner|Feedback|Problem))|showToast|onToast|showError|reportError|fail(?:ed)?|failure|detailMessage|copyText|warnUser|confirm/i;
const LOG_CALLS = /^(?:console|logger|log|debugLog|traceLog)\.|^(?:log|debug|warn|error|info)$/i;
const STATIC_PROP = /^(?:label|title|description|hint|message|placeholder|text|ariaLabel|confirmText|cancelText|emptyText|detail|body|header|subtitle|tooltip)$/i;

function collectFiles(targetPaths) {
  const collected = [];
  function walk(absolute) {
    const stat = fs.statSync(absolute);
    if (stat.isDirectory()) {
      for (const entry of fs.readdirSync(absolute, { withFileTypes: true })) {
        if (['node_modules', '__snapshots__', '__fixtures__', 'locales'].includes(entry.name)) continue;
        walk(path.join(absolute, entry.name));
      }
      return;
    }
    if (!/\.(?:ts|tsx)$/.test(absolute)) return;
    if (/\.(?:test|spec)\.(?:ts|tsx)$/.test(absolute) || /\.d\.ts$/.test(absolute)) return;
    collected.push(absolute);
  }
  for (const target of targetPaths) walk(path.resolve(frontendRoot, target));
  return collected;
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

function containsNode(parents, type) {
  return parents.some((parent) => parent.type === type);
}

function hasTAncestor(parents) {
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const parent = parents[index];
    if (parent.type === 'CallExpression') {
      const name = calleeName(parent.callee);
      if (name === 't' || name === 'tn' || name === 'tnf' || name === 'tx') return true;
      if (VISIBLE_CALLS.test(name)) return false;
    }
  }
  return false;
}

function inVisibleSink(parents) {
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const parent = parents[index];
    if (parent.type === 'CallExpression') {
      const name = calleeName(parent.callee);
      if (LOG_CALLS.test(name)) return false;
      if (VISIBLE_CALLS.test(name)) return true;
    }
    if (parent.type === 'NewExpression' && calleeName(parent.callee) === 'Error') return true;
    if (parent.type === 'ThrowStatement') return true;
  }
  return false;
}

function inStaticProperty(parents) {
  const inFunction = parents.some((parent) => (
    parent.type === 'FunctionDeclaration' || parent.type === 'FunctionExpression' || parent.type === 'ArrowFunctionExpression'
  ));
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    const parent = parents[index];
    if (parent.type === 'ObjectProperty' && !parent.computed) {
      const key = parent.key?.type === 'Identifier' ? parent.key.name : parent.key?.value;
      if (typeof key === 'string' && STATIC_PROP.test(key)) {
        // Module-level tables in plain .ts modules must be wrapped with
        // `localizeTable()` by hand; wrapping with t() there would freeze the
        // locale at import time.
        if (currentFile.endsWith('.ts') && !inFunction) return false;
        return true;
      }
    }
    if (parent.type === 'FunctionDeclaration' || parent.type === 'FunctionExpression' || parent.type === 'ArrowFunctionExpression') return false;
  }
  return false;
}

/**
 * A string literal rendered directly by JSX (`{cond ? '中文' : '英文'}`,
 * `{value || '未知'}`) is user copy as long as it is not a comparison operand.
 */
function insideLiteralMarkup(parents) {
  for (const parent of parents) {
    if (parent.type !== 'JSXElement') continue;
    const name = parent.openingElement?.name;
    const tag = name?.type === 'JSXIdentifier' ? name.name : '';
    if (['code', 'pre', 'kbd', 'samp', 'style', 'script'].includes(tag)) return true;
    if (parent.openingElement?.attributes?.some((attribute) => attribute.type === 'JSXAttribute' && attribute.name?.name === 'data-no-i18n')) return true;
  }
  return false;
}

function inJsxRenderExpression(parents) {  let containerIndex = -1;
  for (let index = parents.length - 1; index >= 0; index -= 1) {
    if (parents[index].type === 'JSXExpressionContainer') { containerIndex = index; break; }
  }
  if (containerIndex < 0) return false;
  const containerParent = parents[containerIndex - 1];
  if (!containerParent || (containerParent.type !== 'JSXElement' && containerParent.type !== 'JSXFragment')) return false;
  for (let index = containerIndex + 1; index < parents.length; index += 1) {
    const parent = parents[index];
    if (parent.type === 'BinaryExpression' && ['===', '!==', '==', '!=', '<', '>', '<=', '>=', 'in', 'instanceof'].includes(parent.operator)) return false;
    if (parent.type === 'SwitchCase' || parent.type === 'ObjectProperty' || parent.type === 'ArrayExpression') return false;
    if (parent.type === 'CallExpression') {
      const name = calleeName(parent.callee);
      if (/includes|indexOf|startsWith|endsWith|match|test|parse|find|filter|some|every|split|replace/.test(name)) return false;
    }
  }
  return true;
}

function stringLiteral(value) {
  return JSON.stringify(value);
}

function nodeText(node) {
  if (node.type === 'StringLiteral') return node.value;
  if (node.type !== 'TemplateLiteral') return '';
  return node.quasis.map((quasi, index) => {
    const text = quasi.value.cooked ?? quasi.value.raw;
    return index < node.expressions.length ? `${text}__U26_SLOT_${index}__` : text;
  }).join('');
}

function insertImport(source, callee) {
  const imported = callee === 'tr' ? 't as tr' : 't';
  const existing = /import\s*\{([^}]*)\}\s*from\s*['"]([^'"]*services\/i18n)['"];?/.exec(source);
  if (existing) {
    const names = existing[1].trim();
    if (new RegExp(`(?:^|,)\\s*${callee === 'tr' ? 't as tr' : 't'}(?:,|$)`).test(names)) return source;
    return source.replace(existing[0], `import { ${names ? `${names}, ` : ''}${imported} } from '${existing[2]}';`);
  }
  const relative = path.relative(path.dirname(currentFile), path.join(rendererRoot, 'services/i18n')).split(path.sep).join('/');
  const specifier = relative.startsWith('.') ? relative : `./${relative}`;
  const importLine = `import { ${imported} } from '${specifier}';\n`;
  const firstImport = /^(?:import[\s\S]*?;\n)/m.exec(source);
  if (firstImport) return source.slice(0, firstImport.index) + importLine + source.slice(firstImport.index);
  return importLine + source;
}

function insertExtraImport(source, imported) {
  if (new RegExp(`import\\s*\\{[^}]*\\b${imported}\\b[^}]*\\}`).test(source)) return source;
  const relative = path.relative(path.dirname(currentFile), path.join(rendererRoot, 'services/i18n')).split(path.sep).join('/');
  const specifier = relative.startsWith('.') ? relative : `./${relative}`;
  const importLine = `import { ${imported} } from '${specifier}';\n`;
  const firstImport = /^(?:import[\s\S]*?;\n)/m.exec(source);
  if (firstImport) return source.slice(0, firstImport.index) + importLine + source.slice(firstImport.index);
  return importLine + source;
}

function unwrapExpression(node) {
  let current = node;
  while (current && ['TSAsExpression', 'TSSatisfiesExpression', 'TSNonNullExpression', 'ParenthesizedExpression'].includes(current.type)) {
    current = current.expression;
  }
  return current;
}

function containsCjkString(node) {
  if (!node || typeof node.type !== 'string') return false;
  if (node.type === 'StringLiteral') return CJK.test(node.value);
  if (node.type === 'TemplateLiteral') return node.quasis.some((quasi) => CJK.test(quasi.value.cooked ?? quasi.value.raw));
  for (const key of Object.keys(node)) {
    if (['loc', 'start', 'end', 'extra', 'leadingComments', 'trailingComments', 'innerComments', 'comments', 'errors', 'tokens'].includes(key)) continue;
    const value = node[key];
    if (Array.isArray(value)) {
      if (value.some((child) => child && typeof child.type === 'string' && containsCjkString(child))) return true;
    } else if (value && typeof value.type === 'string' && containsCjkString(value)) return true;
  }
  return false;
}

let currentFile = '';

function transformFile(file) {
  currentFile = file;
  let source = fs.readFileSync(file, 'utf8');
  const ast = parser.parse(source, {
    sourceType: 'unambiguous',
    plugins: ['typescript', 'jsx', 'decorators-legacy'],
    errorRecovery: true,
  });
  const edits = [];
  let needsT = false;
  const callee = (source.includes('(t) =>') || source.includes('(t,') || source.includes('const t =')) ? 'tr' : 't';

  function addEdit(start, end, text) {
    edits.push({ start, end, text });
  }

  function recordLiteral(node, parents, kind) {
    if (node.type === 'StringLiteral') {
      const raw = node.value;
      if (!CJK.test(raw) || BARE_SINGLE_CHAR.test(raw) || URL_LIKE.test(raw.trim())) return;
      if (hasTAncestor(parents)) return;
      if (kind === 'sink' && !inVisibleSink(parents)) return;
      if (kind === 'static' && !inStaticProperty(parents)) return;
      if (kind === 'jsx' && !inJsxRenderExpression(parents)) return;
      needsT = true;
      addEdit(node.start, node.end, `${callee}(${stringLiteral(raw)})`);
      return;
    }
    if (node.type === 'TemplateLiteral') {
      const reconstructed = node.quasis.map((quasi, index) => {
        const text = quasi.value.cooked ?? quasi.value.raw;
        return index < node.expressions.length ? `${text}__U26_SLOT_${index}__` : text;
      }).join('');
      if (!CJK.test(reconstructed) || URL_LIKE.test(reconstructed.trim())) return;
      if (hasTAncestor(parents)) return;
      if (kind === 'sink' && !inVisibleSink(parents)) return;
      if (kind === 'jsx' && !inJsxRenderExpression(parents)) return;
      needsT = true;
      addEdit(node.start, node.end, `${callee}(${source.slice(node.start, node.end)})`);
    }
  }

  const collapsedChildren = new Set();

  function visit(node, parents) {
    if (!node || typeof node.type !== 'string') return;

    // Collapse single-line elements whose children are text + simple expressions
    // into one template call, so "共 {n} 条消息" stays one translatable unit.
    if (node.type === 'JSXElement' && node.children.length) {
      const eligible = node.children.every((child) => (
        child.type === 'JSXText'
        || (child.type === 'JSXExpressionContainer' && child.expression.type !== 'JSXEmptyExpression' && !source.slice(child.expression.start, child.expression.end).includes('<'))
      ));
      const hasCjkText = node.children.some((child) => child.type === 'JSXText' && CJK.test(child.value));
      if (eligible && hasCjkText && !hasTAncestor(parents) && !insideLiteralMarkup(parents)) {
        const parts = node.children.map((child) => {
          if (child.type === 'JSXText') {
            return child.value.replace(/`/g, '\\`').replace(/\$\{/g, '\\${');
          }
          return `\${${source.slice(child.expression.start, child.expression.end)}}`;
        });
        const template = parts.join('').replace(/[ \t]+/g, ' ');
        if (CJK.test(template)) {
          needsT = true;
          addEdit(node.children[0].start, node.children[node.children.length - 1].end, `{${callee}(\`${template}\`)}`);
          for (const child of node.children) collapsedChildren.add(child);
        }
      }
    }

    if (node.type === 'JSXText' && !collapsedChildren.has(node)) {
      const raw = source.slice(node.start, node.end);
      const leading = /^\s*/.exec(raw)?.[0] ?? '';
      const trailing = /\s*$/.exec(raw)?.[0] ?? '';
      const core = node.value.trim();
      if (CJK.test(core) && !BARE_SINGLE_CHAR.test(core) && !insideLiteralMarkup(parents)) {
        const siblings = parents[parents.length - 1]?.children ?? [];
        const index = siblings.indexOf(node);
        const previous = siblings.slice(0, index).reverse().find((child) => !(child.type === 'JSXText' && !child.value.trim()));
        const next = siblings.slice(index + 1).find((child) => !(child.type === 'JSXText' && !child.value.trim()));
        const glued = previous?.type === 'JSXExpressionContainer' || next?.type === 'JSXExpressionContainer';
        if (!hasTAncestor(parents)) {
          needsT = true;
          addEdit(node.start, node.end, `${leading}{${callee}(${stringLiteral(core)})}${trailing}`);
        }
      }
    }

    if (node.type === 'JSXAttribute' && VISIBLE_ATTRIBUTES.has(node.name?.name) && node.value) {
      if (node.value.type === 'StringLiteral') {
        const value = node.value.value;
        if (CJK.test(value) && !hasTAncestor(parents)) {
          needsT = true;
          addEdit(node.value.start, node.value.end, `{${callee}(${stringLiteral(value)})}`);
        }
      } else if (node.value.type === 'JSXExpressionContainer') {
        const expression = unwrapExpression(node.value.expression);
        const reconstructed = expression && (expression.type === 'StringLiteral' || expression.type === 'TemplateLiteral') ? nodeText(expression) : '';
        if (CJK.test(reconstructed) && !hasTAncestor(parents)) {
          needsT = true;
          addEdit(expression.start, expression.end, `${callee}(${source.slice(expression.start, expression.end)})`);
        }
      }
    }

    if (node.type === 'StringLiteral') {
      const parent = parents[parents.length - 1];
      if (parent?.type === 'JSXAttribute') {
        // handled above / other attributes intentionally untouched
      } else if (inVisibleSink(parents)) {
        recordLiteral(node, parents, 'sink');
      } else if (inJsxRenderExpression(parents)) {
        recordLiteral(node, parents, 'jsx');
      } else if (parents[parents.length - 1]?.type === 'ReturnStatement' && parents.some((parent) => ['FunctionDeclaration', 'FunctionExpression', 'ArrowFunctionExpression'].includes(parent.type))) {
        recordLiteral(node, parents, 'return');
      } else if (inStaticProperty(parents)) {
        recordLiteral(node, parents, 'static');
      }
    } else if (node.type === 'TemplateLiteral') {
      if (inVisibleSink(parents)) recordLiteral(node, parents, 'sink');
      else if (inJsxRenderExpression(parents)) recordLiteral(node, parents, 'jsx');
      else if (inStaticProperty(parents)) recordLiteral(node, parents, 'static');
      else if ((parents[parents.length - 1]?.type === 'ReturnStatement' || (parents[parents.length - 1]?.type === 'ArrowFunctionExpression' && parents[parents.length - 1].body === node)) && parents.some((parent) => ['FunctionDeclaration', 'FunctionExpression', 'ArrowFunctionExpression'].includes(parent.type))) recordLiteral(node, parents, 'return');
    }

    for (const key of Object.keys(node)) {
      if (['loc', 'start', 'end', 'extra', 'leadingComments', 'trailingComments', 'innerComments', 'comments', 'errors', 'tokens'].includes(key)) continue;
      const value = node[key];
      if (Array.isArray(value)) {
        for (const child of value) {
          if (child && typeof child.type === 'string') {
            parents.push(node);
            visit(child, parents);
            parents.pop();
          }
        }
      } else if (value && typeof value.type === 'string') {
        parents.push(node);
        visit(value, parents);
        parents.pop();
      }
    }
  }

  visit(ast.program, []);

  // Module-level label tables: wrap in localizeTable so each property access
  // resolves through t() instead of freezing the locale at import time.
  let needsLocalizeTable = false;
  for (const statement of ast.program.body) {
    const declaration = statement.type === 'ExportNamedDeclaration' ? statement.declaration : statement;
    if (!declaration || declaration.type !== 'VariableDeclaration') continue;
    for (const declarator of declaration.declarations) {
      if (!declarator.init) continue;
      const init = unwrapExpression(declarator.init);
      if (!init || (init.type !== 'ArrayExpression' && init.type !== 'ObjectExpression')) continue;
      if (!containsCjkString(init)) continue;
      addEdit(declarator.init.start, declarator.init.end, `localizeTable(${source.slice(declarator.init.start, declarator.init.end)})`);
      needsLocalizeTable = true;
    }
  }

  if (!needsT && !needsLocalizeTable) return { file, edits: 0, changed: false };

  // Deduplicate nested edits: keep only outermost replacements.
  edits.sort((a, b) => a.start - b.start || b.end - a.end);
  const filtered = [];
  let lastEnd = -1;
  for (const edit of edits) {
    if (edit.start >= lastEnd) {
      filtered.push(edit);
      lastEnd = edit.end;
    }
  }

  let output = source;
  for (const edit of filtered.sort((a, b) => b.start - a.start)) {
    output = output.slice(0, edit.start) + edit.text + output.slice(edit.end);
  }
  if (needsT) output = insertImport(output, callee);
  if (needsLocalizeTable) output = insertExtraImport(output, 'localizeTable');

  if (!dryRun) fs.writeFileSync(file, output, 'utf8');
  return { file, edits: filtered.length, changed: true };
}

const targetPaths = targets.length > 0
  ? targets
  : [rootFlag >= 0 ? args[rootFlag + 1] : path.join('src/renderer')];
const files = collectFiles(targetPaths);
let changedFiles = 0;
let totalEdits = 0;
for (const file of files) {
  try {
    const result = transformFile(file);
    if (result.changed) {
      changedFiles += 1;
      totalEdits += result.edits;
      console.log(`${dryRun ? '[dry-run] ' : ''}${path.relative(frontendRoot, file).split(path.sep).join('/')}: ${result.edits} edits`);
    }
  } catch (error) {
    console.error(`FAILED ${path.relative(frontendRoot, file)}: ${error.message}`);
  }
}
console.log(`\n${dryRun ? 'Would update' : 'Updated'} ${changedFiles}/${files.length} files, ${totalEdits} replacements.`);
