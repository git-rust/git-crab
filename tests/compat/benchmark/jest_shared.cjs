/* T01. Register two pinned CE specs using the native Jest 29 runner.
 * Do not call run(), application imports, lifecycle hooks or test bodies. */
const assert = require('node:assert/strict');
const circus = require('jest-circus');

function flatten(block, spec, parents, rows) {
  for (const child of block.children) {
    if (child.type === 'describeBlock') {
      flatten(child, spec, [...parents, child.name], rows);
      continue;
    }
    assert.equal(child.type, 'test');
    const frame = child.asyncError.stack.match(/\/shared:(\d+):\d+/);
    assert.ok(frame, 'missing shared table origin');
    assert.equal(child.invocations, 0);
    assert.equal(child.errors.length, 0);
    rows.push({ spec, parents, title: child.name, mode: child.mode ?? 'default', line: Number(frame[1]) });
  }
}

async function register(spec, load) {
  circus.resetState();
  await load();
  const state = circus.getState();
  assert.equal(state.hasStarted, false);
  assert.equal(state.unhandledErrors.length, 0);
  const rows = [];
  flatten(state.rootDescribeBlock, spec, [], rows);
  return rows;
}

async function collect() {
  assert.equal(process.versions.node, '22.23.1');
  assert.equal(require('jest-circus/package.json').version, '29.7.0');
  assert.equal(require('jest-each/package.json').version, '29.7.0');
  const { describe, it, beforeEach, afterEach } = circus;
  Object.assign(globalThis, { describe, it, beforeEach, afterEach });
  const group = await register('group_spec.js', () => import('./group_spec.js'));
  const snippets = await register('snippets_spec.js', () => import('./snippets_spec.js'));
  process.stdout.write(JSON.stringify([...group, ...snippets]) + '\n');
}

collect().catch(() => {
  process.stderr.write('Native Jest registration did not finish.\n');
  process.exitCode = 2;
});
