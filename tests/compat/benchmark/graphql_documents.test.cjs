const { test } = require('node:test');
const assert = require('node:assert/strict');
const gql = require(process.env.GRAPHQL_MODULE);
const { hasClient, projection } = require('./graphql_documents.cjs');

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

test('a comment is not an Apollo local selection', () => {
  assert.equal(hasClient(gql, gql.parse('# @client\nquery Card { project { title } }')), false);
  assert.equal(hasClient(gql, gql.parse('query Card { project { title @client } }')), true);
});

test('fragments, aliases and pagination survive projection and type validation', () => {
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
