const { test } = require('node:test');
const { resolve } = require('node:path');
const assert = require('node:assert/strict');
const gql = require(process.env.GRAPHQL_MODULE);
const { hasClient, projection } = require('./graphql_documents.cjs');
const { sourceProof } = require('./graphql_imports.cjs');
const { diagnose } = require('./graphql_variables.cjs');
const { collectFields } = require(resolve(process.env.GRAPHQL_MODULE, 'execution/collectFields.js'));

const ce = gql.buildSchema(`
  type Query { project: Project! }
  type Project { title: String!, notes: Notes! }
  type Notes { pageInfo: PageInfo! }
  type PageInfo { hasNextPage: Boolean! }
`);
const broken = gql.buildSchema('type Query { project: Project! } type Project { title: String! }');
const recipe = {
  kind: 'query',
  directClient: false,
  query: `query Card($show: Boolean = true) { project { ...Details } }
          fragment Details on Project { headline: title notes @include(if: $show) { pageInfo { hasNextPage } } }`,
};

const source = 'app/assets/javascripts/cards/read.graphql';
const details = 'app/assets/javascripts/cards/details.graphql';
const paging = 'app/assets/javascripts/shared/paging.graphql';
const imported = {
  [source]: '#import "./details.graphql"\nquery Card { project { ...Details } }',
  [details]: '#import "~/shared/paging.graphql"\nfragment Details on Project { headline: title notes { ...Paging } }',
  [paging]: 'fragment Paging on Notes { pageInfo { hasNextPage } }',
};
const transmitted = gql.print(gql.parse(Object.values(imported).join('\n')));
function proof(changes = {}, query = transmitted, schema = ce, entry = {}) {
  const operation = { source, line: 2, document_mentions_client: false, ...entry };
  return sourceProof(gql, schema, { ...imported, ...changes }, 'Card', operation, () => ({ query }));
}

test('a comment is not an Apollo local selection', () => {
  assert.equal(hasClient(gql, gql.parse('# @client\nquery Card { project { title } }')), false);
  assert.equal(hasClient(gql, gql.parse('query Card { project { title @client } }')), true);
  assert.equal(proof({ [paging]: 'fragment Paging on Notes { pageInfo @client { hasNextPage } }' }).status,
    'unsupported_directive');
  assert.equal(proof({ [paging]: 'fragment Paging on Notes { pageInfo @local { hasNextPage } }' }).status,
    'unsupported_directive');
});

test('fragments, aliases, variables and pagination survive projection and type validation', () => {
  const valid = projection(gql, ce, ce, recipe, new Set());
  assert.equal(valid.source_validation, 'valid');
  assert.equal(valid.candidate_validation, 'valid');
  assert.deepEqual(valid.roots, ['Query.project']);
  assert.deepEqual(valid.fragments, ['Details']);
  assert.equal(valid.page_info, true);
  assert.equal(valid.fields.find((field) => field.response_key === 'headline').type, 'String!');
  assert.equal(valid.selection, 'server');
  const changed = projection(gql, ce, broken, recipe, new Set(['Details:Project']));
  assert.equal(changed.selection, 'mixed');
  assert.equal(changed.candidate_validation, 'invalid');
  assert.equal(changed.source_validation, 'valid');
  assert.equal(changed.projected_sha256, valid.projected_sha256);
  const selections = diagnose(gql, collectFields, ce, 'Card', recipe.query);
  assert.deepEqual(selections.initial, ['Query.project']);
  assert.deepEqual(selections.switches, []); // The directive only gates a nested selection.
  assert.equal(selections.variables[0].default, 'true');

  const typed = gql.buildSchema(`
    enum State { READY STOPPED }
    input Payload { names: [String!]!, state: State!, steps: [Int!]! = [1] }
    type Query { item(input: Payload!): Boolean!, note: String }
  `);
  const query = `query Card($arg: Payload!, $flag: Boolean! = false) {
    ...Details @include(if: $flag)
    note @skip(if: $flag)
  }
  fragment Details on Query { alias: item(input: $arg) }`;
  const switches = diagnose(gql, collectFields, typed, 'Card', query);
  assert.deepEqual(switches.initial, ['Query.note']);
  assert.deepEqual(switches.enable, { 'Query.item': { flag: true }, 'Query.note': {} });
  assert.deepEqual(switches.rejected, { null: 5, missing: 3, scalar: 2, enum: 1, unknown_field: 1 });
  const changedDefault = diagnose(gql, collectFields, typed, 'Card', query.replace('= false', '= true'));
  assert.deepEqual(changedDefault.initial, ['Query.item']);
  assert.deepEqual(changedDefault.enable['Query.note'], { flag: false });
  assert.throws(() => diagnose(gql, collectFields, typed, 'Card', query.replace('Boolean!', 'Int!')));
  const link = proof();
  assert.equal(link.status, 'verified');
  assert.deepEqual(link.fragments, [
    { source: details, name: 'Details', line: 2 }, { source: paging, name: 'Paging', line: 1 },
  ]);
  assert.match(link.projected_sha256, /^[0-9a-f]{64}$/);
  assert.deepEqual(proof({ [details]: imported[details].replace('~/', 'ee_else_ce/') }), link);
  assert.equal(proof({}, transmitted, broken).status, 'invalid_document');
  assert.throws(() => proof({}, transmitted, ce, { line: 3 }), /operation anchor/);
});

test('do not treat a missing subscription root as a validated operation', () => {
  const schema = gql.buildSchema('type Query { ok: Boolean } type Subscription { updates: String }');
  const op = { kind: 'subscription', query: 'subscription Sub { updates }' };
  const result = projection(gql, schema, broken, op, new Set());
  assert.equal(result.source_validation, 'valid');
  assert.equal(result.candidate_validation, 'missing_root');
});

test('reject a client-only directive in projected bytes', () => {
  const local = { ...recipe, query: 'query Card { project { title @client } }' };
  assert.throws(() => projection(gql, ce, ce, local, new Set()), /client selection/);
  assert.throws(() => diagnose(gql, collectFields, ce, 'Card', local.query), /client selection/);
  assert.equal(proof({}, transmitted.replace('headline: title', 'title')).status, 'projection_changed');
  for (const invalid of ['ee/private.graphql', './absent.graphql', '../../outside.graphql', './read.graphql']) {
    assert.equal(proof({ [details]: imported[details].replace('~/shared/paging.graphql', invalid) }).status,
      'unresolved_import');
  }
  assert.equal(proof({ [paging]: 'query Other { project { title } }' }).status, 'not_fragment');
  assert.equal(proof({ [source]: imported[source] + '\nquery Other { project { title } }' }).status,
    'not_sole_operation');
  assert.equal(proof({ [details]: imported[details] + '\n' + imported[paging] }).status, 'invalid_document');
  assert.equal(proof({ [paging]: imported[paging] + '\nfragment Extra on Notes { pageInfo { hasNextPage } }' }).status,
    'invalid_document');
});

test('pagination survives a response alias on the pageInfo field', () => {
  const operation = { kind: 'query', query: 'query Read { project { notes { cursor: pageInfo { hasNextPage } } } }' };
  const result = projection(gql, ce, null, operation, new Set());
  assert.equal(result.source_validation, 'valid');
  assert.equal(result.page_info, true);
  assert.equal(result.fields.find((field) => field.name === 'pageInfo').response_key, 'cursor');
});

test('a scalar aliased as pageInfo is not a pagination selection', () => {
  const operation = { kind: 'query', query: 'query Read { project { pageInfo: title } }' };
  const result = projection(gql, ce, null, operation, new Set());
  assert.equal(result.source_validation, 'valid');
  assert.equal(result.page_info, false);
});
