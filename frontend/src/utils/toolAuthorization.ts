import type { TFunction } from 'i18next';
import type {
  ArgRule,
  ArgRuleScalar,
  ArgRuleType,
  ToolArgsSchema,
  ToolAuthorizationConfig,
  ToolAuthorizationDefault,
  ToolAuthorizationMode,
} from '../core/types';

/**
 * Draft model of the "Tool permissions" form. Rules are edited as ordered rows (an argument name can be empty or
 * duplicated while typing, which a `Record` cannot hold); `draftToConfig` builds the payload the backend validates
 * (backend/schemas/middleware_schemas.py, `ToolAuthorizationConfig`).
 */

export const ARG_RULE_TYPES: readonly ArgRuleType[] = [
  'any', 'exact', 'one_of', 'not_one_of', 'pattern', 'regex', 'range',
  'subpath', 'url_safe', 'url_pattern', 'cidr', 'shlex',
];

/** Limits mirror the backend schema so errors show before saving. */
export const MAX_LIST_VALUES = 200;
export const MAX_LIST_TEXTS = 100;

export interface RuleRow {
  readonly key: string;
  readonly arg: string;
  readonly rule: ArgRule;
}

export interface ToolDraft {
  /** Stable id used to build DOM ids (tool names are arbitrary text). */
  readonly uid: string;
  readonly allowUnknownArgs: boolean;
  readonly rows: readonly RuleRow[];
}

export interface ToolAuthDraft {
  readonly default: ToolAuthorizationDefault;
  readonly mode: ToolAuthorizationMode;
  readonly tools: Readonly<Record<string, ToolDraft>>;
}

/**
 * Closed vocabulary of denial reasons. Mirrors `ERROR_TYPES` in backend/tools/middleware/tool_policy.py (plus
 * `unknown`, the fallback for anything else): keep both in sync.
 */
export const TOOL_POLICY_REASONS = [
  'tool_not_allowed',
  'constraint_violation',
  'missing_argument',
  'expired',
  'invalid_arguments',
  'evaluation_error',
  'policy_denied',
  'unknown',
] as const;
export type ToolPolicyReason = typeof TOOL_POLICY_REASONS[number];

/**
 * Tool names are arbitrary text (`constructor`, `__proto__`...): the `tools` maps are built without a prototype and
 * only changed through these helpers, never with `name in tools` or `tools[name] = ...` on a plain object.
 */
type ToolMap = Readonly<Record<string, ToolDraft>>;

export const hasTool = (tools: ToolMap, name: string): boolean => Object.hasOwn(tools, name);

function copyTools(tools: ToolMap): Record<string, ToolDraft> {
  const out: Record<string, ToolDraft> = Object.create(null);
  for (const [key, value] of Object.entries(tools)) out[key] = value;
  return out;
}

export function withTool(tools: ToolMap, name: string, tool: ToolDraft): ToolMap {
  const out = copyTools(tools);
  out[name] = tool;
  return out;
}

export function withoutTool(tools: ToolMap, name: string): ToolMap {
  const out = copyTools(tools);
  delete out[name];
  return out;
}

let sequence = 0;
const nextId = (prefix: string) => `${prefix}${++sequence}`;

export const SERVER_TOOL_PREFIX = 'server:';
export const isServerTool = (name: string): boolean => name.toLowerCase().startsWith(SERVER_TOOL_PREFIX);

/** "server:web_search" -> "Web search". */
export function serverToolLabel(name: string): string {
  const raw = (isServerTool(name) ? name.slice(SERVER_TOOL_PREFIX.length) : name).replaceAll('_', ' ').trim();
  return raw ? raw.charAt(0).toUpperCase() + raw.slice(1) : name;
}

export function newToolDraft(): ToolDraft {
  return { uid: nextId('t'), allowUnknownArgs: false, rows: [] };
}

export function newRow(arg = '', rule: ArgRule = defaultRule('exact')): RuleRow {
  return { key: nextId('r'), arg, rule };
}

/** AC-35: a new policy blocks unlisted tools but only observes. */
export function newToolAuthDraft(): ToolAuthDraft {
  return { default: 'deny', mode: 'observe', tools: Object.create(null) as ToolMap };
}

export function defaultRule(type: ArgRuleType): ArgRule {
  switch (type) {
    case 'any': return { type };
    case 'exact': return { type, value: '' };
    case 'one_of':
    case 'not_one_of': return { type, values: [] };
    case 'pattern':
    case 'regex':
    case 'url_pattern': return { type, pattern: '' };
    case 'range': return { type };
    case 'subpath': return { type, root: '' };
    case 'url_safe': return { type, allow_domains: [] };
    case 'cidr': return { type, cidr: '' };
    case 'shlex': return { type, allow: [] };
  }
}

const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v);

/** Builds a draft from a stored config, tolerating anything unexpected (the form must open whatever is stored). */
export function draftFromConfig(config: unknown): ToolAuthDraft {
  if (!isRecord(config)) return newToolAuthDraft();
  const tools: Record<string, ToolDraft> = Object.create(null);
  if (isRecord(config.tools)) {
    for (const [name, rawRule] of Object.entries(config.tools)) {
      const rule = isRecord(rawRule) ? rawRule : {};
      const rows = isRecord(rule.args)
        ? Object.entries(rule.args)
          .filter(([, r]) => isRecord(r) && ARG_RULE_TYPES.includes(r.type as ArgRuleType))
          .map(([arg, r]) => newRow(arg, r as unknown as ArgRule))
        : [];
      tools[name] = { uid: nextId('t'), allowUnknownArgs: rule.allow_unknown_args === true, rows };
    }
  }
  return {
    default: config.default === 'allow' ? 'allow' : 'deny',
    mode: config.mode === 'enforce' ? 'enforce' : 'observe',
    tools,
  };
}

function cleanRule(rule: ArgRule): ArgRule {
  if (rule.type !== 'range') return rule;
  const out: { type: 'range'; min?: number; max?: number } = { type: 'range' };
  if (rule.min !== undefined) out.min = rule.min;
  if (rule.max !== undefined) out.max = rule.max;
  return out;
}

export function draftToConfig(draft: ToolAuthDraft): ToolAuthorizationConfig {
  const tools: ToolAuthorizationConfig['tools'] = Object.create(null);
  for (const [name, tool] of Object.entries(draft.tools)) {
    const args: Record<string, ArgRule> = Object.create(null);
    for (const row of tool.rows) args[row.arg] = cleanRule(row.rule);
    tools[name] = { args, allow_unknown_args: tool.allowUnknownArgs };
  }
  return { default: draft.default, mode: draft.mode, tools };
}

// ---- Argument schemas ----

const SCALAR_TYPES = new Set(['integer', 'number', 'boolean']);

/** Argument names a known schema declares (`properties`). */
export function schemaArgNames(schema: unknown): string[] | null {
  if (!isRecord(schema) || !isRecord(schema.properties)) return null;
  const names = Object.keys(schema.properties);
  return names.length > 0 ? names : null;
}

/** Declared scalar type of an argument (`integer`/`number`/`boolean`), or null if it is a string or unknown. */
export function schemaArgScalarType(schema: ToolArgsSchema | Record<string, unknown> | undefined, arg: string): string | null {
  if (!schema || !isRecord(schema.properties)) return null;
  const prop = Object.hasOwn(schema.properties, arg) ? schema.properties[arg] : undefined;
  const type = isRecord(prop) ? prop.type : undefined;
  return typeof type === 'string' && SCALAR_TYPES.has(type) ? type : null;
}

/** Converts typed text to a number/boolean only when the argument's schema declares it; otherwise keeps the string. */
export function parseScalar(raw: string, scalarType: string | null): ArgRuleScalar {
  if (scalarType === 'integer' && /^-?\d+$/.test(raw.trim())) return Number(raw.trim());
  if (scalarType === 'number' && /^-?\d+(\.\d+)?$/.test(raw.trim())) return Number(raw.trim());
  if (scalarType === 'boolean') {
    const v = raw.trim().toLowerCase();
    if (v === 'true') return true;
    if (v === 'false') return false;
  }
  return raw;
}

// ---- Ids ----

export type RulePart = 'arg' | 'type' | 'value' | 'min' | 'max';

export const ruleFieldId = (toolUid: string, rowKey: string, part: RulePart): string => `mw-ta-${toolUid}-${rowKey}-${part}`;

// ---- Validation ----

/** Rule fields still empty or inconsistent. Returns the field that holds the problem and a message key. */
function ruleProblem(rule: ArgRule): { part: RulePart; key: string } | null {
  switch (rule.type) {
    case 'one_of':
    case 'not_one_of': return rule.values.length === 0 ? { part: 'value', key: 'emptyList' } : null;
    case 'url_safe': return rule.allow_domains.length === 0 ? { part: 'value', key: 'emptyList' } : null;
    case 'shlex': return rule.allow.length === 0 ? { part: 'value', key: 'emptyList' } : null;
    case 'pattern':
    case 'regex':
    case 'url_pattern': return rule.pattern.trim() ? null : { part: 'value', key: 'emptyText' };
    case 'subpath': return rule.root.trim() ? null : { part: 'value', key: 'emptyText' };
    case 'cidr': return rule.cidr.trim() ? null : { part: 'value', key: 'emptyText' };
    case 'range': {
      if (rule.min === undefined && rule.max === undefined) return { part: 'min', key: 'rangeNeedsOne' };
      if (rule.min !== undefined && rule.max !== undefined && rule.min > rule.max) return { part: 'min', key: 'rangeOrder' };
      return null;
    }
    default: return null;
  }
}

/** Blocking problems of the rows, keyed by the id of the control that holds them (insertion order = visual order). */
export function ruleErrors(draft: ToolAuthDraft, t: TFunction<'common'>): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const tool of Object.values(draft.tools)) {
    const seen = new Set<string>();
    for (const row of tool.rows) {
      const arg = row.arg.trim();
      if (!arg) errors[ruleFieldId(tool.uid, row.key, 'arg')] = t('middlewareForm.toolAuth.validation.argRequired');
      else if (seen.has(arg)) errors[ruleFieldId(tool.uid, row.key, 'arg')] = t('middlewareForm.toolAuth.validation.argDuplicated');
      seen.add(arg);
      const problem = ruleProblem(row.rule);
      if (problem) {
        errors[ruleFieldId(tool.uid, row.key, problem.part)] = t(`middlewareForm.toolAuth.validation.${problem.key}`);
      }
    }
  }
  return errors;
}

/** Inline flags at the start of a pattern (`(?i)`) are valid in the backend engine but not in JavaScript. */
export function regexLooksInvalid(pattern: string): boolean {
  if (!pattern) return false;
  try {
    new RegExp(pattern.replace(/^\(\?[a-z]+\)/, ''), 'u');
    return false;
  } catch {
    return true;
  }
}

/** Non-blocking regex warnings (the backend is the authority), keyed by the id of the value control. */
export function regexWarnings(draft: ToolAuthDraft, t: TFunction<'common'>): Record<string, string> {
  const warnings: Record<string, string> = {};
  for (const tool of Object.values(draft.tools)) {
    for (const row of tool.rows) {
      if (row.rule.type === 'regex' && regexLooksInvalid(row.rule.pattern)) {
        warnings[ruleFieldId(tool.uid, row.key, 'value')] = t('middlewareForm.toolAuth.warnings.regexInvalid');
      }
    }
  }
  return warnings;
}

export type ToolAuthWarningKey = 'observe' | 'denyNoPlatform' | 'denyEmptyObserve' | 'allowEmpty';

/**
 * Non-blocking notes about the policy as a whole. `platformToolNames` is null while the catalog is unknown
 * (not loaded or failed): the platform warning is then skipped instead of guessed.
 */
export function policyWarnings(draft: ToolAuthDraft, platformToolNames: ReadonlySet<string> | null): ToolAuthWarningKey[] {
  const warnings: ToolAuthWarningKey[] = [];
  const selected = Object.keys(draft.tools);
  if (draft.mode === 'observe') warnings.push('observe');
  if (draft.default === 'deny') {
    if (platformToolNames && !selected.some((name) => platformToolNames.has(name))) warnings.push('denyNoPlatform');
    if (selected.length === 0 && draft.mode === 'observe') warnings.push('denyEmptyObserve');
  } else if (selected.length === 0) {
    warnings.push('allowEmpty');
  }
  return warnings;
}

// ---- Server (422) errors ----

export interface LocatedServerError {
  readonly id: string;
  readonly reason: string;
}

const SERVER_PREFIX = 'invalid config for tool_authorization (';

/**
 * Finds the control a backend 422 points at. The backend reports `tools.<tool>.args.<arg>[.<field>]`; tool and
 * argument names may contain dots, so the path is matched against the known tools and rows (longest match)
 * instead of being split. Returns null when the error is not about a rule, so the form shows it as general.
 */
export function locateServerError(message: string, draft: ToolAuthDraft): LocatedServerError | null {
  const start = message.indexOf(SERVER_PREFIX);
  if (start < 0) return null;
  const after = message.slice(start + SERVER_PREFIX.length);
  let best: { prefixLength: number; tool: ToolDraft; row: RuleRow } | null = null;
  for (const [name, tool] of Object.entries(draft.tools)) {
    for (const row of tool.rows) {
      const prefix = `tools.${name}.args.${row.arg}`;
      const next = after.charAt(prefix.length);
      if (after.startsWith(prefix) && (next === ')' || next === '.') && (!best || prefix.length > best.prefixLength)) {
        best = { prefixLength: prefix.length, tool, row };
      }
    }
  }
  if (!best) return null;
  const field = after.charAt(best.prefixLength) === '.' ? after.slice(best.prefixLength + 1, after.indexOf(')', best.prefixLength)) : '';
  const close = after.indexOf('): ', best.prefixLength);
  const reason = close >= 0 ? after.slice(close + 3).split(/["\\\n]/)[0].trim() : '';
  let part: RulePart = 'value';
  if (best.row.rule.type === 'any') part = 'type';
  else if (field === 'min' || field === 'max') part = field;
  else if (best.row.rule.type === 'range') part = 'min';
  return { id: ruleFieldId(best.tool.uid, best.row.key, part), reason };
}
