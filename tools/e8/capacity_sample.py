"""Opt-in E8 window observer. Never initiate a workload or change server settings."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import time

import capacity as c

CG = Path('/sys/fs/cgroup')
LIMITS = ('cpu.max', 'memory.max', 'cpuset.cpus.effective')
SIGNALS = ('memory_high', 'cpu_throttled', 'io_full_us')
SQL = b"""
SELECT json_build_object(
 'max_connections',current_setting('max_connections')::integer,
 'active',a.active,'blocked',a.blocked,'temp_bytes',d.temp_bytes,'deadlocks',d.deadlocks,
 'epoch',json_build_array(d.datid,pg_postmaster_start_time(),d.stats_reset))
FROM pg_stat_database d CROSS JOIN (
 SELECT count(*) FILTER (WHERE state='active') AS active,
        count(*) FILTER (WHERE state='active' AND cardinality(pg_blocking_pids(pid))>0) AS blocked
 FROM pg_stat_activity WHERE backend_type='client backend'
) a WHERE d.datname=current_database() AND current_setting('track_counts')='on'
    AND current_setting('track_activities')='on';
"""


def read_json(raw):
    return json.loads(raw, object_pairs_hook=c.unique)


def sample_json(row):
    # Keep integer identifiers and counters distinct from floats and booleans.
    return json.dumps(row, sort_keys=True, allow_nan=False)


def limits(lines):
    cpu, memory, cpus = lines
    c.require(re.fullmatch(r'(?:[1-9]\d*|max) [1-9]\d*', cpu)
              and re.fullmatch(r'[1-9]\d*|max', memory)
              and c.valid_cpuset(cpus), 'invalid limits')
    return {'cpu_max': cpu, 'memory_max': memory, 'cpus': cpus, 'shared': True}


def host_limits(root):
    return limits([(root / name).read_text().strip() for name in LIMITS])


def cgroup(root):
    def counter(value):
        c.require(re.fullmatch('[0-9]+', value), 'invalid cgroup counter')
        return int(value)

    def fields(name):
        return c.unique([line.split() for line in (root / name).read_text().splitlines()])

    events = fields('memory.events')
    pressure = (root / 'io.pressure').read_text().splitlines()
    full, = [line.split()[1:] for line in pressure if line.startswith('full ')]
    total = c.unique([item.split('=') for item in full])['total']
    return {'oom': counter(events['oom']), 'oom_kill': counter(events['oom_kill']),
            'memory_high': counter(events['high']), 'cpu_throttled': counter(fields('cpu.stat')['nr_throttled']),
            'io_full_us': counter(total)}


class Window:
    def __init__(self, budget):
        self.data = c.template()['rounds']['A']['idle']
        del self.data['elapsed_ms']  # Stored alongside the observation until collection.
        self.data.update(samples=0, database_includes_observer=True,
                         limits={side: budget.copy() for side in c.SIDES}, first_ms={})
        for row in [self.data['cgroup'], *self.data['database'].values()]:
            row['lost_samples'] = 0
        self.last = {}
        self.offset = None

    def observe(self, offset, cg, databases):
        c.number(offset, integer=True)
        if self.offset is not None:
            c.require(offset > self.offset, 'clock regression')
        self.offset = offset
        signals = self.data['first_ms']
        row = self.data['cgroup']
        row['lost_samples'] += 1
        snapshot = cg()
        c.require(set(snapshot) == set(c.CGROUP) - {'lost_samples'}, 'missing cgroup counters')
        for key, value in snapshot.items():
            previous = self.last.get('cgroup', snapshot)[key]
            delta = c.number(value, integer=True) - previous
            c.require(delta >= 0, 'cgroup counter reset')
            row[key] = (row[key] or 0) + delta
            if delta and key in SIGNALS:
                signals.setdefault(key, offset)
        self.last['cgroup'] = snapshot.copy()
        row['lost_samples'] -= 1
        self.data['samples'] += 1
        for side in c.SIDES:
            row = self.data['database'][side]
            row['lost_samples'] += 1
            sample = databases[side]()
            epoch = sample['epoch']
            c.require(isinstance(epoch, list) and len(epoch) == 3 and epoch[0] and epoch[1], 'missing database epoch')
            previous = self.last.get(side, sample)
            maximum = c.number(sample['max_connections'], minimum=1, integer=True)
            active = c.number(sample['active'], integer=True)
            blocked = c.number(sample['blocked'], integer=True)
            # The read-only observer is active and cannot be waiting for another client here.
            c.require(blocked < active <= maximum and previous['max_connections'] == maximum
                      and sample_json(previous['epoch']) == sample_json(epoch), 'database changed')
            for key in ('temp_bytes', 'deadlocks'):
                delta = c.number(sample[key], integer=True) - previous[key]
                c.require(delta >= 0, 'database counter reset')
                row[key] = (row[key] or 0) + delta
            row.update(max_connections=maximum, peak_active=max(row['peak_active'] or 0, active),
                       blocked_samples=(row['blocked_samples'] or 0) + int(blocked > 0),
                       samples=(row['samples'] or 0) + 1)
            if active == maximum:
                signals.setdefault(side + '.db_full', offset)
            self.last[side] = sample.copy()
            row['lost_samples'] -= 1

    def missed(self, count):
        for row in [self.data['cgroup'], *self.data['database'].values()]:
            row['lost_samples'] += count
        raise ValueError('missed a scheduled sample')


def receive(stream, *, timeout=1):
    data = b''
    deadline = time.monotonic() + timeout
    while not data.endswith(b'\n'):
        ready, _, _ = select.select([stream], [], [], max(0, deadline - time.monotonic()))
        c.require(ready and len(data) < 4096, 'database sample timeout')
        block = os.read(stream.fileno(), 4096)
        c.require(block, 'database connection closed')
        data += block
    return read_json(data)


def connection(stack, command, env):
    # Persistent psql avoids one new container process and database login per second.
    process = stack.enter_context(subprocess.Popen(
        [*command, '-XqAtw', '-v', 'ON_ERROR_STOP=1'], env=env, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL))
    def close():
        # Disconnect psql cleanly, including the process inside the CE container.
        try:
            process.stdin.close()
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()

    stack.callback(close)
    process.stdin.write(b"SET default_transaction_read_only=on; SET statement_timeout='900ms';\n")
    process.stdin.flush()
    return process


def observe(run, window, budget, db):
    root = CG
    marker = run / 'capacity.ready'
    marker.write_text('ready\n')
    start = run / 'resources.start'
    stop = run / 'resources.stop'
    deadline = time.monotonic() + 120
    while not start.exists() or not start.stat().st_size:
        c.require(time.monotonic() < deadline, 'start timeout')
        time.sleep(0.005)
    stamp = int(start.read_text())
    origin = time.monotonic_ns() + stamp * 1_000_000 - time.time_ns()
    due = 0
    end = None
    while True:
        if end is None and stop.exists() and stop.stat().st_size:
            end = int(stop.read_text()) - stamp
            c.require(end > 0, 'invalid stop barrier')
        tick = due if end is None else min(due, end)
        elapsed = (time.monotonic_ns() - origin) // 1_000_000
        if elapsed < tick:
            time.sleep(min(0.01, (tick - elapsed) / 1000))
            continue
        if elapsed - tick >= 1000:
            window.missed((elapsed - tick) // 1000)
        boundary = tick == end or tick == 0
        if boundary and elapsed - tick >= 100:
            window.missed(1)
        if not boundary and end is not None and elapsed >= end:
            window.missed(1)
        for side in c.SIDES:
            try:
                db[side].stdin.write(SQL)
                db[side].stdin.flush()
            except OSError:
                window.data['database'][side]['lost_samples'] += 1
                raise

        def sample():
            c.require(host_limits(root) == budget, 'cgroup budget changed')
            return cgroup(root)

        # The two edges use the shared E8 clock. Other offsets use the actual request start.
        readers = {side: (lambda side=side: receive(db[side].stdout)) for side in c.SIDES}
        window.observe(tick if boundary else elapsed, sample, readers)
        if tick == end:
            return end
        due += 1000


def candidate(run_id, environment):
    c.require(re.fullmatch(r'e7[0-9a-f]{8}', run_id), 'invalid E8 run')
    forge = environment['forge']
    return {'run_id': run_id, 'revision': c.digest(forge['revision'], 40), 'binary_sha256': c.digest(forge['sha256'])}


def binding(label, window, run_id, environment):
    clients = json.dumps(c.browser_clients(environment), sort_keys=True, separators=(',', ':')).encode()
    return {'round': label, 'window': window, 'candidate': candidate(run_id, environment),
            'profile_sha256': c.PROFILE_SHA, 'ui_clients_sha256': hashlib.sha256(clients).hexdigest()}


def live(name, result):
    run = Path(os.environ['E7_RUN'])
    label = 'B' if os.environ.get('E8_REPLAY') == '1' else 'A'
    container = os.environ['E8_DISPOSABLE_CE_ID']
    c.require(os.environ['E8_CAPACITY'] == '1' and run == Path(os.environ['E8_LAB']) / label.lower()
              and run.is_absolute() and not run.is_symlink() and run.stat().st_mode & 0o077 == 0
              and re.fullmatch('[a-f0-9]{64}', container) and os.environ['E7_CE_CONTAINER'] == container,
              'expected disposable E8 lab')
    results = run / 'results'
    if label == 'A':
        environment = read_json((results / 'environment.json').read_bytes())
        store = run / 'forge'
    else:
        environment = read_json((results / 'input.json').read_bytes())['environment']
        store = run.parent / 'converted'
    result.update(binding(label, name, os.environ['E7_LABEL'], environment))
    budget = environment['limits']
    env = {'PATH': os.environ['PATH'], 'LC_ALL': 'C'}
    docker = ['docker', '--host', 'unix:///var/run/docker.sock', 'exec']

    def shared():
        actual = subprocess.run([*docker, container, 'cat', *(CG / key for key in LIMITS)],
                                capture_output=True, timeout=10, check=True, env=env)
        host = host_limits(CG)
        c.require(limits(actual.stdout.decode().splitlines()) == host == budget,
                  'not the approved shared cgroup limits')
        return host

    result['failed_at'] = 'shared_limits'
    window = Window(shared())
    result['observation'] = window.data
    result['failed_at'] = 'database_setup'
    password = (store / 'password').read_text().strip()
    c.require(re.fullmatch('[0-9a-f]{48}', password), 'wrong disposable PostgreSQL instance')
    signal.signal(signal.SIGUSR1, signal.SIG_IGN)  # Wait for the shared stop barrier.
    with ExitStack() as stack:
        db = {
            'ce': connection(stack, [*docker, '-i', '-u', 'gitlab-psql', container,
                                     '/opt/gitlab/embedded/bin/psql', '-h', '/var/opt/gitlab/postgresql',
                                     '-d', 'gitlabhq_production'], env),
            'forge': connection(stack, ['psql', '-h', '127.0.0.1', '-p', '18452', '-U', 'bench', '-d', 'postgres'],
                                env | {'PGPASSWORD': password, 'PGSSLMODE': 'disable'}),
        }
        for process in db.values():
            process.stdin.write(SQL)
            process.stdin.flush()
        for process in db.values():
            # Include docker exec and psql startup only before the shared start barrier.
            receive(process.stdout, timeout=10)
        result['failed_at'] = 'sampling'
        result['elapsed_ms'] = observe(run, window, budget, db)
    result['failed_at'] = 'shared_limits'
    shared()
    result['failed_at'] = 'e7_resources'
    # Bind this sidecar to the exact E7 samples, including a retry of the same B label.
    hashes = {}
    for side in c.SIDES:
        path = results / f'{side}-{name}.partial.json'
        deadline = time.monotonic() + 15
        while not (raw := path.read_bytes()).endswith(b'\n'):
            c.require(time.monotonic() < deadline, 'missing E7 samples')
            time.sleep(0.02)
        c.require(abs(read_json(raw)['elapsed_ms'] - result['elapsed_ms']) < 100, 'wrong resource interval')
        hashes[side] = hashlib.sha256(raw).hexdigest()
    result['e7_sha256'] = hashes
    del result['failed_at']


def collect(lab, record):
    raw = (lab / 'b/results/final.json').read_bytes()
    data = read_json(raw)
    env = data['environment']
    c.require(data['error'] == '' and record['profile_sha256'] == c.PROFILE_SHA, 'wrong run or profile')
    blank = c.template()
    c.require('windows_sha256' not in record, 'refusing to overwrite existing measurements')
    for key in ('rounds', 'input_sha256', 'candidate'):
        c.require(sample_json(record[key]) == sample_json(blank[key]), 'refusing to overwrite existing measurements')
    for label in 'AB':
        results = lab / label.lower() / 'results'
        for name in c.WINDOWS:
            item = read_json((results / f'capacity-{name}.json').read_bytes())
            expected = binding(label, name, data['run_id'], env)
            c.require(item['status'] == 'complete' and all(item.get(key) == val for key, val in expected.items()),
                      'incorrect capacity window')
            pair = data['rounds'][label]['resources'][name]
            c.require(not {'elapsed_ms', 'round', 'window'}.intersection(item['observation']),
                      'duplicate observation metadata')
            c.require(item['observation'].get('database_includes_observer') is True, 'missing automated observer')
            observation = dict(item['observation'], elapsed_ms=item['elapsed_ms'], round=label, window=name)
            c.resources(pair, observation, label, name, env['limits'], set())
            for side in c.SIDES:
                source = (results / f'{side}-{name}.json').read_bytes()
                c.require(hashlib.sha256(source).hexdigest() == item['e7_sha256'][side]
                          and sample_json(read_json(source)) == sample_json(pair[side]),
                          'mismatched E7 resource samples')
            # finish_window renames all three files only after the workload succeeds.
            for prefix in ('capacity', *c.SIDES):
                c.require(not (results / f'{prefix}-{name}.partial.json').exists(), 'partial capacity window')
            blank['rounds'][label][name] = observation
        c.check_database_limits(blank['rounds'][label])
    c.check_host_clock(data['rounds'])
    source_sha = hashlib.sha256(raw).hexdigest()
    return dict(record, rounds=blank['rounds'], input_sha256=source_sha,
                windows_sha256=c.windows_digest(source_sha, blank['rounds']),
                candidate=candidate(data['run_id'], env))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check-host', action='store_true', help='Read cgroup limits and counters without a lab')
    mode.add_argument('--window', choices=c.WINDOWS, help='Called only by the paired driver')
    mode.add_argument('--collect', type=Path, help='Completed private E8 lab directory')
    parser.add_argument('--record', type=Path, help='Template with manual observations and no window samples')
    args = parser.parse_args()
    if args.check_host:
        if args.record:
            parser.error('--record requires --collect')
        try:
            host_limits(CG)
            cgroup(CG)
        except (ValueError, KeyError, OSError):
            print('Capacity requires readable cgroup v2 limits, memory.events, cpu.stat and io.pressure full total.',
                  file=sys.stderr)
            return 2
        return 0
    result = {'status': 'blocked', 'failed_at': 'identity'}
    try:
        if args.window:
            live(args.window, result)
            result['status'] = 'complete'
        else:
            record = read_json(args.record.read_bytes()) if args.record else c.template()
            result = collect(args.collect, record)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, OverflowError, subprocess.SubprocessError):
        if args.window:
            print(json.dumps(result, allow_nan=False))
        print('Capacity sampling incomplete. Check the private window records.', file=sys.stderr)
        return 2
    print(json.dumps(result, allow_nan=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
