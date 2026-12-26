"""Private, local-only migration file extraction fixtures."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import prepare_migration_files as files


class Rehearsal(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'prepared'
        self.report = self.root / 'report.json'
        self.capture = self.root / 'capture.json'
        self.time = '2026-01-02T03:04:05Z'
        self.stores = {}
        self.data = b'synthetic file'
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.inventory = {
            'kind': 'project', 'id': 42, 'path': 'alice/source', 'target_path': 'alice/renamed',
            'records': {'uploads': 2, 'secure_files': 1, 'generic_packages': 1, 'npm_packages': 2},
            'stores': {kind: {'objects': count, 'bytes': len(self.data) * count}
                       for kind, count in [('uploads', 2), ('secure_files', 1), ('packages', 3)]},
        }
        self.metadata = {
            'source_instance': 'lab', 'project_id': 42, 'visibility': 'private',
            'uploads': [{'id': number, 'secret': str(number) * 32, 'filename': 'same.dat',
                         'uploaded_by': {'id': 9}, 'created_at': self.time} for number in [1, 2]],
            'secure_files': [{'id': 3, 'checksum': self.sha, 'checksum_algorithm': 'sha256',
                              'name': 'protected', 'created_at': self.time}],
            'packages': [],
            'npm': {'widget': {'dist-tags': {'stable': '1.0.0', 'latest': '2.0.0'}, 'versions': {}}},
        }
        for number, family, version in [(4, 'generic', '1'), (5, 'npm', '1.0.0'), (6, 'npm', '2.0.0')]:
            name = 'tool' if family == 'generic' else 'widget'
            filename = 'same.dat' if family == 'generic' else f'{name}-{version}.tgz'
            self.metadata['packages'].append({
                'id': number, 'project_id': 42, 'name': name, 'version': version,
                'package_type': family, 'creator_id': 9, 'status': 'default', 'created_at': self.time,
                'files': [{'id': number, 'package_id': number, 'file_name': filename,
                           'size': len(self.data), 'file_sha256': self.sha, 'created_at': self.time}],
            })
            if family == 'npm':
                self.metadata['npm']['widget']['versions'][version] = {
                    'name': name, 'version': version, 'dist': {
                        'tarball': 'https://source.example.invalid/private-tarball',
                        'shasum': hashlib.sha1(self.data).hexdigest(),
                    },
                }
        for number in range(1, 7):
            kind = 'uploads' if number < 3 else 'secure_files' if number == 3 else 'packages'
            self.put(kind, f'project-files/42/{kind}/{number}.bin', self.data)
        self.put('gitaly', 'projects/42/project.bundle', b'opaque test bundle')

    def put(self, kind, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        store = self.stores.setdefault(kind, {
            'kind': kind, 'location': f'{kind}-east', 'state': 'captured',
            'captured_at': self.time, 'files': [],
        })
        store['files'].append({'path': name, 'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()})

    def freeze(self):
        self.put('postgresql', 'inventory.ndjson', json.dumps(self.inventory).encode())
        self.put('postgresql', 'project-files/42/metadata.json', json.dumps(self.metadata).encode())
        data = json.dumps({
            'format_version': 1, 'source_instance': 'lab', 'edition': 'ce', 'version': '19.6.2',
            'freeze': {'started_at': self.time, 'ended_at': self.time},
            'stores': list(self.stores.values()),
        }).encode()
        self.capture.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def prepare(self, approved=None):
        return files.main(['--capture', str(self.capture), '--approved-sha256', approved or self.freeze(),
                           '--output', str(self.output), '--report', str(self.report)])

    def test_extracts_scoped_bytes_and_versions_with_no_source_urls_in_metadata(self):
        self.assertEqual(self.prepare(), 0)
        project = self.output / 'projects/42'
        self.assertEqual((project / 'secure/3.bin').read_bytes(), self.data)
        for number in (1, 2):
            self.assertEqual((project / 'uploads' / str(number) / 'same.dat').read_bytes(), self.data)
        npm = (project / 'npm.ndjson').read_text()
        self.assertNotIn('private-tarball', npm)
        self.assertEqual([json.loads(line)['npm']['tags'] for line in npm.splitlines()], [['stable'], ['latest']])
        report = json.loads(self.report.read_text())
        self.assertEqual(report['families']['maven']['status'], 'absent')
        self.assertEqual(report['families']['npm']['bytes'], 2 * len(self.data))
        self.assertEqual(report['families']['generic']['status'], 'supported')
        self.assertNotIn('same.dat', self.report.read_text())
        index = json.loads((project / 'file-inventory.json').read_text())
        self.assertEqual(len(index['files']), 6)
        self.assertEqual(index['files'][0]['owner'], 9)
        self.assertEqual(index['files'][0]['backend'], 'uploads-east')
        self.assertEqual(index['files'][2]['visibility'], 'protected')
        for store in json.loads((self.output / 'capture.json').read_text())['stores']:
            for row in store['files']:
                path = self.output / row['path']
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), row['sha256'])

    def test_upload_urls_stay_in_the_frozen_source(self):
        self.assertEqual(self.prepare(), 0)
        frozen = self.root / 'project-files/42/metadata.json'
        expected = hashlib.sha256(frozen.read_bytes()).hexdigest()
        rows = (self.output / 'projects/42/uploads.ndjson').read_text().splitlines()
        for number, line in enumerate(rows, start=1):
            row = json.loads(line)
            self.assertEqual(row['id'], number)
            self.assertEqual(row['source_metadata_sha256'], expected)
            self.assertFalse('secret' in row)
        self.assertEqual(len(rows), 2)
        for original in self.metadata['uploads']:
            token = original['secret']
            self.assertTrue(token in frozen.read_text())
            for path in [self.report, *self.output.rglob('*')]:
                self.assertFalse(token in path.name)
                if path.is_file():
                    self.assertFalse(token.encode() in path.read_bytes())

    def test_repeated_upload_link_blocks_publication(self):
        uploads = self.metadata['uploads']
        uploads[1]['secret'] = uploads[0]['secret']
        self.assertNotEqual(self.prepare(), 0)
        self.assertEqual(json.loads(self.report.read_text())['code'], 'repeated_upload_link')
        self.assertFalse(self.output.exists())

    def test_invalid_upload_secret_blocks_publication_without_disclosure(self):
        self.metadata['uploads'][0]['secret'] = 'malformed-test-value'
        self.assertNotEqual(self.prepare(), 0)
        self.assertNotIn('malformed-test-value', self.report.read_text())
        self.assertFalse(self.output.exists())

    def test_all_unsupported_families_stay_in_the_failure_report(self):
        families = ['maven', 'nuget', 'pypi', 'helm', 'terraform_module', 'future_kind']
        for index, kind in enumerate(families):
            self.metadata['packages'].append({'id': 90 + index, 'package_type': kind,
                                              'files': [{'size': 101}]})
        self.assertNotEqual(self.prepare(), 0)
        report = json.loads(self.report.read_text())
        for kind in families:
            self.assertEqual(report['families'][kind],
                             {'status': 'blocked', 'packages': 1, 'files': 1, 'bytes': 101})
        self.assertFalse(self.output.exists())

    def test_removed_object_stops_publication(self):
        approved = self.freeze()
        (self.root / 'project-files/42/secure_files/3.bin').unlink()
        self.assertNotEqual(self.prepare(approved), 0)
        self.assertFalse(self.output.exists())

    def test_replaced_same_length_file_stops_publication(self):
        approved = self.freeze()
        (self.root / 'project-files/42/packages/5.bin').write_bytes(b'x' * len(self.data))
        self.assertNotEqual(self.prepare(approved), 0)
        self.assertFalse(self.output.exists())

    def test_foreign_metadata_stops_publication(self):
        self.metadata['source_instance'] = 'another'
        self.assertNotEqual(self.prepare(), 0)
        self.assertFalse(self.output.exists())

    def test_oversize_payload_is_rejected(self):
        self.stores['secure_files']['files'][0]['size'] = 5 * 1024 * 1024 + 1
        self.assertNotEqual(self.prepare(), 0)
        self.assertFalse(self.output.exists())

    def test_unmatched_dist_tag_blocks_the_batch(self):
        self.metadata['npm']['widget']['dist-tags']['latest'] = '8.0.0'
        self.assertNotEqual(self.prepare(), 0)
        self.assertEqual(json.loads(self.report.read_text())['code'], 'unknown_dist_tag')
        self.assertFalse(self.output.exists())

    def test_foreign_storage_capture_is_rejected(self):
        self.stores['uploads']['source_instance'] = 'foreign'
        self.assertNotEqual(self.prepare(), 0)
        self.assertEqual(json.loads(self.report.read_text())['code'], 'mixed_checkpoint')
        self.assertFalse(self.output.exists())

    def test_changed_object_counts_are_rejected(self):
        self.inventory['stores']['packages']['objects'] += 1
        self.assertNotEqual(self.prepare(), 0)
        self.assertEqual(json.loads(self.report.read_text())['code'], 'inventory_usage_mismatch')
        self.assertFalse(self.output.exists())

    def test_linked_download_is_rejected_even_when_bytes_match(self):
        approved = self.freeze()
        target = self.root / 'project-files/42/packages/5.bin'
        target.unlink()
        target.symlink_to('6.bin')
        self.assertNotEqual(self.prepare(approved), 0)
        self.assertFalse(self.output.exists())

    def test_a_replaced_capture_is_not_the_approved_checkpoint(self):
        approved = self.freeze()
        self.capture.write_bytes(self.capture.read_bytes() + b' ')
        self.assertNotEqual(self.prepare(approved), 0)
        self.assertFalse(self.output.exists())


if __name__ == '__main__':
    unittest.main()
