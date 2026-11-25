/** Bounded renderer contract inspired by DSH's proposal / decision split. */
export type ActionCardFields = Readonly<Record<string, unknown>>;

export interface ActionCardProposal {
  readonly cardId: string;
  readonly action: string;
  readonly title: string;
  readonly brief: string;
  readonly details: ActionCardFields;
  readonly phase?: string;
  readonly disabledReason?: string;
  readonly actions: readonly ActionCardAction[];
}

export interface ActionCardAction {
  /** Stable action verb. The host maps it to a reviewed capability. */
  readonly verb: string;
  readonly label: string;
  readonly disabled?: boolean;
  readonly unavailableReason?: string;
  readonly payload?: ActionCardFields;
}

export interface ActionCardDecision {
  readonly cardId: string;
  readonly action: string;
  readonly phase: string;
  readonly message?: string;
}

export type ActionCardDispatch = (request: {
  cardId: string;
  action: string;
  verb: string;
  payload?: ActionCardFields;
}) => void | Promise<void>;

const SAFE_ID = /^[A-Za-z0-9._:-]{1,160}$/;
const MAX_TEXT = 4000;
const MAX_JSON = 16000;

/** Validate untrusted serialized card data before rendering; never executes content. */
export function parseActionCard(value: unknown): ActionCardProposal | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const item = value as Record<string, unknown>;
  if (typeof item.cardId !== 'string' || !SAFE_ID.test(item.cardId)
    || typeof item.action !== 'string' || !SAFE_ID.test(item.action)
    || typeof item.title !== 'string' || !item.title.trim()
    || typeof item.brief !== 'string'
    || !isFields(item.details) || !Array.isArray(item.actions) || item.actions.length > 8) return null;
  if (safeJsonLength(item) > MAX_JSON) return null;
  const actions: ActionCardAction[] = [];
  for (const candidate of item.actions) {
    if (!candidate || typeof candidate !== 'object' || Array.isArray(candidate)) return null;
    const action = candidate as Record<string, unknown>;
    if (typeof action.verb !== 'string' || !SAFE_ID.test(action.verb)
      || typeof action.label !== 'string' || !action.label.trim()
      || (action.payload !== undefined && !isFields(action.payload))) return null;
    actions.push({
      verb: action.verb,
      label: action.label.slice(0, 120),
      ...(action.disabled === true ? { disabled: true } : {}),
      ...(typeof action.unavailableReason === 'string' ? { unavailableReason: action.unavailableReason.slice(0, 300) } : {}),
      ...(isFields(action.payload) ? { payload: action.payload } : {}),
    });
  }
  return {
    cardId: item.cardId,
    action: item.action,
    title: item.title.trim().slice(0, 160),
    brief: item.brief.trim().slice(0, MAX_TEXT),
    details: item.details,
    ...(typeof item.phase === 'string' ? { phase: item.phase.slice(0, 80) } : {}),
    ...(typeof item.disabledReason === 'string' ? { disabledReason: item.disabledReason.slice(0, 300) } : {}),
    actions,
  };
}

function isFields(value: unknown): value is ActionCardFields {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  try { return safeJsonLength(value) <= MAX_JSON; } catch { return false; }
}

function safeJsonLength(value: unknown): number {
  try { return JSON.stringify(value).length; } catch { return Infinity; }
}
