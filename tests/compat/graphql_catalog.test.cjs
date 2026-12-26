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

const { rootDiff } = require('./graphql_catalog.cjs');

const scalar = (name) => ({ kind: 'SCALAR', name });
const wrapped = (kind, ofType) => ({ kind, ofType });
const field = (name, type, args = []) => ({
  name, args, type, isDeprecated: false, deprecationReason: null,
});
function snapshot(query, mutation = [], subscription = []) {
  const types = [];
  function object(name, fields) {
    if (!fields.length) return null;
    types.push({ name, fields });
    return { name };
  }
  return { data: { __schema: {
    queryType: object('Query', query), mutationType: object('Mutation', mutation),
    subscriptionType: object('Subscription', subscription), types,
  } } };
}

test('root contracts compare defaults, wrappers, optional args and deprecation separately', () => {
  const str = scalar('String');
  const list = wrapped('LIST', str);
  const arg = { name: 'first', type: scalar('Int'), defaultValue: null };
  const filter = { name: 'filter', type: str, defaultValue: '"sample"' };
  const project = field('project', list, [arg, filter]);
  const changed = { ...project, type: wrapped('LIST', wrapped('NON_NULL', str)),
    isDeprecated: true, deprecationReason: 'Use projects',
    args: [{ ...arg, defaultValue: 'null' }, { ...filter, type: scalar('ID') },
      { ...arg, name: 'optional' }] };
  const ce = snapshot([project], [field('save', str)], [field('review', str)]);
  const forge = snapshot([field('extra', str), changed], [field('save', scalar('ID'))]);
  const diff = rootDiff(ce, forge);
  assert.deepEqual(diff.totals.subscription, { ce: 1, forge: 0, matched: 0 });
  assert.equal(diff.rows['Query.extra'].status, 'additional');
  assert.equal(diff.rows['Subscription.review'].status, 'missing');
  assert.deepEqual(diff.rows['Mutation.save'].differences, ['type']);
  const row = diff.rows['Query.project'];
  assert.equal(row.forge.type, '[String!]');
  assert.deepEqual(row.differences, ['nullability', 'deprecation', 'filter.type',
    'first.default', 'optional.additional']);
  assert.equal(row.ce.arguments.first.default, null);
  assert.equal(row.forge.arguments.first.default, 'null');
  assert.equal(rootDiff(ce, snapshot([{ ...project, args: [filter, arg] }]))
    .rows['Query.project'].status, 'match');
});

test('missing introspection, incomplete wrappers and partial responses fail closed', () => {
  const good = snapshot([field('group', scalar('String'))]);
  for (const bad of [{}, { ...good, errors: [{ message: 'denied' }] },
    snapshot([field('group', { kind: 'NON_NULL' })]),
    snapshot([field('group', scalar('String')), field('group', scalar('ID'))])]) {
    assert.throws(() => rootDiff(good, bad));
  }
});
