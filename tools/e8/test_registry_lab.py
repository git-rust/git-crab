"""Offline-only checks. Never start a Registry, proxy, database or native server."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

import registry_lab as lab
import registry_checkpoint as checkpoint
from registry_client import verify_copy


class RegistryLab(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.seed = self.root / 'seed'
        self.identity = checkpoint.Identity('isolated-lab', '99-1', 'synthetic-metadata', 'registry-volume', 'filesystem')
        checkpoint.fixture(self.seed, self.identity, lab.PROJECT)
        self.metadata = checkpoint.load(self.seed / 'metadata.json')
        self.spec = self.metadata['distribution']
        latest = self.spec['tags']['latest']
        self.layer = checkpoint.load(checkpoint.blob(self.seed, latest))['layers'][0]['digest']

    def setup_commands(self, *, change=None, fail=None):
        self.commands = []
        self.output = io.StringIO()
        plan = {'action': 'create', 'project': lab.PROJECT, 'project_id': 42, 'default_branch': 'main',
                'refs': 1, 'source_instance': self.identity.source_instance, 'snapshot_sha256': 'c' * 64}
        verified = plan | {'action': 'verified'}
        if change:
            phase, overrides = change
            (plan if phase == lab.Phase.PLAN else verified).update(overrides)

        def run(binary, command, *args, env, check=True):
            self.assertEqual(binary, lab.smoke.BINARY)
            self.commands.append((lab.phase, command, args))
            if lab.phase == fail:
                raise RuntimeError('private diagnostics from child')
            if command == 'create-user':
                return Mock(stdout=b'private synthetic token')
            if command == 'import-repository':
                row = verified if '--verify-target' in args else plan
                return Mock(stdout=json.dumps(row).encode() if '--dry-run' in args or '--verify-target' in args
                            else b'Imported owner/demo (ID 42)')
            self.assertEqual(command, 'import-project-policies')
            policy = Path(args[args.index('--source') + 1]) / 'container_expiration_policy.ndjson'
            self.assertEqual(json.loads(policy.read_bytes())['enabled'], not check)
            if not check:
                return Mock(returncode=1, stderr=b'enabled container expiration policy cannot be retained')
            return Mock(stdout=b'{"registry_repositories":{"inserted":1},'
                               b'"container_expiration_policy":{"status":"retained_disabled"}}')

        with tempfile.TemporaryDirectory(dir=self.root) as directory, redirect_stdout(self.output), \
                patch.object(lab.smoke, 'git'), patch.object(lab.smoke, 'run', side_effect=run):
            lab.setup(Path(directory), {}, self.seed, self.identity)

    def test_import_pins_the_reviewed_git_snapshot_and_verifies_it_before_policy_changes(self):
        self.setup_commands()
        plan, apply, verify, enabled, disabled = self.commands[len(lab.ROLES):]
        self.assertEqual([cmd[0] for cmd in (plan, apply, verify, enabled, disabled)],
                         [lab.Phase.PLAN, lab.Phase.IMPORT, lab.Phase.VERIFY, lab.Phase.ENABLED, lab.Phase.POLICY])
        self.assertEqual(plan[2][-1], '--dry-run')
        self.assertEqual(plan[2][-3], '--source')
        self.assertEqual(apply[2], (*plan[2][:-1], '--expect-snapshot', 'c' * 64))
        self.assertEqual(verify[2], (*plan[2][:-3], '--verify-target', '--expect-snapshot', 'c' * 64))
        self.assertNotIn('--source', verify[2])
        self.assertNotIn('private synthetic token', self.output.getvalue())

    def test_stale_preview_and_target_drift_stop_before_the_next_write(self):
        for phase, overrides in [(lab.Phase.PLAN, {'project_id': 43}), (lab.Phase.PLAN, {'action': 'resume'}),
                                 (lab.Phase.PLAN, {'source_instance': 'different'}),
                                 (lab.Phase.PLAN, {'snapshot_sha256': 'not-pinned'}),
                                 (lab.Phase.VERIFY, {'snapshot_sha256': 'e' * 64}),
                                 (lab.Phase.VERIFY, {'default_branch': 'other'})]:
            with self.subTest(phase=phase, overrides=overrides):
                with self.assertRaises(ValueError):
                    self.setup_commands(change=(phase, overrides))
                self.assertEqual(self.commands[-1][0], phase)

    def test_private_cli_errors_report_only_the_fixed_step_and_distinct_call_site(self):
        lines = Path(lab.__file__).read_text().splitlines()
        for phase, marker in [(lab.Phase.ACCOUNTS, "run('create-user'"), (lab.Phase.PLAN, "'--dry-run'"),
                              (lab.Phase.IMPORT, "run(*repository, *source, '--expect-snapshot'"),
                              (lab.Phase.VERIFY, "'--verify-target'"), (lab.Phase.ENABLED, "run(*command, check=False)"),
                              (lab.Phase.POLICY, "json.loads(run(*command)")]:
            with self.subTest(phase=phase):
                try:
                    self.setup_commands(fail=phase)
                except RuntimeError as error:
                    message = lab.diagnostic(error)
                else:
                    self.fail('unexpected successful setup')
                line, = [index for index, code in enumerate(lines, 1) if marker in code]
                self.assertEqual(message, f'Registry rehearsal failed during {phase.value} at registry_lab.py '
                                 f'line {line} (setup). Private diagnostics withheld.')
                self.assertNotIn('private', self.output.getvalue())
        with self.assertRaises(ValueError):
            lab.checking('private token')

    def test_freeze_is_measured_on_the_stopped_service_tree(self):
        source, damaged = self.root / 'source', self.root / 'damaged'
        shutil.copytree(self.seed / checkpoint.TREE, source / checkpoint.TREE)
        checkpoint.write(source / checkpoint.TREE / 'extra/link', b'additional retained content')
        approved = lab.capture(source, self.seed, self.identity)
        self.assertNotEqual(approved, checkpoint.sha(checkpoint.read(self.seed / 'capture.json')))
        lab.damaged_copy(source, self.identity, approved, damaged, self.layer)
        with self.assertRaisesRegex(checkpoint.Blocked, 'missing_blob'):
            checkpoint.check(damaged, self.identity, approved)
        self.assertTrue(checkpoint.check(source, self.identity, approved)['cleanup_paused'])

    def test_bad_live_tree_cannot_borrow_valid_seed_objects(self):
        source = self.root / 'source'
        shutil.copytree(self.seed / checkpoint.TREE, source / checkpoint.TREE)
        checkpoint.blob(source, self.layer).unlink()
        with self.assertRaisesRegex(checkpoint.Blocked, 'missing_blob'):
            lab.capture(source, self.seed, self.identity)

    def test_source_publishes_all_revisions_before_deleting_by_digest(self):
        client = Mock(work=self.root, auth={'owner': 'fixture'})
        expected = [('stable', 'stable'), ('latest', 'stable'), ('latest', 'latest'), ('deleted', 'deleted')]
        pushed, calls = [], []

        def push(reference, directory, push=False):
            self.assertTrue(push)
            tag, revision = expected[len(pushed)]
            self.assertEqual(reference, self.spec['path'] + ':' + tag)
            ref = self.spec['deleted'] if revision == 'deleted' else self.spec['tags'][revision]
            verify_copy(directory, ref)
            pushed.append((directory / 'manifest.json').read_bytes())

        def request(path, auth, statuses, method='GET'):
            calls.append((path, statuses, method))
            if path.startswith('/jwt/auth'):
                return {}, b'{"token":"fixture"}'
            return {}, pushed[-1]

        client.request.side_effect = request
        client.copy.side_effect = push
        with patch.object(lab, 'check_token') as token:
            self.assertEqual(lab.populate(client, self.seed, self.metadata), self.layer)
        self.assertEqual(len(pushed), 4)
        self.assertEqual(pushed[0], pushed[1])
        self.assertNotEqual(pushed[1], pushed[2])
        self.assertEqual(token.call_args.args[-1], ['delete', 'pull', 'push'])
        deleted = '/v2/' + self.spec['path'] + '/manifests/' + self.spec['deleted']
        self.assertEqual(calls[-2:], [(deleted, (202,), 'DELETE'), (deleted, (404,), 'GET')])

    def test_negative_pulls_need_a_new_404_for_the_exact_shared_blob_each_time(self):
        log = self.root / 'access.log'
        expected = 'GET /v2/' + self.spec['path'] + '/blobs/' + self.layer + ' 404\n'
        for traces in ([expected, expected], [expected, ''], [expected.replace('404', '401')],
                       [expected.replace(self.layer, 'other')], [''], [None]):
            log.write_text(expected)
            entries = iter(traces)
            client = Mock(work=self.root)
            client.request.return_value = {}, json.dumps({'tags': list(self.spec['tags'])})

            def pull(*_):
                trace = next(entries)
                if trace is not None:
                    with log.open('a') as file:
                        file.write(trace)
                    raise ValueError('simulated failed transfer')

            client.copy.side_effect = pull
            if traces == [expected, expected]:
                lab.missing_layer(client, self.metadata, self.layer, log)
                self.assertEqual(client.copy.call_count, 2)
            else:
                with self.assertRaises(ValueError):
                    lab.missing_layer(client, self.metadata, self.layer, log)

    def test_proxy_is_loopback_only_and_does_not_log_credentials(self):
        base = 'http://127.0.0.1:8080'
        config = lab.proxy_config(self.root, base, 'http://127.0.0.1:8081')
        self.assertIn('listen 127.0.0.1:18443 ssl;', config)
        self.assertIn("log_format proof '$request_method $uri $status';", config)
        for other in ['http://127.0.0.1:80@other', 'http://example.invalid:80', base + '/path']:
            with self.assertRaises(ValueError):
                lab.proxy_config(self.root, other, base)
            with self.assertRaises(ValueError):
                lab.proxy_config(self.root, base, other)

    def test_runner_rejects_nonisolated_networks_before_starting_commands(self):
        with patch.object(lab.socket, 'if_nameindex', return_value=[(1, 'lo'), (2, 'eth0')]), \
                patch.object(lab.smoke, 'run') as command, self.assertRaises(ValueError):
            lab.main(self.root, 'f' * 40, '1-1')
        command.assert_not_called()


if __name__ == '__main__':
    unittest.main()
