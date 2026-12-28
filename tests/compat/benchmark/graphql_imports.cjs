/* Prove that a sole CE operation and its complete fragment bundle survive the browser loader. */
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { posix, resolve } = require('node:path');
const catalog = require('../graphql_catalog.cjs');

const frontend = 'app/assets/javascripts/';
const shared = 'app/graphql/queries/';

function resolveImport(source, specifier) {
  let target;
  if (specifier.startsWith('./') || specifier.startsWith('../')) {
    target = posix.join(posix.dirname(source), specifier);
  } else if (specifier.startsWith('~/') || specifier.startsWith('ee_else_ce/')) {
    target = posix.join(frontend, specifier.slice(specifier.indexOf('/') + 1));
  } else if (specifier.startsWith('shared_queries/')) {
    target = posix.join(shared, specifier.slice('shared_queries/'.length));
  }
  return target && (target.startsWith(frontend) || target.startsWith(shared)) ? target : null;
}

function sourceProof(gql, schema, files, name, entry, load) {
  const { source } = entry;
  const documents = new Map();
  const active = new Set();
  function visit(path) {
    if (!path || active.has(path) || !Object.hasOwn(files, path)) return 'unresolved_import';
    if (documents.has(path)) return null;
    const text = files[path];
    const ast = gql.parse(new gql.Source(text, path));
    if (path === source) {
      if (ast.definitions.length !== 1) return 'not_sole_operation';
      const operation = ast.definitions[0];
      assert(operation.kind === gql.Kind.OPERATION_DEFINITION && operation.name?.value === name
        && operation.name.loc.startToken.line === entry.line && text.includes('@client') === entry.document_mentions_client,
      'wrong operation anchor');
    } else if (ast.definitions.some((node) => node.kind !== gql.Kind.FRAGMENT_DEFINITION)) {
      return 'not_fragment';
    }
    let unsupported = text.includes('@client');
    gql.visit(ast, { Directive(node) {
      if (!['skip', 'include'].includes(node.name.value)) unsupported = true;
    } });
    if (unsupported) return 'unsupported_directive';
    active.add(path);
    documents.set(path, ast.definitions);
    for (let token = ast.loc.startToken; token; token = token.next) {
      if (token.kind !== gql.TokenKind.COMMENT || !/^\s*import\b/.test(token.value)) continue;
      const match = /^import[ \t]+(["'])([A-Za-z0-9._~/-]+\.graphql)\1[ \t]*$/.exec(token.value);
      if (!match || text.slice(0, token.start).split('\n').at(-1).trim()) return 'unresolved_import';
      const reason = visit(resolveImport(path, match[2]));
      if (reason) return reason;
    }
    active.delete(path);
    return null;
  }

  const reason = visit(source);
  if (reason) return { status: reason };
  if (documents.size < 2) return { status: 'standalone' };
  const [operation] = documents.get(source);
  documents.delete(source);
  const fragments = [...documents.keys()].sort().flatMap((path) => documents.get(path));
  const document = { kind: gql.Kind.DOCUMENT, definitions: [operation, ...fragments] };
  if (gql.validate(schema, document).length) return { status: 'invalid_document' };
  const query = gql.print(document);
  const loaded = load({ name, source, kind: operation.operation });
  if (loaded.query !== query) return { status: 'projection_changed' };
  return {
    status: 'verified', source, name, line: entry.line, kind: operation.operation,
    projected_sha256: createHash('sha256').update(query).digest('hex'),
    fragments: fragments.map((node) => ({
      name: node.name.value, source: node.loc.source.name, line: node.name.loc.startToken.line,
    })),
  };
}

module.exports = { sourceProof };

if (require.main === module) {
  const input = JSON.parse(readFileSync(0, 'utf8'));
  const gql = require(resolve(process.argv[2]));
  assert.equal(gql.version, '16.11.0');
  const schema = gql.buildClientSchema(input.schema.data);
  const load = catalog.operationLoader(gql, input.upstream);
  const entries = Object.entries(input.operations).map(([name, entry]) =>
    [name, sourceProof(gql, schema, input.files, name, entry, load)]);
  process.stdout.write(JSON.stringify(Object.fromEntries(entries)));
}
