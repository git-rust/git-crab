const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const { mkdtempSync, readFileSync, rmSync, writeFileSync } = require('node:fs');
const { tmpdir } = require('node:os');
const { join } = require('node:path');
const test = require('node:test');
const control = require('../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');

test('both CE operation validation controls are pinned', () => {
  for (const hash of [control.catalog_sha256, control.ce_schema_sha256]) {
    assert.match(hash, /^[a-f0-9]{64}$/);
  }
});

// Use the checkout and captures from tools/e8/exchange.md, without altering them.
const { CE_CHECKOUT, OUT } = process.env;
test('validate the original catalog and reject changes to either control', {
  skip: !CE_CHECKOUT || !OUT,
}, (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'graphql-control-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const output = join(dir, 'result.json');
  const catalog = join(OUT, 'graphql-catalog.json');
  const schema = join(OUT, 'ce-schema.json');
  const run = (operations, ce) => spawnSync(process.execPath, [
    join(__dirname, 'graphql_catalog.cjs'), '--upstream', CE_CHECKOUT,
    '--graphql-module', join(CE_CHECKOUT, 'node_modules/graphql'),
    '--validate-operations', operations, '--ce-introspection', ce,
    '--forge-introspection', join(OUT, 'forge-schema.json'), '--output', output,
  ], { encoding: 'utf8' });
  const result = run(catalog, schema);
  assert.equal(result.status, 0, result.stderr);
  assert.equal(JSON.parse(readFileSync(output)).operations.length, control.totals.operations);
  const changed = join(dir, 'changed.json');
  for (const file of [catalog, schema]) {
    writeFileSync(changed, readFileSync(file, 'utf8') + ' ');
    const mismatch = file === catalog ? run(changed, schema) : run(catalog, changed);
    assert.notEqual(mismatch.status, 0);
    assert.match(mismatch.stderr, /Expected the original CE 19\.6\.2 catalog and introspection/);
  }
});
