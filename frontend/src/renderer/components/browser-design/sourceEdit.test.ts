import { describe, expect, it } from 'vitest';
import type { DesignSuggestion, SourceCandidate } from './elementInspector';
import {
  buildDesignEdits,
  createApplyRequestBody,
  createConfirmRequestBody,
  createDesignEdit,
  createRollbackRequestBody,
  formatApplyPreview,
  isStylesheetPath,
  pickSuggestionCandidate,
  toDesignApplyPlan,
  toDesignRollbackResult,
  toDesignTransaction,
} from './sourceEdit';

const suggestion: DesignSuggestion = {
  kind: 'replace-hardcoded-color',
  property: 'background-color',
  current: 'rgb(18, 52, 86)',
  suggested: 'var(--brand)',
  declaration: 'background-color: var(--brand);',
  token: '--brand',
  tokenValue: '#123456',
  source: 'src/theme.css',
  line: 1,
  reason: 'match',
};

function candidate(overrides: Partial<SourceCandidate> = {}): SourceCandidate {
  return {
    path: 'src/theme.css',
    line: 12,
    column: 14,
    kind: 'color',
    term: '#123456',
    snippet: '.card { color: #123456; }',
    ...overrides,
  };
}

describe('design source edit client', () => {
  it('only targets stylesheet paths', () => {
    expect(isStylesheetPath('src/theme.css')).toBe(true);
    expect(isStylesheetPath('src\\theme.SCSS')).toBe(true);
    expect(isStylesheetPath('src/theme.css?v=1')).toBe(true);
    expect(isStylesheetPath('src/App.tsx')).toBe(false);
    expect(isStylesheetPath('src/theme.css.bak')).toBe(false);
  });

  it('picks a declaration-bearing stylesheet candidate for a suggestion', () => {
    const candidates = [
      candidate({ path: 'src/theme.css', line: 1, kind: 'token' }),
      candidate({ path: 'src/Card.tsx', line: 8, kind: 'color' }),
      candidate({ path: 'src/theme.css', line: 12, kind: 'color' }),
    ];
    expect(pickSuggestionCandidate(suggestion, candidates)).toMatchObject({
      path: 'src/theme.css', line: 12,
    });
    expect(pickSuggestionCandidate({ ...suggestion, kind: 'replace-hardcoded-font' }, [candidate({ kind: 'token' })]))
      .toBeNull();
    expect(pickSuggestionCandidate({ ...suggestion, kind: 'replace-hardcoded-font' }, [candidate({ kind: 'class' })]))
      .not.toBeNull();
  });

  it('builds bounded, de-duplicated edits from inspector suggestions', () => {
    const edit = createDesignEdit(suggestion, candidate());
    expect(edit).toEqual({
      path: 'src/theme.css', line: 12, property: 'background-color', token: '--brand',
      current: 'rgb(18, 52, 86)',
    });
    expect(createDesignEdit({ ...suggestion, property: 'background: red;' }, candidate())).toBeNull();
    expect(createDesignEdit({ ...suggestion, token: 'javascript:alert(1)' }, candidate())).toBeNull();
    expect(createDesignEdit(suggestion, candidate({ path: 'src/Card.tsx' }))).toBeNull();

    const edits = buildDesignEdits(
      [suggestion, suggestion, { ...suggestion, property: 'color' }],
      [candidate()],
    );
    expect(edits).toHaveLength(2);
    expect(edits.map((item) => item.property)).toEqual(['background-color', 'color']);
  });

  it('sends dry_run by default and round-trips token + hashes on confirm', () => {
    const edits = [createDesignEdit(suggestion, candidate())!];
    const dry = createApplyRequestBody('C:/project', edits);
    expect(dry.dry_run).toBe(true);
    expect(dry.confirm).toBe('');
    expect(dry.expected_sha256).toEqual({});
    expect(dry.edits[0]).toMatchObject({ path: 'src/theme.css', line: 12 });

    const plan = toDesignApplyPlan({
      dry_run: true,
      changed: true,
      confirm_token: 'token-1',
      files: [{
        path: 'src/theme.css', line: 12, original_sha256: 'aaa', new_sha256: 'bbb',
        original_text: '.card { color: #123456; }', patch: '-old\n+new', changed: true,
        edits: [{ line: 12, property: 'color', before: '#123456', after: 'var(--brand)' }],
      }],
    }, 'C:/project');
    const confirm = createConfirmRequestBody('C:/project', edits, plan);
    expect(confirm.dry_run).toBe(false);
    expect(confirm.confirm).toBe('token-1');
    expect(confirm.expected_sha256).toEqual({ 'src/theme.css': 'aaa' });
  });

  it('maps plan, transaction and rollback responses onto camelCase state', () => {
    const plan = toDesignApplyPlan({
      dry_run: true,
      changed: true,
      confirm_token: 'tok',
      plan_digest: 'digest',
      edit_count: 1,
      files: [{
        path: 'a.css', line: 3, original_sha256: 'o', new_sha256: 'n',
        original_text: 'x', patch: 'p', changed: true,
        edits: [{ line: 3, property: 'color', before: '#000', after: 'var(--fg)' }],
      }],
      files_written: [],
    }, 'C:/p');
    expect(plan).toMatchObject({
      dryRun: true, changed: true, confirmToken: 'tok', planDigest: 'digest', editCount: 1,
      projectPath: 'C:/p',
    });
    expect(plan.files[0]).toMatchObject({
      originalSha256: 'o', newSha256: 'n', originalText: 'x', patch: 'p',
    });
    expect(formatApplyPreview(plan)).toBe('p');

    const transaction = toDesignTransaction({
      changed: true, confirmed: true, transaction_id: 'tx-1',
      backup_dir: 'C:/backup', files_written: ['a.css'],
      files: [{ patch: 'p' }],
    });
    expect(transaction).toMatchObject({
      transactionId: 'tx-1', filesWritten: ['a.css'], backupDir: 'C:/backup', patch: 'p',
    });
    expect(transaction.confirmed).toBe(true);

    expect(createRollbackRequestBody('C:/p', 'tx-1')).toEqual({
      project_path: 'C:/p', transaction_id: 'tx-1', confirm: true, force: false,
    });
    expect(toDesignRollbackResult({
      transaction_id: 'tx-1', restored: ['a.css'], skipped: [], project_path: 'C:/p',
    })).toMatchObject({ transactionId: 'tx-1', restored: ['a.css'] });
  });
});