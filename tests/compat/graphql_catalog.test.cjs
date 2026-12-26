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
const { CE_CHECKOUT, OUT, CONTROL = OUT } = process.env;
test('validate the original catalog and reject changes to either control', {
  skip: !CE_CHECKOUT || !OUT,
}, (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'graphql-control-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const output = join(dir, 'result.json');
  const catalog = join(CONTROL, 'graphql-catalog.json');
  const schema = join(CONTROL, 'ce-schema.json');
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

const { createHash, randomUUID } = require('node:crypto');
const { compareResponses } = require('./graphql_catalog.cjs');
const { browser_roots: roots } = require('../fixtures/ce-19.6.2/api-contracts.json');

const candidate = 'a'.repeat(40);
function pairedFixture() {
  const run = randomUUID();
  const documents = control.browser.observed_operations.map((row) => ({
    ...row, variables: { path: 'String', filter: 'String', fullPath: 'ID!' },
  }));
  const sidebar = { name: 'mergeRequestSetSubscription', variables: { subscribedState: 'Boolean!' } };
  const docs = [...documents, sidebar];
  const hash = createHash('sha256').update(JSON.stringify(docs) + '\n').digest('hex');
  function evidence(side) {
    const rows = [true, false, true, false].map((desired, index) => ({
      ...sidebar, role: index === 3 ? 'revoked' : 'reporter', result: {
        error: index === 3 ? 'denied' : null,
        desired, persisted: index === 3 || desired, owner_unchanged: true,
      },
    }));
    for (const { name } of documents) {
      for (const role of ['owner', 'revoked']) {
        const [root] = roots[name];
        const missing = side === 'ce' && name === 'projectGenerateDescriptionPermissions';
        const hidden = role === 'revoked' && ['workItem', 'mergeRequest', 'project', 'namespace'].includes(root);
        rows.push({ name, role, variables: { path: 'String', fullPath: 'ID!' }, result: {
          data: missing ? null : { [root]: hidden ? 'null' : 'present' },
          error: missing ? 'ce_missing_field' : hidden && root === 'workItem' ? 'denied' : null,
          pagination: [],
        } });
      }
    }
    return { run, side, candidate, binary_sha256: 'b'.repeat(64), upstream: '1d622aeef067af01274e9569ac3760c8c15c7e1d',
      bundle_sha256: hash, page_queries: documents.length, requests_executed: rows.length, rows };
  }
  return { docs, run, ce: evidence('ce'), forge: evidence('forge') };
}

test('complete paired evidence separates upstream missing field and pagination drift', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const report = compareResponses(docs, ce, forge, run, candidate);
  assert.deepEqual(report.requests_executed, { ce: 136, forge: 136 });
  assert.equal(report.rows.filter((row) => row.status === 'known_ce_missing_field').length, 2);
  assert.equal(report.differences, 0);
  forge.rows[4].result.pagination = [{ hasNextPage: true, endCursor: true, nodes: 1 }];
  assert.equal(compareResponses(docs, ce, forge, run, candidate).differences, 1);
});

test('reject fallback, dropped roles, repeats, wrong run, unexpected errors and lost writes', () => {
  const { docs, ce, forge, run } = pairedFixture();
  assert.throws(() => compareResponses(docs.slice(0, 2), ce, forge, run, candidate));
  for (const change of [
    (f) => f.rows.pop(),
    (f) => { f.rows[4] = f.rows[5]; },
    (f) => { f.side = 'ce'; },
    (f) => { f.run = randomUUID(); },
    (f) => { f.candidate = 'b'.repeat(40); },
    (f) => { f.binary_sha256 = 'a'.repeat(64); },
    (f) => { f.bundle_sha256 = 'a'.repeat(64); },
    (f) => { f.rows[3].result.persisted = false; },
    (f) => { f.rows[4].result.error = 'unexpected'; },
    (f) => { f.rows[5].result.data = { project: 'present' }; },
    (f) => { f.rows[5].variables.fullPath = 'private value'; },
    (f) => { f.rows[5].result.pagination = [{ endCursor: 'private value' }]; },
  ]) {
    const changed = structuredClone(forge);
    change(changed);
    assert.throws(() => compareResponses(docs, ce, changed, run, candidate));
  }
});

test('diagnostic comparison retains every rejected role without passing or copying response data', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const raw = 'PRIVATE_FIXTURE_DATA';
  ce.rows[0].result.owner_unchanged = false;
  ce.rows[4].result = { error: 'wrong_visibility', data: raw };
  forge.rows[4].result = { error: 'wrong_visibility', data: raw };
  forge.rows[5].result = { error: raw };
  forge.rows[6].result.pagination = [{ startCursor: raw }];
  const known = forge.rows.findIndex((row) => row.name === 'projectGenerateDescriptionPermissions');
  forge.rows[known].result = { error: 'unexpected_graphql_errors' };
  const measure = () => compareResponses(docs, ce, forge, run, candidate, { collectFailures: true });
  const result = measure();
  assert.equal(result.rows.length, 136);
  assert.equal(result.differences, 5);
  assert.equal(result.rows[0].ce.failure, 'mutation_contract');
  assert.equal(result.rows[4].status, 'different');
  assert.equal(result.rows[4].ce.failure, 'wrong_visibility');
  assert.equal(result.rows[4].forge.failure, 'wrong_visibility');
  assert.equal(result.rows[5].forge.failure, 'response_contract');
  assert.equal(result.rows[6].forge.failure, 'pagination_contract');
  assert.equal(result.rows[known].status, 'different');
  assert.equal(result.rows[known].forge.failure, 'unexpected_graphql_errors');
  assert.ok(!JSON.stringify(result).includes(raw));
  forge.rows.pop();
  assert.throws(measure, /Incomplete/);
});
