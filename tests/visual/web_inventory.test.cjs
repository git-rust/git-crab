'use strict';

const assert = require('node:assert/strict');
const { mkdirSync, mkdtempSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const test = require('node:test');
const { validate } = require('./web_inventory.cjs');

test('local handlers, migrated scenario paths and all row errors', t => {
  const root = mkdtempSync(join(tmpdir(), 'web-inventory-'));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  mkdirSync(join(root, 'tests/server'), { recursive: true });
  writeFileSync(join(root, 'tests/server/scenario.rs'), '');
  writeFileSync(join(root, 'view.rs'), 'pub async fn show() {}');
  const row = { family: 'labels', state: 'group', handler: 'view.rs#show',
    kind: 'upstream', test: 'scenario.py' };
  const result = validate(root, [row]);
  assert.equal(result.categories.upstream, 1);
  writeFileSync(join(root, 'view.rs'), 'fn show_new() {}');
  assert.throws(() => validate(root, [row, { ...row, state: 'detail', test: 'gone.py' }, row]), error => {
    assert.match(error.message, /labels group.*view.rs#show/);
    assert.match(error.message, /labels detail.*gone.py/);
    assert.match(error.message, /labels group.*duplicate/);
    return true;
  });
});

test('missing pages must be explicit and upstream requires a test', () => {
  const row = { family: 'labels', state: 'group', handler: '-', kind: 'missing', test: '-' };
  assert.equal(validate(__dirname, [row]).categories.missing, 1);
  assert.throws(() => validate(__dirname, [{ ...row, kind: 'upstream' }]), /missing handler/);
  assert.throws(() => validate(__dirname, [{ ...row, kind: 'unknown' }]), /unknown category/);
});
