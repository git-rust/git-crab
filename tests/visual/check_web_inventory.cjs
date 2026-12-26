'use strict';

const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const [checkout, dump] = process.argv.slice(2);
const revision = '1d622aeef067af01274e9569ac3760c8c15c7e1d';
const root = resolve(__dirname, '../..');
const read = file => readFileSync(resolve(root, file), 'utf8');
const lines = data => data.trimEnd().split('\n').map(line => line.split('\t'));
const sources = new Set(execFileSync('git', ['-C', checkout, 'ls-tree', '-r', '--name-only', revision,
  '--', 'app/assets/javascripts/pages/', 'app/views/'], { encoding: 'utf8', maxBuffer: 8 * 1024 ** 2 }).trim().split('\n'));
const routes = new Set(lines(readFileSync(dump, 'utf8')).map(([path, controller, action]) => {
  const pattern = path.replace('(.:format)', '').replace(/^\/\*namespace_id\/:(project_)?id/, '/P')
    .replace(/^\/groups\/\*(group_)?id/, '/groups/G');
  return pattern + ' ' + controller + '/' + action;
}));

const { rows, states, categories } = require('./web_inventory.cjs').inventory(root);
const aliases = [];
const catalogue = JSON.parse(read('tests/fixtures/ce-19.6.2/ce-page-entries.json'));
assert.equal(catalogue.ce_revision, revision);
const entries = new Set();
const matched = new Set();
for (const item of rows) {
  const route = item.path + ' ' + item.action;
  assert.ok(routes.has(route), 'Unregistered CE route ' + route);
  matched.add(route);
  const template = item.template === '=' ? item.action : item.template;
  assert.ok(sources.has('app/views/' + template + '.html.haml'), template);
  const entry = item.entry === '=' ? item.action : item.entry;
  if (entry !== '-') {
    const chunk = 'pages.' + entry.replaceAll('/', '.');
    assert.ok(sources.has('app/assets/javascripts/pages/' + entry + '/index.js'), entry);
    assert.ok(catalogue.entries.includes(chunk), chunk);
    entries.add(chunk);
  }
  for (const alias of item.aliases.split(' ')) {
    if (alias.includes('?')) aliases.push(new URLSearchParams(alias.split('?')[1]));
  }
}

// Legacy bookmark handling now lives on the server. Keep the public aliases
// in the inventory even after removing their JavaScript implementations.
for (const view of ['compare', 'tree', 'file', 'edit-file', 'new-file', 'history',
  'commit', 'pipelines', 'reviews', 'keys', 'packages']) {
  assert.ok(aliases.some(query => query.get('view') === view), 'Missing view=' + view);
}
for (const key of ['review', 'job', 'pipeline', 'package', 'ref']) {
  assert.ok(aliases.some(query => query.has(key)), 'Missing query parameter ' + key);
}
console.log(JSON.stringify({
  revision, registered_get_actions: routes.size, matched_get_actions: matched.size,
  source_entries: catalogue.entries.length, matched_entries: entries.size, states, categories,
  unclassified_get_actions: [...routes].filter(route => !matched.has(route)),
  unclassified_entries: catalogue.entries.filter(entry => !entries.has(entry)),
}, null, 2));
