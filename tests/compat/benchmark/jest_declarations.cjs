/* T01. Parse CE frontend sources as data. Never load a spec or its imports. */
const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const { readFileSync, realpathSync } = require('node:fs');
const { createInterface } = require('node:readline');

// package/lib/index.js from @babel/parser 7.29.8 in CE's yarn.lock.
const SHA256 = '6969920ae0610df927b6b3e675d1309372c268e36d391652af8e3e0183cbe8f8';
const NAMES = new Set(['describe', 'xdescribe', 'fdescribe', 'it', 'test', 'fit', 'xit', 'xtest']);
const FUNCTIONS = new Set(['ArrowFunctionExpression', 'FunctionExpression']);

function load(modulePath) {
  const path = realpathSync(modulePath);
  assert.equal(createHash('sha256').update(readFileSync(path)).digest('hex'), SHA256, 'unexpected parser');
  return require(path);
}

function children(node) {
  return Object.values(node).flat().filter(value => value && typeof value.type === 'string');
}

// Conservative file-level warning. Do not treat calls via a bound name as
// known Jest globals, even in a different lexical scope of that file.
function bindings(program) {
  const local = new Set();
  function pattern(node) {
    if (!node) return;
    if (node.type === 'Identifier') local.add(node.name);
    else if (node.type === 'ObjectProperty') pattern(node.value);
    else if (node.type === 'AssignmentPattern') pattern(node.left);
    else if (node.type.endsWith('Pattern') || node.type === 'RestElement') children(node).forEach(pattern);
  }
  function visit(node) {
    pattern(node.id);
    pattern(node.local);
    pattern(node.param);
    if (node.params) node.params.forEach(pattern);
    children(node).forEach(visit);
  }
  visit(program);
  return local;
}

function declaration(node) {
  if (node.type !== 'CallExpression') return null;
  let call = node.callee;
  let table = null;
  if (call.type === 'TaggedTemplateExpression') {
    call = call.tag;
    table = 'tagged';
  } else if (call.type === 'CallExpression') {
    const [arg] = call.arguments;
    const array = arg?.type === 'ArrayExpression' && call.arguments.length === 1;
    table = array && arg.elements.every(v => v && v.type !== 'SpreadElement')
      ? arg.elements.length : 'computed';
    call = call.callee;
  }
  const chain = [];
  while (call.type === 'MemberExpression' && !call.computed && call.property.type === 'Identifier') {
    chain.unshift(call.property.name);
    call = call.object;
  }
  if (call.type !== 'Identifier' || !NAMES.has(call.name)) return null;
  if (chain.some(k => !['each', 'only', 'skip', 'todo', 'concurrent', 'failing'].includes(k))) return null;
  if (chain.includes('each') !== (table !== null)) return null;
  const { line, column } = node.loc.start;
  const name = call.name;
  return { name, chain, at: [line, column + 1], table };
}

function selection({ name, chain }, inherited) {
  if (inherited === 'skip' || name.startsWith('x') || chain.includes('skip')) return 'skip';
  if (chain.includes('todo')) return 'todo';
  if (inherited === 'only' || name.startsWith('f') || chain.includes('only')) return 'only';
  return 'default';
}

function collect(parser, source) {
  const { program } = parser.parse(source, {
    sourceType: 'unambiguous', plugins: ['jsx', 'decorators-legacy'], attachComment: false,
  });
  const local = bindings(program);
  const sites = [];
  function visit(node, parents, inherited, indirect) {
    const hit = declaration(node);
    if (hit) {
      const suite = hit.name.endsWith('describe');
      const mode = selection(hit, inherited);
      const callee = [hit.name, ...hit.chain].join('.');
      const shadow = local.has(hit.name);
      const dynamic = indirect || shadow;
      sites.push({ at: hit.at, parents, kind: suite ? 'suite' : 'test',
        callee, selection: mode, table: hit.table, dynamic, shadow });
      const callback = node.arguments[1];
      for (const arg of node.arguments) {
        if (suite && arg === callback && FUNCTIONS.has(arg.type)) {
          visit(arg.body, [...parents, hit.at], mode, dynamic);
        } else {
          visit(arg, parents, inherited, true);
        }
      }
      return;
    }
    const direct = ['Program', 'BlockStatement', 'ExpressionStatement'].includes(node.type);
    for (const child of children(node)) visit(child, parents, inherited, indirect || !direct);
  }
  visit(program, [], 'default', false);
  return sites;
}

async function main() {
  const parser = load(process.argv[2]);
  const input = createInterface({ input: process.stdin, crlfDelay: Infinity });
  for await (const line of input) {
    const { blob, source } = JSON.parse(line);
    const sites = collect(parser, source);
    process.stdout.write(JSON.stringify({ blob, sites }) + '\n');
  }
}

if (require.main === module) {
  main().catch(() => {
    process.stderr.write('Jest source parsing failed.\n');
    process.exitCode = 2;
  });
}

module.exports = { collect, load };
