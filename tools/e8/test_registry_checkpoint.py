"""Registry recovery checks with synthetic Distribution storage and no network."""

import base64
import json
from pathlib import Path
import time
import tempfile
import unittest

import registry_checkpoint as registry
import registry_client as client


class Checkpoint(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name) / 'checkpoint'
        self.identity = registry.Identity('lab-42', 'freeze-9', 'registry-db', 'registry-disk', 'filesystem')
        self.approved = registry.fixture(self.root, self.identity, 'owner/demo')
        self.metadata = registry.load(self.root / 'metadata.json')
        self.repo = self.root / registry.TREE / 'repositories' / 'owner/demo/tools/cache'

    def check(self):
        return registry.check(self.root, self.identity, self.approved)

    def test_isolated_restore_and_reverification(self):
        self.assertNotEqual(self.metadata['rails']['id'], self.metadata['distribution']['id'])
        report = self.check()
        self.assertTrue(report['cleanup_paused'])
        self.assertEqual(report['tags'], 2)
        self.assertEqual(report['unique_layers'], 1)
        self.assertFalse(report['client_verified'])
        destination = self.root.parent / 'restored'
        self.assertEqual(registry.restore(self.root, self.identity, self.approved, destination), report)
        self.assertEqual(registry.check(destination, self.identity, self.approved), report)
        with self.assertRaisesRegex(registry.Blocked, 'destination_exists'):
            registry.restore(self.root, self.identity, self.approved, destination)

    def test_tag_listing_still_works_after_losing_the_shared_layer(self):
        digest = self.metadata['distribution']['tags']['latest']
        manifest = registry.load(registry.blob(self.root, digest))
        registry.blob(self.root, manifest['layers'][0]['digest']).unlink()
        self.assertEqual(registry.tags(self.repo), self.metadata['distribution']['tags'])
        destination = self.root.parent / 'missing'
        with self.assertRaisesRegex(registry.Blocked, 'missing_blob'):
            registry.restore(self.root, self.identity, self.approved, destination)
        self.assertFalse(destination.exists())

    def test_modified_layer_is_not_a_valid_restoration(self):
        digest = self.metadata['distribution']['tags']['latest']
        layer = registry.load(registry.blob(self.root, digest))['layers'][0]
        registry.blob(self.root, layer['digest']).write_bytes(b'x' * layer['size'])
        with self.assertRaisesRegex(registry.Blocked, 'digest_mismatch'):
            self.check()

    def test_moved_tag_must_point_at_the_new_manifest(self):
        link = self.repo / '_manifests/tags/latest/current/link'
        link.write_text(self.metadata['distribution']['tags']['stable'])
        with self.assertRaisesRegex(registry.Blocked, 'tags_differ'):
            self.check()

    def test_deleted_digest_must_not_be_reachable(self):
        digest = self.metadata['distribution']['deleted']
        path = self.repo / '_manifests/revisions/sha256' / digest[7:] / 'link'
        path.parent.mkdir(parents=True)
        path.write_text(digest)
        with self.assertRaisesRegex(registry.Blocked, 'deleted_manifest'):
            self.check()

    def test_source_freeze_and_both_stores_are_bound(self):
        for field in ('source_instance', 'freeze_id', 'metadata_store', 'blob_store', 'backend'):
            changed = dict(vars(self.identity), **{field: 'another' if field != 'backend' else 'bucket'})
            with self.assertRaisesRegex(registry.Blocked, 'wrong_checkpoint'):
                registry.check(self.root, registry.Identity(**changed), self.approved)
        with self.assertRaisesRegex(registry.Blocked, 'unapproved'):
            registry.check(self.root, self.identity, '0' * 64)

    def test_bucket_mirror_requires_its_own_freeze_marker(self):
        root = self.root.parent / 'bucket'
        identity = registry.Identity('lab-42', 'freeze-9', 'registry-db', 'bucket-2', 'bucket')
        digest = registry.fixture(root, identity, 'owner/demo')
        self.assertTrue(registry.check(root, identity, digest)['cleanup_paused'])
        (root / 'blob-store.json').write_bytes((self.root / 'blob-store.json').read_bytes())
        with self.assertRaisesRegex(registry.Blocked, 'wrong_blob_store'):
            registry.check(root, identity, digest)

    def test_approved_metadata_cannot_enable_cleanup_or_reassign_ids(self):
        for field, value, reason in [('cleanup', {'enabled': True}, 'cleanup_not_paused'),
                                     ('rails', {'id': 7777}, 'rails_inventory')]:
            metadata = registry.encode(self.metadata | {field: value})
            (self.root / 'metadata.json').write_bytes(metadata)
            capture = registry.load(self.root / 'capture.json')
            capture['metadata_sha256'] = registry.sha(metadata)
            raw = registry.encode(capture)
            (self.root / 'capture.json').write_bytes(raw)
            self.approved = registry.sha(raw)
            with self.assertRaisesRegex(registry.Blocked, reason):
                self.check()


    def test_digest_preserving_local_client_copy(self):
        ref = self.metadata['distribution']['tags']['latest']
        destination = self.root.parent / 'copy'
        destination.mkdir()
        data = registry.content(self.root, ref)
        (destination / 'manifest.json').write_bytes(data)
        manifest = json.loads(data)
        for obj in [manifest['config'], *manifest['layers']]:
            (destination / obj['digest'][7:]).write_bytes(registry.content(self.root, obj['digest']))
        client.verify_copy(destination, ref)
        (destination / manifest['layers'][0]['digest'][7:]).write_bytes(b'damaged')
        with self.assertRaises(ValueError):
            client.verify_copy(destination, ref)

    def test_signed_reporter_token_is_scoped_to_one_nested_repository(self):
        private, public = self.root / 'fixture.key', self.root / 'fixture.pub'
        client.command('openssl', 'genpkey', '-algorithm', 'RSA', '-pkeyopt', 'rsa_keygen_bits:2048',
                       '-out', private)
        public.write_bytes(client.command('openssl', 'pkey', '-in', private, '-pubout'))
        repository = self.metadata['distribution']['path']
        now = int(time.time())
        claims = {'iss': 'fixture', 'sub': 'reader', 'aud': client.SERVICE, 'iat': now,
                  'nbf': now - 5, 'exp': now + 300,
                  'access': [{'type': 'repository', 'name': repository, 'actions': ['pull']}]}

        def b64(data):
            return base64.urlsafe_b64encode(data).rstrip(b'=').decode()

        def sign(body):
            payload = b64(registry.encode({'alg': 'RS256'})) + '.' + b64(registry.encode(body))
            signature = client.command('openssl', 'dgst', '-sha256', '-sign', private, data=payload.encode())
            return payload + '.' + b64(signature)

        def verify(token):
            client.check_token(token, public, 'fixture', 'reader', repository, ['pull'])

        verify(sign(claims))
        for change in ({'iss': 'other'}, {'aud': 'unknown'}, {'exp': now - 1},
                       {'access': []}, {'access': claims['access'] * 2}):
            with self.assertRaises(ValueError):
                verify(sign(claims | change))
        with self.assertRaises(ValueError):
            verify(sign(claims).rsplit('.', 1)[0] + '.AAAA')

    def test_non_loopback_client_settings_fail_before_credentials_or_a_request(self):
        for base in ['https://registry.example.invalid', 'http://127.0.0.1:8080']:
            with self.assertRaises(ValueError):
                client.Client({'base': base}, self.root)


if __name__ == '__main__':
    unittest.main()
