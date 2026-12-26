'use strict';

const { readFileSync, statSync } = require('node:fs');
const { resolve } = require('node:path');

function validate(root, rows) {
  const states = new Set();
  const categories = { upstream: 0, component: 0, local: 0, missing: 0 };
  const errors = [];
  const exists = file => statSync(resolve(root, file), { throwIfNoEntry: false })?.isFile();
  for (const row of rows) {
    const key = row.family + ' ' + row.state;
    const fail = reason => errors.push(key + ': ' + reason);
    if (states.has(key)) fail('duplicate key');
    states.add(key);
    if (!Object.hasOwn(categories, row.kind)) fail('unknown category ' + row.kind);
    else categories[row.kind]++;
    if (row.handler === '-') {
      if (row.kind !== 'missing') fail('missing handler');
    } else {
      if (row.kind === 'missing') fail('missing page has a handler');
      for (const handler of row.handler.split(' ')) {
        const [file, name, extra] = handler.split('#');
        if (extra !== undefined || !/^\w+$/.test(name ?? '') || !exists(file)) {
          fail('invalid handler ' + handler);
          continue;
        }
        const keyword = file.endsWith('.rs') ? 'fn' : 'function';
        const symbol = new RegExp('\\b' + keyword + '\\s+' + name + '\\s*\\(');
        if (!symbol.test(readFileSync(resolve(root, file), 'utf8'))) fail('removed handler ' + handler);
      }
    }
    if (row.test === '-') {
      if (row.kind === 'upstream') fail('upstream page needs a test');
    } else {
      const paths = ['tests/' + row.test];
      // Root Python scenarios can move into the Rust server test suite.
      if (/^\w+\.py$/.test(row.test)) paths.push('tests/server/' + row.test.replace(/\.py$/, '.rs'));
      if (!paths.some(exists)) fail('missing test ' + row.test);
    }
  }
  if (errors.length) throw new Error(errors.join('\n'));
  return { states: states.size, categories };
}

function inventory(root) {
  const path = resolve(root, 'tests/fixtures/ce-19.6.2/ce-web-routes.tsv');
  const [header, ...lines] = readFileSync(path, 'utf8').trimEnd().split('\n');
  const keys = header.split('\t');
  const rows = lines.map(line => {
    const fields = line.split('\t');
    return Object.fromEntries(keys.map((name, i) => [name, fields[i] || '']));
  });
  const errors = lines.flatMap((line, i) => {
    const fields = line.split('\t');
    return fields.length === keys.length && fields.every(Boolean)
      ? [] : [rows[i].family + ' ' + rows[i].state + ': invalid columns'];
  });
  if (!rows.length) errors.push('empty inventory');
  let summary;
  try {
    summary = validate(root, rows);
  } catch (error) {
    errors.push(error.message);
  }
  if (errors.length) throw new Error(errors.join('\n'));
  return { rows, ...summary };
}

module.exports = { inventory, validate };

if (require.main === module) {
  const { states, categories } = inventory(resolve(__dirname, '../..'));
  console.log(JSON.stringify({ states, categories }));
}
