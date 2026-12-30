#!/usr/bin/env node
/* Inventory pinned GitLab GraphQL reference fields and original client operations. */
const { execFileSync } = require('node:child_process');
const { createHash } = require('node:crypto');
const { readFileSync, writeFileSync } = require('node:fs');
const { dirname, join, posix, resolve } = require('node:path');
const { parseArgs, isDeepStrictEqual } = require('node:util');

const PIN = '1d622aeef067af01274e9569ac3760c8c15c7e1d';
// SHA-256 of JSON.stringify(graphql_operations) from tools/ce/benchmark/tools/e8/contract-ids.sh.
const OPERATION_IDS_SHA256 = 'dc6d574df0dd048163ffa4b4e4a75f690cce75a69e0a8f12da6477538875217d';
const FRONTEND = 'app/assets/javascripts';
const SHARED = 'app/graphql/queries';
const SCHEMA = 'public/-/graphql/introspection_result.json';
const DOCS = 'doc/api/graphql/reference';
const ENTRY_CONFIG = 'config/helpers/entry_points.js';
const ALIASES = [
  ['~/', FRONTEND],
  ['shared_queries/', SHARED],
  ['ee_else_ce/', FRONTEND],
  ['jh_else_ce/', FRONTEND],
  ['any_else_ce/', FRONTEND],
];
const PAGES = {
  [FRONTEND + '/ci/common/pipeline_inputs/graphql/queries/pipeline_creation_inputs.query.graphql']: {
    name: 'Run pipeline form',
    evidence: ['tests/compat/ci_conditional_input_query.py', 'tests/visual/ce_pipeline_inputs_gateway.py'],
  },
  [SHARED + '/pipelines/get_pipeline_needs.query.graphql']: {
    name: 'Pipeline dependency graph',
    evidence: ['tests/compat/ci_pipeline_needs_graphql.py', 'tests/visual/ce_pipeline_needs_gateway.py'],
  },
  [FRONTEND + '/ci/pipeline_schedules/graphql/queries/get_pipeline_schedules.query.graphql']: {
    name: 'Pipeline schedules table',
    evidence: ['tests/compat/ci_schedule_table_graphql.py'],
  },
};

function digest(bytes) {
  return createHash('sha256').update(bytes).digest('hex');
}

function git(root, ...args) {
  return execFileSync('git', ['-C', root, ...args], { encoding: 'utf8', maxBuffer: 8 * 1024 * 1024 });
}

function loadSchema(gql, path) {
  const contents = readFileSync(path);
  const value = JSON.parse(contents);
  return { schema: gql.buildClientSchema(value.data ?? value), sha256: digest(contents) };
}

function roots(schema) {
  return {
    query: schema.getQueryType(),
    mutation: schema.getMutationType(),
    subscription: schema.getSubscriptionType(),
  };
}

function rootCounts(types) {
  return Object.fromEntries(Object.entries(types).map(([kind, type]) => [
    kind, Object.keys(type?.getFields() ?? {}).length,
  ]));
}

// Compare introspection directly. A missing default is JSON null, while an
// explicit GraphQL null is the literal string "null". Do not coerce either
// through JavaScript input values or discard a missing subscription root.
function typeRef(type) {
  if (type?.kind === 'NON_NULL' || type?.kind === 'LIST') {
    const inner = typeRef(type.ofType);
    return { kind: inner.kind, type: type.kind === 'LIST' ? '[' + inner.type + ']' : inner.type + '!' };
  }
  if (!type?.name || !['SCALAR', 'ENUM', 'OBJECT', 'INTERFACE', 'UNION', 'INPUT_OBJECT'].includes(type.kind)) {
    throw new Error('Incomplete GraphQL type reference');
  }
  return { kind: type.kind, type: type.name };
}

function signatures(response, kind) {
  if (response.errors) throw new Error('GraphQL introspection returned errors');
  const schema = (response.data ?? response).__schema;
  const root = schema[kind.toLowerCase() + 'Type'];
  if (root === null && kind !== 'Query') return new Map();
  const types = schema.types.filter((type) => type.name === root.name);
  if (types.length !== 1 || !types[0].fields?.length) throw new Error('Missing root ' + kind);
  const fields = new Map();
  for (const field of types[0].fields) {
    if (!field.name || fields.has(field.name) || typeof field.isDeprecated !== 'boolean'
      || !Object.hasOwn(field, 'deprecationReason')) throw new Error('Invalid root field');
    const args = new Map();
    for (const arg of field.args) {
      if (!arg.name || args.has(arg.name) || !Object.hasOwn(arg, 'defaultValue')) {
        throw new Error('Invalid root argument');
      }
      const signature = { ...typeRef(arg.type), default: arg.defaultValue };
      // Archived captures predate these two fields. Unknown does not mean false.
      if (Object.hasOwn(arg, 'isDeprecated') || Object.hasOwn(arg, 'deprecationReason')) {
        if (typeof arg.isDeprecated !== 'boolean'
          || (arg.deprecationReason !== null && typeof arg.deprecationReason !== 'string')) {
          throw new Error('Invalid argument deprecation');
        }
        signature.deprecated = arg.isDeprecated;
        signature.reason = arg.deprecationReason;
      }
      args.set(arg.name, signature);
    }
    fields.set(field.name, {
      ...typeRef(field.type), deprecated: field.isDeprecated, reason: field.deprecationReason,
      arguments: Object.fromEntries([...args.keys()].sort().map((name) => [name, args.get(name)])),
    });
  }
  return fields;
}

function rootDiff(ce, forge) {
  const rows = {};
  const totals = {};
  for (const kind of ['Query', 'Mutation', 'Subscription']) {
    const expected = signatures(ce, kind);
    const actual = signatures(forge, kind);
    const sizes = { ce: expected.size, forge: actual.size, matched: 0 };
    totals[kind.toLowerCase()] = sizes;
    for (const name of [...new Set([...expected.keys(), ...actual.keys()])].sort()) {
      const left = expected.get(name);
      const right = actual.get(name);
      const id = kind + '.' + name;
      if (!left || !right) {
        rows[id] = { status: left ? 'missing' : 'additional', ce: left ?? null, forge: right ?? null };
        continue;
      }
      const differences = [];
      function compareType(a, b, prefix = '') {
        if (a.kind !== b.kind) differences.push(prefix + 'kind');
        if (a.type !== b.type) differences.push(prefix +
          (a.type.replaceAll('!', '') === b.type.replaceAll('!', '') ? 'nullability' : 'type'));
      }
      compareType(left, right);
      if (left.deprecated !== right.deprecated || left.reason !== right.reason) {
        differences.push('deprecation');
      }
      const names = new Set([...Object.keys(left.arguments), ...Object.keys(right.arguments)]);
      for (const arg of [...names].sort()) {
        const a = Object.hasOwn(left.arguments, arg) && left.arguments[arg];
        const b = Object.hasOwn(right.arguments, arg) && right.arguments[arg];
        if (!a || !b) differences.push(arg + (a ? '.missing' : '.additional'));
        else {
          compareType(a, b, arg + '.');
          if (a.default !== b.default) differences.push(arg + '.default');
          if (a.deprecated !== undefined && b.deprecated !== undefined
              && (a.deprecated !== b.deprecated || a.reason !== b.reason)) {
            differences.push(arg + '.deprecation');
          }
        }
      }
      if (!differences.length) sizes.matched++;
      rows[id] = { status: differences.length ? 'changed' : 'match', differences, ce: left, forge: right };
    }
  }
  return { totals, rows };
}

function compareRoots(args) {
  const control = require('../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');
  const ids = require('../fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json').graphql_roots;
  const ce = readFileSync(args['ce-introspection']);
  const forge = readFileSync(args['forge-introspection']);
  if (digest(ce) !== control.ce_schema_sha256) throw new Error('Expected the pinned CE introspection');
  const result = rootDiff(JSON.parse(ce), JSON.parse(forge));
  const names = Object.keys(result.rows).filter((k) => result.rows[k].ce).sort();
  if (JSON.stringify(names) !== JSON.stringify(ids)) throw new Error('CE root inventory changed');
  return { upstream: PIN, ce_sha256: digest(ce), forge_sha256: digest(forge), ...result };
}

function documentedStatuses(text) {
  const sections = text.split(/^## `([_A-Za-z][_0-9A-Za-z]*)`\s*$/m);
  const result = new Map();
  for (let index = 1; index < sections.length; index += 2) {
    const [name, body] = [sections[index], sections[index + 1]];
    const signals = {};
    const stage = body.match(/^- Status: (Experiment|Beta)\s*$/m);
    const edition = body.match(/\b(?:Premium|Ultimate) only\b/);
    if (stage) signals.preview = stage[1];
    if (edition) signals.edition = edition[0];
    if (Object.keys(signals).length) result.set(name, signals);
  }
  return result;
}

function rootFields(root, target, statuses, runtime, clientOperations) {
  return Object.values(root?.getFields() ?? {}).map((field) => ({
    name: field.name,
    type: String(field.type),
    arguments: field.args.map((arg) => ({ name: arg.name, type: String(arg.type) })),
    deprecated: typeof field.deprecationReason === 'string',
    documented_status: statuses?.get(field.name) ?? null,
    ce_runtime_applicability: runtime ? 'registered_schema' : 'unknown',
    access_evidence: 'schema_only',
    client_operations: clientOperations.get(field.name) ?? [],
    scenario: clientOperations.has(field.name) ? 'verify_associated_client_operation' : 'test_root_with_intended_role_and_feature_flags',
    forge: target === undefined ? undefined : fieldDifference(field, target?.getFields()[field.name], field.args),
  }));
}

function resolveImport(path, specifier) {
  if (specifier.startsWith('./') || specifier.startsWith('../')) {
    return posix.normalize(posix.join(posix.dirname(path), specifier));
  }
  for (const [alias, directory] of ALIASES) {
    if (specifier.startsWith(alias)) return posix.join(directory, specifier.slice(alias.length));
  }
  return null;
}

function documents(gql, upstream, paths, pinned = false) {
  return new Map(paths.map((path) => {
    const text = pinned ? git(upstream, 'show', PIN + ':' + path) : readFileSync(join(upstream, path), 'utf8');
    const imports = [...text.matchAll(/^[ \t]*#import[ \t]+["']([^"'\r\n]+)["']/gm)]
      .map(([, specifier]) => ({ specifier, path: resolveImport(path, specifier) }));
    const featureCategory = text.match(/^[ \t]*#[ \t]*@feature_category:[ \t]*(\w+)/m);
    return [path, {
      ast: gql.parse(new gql.Source(text, path), { noLocation: true }),
      imports, feature_category: featureCategory?.[1] ?? 'unknown', sha256: digest(text),
    }];
  }));
}

// Replay the operations actually observed in Chromium, including imported fragments.
// Read the pinned git objects so a sparse checkout also works.
function operationLoader(gql, upstream) {
  const sources = new Map();
  function load(path) {
    if (sources.has(path)) return;
    const file = documents(gql, upstream, [path], true).get(path);
    sources.set(path, file);
    file.imports.forEach((item) => load(item.path));
  }
  return ({ name, source, kind }) => {
    load(source);
    const related = dependencies(gql, source, sources);
    if (related.unresolved.length || related.ambiguous.size) throw new Error('Missing or ambiguous imports: ' + name);
    const definitions = [source, ...related.files].flatMap((file) => sources.get(file).ast.definitions);
    const server = gql.visit({ kind: gql.Kind.DOCUMENT, definitions }, {
      enter(node) {
        if (node.directives?.some((d) => d.name.value === 'client')) return null;
      },
    });
    const document = gql.separateOperations(server)[name];
    const op = document.definitions.find((node) => node.kind === gql.Kind.OPERATION_DEFINITION);
    if (op.operation !== kind) throw new Error('Unexpected operation kind: ' + name);
    // Apollo drops variables that were only referenced from client-side selections.
    const used = new Set();
    gql.visit(document, {
      VariableDefinition() { return false; },
      Variable(node) { used.add(node.name.value); },
    });
    op.variableDefinitions = op.variableDefinitions.filter((v) => used.has(v.variable.name.value));
    const variables = Object.fromEntries(op.variableDefinitions.map((v) =>
      [v.variable.name.value, gql.print(v.type)]));
    return { name, source, variables, query: gql.print(document) };
  };
}

function browserOperations(gql, upstream) {
  const { browser } = require('../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');
  const read = operationLoader(gql, upstream);
  const queries = browser.observed_operations.map((row) => {
    if (row.kind !== 'query') throw new Error('Expected a read-only operation: ' + row.name);
    return read(row);
  });
  verifyBrowserPagination(gql, queries);
  return queries;
}

const SIDEBAR = {
  source: FRONTEND + '/sidebar/queries/update_merge_request_subscription.mutation.graphql',
  name: 'mergeRequestSetSubscription', kind: 'mutation',
};

// Only these pinned browser queries select pageInfo, including through fragments.
// A selection of nodes alone cannot produce a page in the Rust capture.
const PAGINATED_QUERIES = new Set([
  'getProjectMergeRequests', 'getCommitList', 'projectWorkItemAwardEmojis', 'workItemNotesByIid',
  'workItemTreeQuery', 'savedViews', 'getPaginatedTree',
]);

function verifyBrowserPagination(gql, queries) {
  const selected = new Set();
  // Inspect only the server document and its reachable fragments. The Rust
  // observer reads the response key, which can differ from the field name.
  for (const { name, query } of queries) {
    gql.visit(gql.parse(query), {
      Field(node) {
        if ((node.alias ?? node.name).value === 'pageInfo') selected.add(name);
      },
    });
  }
  if (!isDeepStrictEqual(selected, PAGINATED_QUERIES)) throw new Error('Unexpected browser pageInfo selections');
}

function pairedDocuments(gql, upstream) {
  return [...browserOperations(gql, upstream), operationLoader(gql, upstream)(SIDEBAR)];
}

// Read the documents from pinned Git objects again instead of trusting the
// contents of a caller-supplied bundle. Never echo values from a failed run.
function compareResponses(docs, ce, forge, run, candidate, { collectFailures = false } = {}) {
  const { browser_roots: expected } = require('../fixtures/ce-19.6.2/api-contracts.json');
  const hash = digest(JSON.stringify(docs) + '\n');
  const queries = docs.slice(0, -1);
  const mutation = docs.at(-1);
  const count = 2 * queries.length + 4;
  if (!/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(run)
      || !/^[0-9a-f]{40}$/.test(candidate) || !/^[0-9a-f]{64}$/.test(forge.binary_sha256)
      || mutation?.name !== SIDEBAR.name ||
      !isDeepStrictEqual(queries.map((doc) => doc.name).sort(), Object.keys(expected).sort())) {
    throw new Error('Expected the complete pinned browser documents and a run ID');
  }
  function check(report, side) {
    if (report.side !== side || report.run !== run || report.upstream !== PIN
        || report.candidate !== candidate || report.binary_sha256 !== forge.binary_sha256
        || report.bundle_sha256 !== hash || report.page_queries !== queries.length
        || report.requests_executed !== count || report.rows?.length !== count) {
      throw new Error('Incomplete or unrelated ' + side + ' browser evidence');
    }
    const rows = [];
    function consume(op, role, result) {
      const row = report.rows[rows.length];
      const id = role + ' ' + op.name;
      if (row?.name !== op.name || row.role !== role || !row.variables) {
        throw new Error('Missing or out-of-order ' + side + ' operation ' + id);
      }
      const variables = Object.fromEntries(Object.entries(op.variables).filter(([key, type]) =>
        type.endsWith('!') || ['id', 'path', 'targetBranch', 'pageSize'].includes(key)));
      if (!isDeepStrictEqual(row.variables, variables)) throw new Error('Wrong variable shape for ' + id);
      // A paired run must retain all rejected operations for diagnosis. Never copy
      // any field from an invalid response, even when both sides failed identically.
      function invalid(failure) {
        if (!collectFailures) throw new Error(failure + ' for ' + id);
        rows.push({ name: op.name, role, variables, result: { failure } });
      }
      if (result) {
        if (!isDeepStrictEqual(row.result, result)) return invalid('mutation_contract');
      } else {
        const roots = expected[op.name];
        const revoked = role === 'revoked';
        const missing = side === 'ce' && op.name === 'projectGenerateDescriptionPermissions';
        const preferences = op.name === 'getUserWorkItemsPreferences';
        const flag = row.result?.data?.gitpodEnabled;
        const data = missing ? null : Object.fromEntries(roots.map((root) => {
          if (root === 'gitpodEnabled') return [root, flag];
          return [root, revoked && root !== 'currentUser' ? 'null' : 'present'];
        }));
        const error = missing ? 'ce_missing_field'
          : revoked && preferences ? 'preferences_denied'
          : revoked && roots.includes('workItem') ? 'denied' : null;
        if (row.result?.error !== error || !isDeepStrictEqual(row.result.data, data)
          || (roots.includes('gitpodEnabled') && !['enabled', 'disabled'].includes(flag))
          || !isDeepStrictEqual(Object.keys(row.result).sort(), ['data', 'error', 'pagination'])
          || !Array.isArray(row.result.pagination)) {
          const reasons = ['wrong_missing_field_response', 'wrong_denial', 'unexpected_graphql_errors',
            'missing_data', 'wrong_selection', 'wrong_visibility', 'pagination_contract'];
          return invalid(reasons.includes(row.result?.error) ? row.result.error : 'response_contract');
        }
        if (row.result.pagination.length
          && (!PAGINATED_QUERIES.has(op.name) || roots.every((root) => data[root] !== 'present'))) {
          return invalid('pagination_contract');
        }
        for (const page of row.result.pagination) {
          if (page === null) continue;
          if (!page || typeof page !== 'object' || Array.isArray(page)
            || !['hasNextPage', 'hasPreviousPage', 'startCursor', 'endCursor'].some((key) => Object.hasOwn(page, key))
            || Object.entries(page).some(([field, value]) => ['nodes', 'edges'].includes(field)
              ? value !== null && !(Number.isSafeInteger(value) && value >= 0)
              : !['hasNextPage', 'hasPreviousPage', 'startCursor', 'endCursor'].includes(field)
                || typeof value !== 'boolean')) {
            return invalid('pagination_contract');
          }
        }
        // The discussions connection is nullable. When present it selects one
        // non-null PageInfo, all four flags and nodes with first: $pageSize (15).
        if (op.name === 'workItemNotesByIid' && row.result.pagination.length) {
          const [page] = row.result.pagination;
          if (row.result.pagination.length !== 1 || !page || page.nodes > 15
            || !isDeepStrictEqual(Object.keys(page).sort(),
              ['endCursor', 'hasNextPage', 'hasPreviousPage', 'nodes', 'startCursor'])) {
            return invalid('pagination_contract');
          }
        }
      }
      rows.push({ name: op.name, role, variables, result: row.result });
    }
    for (const desired of [true, false, true]) {
      consume(mutation, 'reporter', { error: null, desired, persisted: desired, owner_unchanged: true });
    }
    consume(mutation, 'revoked', { error: 'denied', desired: false, persisted: true, owner_unchanged: true });
    for (const doc of queries) {
      consume(doc, 'owner');
      consume(doc, 'revoked');
    }
    return rows;
  }
  const left = check(ce, 'ce');
  const right = check(forge, 'forge');
  const rows = left.map((row, i) => {
    const { name, role, variables, result } = row;
    const target = right[i].result;
    const status = result.failure || target.failure ? 'different'
      : result.error === 'ce_missing_field' ? 'known_ce_missing_field'
      : isDeepStrictEqual(result, target) ? 'match' : 'different';
    return { name, role, variables, status, ce: result, forge: target };
  });
  return { upstream: PIN, run, candidate, binary_sha256: forge.binary_sha256,
    bundle_sha256: hash, page_queries: queries.length,
    mutations: 1, requests_executed: { ce: left.length, forge: right.length },
    differences: rows.filter((row) => row.status === 'different').length, rows };
}

// Runtime introspection is a fresh observation, independent of the byte-pinned
// archived controls. Validate every selected document against both schemas.
function pairedSchemas(gql, docs, ce, forge) {
  const { graphql_roots: identities, graphql_operations: catalog } =
    require('../fixtures/ce-19.6.2/ce-19.6.2-contract-ids.json');
  const { browser } = require('../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');
  const expected = [...browser.observed_operations, SIDEBAR].map((row) => row.name);
  if (!isDeepStrictEqual(docs.map((row) => row.name), expected)) throw new Error('Incomplete browser bundle');
  const selected = new Set(expected);
  if (!Array.isArray(catalog) || digest(JSON.stringify(catalog)) !== OPERATION_IDS_SHA256
    || selected.size !== expected.length || expected.some((name) => !catalog.includes(name))) {
    throw new Error('Unexpected pinned GraphQL operation inventory');
  }
  const diff = rootDiff(ce, forge);
  const names = Object.keys(diff.rows).filter((key) => diff.rows[key].ce).sort();
  if (!isDeepStrictEqual(names, identities)) throw new Error('Unexpected live CE root inventory');
  const reference = gql.buildClientSchema(ce.data);
  const target = gql.buildClientSchema(forge.data);
  const operations = docs.map(({ name, query }) => {
    const doc = gql.parse(query);
    const errors = gql.validate(reference, doc);
    const candidate = gql.validate(target, doc);
    const known = name === 'projectGenerateDescriptionPermissions' && errors.length === 1
      && errors[0].message.startsWith('Cannot query field "generateDescription" on type "ProjectPermissions".');
    const result = { name, ce: known ? 'known_ce_missing_field' : errors.length ? 'invalid' : 'valid',
      forge: candidate.length ? 'invalid' : 'valid' };
    // Two direct selections reuse the same User fragment. Keep the document
    // invalid and identify only this exact GraphQL.js 16.11 conflict.
    if (name === 'workspaceAutocompleteUsersSearch' && !candidate.length && errors.length === 2
      && errors.every(({ message, nodes }) => message.startsWith('Fields "compositeIdentityEnforced" conflict '
        + 'because they return conflicting types "Boolean!" and "Boolean".')
        && nodes?.length === 2 && nodes.every((node) => node.name?.value === 'compositeIdentityEnforced'))
      && errors[0].nodes[0] !== errors[1].nodes[0] && errors[0].nodes[1] === errors[1].nodes[1]) {
      result.ce_reason = 'autocomplete_identity_nullability';
    }
    return result;
  });
  return { upstream: PIN, bundle_sha256: digest(JSON.stringify(docs) + '\n'),
    unselected_operations: catalog.filter((name) => !selected.has(name)),
    roots: diff, operations, documents_validated: { ce: operations.length, forge: operations.length },
    requests_executed: 0 };
}

// Validate the server documents only. This never executes a mutation or
// awards workload credit. Keep failures of the CE control in a separate set.
function validateOperations(gql, args) {
  const control = require('../fixtures/ce-19.6.2/ce-graphql-19.6.2.json');
  const bytes = readFileSync(args['validate-operations']);
  const ce = loadSchema(gql, args['ce-introspection']);
  const forge = loadSchema(gql, args['forge-introspection']);
  if (digest(bytes) !== control.catalog_sha256 || ce.sha256 !== control.ce_schema_sha256) {
    throw new Error('Expected the original CE 19.6.2 catalog and introspection');
  }
  const read = operationLoader(gql, resolve(args.upstream));
  const missing = [];
  for (const [kind, type] of Object.entries(roots(ce.schema))) {
    const available = roots(forge.schema)[kind]?.getFields() || {};
    for (const field of Object.keys(type.getFields())) {
      if (!Object.hasOwn(available, field)) missing.push(type.name + '.' + field);
    }
  }
  const operations = JSON.parse(bytes).operations.map((row) => {
    const { name, source, kind } = row;
    if (row.unresolved_imports.length || row.unresolved_fragments.length) {
      return { name, kind, source, status: 'unresolved' };
    }
    if (row.fields.length && row.fields.every((f) => f.source === 'client_only')) {
      return { name, kind, source, status: 'client_only' };
    }
    const document = gql.parse(read(row).query);
    const reference = gql.validate(ce.schema, document);
    // No field validation is possible if the operation type itself is missing.
    const target = roots(forge.schema)[kind] ? gql.validate(forge.schema, document)
      : [new Error('Missing ' + kind + ' root')];
    const status = reference.length ? 'ce_invalid' : target.length ? 'forge_invalid' : 'valid';
    const errors = reference.length ? reference : target;
    return { name, kind, source, status, errors: errors.map((e) => e.message) };
  });
  const totals = {};
  for (const { status } of operations) totals[status] = (totals[status] || 0) + 1;
  const documentsValidated = (totals.valid ?? 0) + (totals.ce_invalid ?? 0) + (totals.forge_invalid ?? 0);
  return { ce_sha256: ce.sha256, forge_sha256: forge.sha256, missing, totals, operations,
    catalog_documents: operations.length, documents_validated: documentsValidated, requests_executed: 0 };
}

function directConsumers(upstream, paths, sources) {
  const result = new Map();
  const literalImports = /^[ \t]*(?:import\b[^'"\r\n;]*\bfrom[ \t]*|import[ \t]+|}[ \t]*from[ \t]*)["']([^"'\r\n]+\.graphql)["']/gm;
  for (const file of paths) {
    if (!/\.(js|ts|vue)$/.test(file)) continue;
    const text = readFileSync(join(upstream, file), 'utf8');
    for (const [, specifier] of text.matchAll(literalImports)) {
      const target = resolveImport(file, specifier);
      if (!sources.has(target)) continue;
      if (!result.has(target)) result.set(target, new Set());
      result.get(target).add(file);
    }
  }
  return result;
}

function vueScripts(compiler, filename, text) {
  const { descriptor, errors } = compiler.parse(text, { filename, sourceMap: false });
  if (errors.length) throw new Error('Cannot parse Vue component ' + filename);
  return [descriptor.script, descriptor.scriptSetup].filter(Boolean)
    .sort((a, b) => a.loc.start.offset - b.loc.start.offset)
    .map((block) => block.content);
}

function entrypointConsumers(ts, gql, upstream, paths, compiler) {
  const known = new Set(paths);
  const entrypoints = new Map(paths.filter((path) => path.startsWith(`${FRONTEND}/pages/`) && path.endsWith('/index.js'))
    .map((path) => [path, path.slice(FRONTEND.length + 1, -'/index.js'.length).replaceAll('/', '.')]));
  const config = readFileSync(join(upstream, ENTRY_CONFIG), 'utf8');
  const baseEntries = config.match(/const baseEntryPoints = \{([^}]+)\}/)?.[1];
  if (!baseEntries) throw new Error('Cannot read GitLab base frontend entrypoints');
  for (const [, name, suffix] of baseEntries.matchAll(/\b(\w+): '\.\/([^']+)'/g)) {
    entrypoints.set(`${FRONTEND}/${suffix}`, name);
  }
  const importers = new Map();
  const inlineTemplates = [];
  for (const file of paths) {
    if (!/\.(?:mjs|js|ts|vue)$/.test(file)) continue;
    const text = readFileSync(join(upstream, file), 'utf8');
    const scripts = file.endsWith('.vue') ? vueScripts(compiler, file, text) : [text];
    for (const script of scripts) {
      if (/\bgql\s*`/.test(script)) {
        const source = ts.createSourceFile(file, script, ts.ScriptTarget.Latest, false, ts.ScriptKind.TSX);
        function visit(node) {
          if (ts.isTaggedTemplateExpression(node) && ts.isIdentifier(node.tag) && node.tag.text === 'gql') {
            const template = node.template;
            const line = source.getLineAndCharacterOfPosition(node.getStart(source)).line + 1;
            if (ts.isNoSubstitutionTemplateLiteral(template)) {
              const definitions = gql.parse(template.text, { noLocation: true }).definitions;
              inlineTemplates.push({ source: file, script_line: line, definitions: definitions.map((definition) => ({
                kind: definition.operation ?? definition.kind, name: definition.name?.value ?? null,
              })) });
            } else {
              inlineTemplates.push({ source: file, script_line: line, scenario: 'capture_runtime_document' });
            }
          }
          ts.forEachChild(node, visit);
        }
        visit(source);
      }
      for (const { fileName } of ts.preProcessFile(script, true, true).importedFiles) {
        const path = resolveImport(file, fileName);
        if (!path) continue;
        const target = [path, `${path}.mjs`, `${path}.js`, `${path}/index.mjs`, `${path}/index.js`]
          .find((candidate) => known.has(candidate));
        if (!target) continue;
        if (!importers.has(target)) importers.set(target, new Set());
        importers.get(target).add(file);
      }
    }
  }

  function from(source) {
    const direct = importers.get(source) ?? new Set();
    const queue = [source];
    const visited = new Set(queue);
    const entries = new Set();
    for (const path of queue) {
      if (entrypoints.has(path)) entries.add(entrypoints.get(path));
      for (const parent of importers.get(path) ?? []) {
        if (visited.has(parent)) continue;
        visited.add(parent);
        queue.push(parent);
      }
    }
    return { direct: [...direct].sort(), entrypoints: [...entries].sort() };
  }

  return { from, entrypoint_count: entrypoints.size, inline_templates: inlineTemplates };
}

function dependencies(gql, path, sources) {
  const visited = new Set();
  const fragments = new Map();
  const ambiguous = new Set();
  const unresolved = [];
  function visit(file) {
    if (visited.has(file)) return;
    visited.add(file);
    const source = sources.get(file);
    for (const definition of source.ast.definitions) {
      if (definition.kind !== gql.Kind.FRAGMENT_DEFINITION) continue;
      const name = definition.name.value;
      if (!fragments.has(name)) {
        fragments.set(name, definition);
      } else if (gql.print(fragments.get(name)) !== gql.print(definition)) {
        ambiguous.add(name);
      }
    }
    for (const item of source.imports) {
      if (sources.has(item.path)) {
        visit(item.path);
      } else {
        unresolved.push({ from: file, import: item.specifier,
          applicability: item.specifier.startsWith('ee/') ? 'ee_source' : 'unknown' });
      }
    }
  }
  visit(path);
  return { files: [...visited].filter((file) => file !== path).sort(), fragments, ambiguous, unresolved };
}

function fieldDefinition(gql, parent, name) {
  if (!parent) return undefined;
  if (name === '__typename' && gql.isCompositeType(parent)) return gql.TypeNameMetaFieldDef;
  return parent.getFields?.()[name];
}

function fieldDifference(reference, target, selectedArguments) {
  if (!target) return { type: null, difference: 'missing_field' };
  const expected = String(reference.type);
  const type = String(target.type);
  const argumentDifferences = selectedArguments.flatMap(({ name }) => {
    const expectedArg = reference.args.find((arg) => arg.name === name);
    const actualArg = target.args.find((arg) => arg.name === name);
    if (!expectedArg || (actualArg && String(actualArg.type) === String(expectedArg.type))) return [];
    return [{ name, reference: String(expectedArg.type), type: actualArg ? String(actualArg.type) : null }];
  });
  const selected = new Set(selectedArguments.map(({ name }) => name));
  for (const arg of target.args) {
    if (arg.defaultValue !== undefined || !String(arg.type).endsWith('!')) continue;
    const expectedArg = reference.args.find(({ name }) => name === arg.name);
    const referenceOptional = expectedArg && (expectedArg.defaultValue !== undefined || !String(expectedArg.type).endsWith('!'));
    if (!expectedArg || (!selected.has(arg.name) && referenceOptional)) {
      argumentDifferences.push({ name: arg.name, reference: expectedArg ? String(expectedArg.type) : null,
        type: String(arg.type), omitted_by_client: !selected.has(arg.name) });
    }
  }
  if (type === expected && !argumentDifferences.length) return undefined;
  const difference = type === expected ? 'arguments'
    : type.replaceAll('!', '') === expected.replaceAll('!', '') ? 'nullability' : 'type';
  return { type, difference, argument_differences: argumentDifferences };
}

function fields(gql, reference, forge, operation, transitive) {
  const selected = new Map();
  const missingFragments = new Set();
  const active = new Set();
  const root = roots(reference)[operation.operation];
  const forgeRoot = forge && roots(forge)[operation.operation];
  const hasClient = (node) => node.directives?.some((directive) => directive.name.value === 'client');
  function visit(selectionSet, parent, path, local) {
    for (const child of selectionSet.selections) {
      const clientOnly = local || hasClient(child) || false;
      if (child.kind === gql.Kind.FIELD) {
        const name = child.name.value;
        const childPath = [...path, child.alias?.value ?? name];
        const definition = fieldDefinition(gql, parent, name);
        const expected = definition ? String(definition.type) : null;
        const row = {
          path: childPath.join('.'), field: name, parent: parent?.name ?? null,
          type: expected, source: clientOnly ? 'client_only' : expected ? 'reference' : 'unknown',
          arguments: (child.arguments ?? []).map((argument) => ({
            name: argument.name.value,
            type: definition?.args.find((item) => item.name === argument.name.value)?.type?.toString() ?? null,
          })),
        };
        if (forge && row.source === 'reference') {
          const target = parent === root ? forgeRoot : forge.getType(parent.name);
          row.forge = fieldDifference(definition, fieldDefinition(gql, target, name), row.arguments);
        }
        selected.set(JSON.stringify([row.path, row.parent, row.field, row.source, row.arguments]), row);
        if (child.selectionSet) {
          visit(child.selectionSet, definition && gql.getNamedType(definition.type), childPath, clientOnly);
        }
      } else if (child.kind === gql.Kind.INLINE_FRAGMENT) {
        const type = child.typeCondition ? reference.getType(child.typeCondition.name.value) : parent;
        visit(child.selectionSet, type, path, clientOnly);
      } else {
        const name = child.name.value;
        const fragment = transitive.fragments.get(name);
        if (!fragment || transitive.ambiguous.has(name) || active.has(name)) {
          missingFragments.add(name);
          continue;
        }
        active.add(name);
        visit(fragment.selectionSet, reference.getType(fragment.typeCondition.name.value),
          path, clientOnly || hasClient(fragment));
        active.delete(name);
      }
    }
  }
  visit(operation.selectionSet, root, [], hasClient(operation));
  return { fields: [...selected.values()], unresolved_fragments: [...missingFragments].sort() };
}

function observedPages(file) {
  const pages = new Map();
  if (!file) return pages;
  const report = JSON.parse(readFileSync(file, 'utf8'));
  if (report.side !== 'ce' || report.revision !== PIN) throw new Error('Expected a browser trace of pinned CE');
  for (const row of report.results) {
    if (!row.contract) throw new Error('Expected HTTP contracts in each browser result');
    for (const [, path, , , operations] of row.contract.requests) {
      if (path !== '/api/graphql') continue;
      for (const [kind, name] of operations) {
        const key = `${kind}:${name}`;
        if (!pages.has(key)) pages.set(key, new Set());
        pages.get(key).add(row.page);
      }
    }
  }
  return pages;
}

function inventory(gql, ts, compiler, upstream, target, ceIntrospection, browserCapture) {
  if (git(upstream, 'rev-parse', 'HEAD').trim() !== PIN) throw new Error('Expected the pinned GitLab CE checkout');
  const relevant = [FRONTEND, 'app/graphql', SCHEMA, DOCS, ENTRY_CONFIG];
  if (git(upstream, 'status', '--porcelain', '--untracked-files=no', '--', ...relevant)) {
    throw new Error('Expected unchanged schema, operation and GraphQL documentation sources');
  }
  const paths = git(upstream, 'ls-files', '-z', '--', FRONTEND, 'app/graphql').split('\0').filter(Boolean);
  const graphPaths = paths.filter((path) => path.endsWith('.graphql'));
  const ce = loadSchema(gql, ceIntrospection ?? join(upstream, SCHEMA));
  const forge = target ? loadSchema(gql, target) : null;
  const sources = documents(gql, upstream, graphPaths);
  const graph = ts && entrypointConsumers(ts, gql, upstream, paths, compiler);
  const consumers = graph ? null : directConsumers(upstream, paths, sources);
  const observed = observedPages(browserCapture);
  const declarations = new Map();
  for (const { ast } of sources.values()) {
    for (const definition of ast.definitions) {
      if (definition.kind !== gql.Kind.OPERATION_DEFINITION || !definition.name) continue;
      const key = `${definition.operation}:${definition.name.value}`;
      declarations.set(key, (declarations.get(key) ?? 0) + 1);
    }
  }
  const status = {
    query: documentedStatuses(readFileSync(join(upstream, DOCS, 'queries.md'), 'utf8')),
    mutation: documentedStatuses(readFileSync(join(upstream, DOCS, 'mutations.md'), 'utf8')),
  };
  const operationRows = [];
  const clientRoots = { query: new Map(), mutation: new Map(), subscription: new Map() };
  const schemaRoots = roots(ce.schema);
  for (const [path, document] of sources) {
    const operations = document.ast.definitions.filter((definition) => definition.kind === gql.Kind.OPERATION_DEFINITION);
    if (!operations.length) continue;
    const related = dependencies(gql, path, sources);
    const sourceLinks = graph?.from(path);
    for (const op of operations) {
      const key = `${op.operation}:${op.name?.value ?? ''}`;
      const observedOn = op.name && observed.get(key);
      const ambiguous = observedOn && declarations.get(key) !== 1;
      const contract = fields(gql, ce.schema, forge?.schema, op, related);
      const rootsUsed = new Set(contract.fields.filter((field) => field.source === 'reference' &&
        field.parent === schemaRoots[op.operation]?.name).map((field) => field.field));
      for (const field of rootsUsed) {
        const index = clientRoots[op.operation];
        if (!index.has(field)) index.set(field, []);
        index.get(field).push({ source: path, name: op.name?.value ?? null });
      }
      const page = PAGES[path];
      const entrypoints = sourceLinks?.entrypoints ?? [];
      operationRows.push({
        source: path, sha256: document.sha256, name: op.name?.value ?? null, kind: op.operation,
        feature_category: document.feature_category,
        variables: (op.variableDefinitions ?? []).map((variable) => ({
          name: variable.variable.name.value, type: gql.print(variable.type),
        })),
        page: page ?? 'unknown',
        ce_runtime_applicability: ambiguous ? 'observed_name_candidate' : observedOn ? 'observed_request' : 'unknown',
        ...(observedOn ? { observed_pages: [...observedOn].sort() } : {}),
        import_consumers: sourceLinks?.direct ?? [...(consumers.get(path) ?? [])].sort(),
        ...(graph ? { source_entrypoints: entrypoints } : {}),
        scenario: page ? 'checked_in_scenario' : observedOn ? 'recorded_page_load'
          : entrypoints.length ? 'load_source_entrypoint_and_exercise_operation'
            : 'identify_runtime_activation_from_source_consumer',
        access_evidence: 'not_established_by_introspection',
        imports: related.files, unresolved_imports: related.unresolved,
        ...contract,
      });
    }
  }
  const ceRootCounts = rootCounts(schemaRoots);
  const forgeRoots = forge && roots(forge.schema);
  const rootRows = Object.fromEntries(Object.entries(schemaRoots).map(([kind, type]) => [
    kind, rootFields(type, forge ? forgeRoots[kind] ?? null : undefined, status[kind],
      Boolean(ceIntrospection), clientRoots[kind]),
  ]));
  const allRoots = Object.values(rootRows).flat();
  const selected = operationRows.flatMap((row) => row.fields);
  return {
    format: 1, upstream: PIN, parser: gql.version,
    ...(graph ? { import_parser: ts.version, source_entrypoints: graph.entrypoint_count,
      inline_templates: graph.inline_templates } : {}),
    reference: {
      file: ceIntrospection ? undefined : SCHEMA, sha256: ce.sha256,
      scope: ceIntrospection ? 'operator-captured runtime introspection'
        : 'generated upstream snapshot with SaaS simulation and introspection feature flags',
    },
    forge_schema_sha256: forge?.sha256 ?? null,
    forge_schema_roots: forge ? rootCounts(forgeRoots) : null,
    evidence: {
      applicability: browserCapture ? 'observed_request records a browser request; it does not certify ACL or a successful response'
        : 'documented status is a source hint; runtime availability and ACL remain unknown',
      consumers: graph ? 'direct literal imports and reverse paths to page and base entrypoints; feature flags and runtime activation require a separate check'
        : 'literal source imports of tracked .graphql documents; page names use checked-in test evidence',
      differences: 'response and input argument types, including nullability; client-only and unknown fields are separate',
    },
    totals: {
      graphql_documents: graphPaths.length, operations: operationRows.length,
      queries: ceRootCounts.query, mutations: ceRootCounts.mutation, subscriptions: ceRootCounts.subscription,
      operations_with_known_page: operationRows.filter((row) => row.page !== 'unknown').length,
      operations_with_direct_consumer: operationRows.filter((row) => row.import_consumers.length).length,
      ...(graph ? { operations_with_source_entrypoint: operationRows.filter((row) => row.source_entrypoints.length).length } : {}),
      operations_with_unresolved_imports: operationRows.filter((row) => row.unresolved_imports.length).length,
      operations_with_unresolved_fragments: operationRows.filter((row) => row.unresolved_fragments.length).length,
      operations_with_unknown_fields: operationRows.filter((row) => row.fields.some((field) => field.source === 'unknown')).length,
      unknown_fields: selected.filter((field) => field.source === 'unknown').length,
      client_only_fields: selected.filter((field) => field.source === 'client_only').length,
      documented_preview_root_fields: allRoots.filter((field) => field.documented_status?.preview).length,
      documented_paid_root_fields: allRoots.filter((field) => field.documented_status?.edition).length,
      forge_field_differences: forge ? selected.filter((field) => field.forge).length : null,
      forge_root_differences: forge ? allRoots.filter((field) => field.forge).length : null,
    },
    roots: rootRows,
    operations: operationRows,
    ...(browserCapture ? { unmatched_observed_operations: [...observed.entries()]
      .filter(([key]) => !declarations.has(key))
      .map(([key, pages]) => ({ operation: key, pages: [...pages].sort() })) } : {}),
  };
}

function compareRun(docs, ce, forge, env) {
  return compareResponses(docs, ce, forge, env.FORGE_TEST_GRAPHQL_RUN,
    env.FORGE_TEST_GRAPHQL_SHA ?? env.E8_FORGE_SHA, { collectFailures: true });
}

module.exports = { operationLoader, rootDiff, compareResponses, compareRun, pairedSchemas, verifyBrowserPagination };
if (require.main !== module) return;

const args = parseArgs({ options: {
  upstream: { type: 'string' },
  'browser-operations': { type: 'boolean' },
  paired: { type: 'boolean' },
  'compare-responses': { type: 'boolean' },
  'ce-responses': { type: 'string' },
  'forge-responses': { type: 'string' },
  'compare-roots': { type: 'boolean' },
  'compare-live-schemas': { type: 'boolean' },
  'validate-operations': { type: 'string' },
  'graphql-module': { type: 'string' },
  'typescript-module': { type: 'string' },
  'ce-introspection': { type: 'string' },
  'ce-browser-capture': { type: 'string' },
  'forge-introspection': { type: 'string' },
  output: { type: 'string' },
} }).values;
if (args['compare-roots']) {
  const result = compareRoots(args);
  writeFileSync(args.output, JSON.stringify(result) + '\n');
  console.log(JSON.stringify(result.totals));
  process.exit(0);
}
if (!args.upstream || !args.output || !args['graphql-module']) {
  throw new Error('Usage: node graphql_catalog.cjs --upstream PATH --graphql-module PATH --output PATH [--typescript-module PATH] [--ce-introspection PATH] [--forge-introspection PATH] [--ce-browser-capture PATH]');
}
const gql = require(resolve(args['graphql-module']));
if (gql.version !== '16.11.0') throw new Error('Use graphql 16.11.0 from the pinned GitLab lockfile');
if (args['compare-live-schemas']) {
  const ce = readFileSync(args['ce-introspection']);
  const forge = readFileSync(args['forge-introspection']);
  const report = pairedSchemas(gql, pairedDocuments(gql, resolve(args.upstream)), JSON.parse(ce), JSON.parse(forge));
  writeFileSync(args.output, JSON.stringify({ ...report, ce_sha256: digest(ce), forge_sha256: digest(forge) }) + '\n',
    { flag: 'wx', mode: 0o600 });
  const invalid = report.operations.filter((row) => row.ce === 'invalid' || row.forge === 'invalid');
  console.log(JSON.stringify({ documents_validated: report.documents_validated, invalid: invalid.length }));
  process.exit(invalid.length ? 1 : 0);
}
if (args['validate-operations']) {
  const result = validateOperations(gql, args);
  writeFileSync(args.output, JSON.stringify(result) + '\n');
  console.log(JSON.stringify({ missingRoots: result.missing.length, ...result.totals }));
  process.exit(0);
}
if (args['compare-responses']) {
  const result = compareRun(pairedDocuments(gql, resolve(args.upstream)),
    JSON.parse(readFileSync(args['ce-responses'])), JSON.parse(readFileSync(args['forge-responses'])),
    process.env);
  writeFileSync(args.output, JSON.stringify(result) + '\n');
  console.log(JSON.stringify({ requests: result.requests_executed, differences: result.differences }));
  process.exit(result.differences ? 1 : 0);
}
if (args['browser-operations']) {
  const generate = args.paired ? pairedDocuments : browserOperations;
  writeFileSync(args.output, JSON.stringify(generate(gql, resolve(args.upstream))) + '\n');
  process.exit(0);
}
const ts = args['typescript-module'] && require(resolve(args['typescript-module']));
if (ts && ts.version !== '4.1.5') throw new Error('Use TypeScript 4.1.5 from the pinned GitLab lockfile');
const compiler = ts && require(join(dirname(resolve(args['typescript-module'])), '@vue/compiler-sfc'));
if (compiler && compiler.version !== '3.5.43') throw new Error('Use @vue/compiler-sfc 3.5.43 from the pinned GitLab lockfile');
for (const binding of Object.values(PAGES)) {
  for (const file of binding.evidence) {
    readFileSync(join(dirname(__dirname), '..', file));
  }
}
const result = inventory(gql, ts, compiler, resolve(args.upstream), args['forge-introspection'], args['ce-introspection'], args['ce-browser-capture']);
writeFileSync(args.output, JSON.stringify(result) + '\n');
console.log(JSON.stringify(result.totals, null, 2));
