import { describe, expect, it } from 'vitest';
import {
  draftFromConfig,
  draftToConfig,
  hasTool,
  newToolDraft,
  newToolAuthDraft,
  withTool,
  withoutTool,
} from '../../src/utils/toolAuthorization';

describe('tool names that clash with Object.prototype', () => {
  const config = JSON.parse(`{
    "default": "deny", "mode": "enforce",
    "tools": {
      "constructor": { "args": { "toString": { "type": "exact", "value": "a" } }, "allow_unknown_args": false },
      "__proto__": { "args": { "__proto__": { "type": "any" } }, "allow_unknown_args": true }
    }
  }`);

  it('round-trips through the draft without losing or inheriting anything', () => {
    const draft = draftFromConfig(config);
    expect(Object.keys(draft.tools).sort()).toEqual(['__proto__', 'constructor']);
    const byName = new Map(Object.entries(draft.tools));
    expect(byName.get('constructor')?.rows.map((row) => row.arg)).toEqual(['toString']);
    expect(byName.get('__proto__')?.allowUnknownArgs).toBe(true);

    const out = JSON.parse(JSON.stringify(draftToConfig(draft)));
    expect(Object.keys(out.tools).sort()).toEqual(['__proto__', 'constructor']);
    expect(Object.keys(out.tools.__proto__.args)).toEqual(['__proto__']);
    expect(out.tools.constructor.args.toString).toEqual({ type: 'exact', value: 'a' });
  });

  it('does not see inherited properties as selected tools', () => {
    const empty = newToolAuthDraft();
    expect(hasTool(empty.tools, 'constructor')).toBe(false);
    expect(hasTool(empty.tools, '__proto__')).toBe(false);
    expect(hasTool(empty.tools, 'toString')).toBe(false);
  });

  it('adds and removes them as own entries, without touching the prototype', () => {
    let tools = newToolAuthDraft().tools;
    tools = withTool(tools, '__proto__', newToolDraft());
    tools = withTool(tools, 'constructor', newToolDraft());
    expect(Object.keys(tools).sort()).toEqual(['__proto__', 'constructor']);
    expect(Object.getPrototypeOf(tools)).toBeNull();
    tools = withoutTool(tools, '__proto__');
    expect(Object.keys(tools)).toEqual(['constructor']);
  });
});
