/* Coerce synthetic inputs and collect root fields without executing any resolver. */
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const { hasClient } = require('./graphql_documents.cjs');

function witnesses(gql, schema, definitions) {
  const opaque = new Set();
  const required = {};
  const supplied = {};
  const invalid = [];

  function sample(type, path, parents) {
    if (gql.isNonNullType(type)) {
      invalid.push(['null', path, null]);
      return sample(type.ofType, path, parents);
    }
    if (gql.isListType(type)) return [sample(type.ofType, [...path, 0], parents)];
    if (gql.isInputObjectType(type)) {
      assert(!parents.includes(type.name), 'recursive sample');
      const value = {};
      for (const field of Object.values(type.getFields())) {
        if (!gql.isRequiredInputField(field)) continue;
        const nested = [...path, field.name];
        invalid.push(['missing', nested]);
        value[field.name] = sample(field.type, nested, [...parents, type.name]);
      }
      invalid.push(['unknown_field', [...path, '__t03_unknown'], true]);
      return value;
    }
    if (gql.isEnumType(type)) {
      invalid.push(['enum', path, '__T03_INVALID__']);
      return type.getValues()[0].name;
    }
    assert(gql.isScalarType(type));
    if (gql.isSpecifiedScalarType(type)) {
      invalid.push(['scalar', path, {}]);
      return { Boolean: false, Int: 1, Float: 1.5, String: 'fixture', ID: '1' }[type.name];
    }
    // Introspection cannot provide the server's custom scalar parser.
    opaque.add(type.name);
    return 'fixture';
  }

  for (const definition of definitions) {
    const name = definition.variable.name.value;
    const type = gql.typeFromAST(schema, definition.type);
    supplied[name] = sample(type, [name], []);
    if (gql.isNonNullType(type) && !definition.defaultValue) {
      required[name] = supplied[name];
      invalid.push(['missing', [name]]);
    }
  }

  const coerce = (input) => {
    const result = gql.getVariableValues(schema, definitions, input);
    assert.ok(result.coerced, 'unexpected variable coercion error');
    return result.coerced;
  };
  coerce(supplied);
  const defaults = coerce(required);
  const rejected = {};
  for (const [kind, path, value] of invalid) {
    const changed = structuredClone(supplied);
    const parent = path.slice(0, -1).reduce((object, key) => object[key], changed);
    if (kind === 'missing') delete parent[path.at(-1)];
    else parent[path.at(-1)] = value;
    const { errors } = gql.getVariableValues(schema, definitions, changed);
    assert.equal(errors?.length, 1, 'expected one coercion failure');
    assert.equal(errors[0].nodes[0].variable.name.value, path[0]);
    rejected[kind] = (rejected[kind] ?? 0) + 1;
  }
  return { coerce, required, defaults, rejected, opaque: [...opaque].sort() };
}

function rootSwitches(gql, selections, fragments) {
  const variables = new Set();
  const visited = new Set();
  function inspect(nodes) {
    for (const node of nodes) {
      for (const directive of node.directives) {
        if (!['include', 'skip'].includes(directive.name.value)) continue;
        const condition = directive.arguments.find((arg) => arg.name.value === 'if').value;
        if (condition.kind === gql.Kind.VARIABLE) variables.add(condition.name.value);
      }
      if (node.kind === gql.Kind.INLINE_FRAGMENT) inspect(node.selectionSet.selections);
      if (node.kind === gql.Kind.FRAGMENT_SPREAD && !visited.has(node.name.value)) {
        visited.add(node.name.value);
        inspect(fragments[node.name.value].selectionSet.selections);
      }
    }
  }
  inspect(selections);
  assert(variables.size <= 8, 'review root branch count');
  return [...variables].sort();
}

function diagnose(gql, collectFields, schema, name, query) {
  const ast = gql.parse(query);
  assert(!hasClient(gql, ast), 'client selection in server projection');
  assert.equal(gql.validate(schema, ast).length, 0, 'invalid CE document');
  const op = gql.getOperationAST(ast, name);
  const root = schema.getRootType(op.operation);
  const fragments = Object.fromEntries(ast.definitions.filter((d) => d.kind === gql.Kind.FRAGMENT_DEFINITION)
    .map((d) => [d.name.value, d]));
  assert.equal(ast.definitions.length, Object.keys(fragments).length + 1);
  const { coerce, required, defaults, rejected, opaque } = witnesses(gql, schema, op.variableDefinitions);
  const switches = rootSwitches(gql, op.selectionSet.selections, fragments);
  const enable = {};
  function collect(values, overrides) {
    const selected = new Set();
    const fields = collectFields(schema, fragments, values, root, op.selectionSet);
    for (const nodes of fields.values()) {
      for (const field of nodes) {
        const key = root.name + '.' + field.name.value;
        const definition = root.getFields()[field.name.value];
        gql.getArgumentValues(definition, field, values);
        selected.add(key);
        enable[key] ??= overrides;
      }
    }
    return [...selected].sort();
  }
  const initial = collect(defaults, {});
  for (let mask = 0; switches.length && mask < 2 ** switches.length; mask++) {
    const overrides = Object.fromEntries(switches.map((key, index) => [key, Boolean(mask & (1 << index))])
      .filter(([key, value]) => defaults[key] !== value));
    collect(coerce({ ...required, ...overrides }), overrides);
  }
  const variables = op.variableDefinitions.map((v) => ({ name: v.variable.name.value,
    type: gql.print(v.type), default: v.defaultValue ? gql.print(v.defaultValue) : null }));
  return { variables, initial, enable, switches, rejected, opaque };
}

module.exports = { diagnose };
if (require.main === module) {
  const modulePath = resolve(process.argv[2]);
  const gql = require(modulePath);
  assert.equal(gql.version, '16.11.0');
  const { collectFields } = require(resolve(modulePath, 'execution/collectFields.js'));
  const { schema, documents } = JSON.parse(readFileSync(0, 'utf8'));
  const ce = gql.buildClientSchema(schema.data);
  const result = {};
  for (const [name, doc] of Object.entries(documents)) result[name] = diagnose(gql, collectFields, ce, name, doc.query);
  process.stdout.write(JSON.stringify(result));
}
