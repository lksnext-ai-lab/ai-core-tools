const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

const source = fs.readFileSync(path.join(__dirname, '../src/utils/dateFormat.ts'), 'utf8');
const fmt = {};
vm.runInNewContext(
  ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText,
  { exports: fmt, Intl, Date, Map, Number },
);
const utc = { timeZone: 'UTC' };

test('dates are yyyy/mm/dd and times 24-hour HH:mm without seconds', () => {
  assert.equal(fmt.formatDate('2026-11-30T07:05:09Z', utc), '2026/11/30');
  assert.equal(fmt.formatDateTime('2026-11-30T19:05:09Z', utc), '2026/11/30 19:05');
  assert.equal(fmt.formatTime('2026-11-30T19:05:09Z', utc), '19:05');
});

test('midnight is 00, never 24', () => {
  assert.equal(fmt.formatDateTime('2026-01-02T00:00:00Z', utc), '2026/01/02 00:00');
});

test('accepts Date objects and timestamps; local time zone by default', () => {
  const date = new Date(2026, 0, 5, 8, 3);
  assert.equal(fmt.formatDateTime(date), '2026/01/05 08:03');
  assert.equal(fmt.formatDate(date.getTime()), '2026/01/05');
});

test('invalid input renders a dash instead of "Invalid Date"', () => {
  assert.equal(fmt.formatDate('not a date'), '—');
  assert.equal(fmt.formatDateTime(''), '—');
  assert.equal(fmt.formatTime(Number.NaN), '—');
});
