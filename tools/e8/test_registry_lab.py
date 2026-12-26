"""Offline-only checks. Never start a Registry, proxy, database or native server."""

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
