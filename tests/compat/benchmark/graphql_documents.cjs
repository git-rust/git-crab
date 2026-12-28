/* Project the pinned CE syntax tree with #42's exact browser document loader. */
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const catalog = require('../graphql_catalog.cjs');
const { browser } = require('../../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');

function digest(text) {
  return createHash('sha256').update(text).digest('hex');
}

function counts(values) {
  const result = {};
  for (const value of values) result[value] = (result[value] ?? 0) + 1;
  return result;
}

function hasClient(gql, definition) {
  let found = false;
  gql.visit(definition, { Directive(node) { if (node.name.value === 'client') found = true; } });
  return found;
}

function inputs(introspection) {
  const result = {};
  for (const type of introspection.data.__schema.types) {
    if (type.kind === 'INPUT_OBJECT' || type.kind === 'ENUM') {
      result[type.name] = { kind: type.kind, members: type.inputFields ?? type.enumValues };
    }
  }
  return result;
}

function validate(gql, schema, document, kind) {
  if (!schema) return 'unobserved';
  if (!schema.getRootType(kind)) return 'missing_root';
  return gql.validate(schema, document).length ? 'invalid' : 'valid';
}

function projection(gql, schema, candidate, recipe, localFragments) {
  const document = gql.parse(recipe.query);
  assert(!hasClient(gql, document), 'client selection in server projection');
  const info = new gql.TypeInfo(schema);
  const fields = [];
  const roots = new Set();
  const fragments = [];
  let importedClient = false;
  gql.visit(document, gql.visitWithTypeInfo(info, {
    FragmentDefinition(node) {
      fragments.push(node.name.value);
      const key = node.name.value + ':' + node.typeCondition.name.value;
      if (localFragments.has(key)) importedClient = true;
    },
    Field(node) {
      const parent = info.getParentType();
      const definition = info.getFieldDef();
      fields.push({ parent: parent?.name ?? null, name: node.name.value,
        response_key: node.alias?.value ?? node.name.value,
        type: definition ? String(definition.type) : null,
        deprecated: definition?.deprecationReason ?? null });
      if (parent && parent === schema.getRootType(recipe.kind)) {
        roots.add(parent.name + '.' + node.name.value);
      }
    },
  }));
  return {
    selection: recipe.directClient || importedClient ? 'mixed' : 'server',
    fragments, fields, roots: [...roots].sort(),
    page_info: fields.some((field) => field.response_key === 'pageInfo'),
    projected: recipe.query, projected_sha256: digest(recipe.query),
    source_validation: validate(gql, schema, document, recipe.kind),
    candidate_validation: validate(gql, candidate, document, recipe.kind),
  };
}

function compile(gql, input) {
  assert.equal(gql.version, '16.11.0');
  const schema = gql.buildClientSchema(input.schema.data);
  const candidate = input.target ? gql.buildClientSchema(input.target.data) : null;
  const loader = catalog.operationLoader(gql, input.upstream);
  const sources = new Map();
  const localFragments = new Set();
  for (const [source, text] of Object.entries(input.files)) {
    const ast = gql.parse(new gql.Source(text, source));
    for (const node of ast.definitions) {
      if (node.kind === gql.Kind.FRAGMENT_DEFINITION && hasClient(gql, node)) {
        localFragments.add(node.name.value + ':' + node.typeCondition.name.value);
      }
      if (node.kind !== gql.Kind.OPERATION_DEFINITION) continue;
      const name = node.name.value;
      assert(!sources.has(name), 'duplicate source operation');
      sources.set(name, { node, source, text });
    }
  }
  assert.deepEqual([...sources.keys()].sort(), Object.keys(input.operations).sort());
  const documents = new Map();
  const operations = {};
  for (const [name, entry] of Object.entries(input.operations)) {
    const { node, source, text } = sources.get(name);
    assert.equal(source, entry.source);
    assert.equal(node.name.loc.startToken.line, entry.line);
    assert.equal(text.includes('@client'), entry.document_mentions_client);
    const kind = node.operation;
    const row = { ...entry, kind, source_sha256: digest(text), declaration: gql.print(node),
      variables: node.variableDefinitions.map((v) => ({ name: v.variable.name.value,
        type: gql.print(v.type), default: v.defaultValue ? gql.print(v.defaultValue) : null })),
      roots: [], source_validation: 'not_applicable', candidate_validation: 'not_applicable',
    };
    operations[name] = row;
    if (/^\s*#import\s+["']ee\//m.test(text)) {
      row.selection = 'unresolved_ee_import';
      continue;
    }
    const directClient = hasClient(gql, node);
    const recipe = loader({ name, source, kind });
    // The pinned loader prints an empty selection as a bare operation header.
    if (!recipe.query.includes('{')) {
      assert(directClient, 'empty server document without a local directive');
      row.selection = 'local_only';
      continue;
    }
    documents.set(name, recipe);
    Object.assign(row, projection(gql, schema, candidate, { ...recipe, kind, directClient }, localFragments));
  }
  const roots = catalog.rootDiff(input.schema, input.target ?? input.schema).rows;
  for (const [name, row] of Object.entries(roots)) {
    if (!candidate) roots[name] = { status: 'unobserved', ce: row.ce };
    roots[name].selected_by = [];
  }
  for (const [name, row] of Object.entries(operations)) {
    for (const root of row.roots) roots[root]?.selected_by.push(name);
  }
  const result = { operations, roots, inputs: inputs(input.schema),
    candidate_inputs: candidate ? inputs(input.target) : null,
    selection: counts(Object.values(operations).map((row) => row.selection)),
    source_validation: counts(Object.values(operations).map((row) => row.source_validation)),
    candidate_validation: counts(Object.values(operations).map((row) => row.candidate_validation)),
    root_status: counts(Object.values(roots).map((row) => row.status)),
    browser: null };
  if (input.pair) {
    const queries = browser.observed_operations.map(({ name, source }) => {
      assert.equal(documents.get(name)?.source, source);
      return documents.get(name);
    });
    catalog.verifyBrowserPagination(gql, queries);
    const docs = [...queries, documents.get('mergeRequestSetSubscription')];
    result.browser = catalog.compareResponses(docs, input.pair.ce, input.pair.forge,
      input.pair.run, input.pair.candidate, { collectFailures: true });
  }
  return result;
}

module.exports = { compile, projection, hasClient };
if (require.main === module) {
  const input = JSON.parse(readFileSync(0, 'utf8'));
  process.stdout.write(JSON.stringify(compile(require(resolve(process.argv[2])), input)));
}
