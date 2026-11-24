/** Type filtering for hierarchical session data; matching rows retain their context. */
export interface DataViewRow {
  readonly key: string;
  readonly parent?: string;
  readonly depth: number;
  readonly disclosure?: 'open' | 'closed';
}

export interface DataViewFilterResult<T extends DataViewRow> {
  readonly rows: readonly T[];
  /** Exact matching rows, excluding ancestors added for context. */
  readonly matches: ReadonlySet<string>;
}

export class DataViewTypeFilter {
  readonly query: string;
  private readonly needle: string;

  constructor(query: string) {
    this.query = query.trim().replace(/^\*+|\*+$/g, '').trim();
    this.needle = this.query.toLocaleLowerCase();
  }

  get active(): boolean { return this.needle !== ''; }

  matches(type: string | undefined): boolean {
    return !this.active || (type !== undefined && type.toLocaleLowerCase().includes(this.needle));
  }

  apply<T extends DataViewRow>(rows: readonly T[], typeOf: (key: string) => string | undefined): DataViewFilterResult<T> {
    if (!this.active) return { rows, matches: new Set(rows.map(row => row.key)) };
    const byKey = new Map(rows.map(row => [row.key, row]));
    const matches = new Set(rows.filter(row => this.matches(typeOf(row.key))).map(row => row.key));
    const retained = new Set(matches);
    for (const key of matches) {
      let parent = byKey.get(key)?.parent;
      while (parent !== undefined && !retained.has(parent)) {
        retained.add(parent);
        parent = byKey.get(parent)?.parent;
      }
    }
    const ancestors = new Set<string>();
    for (const key of retained) {
      const parent = byKey.get(key)?.parent;
      if (parent !== undefined) ancestors.add(parent);
    }
    return {
      matches,
      rows: rows.filter(row => retained.has(row.key)).map(row => ancestors.has(row.key)
        ? { ...row, disclosure: 'open' as const }
        : row),
    };
  }

  async suggest<T extends DataViewRow>(rows: readonly T[], typeOf: (key: string) => string | undefined): Promise<readonly string[]> {
    await Promise.resolve();
    const values = new Set<string>();
    for (const row of rows) {
      const type = typeOf(row.key);
      if (type !== undefined && this.matches(type)) values.add(type);
    }
    return [...values].sort((a, b) => a.localeCompare(b));
  }
}
