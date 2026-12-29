/* Validate the generated root documents without running any resolver. */
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const gql = require(resolve(process.argv[2]));
assert.equal(gql.version, '16.11.0');
const { schema, documents } = JSON.parse(readFileSync(0, 'utf8'));
const reference = gql.buildClientSchema(schema.data);
for (const [key, document] of Object.entries(documents)) {
  const ast = gql.parse(document.query);
  assert.equal(ast.definitions.length, 1);
  const op = gql.getOperationAST(ast, document.name);
  assert.equal(op.selectionSet.selections.length, 1);
  const [field] = op.selectionSet.selections;
  assert.equal(reference.getRootType(op.operation).name + '.' + field.name.value, key);
  assert.equal(gql.validate(reference, ast).length, 0, 'Invalid generated root probe ' + key);
  for (const variables of document.examples ?? []) {
    const result = gql.getVariableValues(reference, op.variableDefinitions, variables);
    assert.deepEqual(result.coerced, variables, 'Invalid variables for ' + key);
  }
}
