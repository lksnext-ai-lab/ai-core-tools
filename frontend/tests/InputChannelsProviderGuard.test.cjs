const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

/**
 * Only `frontend/src/components/inputChannels/providers/` may name a provider key: the page, the hook, the
 * generic components and the translations stay provider-neutral (AD-16/AD-17).
 */
const SRC = path.join(__dirname, '../src');
const ALLOWED = path.join(SRC, 'components/inputChannels/providers') + path.sep;
const SKIPPED_DIRS = new Set(['node_modules', 'dist']);
const FORBIDDEN = /['"`]teams_bot['"`]/;

function walk(dir, out = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      if (!SKIPPED_DIRS.has(entry.name)) walk(full, out);
    } else {
      out.push(full);
    }
  }
  return out;
}

/** Files outside the allowed folder whose text contains a quoted provider key. */
function violations(files, read = (file) => fs.readFileSync(file, 'utf8')) {
  return files.filter((file) => !file.startsWith(ALLOWED) && FORBIDDEN.test(read(file)));
}

test('no generic file in frontend/src names the teams_bot provider key', () => {
  const files = walk(SRC);
  assert.ok(files.length > 100, 'the guard must actually scan the source tree');
  assert.deepEqual(violations(files).map((file) => path.relative(SRC, file)), []);
});

test('the provider folder and its registry do exist (the guard is not vacuous)', () => {
  const registry = path.join(ALLOWED, 'registry.ts');
  assert.ok(fs.readFileSync(registry, 'utf8').includes('teams_bot'));
});

test('negative control: a generic file naming the key is detected, the provider folder is not', () => {
  const memory = new Map([
    [path.join(SRC, 'pages/settings/Leaky.tsx'), `const key = 'teams_bot';`],
    [path.join(SRC, 'components/inputChannels/Leaky.tsx'), `const key = "teams_bot";`],
    [path.join(SRC, 'i18n/locales/en/common.json'), `{"teams_bot": "x"}`],
    [path.join(ALLOWED, 'teamsBot/Fine.ts'), `const key = 'teams_bot';`],
    [path.join(SRC, 'components/inputChannels/Tick.ts'), 'const key = `teams_bot`;'],
    [path.join(SRC, 'pages/settings/Clean.tsx'), `const key = 'other';`],
  ]);
  const found = violations([...memory.keys()], (file) => memory.get(file));
  assert.deepEqual(
    found.map((file) => path.relative(SRC, file)),
    ['pages/settings/Leaky.tsx', 'components/inputChannels/Leaky.tsx', 'i18n/locales/en/common.json', 'components/inputChannels/Tick.ts'],
  );
});
