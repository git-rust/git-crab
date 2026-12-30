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

// Use the checkout and captures from tools/ce/benchmark/tools/e8/exchange.md, without altering them.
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

test('a shared GraphQL type name does not hide a different return or argument kind', () => {
  function issue(kind, input) {
    const state = { name: 'state', type: wrapped('LIST', { name: 'IssueState', kind: input }), defaultValue: null };
    return snapshot([field('issue', wrapped('NON_NULL', { name: 'Issue', kind }), [state])]);
  }
  const diff = rootDiff(issue('OBJECT', 'ENUM'), issue('INTERFACE', 'SCALAR'));
  const row = diff.rows['Query.issue'];
  assert.equal(diff.totals.query.matched, 0);
  assert.deepEqual(row.differences, ['kind', 'state.kind']);
  assert.equal(row.ce.type, 'Issue!');
  assert.equal(row.ce.kind, 'OBJECT');
  assert.equal(row.forge.arguments.state.type, '[IssueState]');
  assert.equal(row.forge.arguments.state.kind, 'SCALAR');
});

test('compare argument deprecation and preserve earlier captures without that metadata', () => {
  function schema(metadata) {
    const arg = { name: 'organizationId', type: scalar('ID'), defaultValue: null, ...metadata };
    return snapshot([field('topics', scalar('String'), [arg])]);
  }
  const ce = schema({ isDeprecated: true, deprecationReason: 'Experiment' });
  const compare = (metadata) => rootDiff(ce, schema(metadata)).rows['Query.topics'];
  for (const metadata of [
    { isDeprecated: true, deprecationReason: 'Retired' },
    { isDeprecated: false, deprecationReason: null },
  ]) {
    const row = compare(metadata);
    assert.deepEqual(row.differences, ['organizationId.deprecation']);
    assert.equal(row.ce.arguments.organizationId.reason, 'Experiment');
    assert.equal(row.forge.arguments.organizationId.deprecated, metadata.isDeprecated);
  }
  assert.equal(compare({}).status, 'match');
  assert.equal(compare({}).forge.arguments.organizationId.deprecated, undefined);
  assert.throws(() => compare({ isDeprecated: false }), /deprecation/);
  assert.throws(() => compare({ deprecationReason: null }), /deprecation/);
  assert.throws(() => compare({ isDeprecated: true, deprecationReason: 42 }), /deprecation/);
});

test('missing introspection, incomplete wrappers and partial responses fail closed', () => {
  const good = snapshot([field('group', scalar('String'))]);
  for (const bad of [{}, { ...good, errors: [{ message: 'denied' }] },
    snapshot([field('group', { kind: 'NON_NULL' })]),
    snapshot([field('group', { name: 'Group' })]),
    snapshot([field('group', scalar('String')), field('group', scalar('ID'))])]) {
    assert.throws(() => rootDiff(good, bad));
  }
});

const { createHash, randomUUID } = require('node:crypto');
const { compareResponses, compareRun } = require('./graphql_catalog.cjs');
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
        const preferencesDenied = role === 'revoked' && name === 'getUserWorkItemsPreferences';
        const hidden = role === 'revoked' && ['workItem', 'mergeRequest', 'project', 'namespace'].includes(root);
        rows.push({ name, role, variables: { path: 'String', fullPath: 'ID!' }, result: {
          data: missing ? null : { [root]: root === 'gitpodEnabled' ? 'disabled' : hidden ? 'null' : 'present' },
          error: missing ? 'ce_missing_field' : preferencesDenied ? 'preferences_denied'
            : hidden && root === 'workItem' ? 'denied' : null,
          pagination: [],
        } });
      }
    }
    return { run, side, candidate, binary_sha256: 'b'.repeat(64), upstream: '1d622aeef067af01274e9569ac3760c8c15c7e1d',
      bundle_sha256: hash, page_queries: documents.length, requests_executed: rows.length, rows };
  }
  return { docs, run, ce: evidence('ce'), forge: evidence('forge') };
}

test('the GraphQL candidate takes precedence over the historical benchmark setting', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const env = { FORGE_TEST_GRAPHQL_RUN: run, E8_FORGE_SHA: candidate };
  assert.equal(compareRun(docs, ce, forge, env).candidate, candidate);
  env.FORGE_TEST_GRAPHQL_SHA = 'b'.repeat(40);
  assert.throws(() => compareRun(docs, ce, forge, env), /unrelated ce browser evidence/);
  delete env.E8_FORGE_SHA;
  env.FORGE_TEST_GRAPHQL_SHA = candidate;
  assert.equal(compareRun(docs, ce, forge, env).candidate, candidate);
});

test('complete paired evidence separates upstream missing field and pagination drift', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const report = compareResponses(docs, ce, forge, run, candidate);
  assert.deepEqual(report.requests_executed, { ce: 136, forge: 136 });
  assert.equal(report.rows.filter((row) => row.status === 'known_ce_missing_field').length, 2);
  assert.equal(report.differences, 0);
  const commits = forge.rows.find((row) => row.name === 'getCommitList' && row.role === 'owner');
  commits.result.pagination = [{ hasNextPage: true, hasPreviousPage: false, startCursor: true, endCursor: true, nodes: 1 }];
  assert.equal(compareResponses(docs, ce, forge, run, candidate).differences, 1);
});

test('the revoked actor keeps currentUser and both namespace preferences are denied', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const compare = () => compareResponses(docs, ce, forge, run, candidate);
  const preferences = (side) => side.rows.filter((row) => row.name === 'getUserWorkItemsPreferences');
  assert.deepEqual(preferences(compare()).map((row) => row.status), ['match', 'match']);
  for (const side of [ce, forge]) {
    const [owner, revoked] = preferences(side);
    for (const error of [null, 'denied', 'unexpected_graphql_errors']) {
      revoked.result.error = error;
      assert.throws(compare, /revoked getUserWorkItemsPreferences/);
    }
    revoked.result.error = 'preferences_denied';
    owner.result.error = 'preferences_denied';
    assert.throws(compare, /owner getUserWorkItemsPreferences/);
    owner.result.error = null;
    revoked.result.data.currentUser = 'null';
    assert.throws(compare, /response_contract/);
    revoked.result.data.currentUser = 'present';
    revoked.result.pagination = [{ hasNextPage: false }];
    assert.throws(compare, /pagination_contract/);
    revoked.result.pagination = [];
  }
});

test('application flag differences count for both roles without accepting arbitrary response values', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const compare = (options) => compareResponses(docs, ce, forge, run, candidate, options);
  const flags = (side) => side.rows.filter((row) => row.name === 'getApplicationInfo');
  assert.deepEqual(flags(ce).map((row) => row.role), ['owner', 'revoked']);
  for (const side of [ce, forge]) {
    for (const row of flags(side)) row.result.data.gitpodEnabled = 'present';
  }
  assert.throws(() => compare(), /response_contract/);
  for (const row of flags(ce)) row.result.data.gitpodEnabled = 'disabled';
  for (const row of flags(forge)) row.result.data.gitpodEnabled = 'enabled';
  const result = compare();
  assert.equal(result.differences, 2);
  assert.deepEqual(flags(result).map((row) => row.status), ['different', 'different']);
  for (const row of flags(ce)) row.result.data.gitpodEnabled = 'enabled';
  assert.equal(compare().differences, 0);
  flags(ce)[0].result.data.gitpodEnabled = 'PRIVATE_FIXTURE_DATA';
  flags(forge)[1].result.pagination = [{ hasNextPage: false }];
  const rejected = compare({ collectFailures: true });
  assert.equal(rejected.differences, 2);
  assert.equal(flags(rejected)[0].ce.failure, 'response_contract');
  assert.equal(flags(rejected)[1].forge.failure, 'pagination_contract');
  assert.ok(!JSON.stringify(rejected).includes('PRIVATE_FIXTURE_DATA'));
});

test('pagination must be possible for the observed root even when both sides agree', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const compare = (options) => compareResponses(docs, ce, forge, run, candidate, options);
  const page = { hasNextPage: false, hasPreviousPage: false, startCursor: false, endCursor: false, nodes: 0 };
  const requests = (side) => side.rows.filter((row) => row.name === 'getProjectMergeRequests');
  for (const side of [ce, forge]) requests(side)[0].result.pagination = [page];
  assert.equal(compare().differences, 0);

  for (const side of [ce, forge]) {
    const [owner, revoked] = requests(side);
    owner.result.pagination = [{}];
    revoked.result.pagination = [page]; // private root is null
    side.rows[6].result = { error: 'pagination_contract' };
  }
  const missing = ce.rows.find((row) => row.result.error === 'ce_missing_field');
  missing.result.pagination = [page];
  assert.throws(() => compare(), /pagination_contract/);
  const report = compare({ collectFailures: true });
  assert.equal(report.differences, 4);
  for (const row of [...requests(report), report.rows[6]]) {
    assert.equal(row.ce.failure, 'pagination_contract');
    assert.equal(row.forge.failure, 'pagination_contract');
  }
  assert.equal(report.rows[ce.rows.indexOf(missing)].ce.failure, 'pagination_contract');
});

test('browser pagination follows the final server selections, including fragments and aliases', {
  skip: !process.env.GRAPHQL_MODULE,
}, () => {
  const gql = require(process.env.GRAPHQL_MODULE);
  const { verifyBrowserPagination } = require('./graphql_catalog.cjs');
  const queries = ['getProjectMergeRequests', 'getCommitList', 'projectWorkItemAwardEmojis',
    'workItemNotesByIid', 'workItemTreeQuery', 'savedViews', 'getPaginatedTree'].map((name) => ({
    name, query: 'query { results { ...Page } } fragment Page on Connection { pageInfo { endCursor } }',
  }));
  queries.push({ name: 'currentUser', query: 'query { currentUser { id } }' });
  verifyBrowserPagination(gql, queries);
  assert.throws(() => verifyBrowserPagination(gql, queries.slice(1)), /pageInfo/);
  const extra = { name: 'reviewDrawer', query: 'query { pageInfo: metadata { id } }' };
  assert.throws(() => verifyBrowserPagination(gql, [...queries, extra]), /pageInfo/);
  queries[0].query = 'query { results { info: pageInfo { endCursor } } }';
  assert.throws(() => verifyBrowserPagination(gql, queries), /pageInfo/);
});

test('matching pages cannot count for queries that never select pageInfo', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const page = { hasNextPage: false, hasPreviousPage: false, startCursor: false, endCursor: false, nodes: 0 };
  const names = ['reviewDrawer', 'currentUser', 'workspaceAutocompleteUsersSearch'];
  for (const side of [ce, forge]) {
    for (const row of side.rows) {
      if (names.includes(row.name) && row.role === 'owner') row.result.pagination = [page];
    }
  }
  assert.throws(() => compareResponses(docs, ce, forge, run, candidate), /pagination_contract for owner reviewDrawer/);
  const report = compareResponses(docs, ce, forge, run, candidate, { collectFailures: true });
  assert.equal(report.differences, names.length);
  for (const name of names) {
    const [owner, revoked] = report.rows.filter((row) => row.name === name);
    assert.deepEqual(owner.ce, { failure: 'pagination_contract' });
    assert.deepEqual(owner.forge, owner.ce);
    assert.equal(revoked.status, 'match');
  }
});

test('work item discussions require the selected PageInfo and respect the requested page size', () => {
  const { docs, ce, forge, run } = pairedFixture();
  const compare = (options) => compareResponses(docs, ce, forge, run, candidate, options);
  const notes = (side) => side.rows.filter((row) => row.name === 'workItemNotesByIid');
  const page = { hasNextPage: true, hasPreviousPage: false, startCursor: true, endCursor: true, nodes: 15 };
  for (const nodes of [null, 15]) {
    for (const side of [ce, forge]) notes(side)[0].result.pagination = [{ ...page, nodes }];
    assert.equal(compare().differences, 0);
  }
  const invalidPages = [[null], [page, page], [{ ...page, nodes: 16 }], [{ ...page, edges: 15 }]];
  for (const key of Object.keys(page)) {
    const partial = { ...page };
    delete partial[key];
    invalidPages.push([partial]);
  }
  for (const invalid of invalidPages) {
    for (const side of [ce, forge]) notes(side)[0].result.pagination = invalid;
    assert.throws(() => compare(), /pagination_contract for owner workItemNotesByIid/);
    const [owner, revoked] = notes(compare({ collectFailures: true }));
    assert.deepEqual(owner.ce, { failure: 'pagination_contract' });
    assert.deepEqual(owner.forge, owner.ce);
    assert.equal(owner.status, 'different');
    assert.equal(revoked.status, 'match');
  }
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

test('rebuild the nested list signatures in the pinned CE introspection', {
  skip: !process.env.GRAPHQL_MODULE,
}, () => {
  const gql = require(process.env.GRAPHQL_MODULE);
  const source = readFileSync(join(__dirname, 'graphql_introspection.graphql'), 'utf8');
  // buildClientSchema checks all fields, including types outside the selected browser queries.
  const schema = gql.buildSchema(`
    type Query { gitpodEnabled: Boolean }
    type SearchBlobLine { highlights: [[Int!]!] }
    type VulnerabilityDetailCodeFlows { items: [[VulnerabilityDetailCodeFlowNode!]!]! }
    type VulnerabilityDetailCodeFlowNode { label: String }
  `);
  const result = gql.graphqlSync({ schema, source, operationName: 'IntrospectionQuery' });
  assert.equal(result.errors, undefined);
  const rebuilt = gql.buildClientSchema(result.data);
  for (const [name, field] of [['SearchBlobLine', 'highlights'], ['VulnerabilityDetailCodeFlows', 'items']]) {
    assert.equal(String(rebuilt.getType(name).getFields()[field].type),
      String(schema.getType(name).getFields()[field].type));
  }
});

test('retain deprecated arguments and input types whose last field was deprecated', {
  skip: !process.env.GRAPHQL_MODULE,
}, () => {
  const gql = require(process.env.GRAPHQL_MODULE);
  const source = readFileSync(join(__dirname, 'graphql_introspection.graphql'), 'utf8');
  const schema = gql.buildSchema(`
    directive @legacy(size: Int @deprecated(reason: "old directive")) on FIELD
    type Query { projects(legacy: LegacyInput @deprecated(reason: "old argument")): Boolean }
    input LegacyInput { limit: Int @deprecated(reason: "old input") }
  `);
  const result = gql.graphqlSync({ schema, source, operationName: 'IntrospectionQuery' });
  assert.equal(result.errors, undefined);
  const rebuilt = gql.buildClientSchema(result.data);
  assert.deepEqual(gql.validateSchema(rebuilt), []);
  assert.equal(rebuilt.getDirective('legacy').args[0].deprecationReason, 'old directive');
  assert.equal(rebuilt.getType('LegacyInput').getFields().limit.deprecationReason, 'old input');
  assert.equal(rebuilt.getQueryType().getFields().projects.args[0].deprecationReason, 'old argument');
});

test('live schema validation separates root signatures, 67 documents and zero browser requests', {
  skip: !process.env.GRAPHQL_MODULE,
}, () => {
  const gql = require(process.env.GRAPHQL_MODULE);
  assert.equal(gql.version, '16.11.0');
  const { pairedSchemas } = require('./graphql_catalog.cjs');
  const ids = require('../fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json').graphql_roots;
  const source = readFileSync(join(__dirname, 'graphql_introspection.graphql'), 'utf8');
  function introspect(ce) {
    const types = ['Query', 'Mutation', 'Subscription'].map((kind) => {
      if (!ce && kind === 'Subscription') return '';
      const fields = ids.filter((id) => id.startsWith(kind + '.')).map((id) => {
        const name = id.split('.')[1];
        return name + ': ' + (id === 'Query.project' ? 'ProjectPermissions' : 'Boolean');
      });
      return 'type ' + kind + ' { ' + fields.join(' ') + ' }';
    });
    types.push('type ProjectPermissions { users: AutocompletedUser read: Boolean '
      + (ce ? '' : 'generateDescription: Boolean') + ' }');
    types.push('interface User { compositeIdentityEnforced: Boolean }');
    types.push('type AutocompletedUser implements User { compositeIdentityEnforced: Boolean' + (ce ? '!' : '') + ' }');
    const schema = gql.buildSchema(types.join('\n'));
    const result = gql.graphqlSync({ schema, source, operationName: 'IntrospectionQuery' });
    assert.equal(result.errors, undefined);
    return result;
  }

  const ce = introspect(true);
  const forge = introspect(false);
  const docs = control.browser.observed_operations.map(({ name }) => ({
    name, query: name === 'projectGenerateDescriptionPermissions'
      ? 'query { project { generateDescription } }' : 'query { gitpodEnabled }',
  }));
  docs.push({ name: 'mergeRequestSetSubscription', query: 'mutation { mergeRequestSetSubscription }' });
  const result = pairedSchemas(gql, docs, ce, forge);
  assert.deepEqual(result.documents_validated, { ce: 67, forge: 67 });
  assert.equal(result.requests_executed, 0);
  assert.deepEqual(result.roots.totals.subscription, { ce: 44, forge: 0, matched: 0 });
  assert.equal(result.operations.filter((op) => op.ce === 'known_ce_missing_field').length, 1);
  assert.ok(result.operations.every((op) => op.forge === 'valid' && op.ce !== 'invalid'));
  assert.throws(() => pairedSchemas(gql, docs.slice(1), ce, forge), /Incomplete/);
  assert.throws(() => pairedSchemas(gql, docs, forge, ce), /root inventory/);
  const auto = docs.find((op) => op.name === 'workspaceAutocompleteUsersSearch');
  const users = 'users { compositeIdentityEnforced ...UserIdentity }';
  auto.query = `query { first: project { ${users} } second: project { ${users} } }
    fragment UserIdentity on User { compositeIdentityEnforced }`;
  const report = pairedSchemas(gql, docs, ce, forge);
  assert.deepEqual(report.operations.find((op) => op.name === auto.name), { name: auto.name, ce: 'invalid', forge: 'valid',
    ce_reason: 'autocomplete_identity_nullability' });
  const selected = docs.map(({ name }) => name);
  const fixture = require('../fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json');
  const inventory = fixture.graphql_operations;
  assert.deepEqual(report.operations.map(({ name }) => name), selected);
  assert.deepEqual(report.documents_validated, { ce: 67, forge: 67 });
  assert.equal(report.requests_executed, 0);
  assert.equal(report.unselected_operations.length, 924);
  assert.deepEqual(report.unselected_operations, inventory.filter((name) => !selected.includes(name)));
  // A substitution outside the bundle preserves both selection and catalog size.
  try {
    fixture.graphql_operations = inventory.map((name) =>
      name === report.unselected_operations[0] ? 'substitutedOperation' : name);
    assert.throws(() => pairedSchemas(gql, docs, ce, forge), /operation inventory/);
  } finally {
    fixture.graphql_operations = inventory;
  }
  const inspect = () => pairedSchemas(gql, docs, ce, forge).operations.find((op) => op.name === auto.name);
  auto.query = auto.query.replace('second: project', 'PRIVATE_UNKNOWN_FIELD second: project');
  assert.deepEqual(inspect(), { name: auto.name, ce: 'invalid', forge: 'invalid' });
  auto.query = `query { project { ${users} } } fragment UserIdentity on User { compositeIdentityEnforced }`;
  assert.deepEqual(inspect(), { name: auto.name, ce: 'invalid', forge: 'valid' });
  docs[0].query = 'query { PRIVATE_UNKNOWN_FIELD }';
  const invalid = pairedSchemas(gql, docs, ce, forge).operations;
  assert.equal(invalid[0].ce, 'invalid');
  assert.equal(invalid[0].forge, 'invalid');
  assert.ok(!JSON.stringify(invalid).includes('PRIVATE_UNKNOWN_FIELD'));
});
