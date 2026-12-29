const assert = require('node:assert/strict');
const { test } = require('node:test');
const { load, collect } = require('./jest_declarations.cjs');
const parser = load(process.env.BABEL_PARSER);

test('strings, comments, regex checks and unrelated methods do not register', () => {
  const sites = collect(parser, `
// it('comment', f)
const text = "test('fake')";
/x/.test(text);
object.it('not Jest', f); test.dropdownButtonElement.click();
it('ok', () => { expect(text).toBeDefined(); });
`);
  assert.equal(sites.length, 1);
  assert.deepEqual(sites[0], {
    at: [6, 1], parents: [], kind: 'test', callee: 'it',
    selection: 'default', table: null, dynamic: false, shadow: false,
  });
});

test('one site per declaration with inherited modifiers and no fan-out claims', () => {
  const sites = collect(parser, `describe.skip('group', () => {
  describe.each([[1], [2]])('nested', () => {
    it.only('direct', () => {});
    test.each(rows)('computed', fn);
    test.todo('pending');
  });
});`);
  assert.equal(sites.length, 5);
  assert.equal(sites[1].table, 2);
  assert.equal(sites[3].table, 'computed');
  assert.ok(sites.every(site => site.selection === 'skip'));
  assert.deepEqual(sites[4].parents, [[1, 1], [2, 3]]);
});

test('tagged tables, async examples, skipped aliases and same-line columns', () => {
  const cases = collect(parser, "it.each`x | y`('tab', fn); fit('x', fn); xtest('y', fn); test.concurrent('z', fn);");
  assert.deepEqual(cases.map(s => s.selection), ['default', 'only', 'skip', 'default']);
  assert.equal(cases[0].table, 'tagged');
  assert.equal(new Set(cases.map(s => s.at[1])).size, 4);
  assert.equal(cases[3].callee, 'test.concurrent');
});

test('nested callbacks and local names stay visible as uncertain', () => {
  const cases = collect(parser, "for (const x of xs) { it('loop', fn); }\nfunction helper(test) { test('local', fn); }\nit('top', fn);");
  assert.deepEqual(cases.map(s => s.dynamic), [true, true, false]);
  assert.equal(collect(parser, "describe('suite', () => { items.forEach(() => it(name, fn)); });")[1].dynamic, true);
  const [bound] = collect(parser, "const it = helper; it('local', fn);");
  assert.ok(bound.dynamic && bound.shadow);
});

test('source collection never evaluates input or fabricates rows for holes', () => {
  const sites = collect(parser, "throw new Error('stop'); test.each([,1])('hole', fn); test.todo('later');");
  assert.equal(sites[0].table, 'computed');
  assert.equal(sites[1].selection, 'todo');
  assert.throws(() => collect(parser, "test('incomplete'"));
  assert.throws(() => load(__filename), /parser/);
});
