/**
 * Output-style catalog.
 *
 * The backend persists one of `concise | balanced | detailed | custom` plus a
 * persona string. ZCode also ships `explanatory` and `learning`; those map onto
 * the `custom` preset with a built-in persona so the same prompt-injection path
 * applies without a backend schema change.
 */

export type BuiltInOutputStyleId = 'default' | 'concise' | 'detailed' | 'explanatory' | 'learning' | 'custom';
/** Built-ins plus file-backed user style ids (``~/.claude/output-styles``). */
export type OutputStyleId = BuiltInOutputStyleId | (string & {});
export type OutputStyleBackendPreset = 'concise' | 'balanced' | 'detailed' | 'custom';

export interface OutputStyleDefinition {
  readonly id: OutputStyleId;
  readonly label: string;
  readonly description: string;
  readonly builtIn: boolean;
  readonly preset: OutputStyleBackendPreset;
  /** Persona injected when this style uses the `custom` backend preset. */
  readonly persona: string;
}

const EXPLANATORY_PERSONA = '先直接给出答案或结论，再解释关键原因、取舍和依据。保持结构清晰，复杂处用短段落或列表，不堆砌无关背景。';
const LEARNING_PERSONA = '以教学方式回答：先给结论，再分步骤讲解背景和原理，指出常见误区，并在结尾给出一个可练习的小结或检查问题。';

export const BUILT_IN_OUTPUT_STYLES: readonly OutputStyleDefinition[] = [
  { id: 'default', label: '默认', description: '沿用 Atlas 的通用表达方式。', builtIn: true, preset: 'balanced', persona: '' },
  { id: 'concise', label: '简洁', description: '先给结果，压缩非必要解释。', builtIn: true, preset: 'concise', persona: '' },
  { id: 'detailed', label: '详细', description: '在复杂任务中说明依据、步骤和取舍。', builtIn: true, preset: 'detailed', persona: '' },
  { id: 'explanatory', label: '解释型', description: '先给答案，再解释为什么这样做、有哪些取舍。', builtIn: true, preset: 'custom', persona: EXPLANATORY_PERSONA },
  { id: 'learning', label: '学习型', description: '按步骤讲解原理，并在结尾给出练习或检查问题。', builtIn: true, preset: 'custom', persona: LEARNING_PERSONA },
  { id: 'custom', label: '自定义', description: '用自己的 persona 描述偏好的语气和呈现方式。', builtIn: false, preset: 'custom', persona: '' },
];

/** Resolve a style id plus user persona into the router's PUT body. */
export function outputStylePayload(
  styleId: OutputStyleId,
  customPersona = '',
): { preset: OutputStyleBackendPreset; custom_persona: string } {
  if (styleId === 'custom') return { preset: 'custom', custom_persona: customPersona.trim() };
  const style = BUILT_IN_OUTPUT_STYLES.find((item) => item.id === styleId);
  if (!style) return { preset: 'balanced', custom_persona: '' };
  return { preset: style.preset, custom_persona: style.persona };
}

/** Identify the selector value for a persisted backend setting. */
export function outputStyleFromSettings(preset: OutputStyleBackendPreset, customPersona = ''): OutputStyleId {
  if (preset !== 'custom') return preset === 'balanced' ? 'default' : preset;
  const persona = customPersona.trim();
  const match = BUILT_IN_OUTPUT_STYLES.find((style) => style.preset === 'custom' && style.persona && style.persona === persona);
  return match?.id ?? 'custom';
}

/** True when the selected style needs the user persona editor. */
export function outputStyleNeedsPersona(styleId: OutputStyleId): boolean {
  return styleId === 'custom';
}

const STORAGE_KEY = 'atlas.output-styles.custom.v1';

export interface StoredOutputStyle {
  readonly id: string;
  readonly label: string;
  readonly description?: string;
  readonly persona: string;
}

/** User-defined styles are a local list until the backend grows a file store. */
export function readStoredOutputStyles(storage: Pick<Storage, 'getItem'>): StoredOutputStyle[] {
  try {
    const raw = storage.getItem(STORAGE_KEY);
    if (!raw) return [];
    const value: unknown = JSON.parse(raw);
    if (!Array.isArray(value)) return [];
    return value.filter((item): item is StoredOutputStyle => Boolean(item)
      && typeof item === 'object'
      && typeof (item as StoredOutputStyle).id === 'string'
      && typeof (item as StoredOutputStyle).label === 'string'
      && typeof (item as StoredOutputStyle).persona === 'string');
  } catch {
    return [];
  }
}

export function writeStoredOutputStyles(storage: Pick<Storage, 'setItem'>, styles: readonly StoredOutputStyle[]): void {
  try {
    storage.setItem(STORAGE_KEY, JSON.stringify(styles));
  } catch {
    /* storage unavailable: custom styles remain session-only */
  }
}
