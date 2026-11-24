import { afterAll, beforeAll, beforeEach, describe, expect, it } from 'vitest';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { clearGrantedDropRoots, grantDropRoot, grantedDropRoots, MAX_DROPPED_PATHS, validateDroppedPaths } from './fileDrag.js';

const base = process.env.ATLAS_TEST_TMP || tmpdir();
let root = '';
let outside = '';
let insideFile = '';
let insideOther = '';
let insideDirectory = '';
let outsideFile = '';

beforeAll(() => {
  root = mkdtempSync(path.join(base, 'atlas-drop-root-'));
  outside = mkdtempSync(path.join(base, 'atlas-drop-outside-'));
  insideFile = path.join(root, 'alpha.txt');
  insideOther = path.join(root, 'beta.txt');
  insideDirectory = path.join(root, 'folder');
  outsideFile = path.join(outside, 'secret.txt');
  writeFileSync(insideFile, 'alpha');
  writeFileSync(insideOther, 'beta');
  writeFileSync(outsideFile, 'secret');
  mkdirSync(insideDirectory);
});

afterAll(() => {
  rmSync(root, { recursive: true, force: true });
  rmSync(outside, { recursive: true, force: true });
});

beforeEach(() => clearGrantedDropRoots());

describe('file drag path validation', () => {
  it('accepts multiple files and a folder inside an explicit workspace', () => {
    const result = validateDroppedPaths({ paths: [insideFile, insideOther, insideDirectory], workspaceRoot: root });
    expect(result.rejected).toEqual([]);
    expect(result.accepted.map((item) => [item.name, item.kind, item.size])).toEqual([
      ['alpha.txt', 'file', 5], ['beta.txt', 'file', 4], ['folder', 'directory', 0],
    ]);
    expect(result.accepted.every((item) => path.isAbsolute(item.path))).toBe(true);
  });

  it('accepts paths under a root the user explicitly granted via the folder picker', () => {
    expect(grantDropRoot(root)).not.toBeNull();
    expect(grantedDropRoots()).toHaveLength(1);
    const result = validateDroppedPaths({ paths: [insideFile] }, grantedDropRoots());
    expect(result.accepted).toHaveLength(1);
    expect(result.rejected).toEqual([]);
  });

  it('rejects paths outside the authorized workspace and keeps valid siblings', () => {
    const result = validateDroppedPaths({ paths: [insideFile, outsideFile], workspaceRoot: root });
    expect(result.accepted.map((item) => item.name)).toEqual(['alpha.txt']);
    expect(result.rejected).toEqual([{ path: outsideFile, reason: '路径不在授权工作区内。' }]);
  });

  it('rejects relative, traversing, missing and malformed paths', () => {
    const result = validateDroppedPaths({
      paths: ['relative.txt', path.join(root, '..', 'escape.txt'), path.join(root, 'missing.txt'), 'C:\\bad\0path'],
      workspaceRoot: root,
    });
    expect(result.accepted).toEqual([]);
    expect(result.rejected).toHaveLength(4);
    expect(result.rejected.map((item) => item.reason)).toEqual([
      '必须是绝对路径。', '路径不存在或无法访问。', '路径不存在或无法访问。', '路径包含非法字符。',
    ]);
  });

  it('rejects duplicate paths instead of adding the same drop twice', () => {
    const result = validateDroppedPaths({ paths: [insideFile, insideFile], workspaceRoot: root });
    expect(result.accepted).toHaveLength(1);
    expect(result.rejected).toEqual([{ path: insideFile, reason: '重复的路径。' }]);
  });

  it('rejects every path when no workspace or grant exists', () => {
    const result = validateDroppedPaths({ paths: [insideFile] });
    expect(result.accepted).toEqual([]);
    expect(result.rejected).toEqual([{ path: insideFile, reason: '路径不在授权工作区内。' }]);
  });

  it('rejects malformed requests and oversized batches', () => {
    expect(() => validateDroppedPaths({ paths: [] }, [root])).toThrow('没有可校验的拖入路径。');
    expect(() => validateDroppedPaths({ paths: Array.from({ length: MAX_DROPPED_PATHS + 1 }, () => insideFile) }, [root]))
      .toThrow(`一次最多校验 ${MAX_DROPPED_PATHS} 个拖入路径。`);
    expect(() => validateDroppedPaths(null, [root])).toThrow('拖入路径请求无效。');
    expect(() => validateDroppedPaths({ paths: [insideFile], workspaceRoot: 'relative-root' }, [])).toThrow('工作区路径必须是绝对路径。');
  });

  it('refuses invalid explicit grants', () => {
    expect(grantDropRoot('relative')).toBeNull();
    expect(grantDropRoot(outsideFile)).toBeNull();
    expect(grantedDropRoots()).toEqual([]);
  });
});