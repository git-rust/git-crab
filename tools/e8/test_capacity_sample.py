"""Generated inputs only. No live database, Docker or cgroup access."""
import hashlib
import io
import json
import os
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import capacity as c
import capacity_sample as sample
from test_capacity import fixture


def session(**updates):
    return {'max_connections': 4, 'active': 2, 'blocked': 0, 'deadlocks': 5,
            'temp_bytes': 40000, 'epoch': [10, 'start', None]} | updates


class Sampling(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.report, self.record = fixture(max_connections=session()['max_connections'])
        self.budget = self.report['environment']['limits']
        for field, value in zip(sample.LIMITS, ('400000 100000', '8589934592', '0-3')):
            (self.root / field).write_text(value + '\n')
        (self.root / 'memory.events').write_text('low 5\nhigh 8\nmax 9\noom 1\noom_kill 1\n')
        (self.root / 'cpu.stat').write_text('usage_usec 2500\nnr_throttled 20\n')
        (self.root / 'io.pressure').write_text('some avg10=0 total=500\nfull avg10=0 total=321\n')
        self.cg = sample.cgroup(self.root)

    def test_effective_cpu_ranges_must_be_possible_even_if_all_windows_agree(self):
        def set_cpus(value):
            (self.root / 'cpuset.cpus.effective').write_text(value + '\n')
            self.budget['cpus'] = value
            for windows in self.record['rounds'].values():
                for observation in windows.values():
                    for limits in observation['limits'].values():
                        limits['cpus'] = value

        for value in ('0', '0-3', '0-4,6,8-10', '1,3,7-12,1024'):
            with self.subTest(value=value):
                set_cpus(value)
                self.assertEqual(sample.host_limits(self.root), self.budget)
                self.assertEqual(c.assess(self.report, self.record, 'e' * 64)['status'], 'within_profile')
        for value in ('', '3-0', '4-4', '0-1,1-2', '1,3,1', '0-1,2', '01-03', '1,,3'):
            set_cpus(value)
            with self.subTest(value=value, step='capture'), self.assertRaises(ValueError):
                sample.host_limits(self.root)
            with self.subTest(value=value, step='assessment'), self.assertRaises(ValueError):
                c.assess(self.report, self.record, 'e' * 64)

    def test_host_preflight_has_no_window_output_or_lab_dependencies(self):
        def check(status):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(sample, 'CG', self.root), patch.multiple(
                    sample.sys, argv=['capacity_sample', '--check-host'], stdout=out, stderr=err):
                self.assertEqual(sample.main(), status)
            self.assertEqual(out.getvalue(), '')
            self.assertEqual('io.pressure' in err.getvalue(), status != 0)

        check(0)
        for key in (*sample.LIMITS, 'memory.events', 'cpu.stat', 'io.pressure'):
            file = self.root / key
            content = file.read_bytes()
            file.unlink()
            with self.subTest(key=key):
                check(2)
            file.write_bytes(content)
        for value in ('some total=1', 'full total=-1', 'full total=1 total=2', 'full total=1\nfull total=2'):
            (self.root / 'io.pressure').write_text(value)
            check(2)

    def test_exact_contract_deltas_and_first_signal(self):
        self.assertEqual(sample.host_limits(self.root), self.budget)
        self.assertEqual(self.cg, {'oom': 1, 'oom_kill': 1, 'cpu_throttled': 20, 'memory_high': 8, 'io_full_us': 321})
        window = sample.Window(self.budget)
        window.observe(0, lambda: self.cg, {'ce': session, 'forge': session})
        mid = self.cg | {'io_full_us': 370, 'memory_high': 9}
        window.observe(1004, lambda: mid, {'ce': lambda: session(active=3, blocked=2), 'forge': session})
        window.observe(2032, lambda: mid | {'memory_high': 12, 'cpu_throttled': 23},
                       {'ce': lambda: session(active=4, temp_bytes=50000), 'forge': lambda: session(deadlocks=6)})
        data = window.data
        self.assertEqual(set(data) | {'elapsed_ms'}, set(c.template()['rounds']['A']['load']))
        self.assertEqual(data['samples'], 3)
        self.assertEqual(data['first_ms'], {'memory_high': 1004, 'io_full_us': 1004, 'cpu_throttled': 2032,
                                           'ce.db_full': 2032})
        self.assertEqual(data['cgroup'], {'oom': 0, 'oom_kill': 0, 'cpu_throttled': 3, 'memory_high': 4,
                                          'io_full_us': 49, 'lost_samples': 0})
        self.assertEqual(data['database']['ce'], {'max_connections': 4, 'peak_active': 4, 'blocked_samples': 1,
                                                 'temp_bytes': 10000, 'deadlocks': 0, 'samples': 3, 'lost_samples': 0})
        for i in range(3, 61):
            window.observe(i * 1000, lambda: window.last['cgroup'],
                           {side: lambda side=side: window.last[side] for side in c.SIDES})
        self.record['rounds']['A']['load'] = dict(data, elapsed_ms=60000)
        result = c.assess(self.report, self.record, 'e' * 64)
        self.assertEqual(result['misses'], ['A.load.forge.deadlocks'])
        self.assertEqual(result['first_saturation']['offset_ms'], 1004)

    def test_reject_missing_duplicate_negative_and_reset_counters(self):
        for contents in ('usage_usec 10', 'nr_throttled 5\nnr_throttled 5', 'nr_throttled -1', 'nr_throttled 19'):
            (self.root / 'cpu.stat').write_text(contents)
            window = sample.Window(self.budget)
            window.observe(0, lambda: self.cg, dict.fromkeys(c.SIDES, session))
            with self.assertRaises((ValueError, KeyError)):
                window.observe(1000, lambda: sample.cgroup(self.root), dict.fromkeys(c.SIDES, session))
            self.assertEqual(window.data['cgroup']['lost_samples'], 1)
        for key in self.cg:
            window = sample.Window(self.budget)
            window.observe(0, lambda: self.cg, dict.fromkeys(c.SIDES, session))
            with self.assertRaisesRegex(ValueError, 'reset'):
                window.observe(1000, lambda: self.cg | {key: 0}, dict.fromkeys(c.SIDES, session))

    def test_database_gaps_negative_values_resets_and_configuration_changes(self):
        for change in ({'active': -1}, {'active': 0}, {'active': 1, 'blocked': 1},
                       {'active': 2, 'blocked': 3}, {'blocked': -1}, {'temp_bytes': 39999}, {'deadlocks': 4},
                       {'max_connections': 12}, {'active': 5}, {'epoch': [10, 'start', 'reset']},
                       {'epoch': [10, 'restarted', None]}, {'epoch': [10.0, 'start', None]},
                       {'epoch': []}, {'active': None}):
            window = sample.Window(self.budget)
            window.observe(0, lambda: self.cg, dict.fromkeys(c.SIDES, session))
            with self.assertRaises(ValueError):
                window.observe(1000, lambda: self.cg, {'ce': session, 'forge': lambda: session(**change)})
            self.assertEqual(window.data['database']['forge']['lost_samples'], 1)
            self.assertEqual(window.data['database']['ce']['lost_samples'], 0)
        with self.assertRaises(KeyError):
            window.observe(2000, lambda: self.cg, {'ce': lambda: {}})

    def clock(self, delay=0):
        (self.root / 'resources.start').write_text('1000\n')
        (self.root / 'resources.stop').write_text('61010\n')
        clock = [1_000_000_000]

        def advance(seconds):
            clock[0] += round(seconds * 1_000_000_000) + delay

        return patch.multiple(sample.time, monotonic_ns=lambda: clock[0], time_ns=lambda: clock[0], sleep=advance)

    def test_shared_boundaries_and_stalled_sampler(self):
        db = {side: SimpleNamespace(stdin=io.BytesIO(), stdout=None) for side in c.SIDES}
        with patch.object(sample, 'CG', self.root), patch.object(sample, 'receive', return_value=session()):
            window = sample.Window(self.budget)
            with self.clock():
                self.assertEqual(sample.observe(self.root, window, self.budget, db), 60010)
            self.assertEqual(window.data['samples'], 62)
            self.assertEqual(window.data['first_ms'], {})
            for side in c.SIDES:
                self.assertEqual(db[side].stdin.getvalue(), sample.SQL * 62)
            window = sample.Window(self.budget)
            with self.clock(2_000_000_000), self.assertRaisesRegex(ValueError, 'missed'):
                sample.observe(self.root, window, self.budget, db)
            self.assertEqual(window.data['cgroup']['lost_samples'], 1)
            for side in c.SIDES:
                self.assertEqual(window.data['database'][side]['lost_samples'], 1)

    def test_signal_at_the_shared_stop_can_follow_both_process_clocks(self):
        db = {side: SimpleNamespace(stdin=io.BytesIO(), stdout=None) for side in c.SIDES}
        window = sample.Window(self.budget)
        # The CE database first fills at the closing boundary, after 61 paired polls.
        replies = [session()] * (61 * 2) + [session(active=4), session()]
        with self.clock(), patch.object(sample, 'CG', self.root), patch.object(sample, 'receive', side_effect=replies):
            elapsed = sample.observe(self.root, window, self.budget, db)
        self.record['rounds']['B']['load'] = dict(window.data, elapsed_ms=elapsed)
        for side in c.SIDES:
            self.report['rounds']['B']['resources']['load'][side]['elapsed_ms'] = elapsed - 1
        result = c.assess(self.report, self.record, self.record['input_sha256'])
        self.assertEqual(result['first_saturation'],
                         {'round': 'B', 'window': 'load', 'signal': 'ce.db_full', 'offset_ms': elapsed})
        window.data['first_ms']['ce.db_full'] += 1
        with self.assertRaisesRegex(ValueError, 'signal outside observation window'):
            c.assess(self.report, self.record, self.record['input_sha256'])

    def test_driver_binds_two_local_channels_without_emitting_password_or_sql(self):
        env = self.report['environment']
        for label in 'AB':
            run = self.root / label.lower()
            run.mkdir(mode=0o700)
            directory = run / 'forge' if label == 'A' else self.root / 'converted'
            directory.mkdir()
            (directory / 'password').write_text('b' * 48)
            results = run / 'results'
            results.mkdir()
            (results / 'environment.json').write_text(json.dumps(env))
            (results / 'input.json').write_text(json.dumps({'environment': env}))
            for side in c.SIDES:
                data = self.report['rounds'][label]['resources']['load'][side]
                (results / f'{side}-load.partial.json').write_text(json.dumps(data) + '\n')
            (run / 'resources.start').write_text('1000')
            (run / 'resources.stop').write_text('61010')
            variables = dict(E7_RUN=str(run), E8_LAB=str(self.root), E8_REPLAY='1' if label == 'B' else '',
                             E8_CAPACITY='1', E8_DISPOSABLE_CE_ID='e' * 64, E7_CE_CONTAINER='e' * 64,
                             E7_LABEL=self.report['run_id'])
            result = {}
            limits = SimpleNamespace(stdout=b'400000 100000\n8589934592\n0-3\n')

            def ready(readers, _write, _errors, timeout):
                # Cold psql startup needs 1.5s. Every measured poll is immediate.
                if reads.call_count < 2:
                    return (readers if timeout >= 1.5 else []), [], []
                self.assertLessEqual(timeout, 1)
                return readers, [], []

            with patch.dict(os.environ, variables), patch.object(sample, 'CG', self.root), self.clock(), \
                    patch.object(sample.subprocess, 'run', return_value=limits) as read_limits, \
                    patch.object(sample.select, 'select', ready), \
                    patch.object(sample.os, 'read', return_value=json.dumps(session()).encode() + b'\n') as reads, \
                    patch.object(sample.signal, 'signal'), patch.object(sample, 'connection') as connection:
                stream = SimpleNamespace(fileno=lambda: 7)
                connection.side_effect = lambda *_: SimpleNamespace(stdin=io.BytesIO(), stdout=stream)
                sample.live('load', result)
            self.assertEqual(reads.call_count, 2 + 2 * 62)
            self.assertEqual(read_limits.call_count, 2)
            self.assertEqual(connection.call_count, 2)
            self.assertIn('/var/opt/gitlab/postgresql', connection.call_args_list[0].args[1])
            self.assertIn('127.0.0.1', connection.call_args_list[1].args[1])
            self.assertEqual(result['round'], label)
            self.assertEqual(result['observation']['samples'], 62)
            self.assertNotIn('b' * 48, json.dumps(result))
            self.assertNotIn('pg_stat', json.dumps(result))

    def test_failure_retains_incomplete_observations_without_raw_errors(self):
        def fail(_name, result):
            window = sample.Window(self.budget)
            result.update(failed_at='sampling', observation=window.data)
            window.observe(0, lambda: self.cg, dict.fromkeys(c.SIDES, session))

            def interrupted():
                raise OSError('private data')

            window.observe(1000, lambda: self.cg, {'ce': session, 'forge': interrupted})

        out, err = io.StringIO(), io.StringIO()
        with patch.object(sample, 'live', side_effect=fail), patch.multiple(
                sample.sys, argv=['capacity_sample', '--window', 'idle'], stdout=out, stderr=err):
            self.assertEqual(sample.main(), 2)
        result = json.loads(out.getvalue())
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['failed_at'], 'sampling')
        self.assertEqual(result['observation']['database']['forge']['lost_samples'], 1)
        self.assertNotIn('private data', out.getvalue() + err.getvalue())

    def test_opt_in_shell_barriers_keep_interrupted_windows_partial(self):
        # The existing shell harness runs one synthetic interruption and one success.
        dummy = self.root / 'python3'
        dummy.write_text("""#!/bin/bash
set -eu
[[ $* == "-B tools/e8/capacity_sample.py --window "* ]]
trap '' USR1
echo ready > "$E7_RUN/capacity.ready"
while [[ ! -s $E7_RUN/resources.stop ]]; do sleep 0.02; done
echo '{"fixture":true}'
""")
        dummy.chmod(0o700)
        env = {'PATH': str(self.root) + os.pathsep + os.environ['PATH'], 'E8_CAPACITY': '1'}
        run = subprocess.run(['bash', 'tools/e7/test-windows.sh'], env=env, capture_output=True,
                             cwd=Path(__file__).resolve().parents[2], timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_record_timed_http_and_ssh_client_versions(self):
        script = r"""
set -euo pipefail
source tools/e8/exchange.sh
curl() { [[ $* == "-q --version" ]] && printf 'curl 8.14.1 (fixture) libcurl/8.14.1\nFeatures: test\n'; }
ssh() { [[ $* == "-V" ]] && echo 'OpenSSH_10.0p2 Debian-7, OpenSSL 3.5.1' >&2; }
"""
        checkout = Path(__file__).resolve().parents[2]
        captured = subprocess.run(['bash', '-c', script + 'e8_transport_clients'], cwd=checkout,
                                  capture_output=True, timeout=5, check=True)
        versions = {'curl': '8.14.1', 'ssh': 'OpenSSH_10.0p2'}
        self.assertEqual(json.loads(captured.stdout), versions)
        saved = self.root / 'input.json'
        for key in ('', 'curl', 'ssh'):
            clients = versions | {'git': 'fixture'}
            if key:
                clients[key] = 'different'
            saved.write_text(json.dumps({'environment': {'clients': clients}}))
            result = subprocess.run(['bash', '-c', script + 'e8_check_transport_clients "$1"', 'test', saved],
                                    cwd=checkout, capture_output=True, timeout=5)
            with self.subTest(changed=key):
                self.assertEqual(result.returncode, 1 if key else 0, result.stderr)
                self.assertEqual(result.stdout, b'')

    def test_resume_requires_the_same_ui_client_settings(self):
        saved = self.root / 'input.json'
        pinned = {'affinity': 'per_client', 'cpus': [4, 2], 'nice_adjustment': 10}
        inherited = {'affinity': 'inherited', 'nice_adjustment': 0}
        for profile, cpus, valid in (
            (inherited, '', True), (pinned, '4,2', True),
            (inherited, '4,2', False), (pinned, '', False), (pinned, '2,4', False),
            (pinned, '4,3', False), (pinned, '04,2', False), (None, '', False),
            (pinned | {'nice_adjustment': 0}, '4,2', False),
            (pinned | {'cpus': [4, 4]}, '4,4', False),
        ):
            saved.write_text(json.dumps({'environment': {'profile': {'ui_clients': profile}}}))
            run = subprocess.run(
                ['bash', '-c', 'source tools/e8/exchange.sh && e8_check_ui_clients "$1"', 'test', str(saved)],
                cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=5,
                env={'PATH': os.environ['PATH'], 'E8_BROWSER_CPUS': cpus})
            with self.subTest(profile=profile, cpus=cpus):
                self.assertEqual(run.returncode, 0 if valid else 1, run.stderr)
                self.assertEqual(run.stdout, b'')

    def test_truncated_or_duplicate_database_reply(self):
        for raw in (b'', b'{"active":2}', b'{"active":2,"active":1}\n'):
            reader, writer = os.pipe()
            with os.fdopen(reader, 'rb') as stream:
                os.write(writer, raw)
                os.close(writer)
                with self.assertRaises(ValueError):
                    sample.receive(stream)

    def write_windows(self):
        env = self.report['environment']
        for label in 'AB':
            results = self.root / label.lower() / 'results'
            results.mkdir(parents=True, exist_ok=True)
            for name in c.WINDOWS:
                obs = self.record['rounds'][label][name].copy()
                obs['database_includes_observer'] = True
                elapsed = obs.pop('elapsed_ms')
                bound = sample.binding(label, name, self.report['run_id'], env)
                hashes = {}
                for side in c.SIDES:
                    raw = json.dumps(self.report['rounds'][label]['resources'][name][side]).encode()
                    (results / f'{side}-{name}.json').write_bytes(raw)
                    hashes[side] = hashlib.sha256(raw).hexdigest()
                bound.update(observation=obs, status='complete', elapsed_ms=elapsed, e7_sha256=hashes)
                file = results / f'capacity-{name}.json'
                file.write_text(json.dumps(bound))
        final = self.root / 'b/results/final.json'
        final.write_text(json.dumps(self.report))
        return self.record | {key: c.template()[key] for key in ('candidate', 'input_sha256', 'rounds')}

    def test_collection_matches_e7_counter_types_independently_of_key_order(self):
        manual = self.write_windows()
        results = self.root / 'b/results'
        source = results / 'forge-load.json'
        sidecar = results / 'capacity-load.json'
        window = json.loads(sidecar.read_bytes())
        row = json.loads(source.read_bytes())

        # Keep the sidecar digest valid while changing a nested value in the E7 file alone.
        def replace_offset(value):
            row['periodic_offsets_ms'][0] = value
            raw = json.dumps(row, sort_keys=True, indent=2).encode()
            source.write_bytes(raw)
            window['e7_sha256']['forge'] = hashlib.sha256(raw).hexdigest()
            sidecar.write_text(json.dumps(window))

        expected = sample.collect(self.root, manual)
        replace_offset(0)
        self.assertEqual(sample.collect(self.root, manual), expected)
        for value in (False, 0.0):
            replace_offset(value)
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'mismatched E7 resource samples'):
                sample.collect(self.root, manual)

    def test_collection_requires_a_blank_observer_flag(self):
        manual = self.write_windows()
        for value in (0, 0.0):
            manual['rounds']['B']['load']['database_includes_observer'] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'overwrite'):
                sample.collect(self.root, manual)

    def test_automated_signals_require_a_possible_sample_time(self):
        obs = self.record['rounds']['B']['load']
        obs['cgroup']['cpu_throttled'] = 1
        obs['database']['ce']['peak_active'] = obs['database']['ce']['max_connections']
        # The baseline can see a full database. Cgroup deltas need a second sample.
        baseline = {'ce.db_full': 0, 'cpu_throttled': 1000}
        obs['first_ms'] = baseline
        record = sample.collect(self.root, self.write_windows())
        sha = record['input_sha256']
        self.assertEqual(c.assess(self.report, record, sha)['status'], 'within_profile')
        for signal, offset in (('cpu_throttled', 0), ('cpu_throttled', 999), ('ce.db_full', 1)):
            times = baseline | {signal: offset}
            obs['first_ms'] = times
            with self.subTest(signal=signal, offset=offset, step='collect'), self.assertRaises(ValueError):
                sample.collect(self.root, self.write_windows())
            record['rounds']['B']['load']['first_ms'] = times
            record['windows_sha256'] = c.windows_digest(sha, record['rounds'])
            with self.subTest(signal=signal, offset=offset, step='assess'), self.assertRaises(ValueError):
                c.assess(self.report, record, sha)

    def test_only_labeled_windows_require_integer_saturation_offsets(self):
        obs = self.record['rounds']['B']['load']
        obs['cgroup']['cpu_throttled'] = 1
        obs['first_ms'] = {'cpu_throttled': 1000}
        record = sample.collect(self.root, self.write_windows())
        sha = record['input_sha256']
        self.assertEqual(c.assess(self.report, record, sha)['first_saturation']['offset_ms'], 1000)
        for offset in (1000.0, 1000.5):
            obs['first_ms']['cpu_throttled'] = offset
            manual = c.assess(self.report, self.record, self.record['input_sha256'])
            self.assertEqual(manual['first_saturation']['offset_ms'], offset)
            with self.subTest(offset=offset, step='collect'), self.assertRaisesRegex(ValueError, 'invalid counter'):
                sample.collect(self.root, self.write_windows())
            record['rounds']['B']['load']['first_ms']['cpu_throttled'] = offset
            record['windows_sha256'] = c.windows_digest(sha, record['rounds'])
            with self.subTest(offset=offset, step='assess'), self.assertRaisesRegex(ValueError, 'invalid counter'):
                c.assess(self.report, record, sha)

    def test_collection_rejects_reassigned_browser_cpus(self):
        clients = {'affinity': 'per_client', 'cpus': [0, 1], 'nice_adjustment': 10}
        self.report['environment']['profile']['ui_clients'] = clients
        manual = self.write_windows()
        sample.collect(self.root, manual)
        window = self.root / 'a/results/capacity-idle.json'
        previous = window.read_bytes()
        data = json.loads(previous)
        del data['ui_clients_sha256']
        window.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, 'incorrect capacity window'):
            sample.collect(self.root, manual)
        window.write_bytes(previous)
        clients['cpus'].reverse()
        (self.root / 'b/results/final.json').write_text(json.dumps(self.report))
        with self.assertRaisesRegex(ValueError, 'incorrect capacity window'):
            sample.collect(self.root, manual)

    def test_collection_checks_connection_limits_between_windows(self):
        windows = self.record['rounds']['B']
        windows['idle']['database']['forge']['max_connections'] = 50
        with self.assertRaisesRegex(ValueError, 'max_connections'):
            sample.collect(self.root, self.write_windows())
        # The post-transfer instance and its peer can have different settings.
        windows['load']['database']['forge']['max_connections'] = 50
        sample.collect(self.root, self.write_windows())

    def test_single_host_clock_must_match_across_windows_and_rounds(self):
        def change_clock(label, name):
            for row in self.report['rounds'][label]['resources'][name].values():
                row['clock_ticks_per_second'] = 200

        # Both sides agree within each window. Regenerate all file hashes too.
        for name in ('load', 'idle'):
            change_clock('B', name)
            manual = self.write_windows()
            with self.subTest(window=name, step='collect'), self.assertRaisesRegex(ValueError, 'clock frequency'):
                sample.collect(self.root, manual)
            with self.subTest(window=name, step='assess'), self.assertRaisesRegex(ValueError, 'clock frequency'):
                c.assess(self.report, self.record, 'e' * 64)

        for name in c.WINDOWS:
            change_clock('A', name)
        record = sample.collect(self.root, self.write_windows())
        self.assertEqual(c.assess(self.report, record, record['input_sha256'])['status'], 'within_profile')

    def test_same_window_from_a_different_run_cannot_hide_an_oom(self):
        clean = sample.collect(self.root, self.write_windows())
        self.report, self.record = fixture(max_connections=session()['max_connections'], run_id='e7bb123456')
        self.record['rounds']['B']['load']['cgroup']['oom_kill'] = 1
        record = sample.collect(self.root, self.write_windows())
        sha = record['input_sha256']
        self.assertNotEqual(clean['input_sha256'], sha)
        self.assertEqual(c.assess(self.report, record, sha)['status'], 'failed')
        # A foreign load interval fits all duration and sample count checks.
        with patch.dict(record['rounds']['B'], load=clean['rounds']['B']['load']):
            with self.assertRaisesRegex(ValueError, 'capacity window'):
                c.assess(self.report, record, sha)
        with patch.dict(record, rounds=clean['rounds'], windows_sha256=clean['windows_sha256']):
            with self.assertRaisesRegex(ValueError, 'capacity window'):
                c.assess(self.report, record, sha)

    def test_partial_files_prevent_reusing_previous_complete_windows(self):
        manual = self.write_windows()
        previous = sample.collect(self.root, manual)
        for label in 'ab':
            results = self.root / label / 'results'
            for window in c.WINDOWS:
                for prefix in ('capacity', *c.SIDES):
                    complete = results / f'{prefix}-{window}.json'
                    partial = results / f'{prefix}-{window}.partial.json'
                    saved = complete.read_bytes()
                    # A failed startup can leave an empty file. A failed client can
                    # leave complete counters that the shell never promoted.
                    for data in (b'', saved):
                        partial.write_bytes(data)
                        with self.subTest(file=partial.name, label=label, size=len(data)):
                            with self.assertRaisesRegex(ValueError, 'partial'):
                                sample.collect(self.root, manual)
                            self.assertEqual(partial.read_bytes(), data)
                            self.assertEqual(complete.read_bytes(), saved)
                    partial.unlink()
        self.assertEqual(sample.collect(self.root, manual), previous)

    def test_assemble_both_rounds_only_from_bound_complete_windows(self):
        manual = self.write_windows()
        results = self.root / 'b/results'
        final = results / 'final.json'
        file = results / 'capacity-load.json'
        bound = json.loads(file.read_bytes())
        obs, hashes = bound['observation'], bound['e7_sha256']
        record = json.loads(json.dumps(sample.collect(self.root, manual), sort_keys=True))
        self.assertEqual(record['input_sha256'], hashlib.sha256(final.read_bytes()).hexdigest())
        self.assertEqual(record['rounds']['B']['load']['elapsed_ms'], 60010)
        self.assertEqual(c.assess(self.report, record, record['input_sha256'])['status'], 'within_profile')
        # Equal measurement intervals are valid. Reusing the first round is not.
        rounds = record['rounds']
        with patch.dict(rounds, B=rounds['A']), self.assertRaisesRegex(ValueError, 'capacity window'):
            c.assess(self.report, record, record['input_sha256'])
        unbound = {k: v for k, v in rounds['B']['load'].items() if k not in ('round', 'window')}
        for replacement in (rounds['B']['idle'], rounds['A']['load'], unbound):
            with patch.dict(rounds['B'], load=replacement), self.assertRaisesRegex(ValueError, 'capacity window'):
                c.assess(self.report, record, record['input_sha256'])
        with self.assertRaisesRegex(ValueError, 'overwrite'):
            sample.collect(self.root, record)
        with self.assertRaisesRegex(ValueError, 'overwrite'):
            sample.collect(self.root, manual | {'windows_sha256': record['windows_sha256']})
        for change in ({'observation': obs | {'database_includes_observer': False}},
                       {'observation': obs | {'database': obs['database'] | {
                           'ce': obs['database']['ce'] | {'peak_active': 0}}}},
                       {'status': 'blocked'}, {'round': 'A'}, {'window': 'idle'}, {'candidate': {}},
                       {'elapsed_ms': 10000}, {'elapsed_ms': 60000}, {'observation': obs | {'elapsed_ms': 60000}},
                       {'observation': obs | {'round': 'A'}}, {'observation': obs | {'window': 'idle'}},
                       {'e7_sha256': dict.fromkeys(c.SIDES, '0' * 64)}):
            file.write_text(json.dumps(bound | change))
            with self.assertRaises(ValueError):
                sample.collect(self.root, c.template())
        # A complete sidecar bound to the right resource bytes can still
        # contain a gap. Replace the 30th second with another poll in slot 31.
        row = self.report['rounds']['B']['resources']['load']['forge']
        row['periodic_offsets_ms'][30] = 31001
        raw = json.dumps(row).encode()
        (results / 'forge-load.json').write_bytes(raw)
        hashes['forge'] = hashlib.sha256(raw).hexdigest()
        final.write_text(json.dumps(self.report))
        file.write_text(json.dumps(bound))
        with self.assertRaisesRegex(ValueError, 'invalid process sampling slot'):
            sample.collect(self.root, c.template())
        file.rename(file.with_suffix('.partial.json'))
        with self.assertRaises(FileNotFoundError):
            sample.collect(self.root, c.template())


if __name__ == '__main__':
    unittest.main()
