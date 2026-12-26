"""Prepare migration inputs from one immutable local CE checkpoint. No network access."""

import argparse
from base64 import b64encode
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile

MIB = 1024 * 1024
LIMITS = {'uploads': 100 * MIB, 'secure_files': 5 * MIB, 'packages': 16 * MIB}
SUPPORTED = {'generic', 'npm'}
FAMILIES = SUPPORTED | {'maven', 'nuget', 'pypi', 'helm', 'terraform_module'}


class Blocked(Exception):
    """Only fixed reason codes may leave the protected workspace."""


def require(condition, code='invalid_metadata'):
    if not condition:
        raise Blocked(code)


def number(value):
    require(type(value) is int and 0 < value < 2**63 - 1)
    return value


def private(path):
    return open(path, 'xb', opener=lambda name, flags: os.open(name, flags, 0o600))


def encode(value):
    return (json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) + '\n').encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def timestamp(value):
    instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    require(instant.tzinfo is not None, 'invalid_freeze')
    return instant


def safe(name):
    require(isinstance(name, str) and name and name not in {'.', '..'} and len(name.encode()) <= 255)
    require(not re.search(r'[/\\\x00-\x1f\x7f]', name), 'invalid_filename')
    return name


def increment(families, package):
    kind = package['package_type']
    require(re.fullmatch(r'[a-z0-9_]{1,48}', kind))
    totals = families.setdefault(kind, {'packages': 0, 'files': 0, 'bytes': 0})
    totals['packages'] += 1
    totals['status'] = 'supported' if kind in SUPPORTED else 'blocked'
    for file in package['files']:
        require(type(file['size']) is int and file['size'] >= 0)
        totals['files'] += 1
        totals['bytes'] += file['size']


class Snapshot:
    def __init__(self, path, approved, output):
        self.root = path.absolute().parent.resolve(strict=True)
        self.output = output
        self.approved = approved
        require(path.is_file() and path.stat().st_size <= 4 * MIB, 'invalid_capture')
        data = path.read_bytes()
        require(digest(data) == approved, 'capture_changed')
        self.capture = json.loads(data)
        require(self.capture['format_version'] == 1 and self.capture['edition'] == 'ce'
                and self.capture['version'] == '19.6.2', 'unsupported_source')
        self.instance = self.capture['source_instance']
        require(re.fullmatch(r'[A-Za-z0-9._-]{1,128}', self.instance))
        freeze = self.capture['freeze']
        start, end = timestamp(freeze['started_at']), timestamp(freeze['ended_at'])
        self.entries = {}
        for store in self.capture['stores']:
            if not store.get('files'):
                continue
            require(re.fullmatch(r'[A-Za-z0-9._-]{1,128}', store['location']))
            require(store['state'] == 'captured' and start <= timestamp(store['captured_at']) <= end
                    and store.get('source_instance', self.instance) == self.instance, 'mixed_checkpoint')
            for entry in store['files']:
                name = entry['path']
                require(name not in self.entries and not Path(name).is_absolute()
                        and all(safe(part) for part in name.split('/')), 'invalid_path')
                self.entries[name] = (store, entry)
            store['files'] = []

    def read(self, name, kind=None, limit=None, target=None):
        require(name in self.entries, 'missing_or_repeated_object')
        store, entry = self.entries.pop(name)
        require(kind is None or store['kind'] == kind, 'wrong_store')
        require(limit is None or entry['size'] <= limit, 'payload_too_large')
        path = self.root / name
        require(path.resolve(strict=True) == path, 'linked_object')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_size == entry['size'], 'object_changed')
            checksum = hashlib.sha256()
            if target is None:
                # Only small metadata or a single bounded package payload is held in memory.
                require(limit is not None)
                data = source.read(limit + 1)
                require(len(data) == entry['size'], 'object_changed')
                checksum.update(data)
            else:
                data = None
                with self.create(target) as copied:
                    while block := source.read(MIB):
                        checksum.update(block)
                        copied.write(block)
                    require(copied.tell() == entry['size'], 'object_changed')
                store['files'].append(dict(entry, path=target))
        require(checksum.hexdigest() == entry['sha256'], 'object_changed')
        return store, entry, data

    def create(self, name):
        path = self.output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return private(path)

    def write(self, store, name, data):
        with self.create(name) as target:
            target.write(data)
        store['files'].append({'path': name, 'size': len(data), 'sha256': digest(data)})

    def finish(self):
        for name in sorted(self.entries):
            require(not name.startswith('project-files/'), 'unclaimed_object')
            self.read(name, target=name)
        for store in self.capture['stores']:
            if 'files' in store:
                store['files'].sort(key=lambda entry: entry['path'])
        capture = encode(self.capture)
        require(len(capture) <= 4 * MIB, 'capture_too_large')
        with self.create('capture.json') as output:
            output.write(capture)


class Project:
    def __init__(self, snapshot, project):
        self.snapshot = snapshot
        self.id = number(project['id'])
        self.project = project
        self.source = f'project-files/{self.id}'
        self.target = f'projects/{self.id}'
        self.store, entry, raw = snapshot.read(f'{self.source}/metadata.json', 'postgresql', 32 * MIB)
        self.metadata_sha256 = entry['sha256']
        self.meta = json.loads(raw)
        require(self.meta['source_instance'] == snapshot.instance and self.meta['project_id'] == self.id,
                'mixed_checkpoint')
        require(self.meta['visibility'] in ('public', 'private', 'internal'))
        self.objects = []
        self.usage = {kind: {'bytes': 0, 'objects': 0} for kind in LIMITS}

    def write(self, name, data):
        self.snapshot.write(self.store, f'{self.target}/{name}', data)

    def extract(self, kind, row, name, owner=None, package=None):
        identity = number(row['id'])
        require(row.get('project_id', self.id) == self.id, 'foreign_object')
        if owner is not None:
            number(owner)
        target = f'{self.target}/{name}'
        source = f'{self.source}/{kind}/{identity}.bin'
        store, entry, _ = self.snapshot.read(source, kind, LIMITS[kind], target)
        size, checksum = entry['size'], entry['sha256']
        require(row.get('size', size) == size, 'size_mismatch')
        require(kind != 'secure_files' or size > 0, 'empty_secure_file')
        self.usage[kind]['bytes'] += size
        self.usage[kind]['objects'] += 1
        visibility = self.meta['visibility']
        if package and self.meta.get('package_registry_access_level') == 'private':
            visibility = 'private'
        self.objects.append({
            'project_id': self.id, 'id': identity, 'package_id': package['id'] if package else None,
            'type': package['package_type'] if package else kind, 'owner': owner,
            'visibility': 'protected' if kind == 'secure_files' else visibility,
            'backend': store['location'], 'size': size, 'sha256': checksum,
            'path_sha256': digest(target.encode()),
        })
        return checksum

    def attachments(self):
        uploads = []
        links = set()
        for row in self.meta['uploads']:
            secret = row['secret']
            require(re.fullmatch('[a-f0-9]{32}', secret))
            owner = row.get('uploaded_by')
            if isinstance(owner, dict):
                owner = owner['id']
            name = safe(row['filename'])
            require((secret, name) not in links, 'repeated_upload_link')
            links.add((secret, name))
            # The importer resolves the original URL in memory from the approved frozen metadata.
            identity = number(row['id'])
            checksum = self.extract('uploads', row, f'uploads/{identity}/{name}', owner)
            require(row.get('sha256') in (None, checksum), 'upload_digest_mismatch')
            uploads.append({'project_id': self.id, 'id': identity,
                            'source_metadata_sha256': self.metadata_sha256,
                            'filename': name, 'sha256': checksum, 'created_at': row['created_at'],
                            'uploaded_by': owner})
        if uploads:
            self.write('uploads.ndjson', b''.join(map(encode, uploads)))
        protected = self.meta['secure_files']
        require(len({safe(row['name']) for row in protected}) == len(protected), 'repeated_secure_name')
        for row in protected:
            checksum = self.extract('secure_files', row, f"secure/{number(row['id'])}.bin", row.get('owner_id'))
            require(row['checksum_algorithm'] == 'sha256' and row['checksum'] == checksum,
                    'secure_digest_mismatch')
        if protected:
            self.write('secure-files.json', encode({'source_instance': self.snapshot.instance,
                                                    'project_id': self.id, 'secure_files': protected}))

    def packages(self):
        rows = {kind: [] for kind in SUPPORTED}
        ids, versions = set(), set()
        for package in self.meta['packages']:
            kind, name, version = (package[key] for key in ('package_type', 'name', 'version'))
            require(package.get('project_id', self.id) == self.id, 'foreign_package')
            identity = number(package['id'])
            require(identity not in ids and (kind, name, version) not in versions, 'repeated_package')
            ids.add(identity)
            versions.add((kind, name, version))
            require(package['status'] in {'default', 'hidden', 'deprecated', 'error'} and package['files'],
                    'incomplete_package')
            item = {key: package[key] for key in ('id', 'name', 'version', 'package_type', 'status', 'created_at')}
            item.update(project_id=self.id, creator_id=package.get('creator_id'),
                        last_downloaded_at=package.get('last_downloaded_at'), files=[])
            for row in package['files']:
                require(row['package_id'] == identity and row.get('file_md5') is None, 'invalid_package_file')
                target = f"{kind}-files/{number(row['id'])}.bin"
                checksum = self.extract('packages', row, target, item['creator_id'], package)
                require(row.get('file_sha256') in (None, checksum), 'package_digest_mismatch')
                data = (self.snapshot.output / self.target / target).read_bytes()
                sha1 = hashlib.sha1(data).hexdigest()
                require(row.get('file_sha1') in (None, sha1), 'package_sha1_mismatch')
                item['files'].append({
                    'id': row['id'], 'package_id': identity, 'file_name': row['file_name'],
                    'path': row.get('path', row['file_name']), 'size': row['size'],
                    'created_at': row['created_at'], 'file_sha256': checksum, 'file_sha1': row.get('file_sha1'),
                })
            if kind == 'npm':
                require(len(package['files']) == 1 and data and row['file_name'] == f'{name}-{version}.tgz',
                        'invalid_tarball_record')
                registry = self.meta['npm'][name]
                manifest = registry['versions'][version]
                require(manifest['name'] == name and manifest['version'] == version, 'npm_version_mismatch')
                dist = manifest['dist']
                require(dist['shasum'] == sha1, 'npm_shasum_mismatch')
                integrity = 'sha512-' + b64encode(hashlib.sha512(data).digest()).decode()
                require(dist.get('integrity', integrity) == integrity, 'npm_integrity_mismatch')
                dist.pop('tarball', None)
                tags = sorted(tag for tag, value in registry['dist-tags'].items() if value == version)
                item['npm'] = {'manifest': manifest, 'tags': tags}
            rows[kind].append(item)
        for name, registry in self.meta.get('npm', {}).items():
            require(set(registry['dist-tags'].values()) <= set(registry['versions']), 'unknown_dist_tag')
            require(all(('npm', name, version) in versions for version in registry['versions']),
                    'missing_npm_version')
        for kind, entries in rows.items():
            if entries:
                self.write(f'{kind}.ndjson', b''.join(map(encode, entries)))
        return {f'{kind}_packages': len(entries) for kind, entries in rows.items()}

    def prepare(self):
        self.attachments()
        records = self.packages()
        records.update(uploads=len(self.meta['uploads']), secure_files=len(self.meta['secure_files']))
        for key, count in records.items():
            require(self.project.get('records', {}).get(key, 0) == count, 'inventory_count_mismatch')
        for key, count in self.project.get('records', {}).items():
            if count and (key.endswith('_packages') or key == 'terraform_modules'):
                require(key in records, 'unsupported_packages')
        for kind, usage in self.usage.items():
            expected = self.project.get('stores', {}).get(kind, {'objects': 0, 'bytes': 0})
            require(expected == usage, 'inventory_usage_mismatch')
        self.write('file-inventory.json', encode({
            'format_version': 1, 'source_instance': self.snapshot.instance,
            'capture_sha256': self.snapshot.approved, 'project_id': self.id, 'files': self.objects,
        }))


def prepare(snapshot, report):
    store, _, data = snapshot.read('inventory.ndjson', 'postgresql', 32 * MIB)
    snapshot.write(store, 'inventory.ndjson', data)
    projects = []
    for line in data.splitlines():
        if line.strip():
            row = json.loads(line)
            if row['kind'] == 'project':
                project = Project(snapshot, row)
                projects.append(project)
                for package in project.meta['packages']:
                    increment(report['families'], package)
    require(projects, 'no_projects')
    for row in report['families'].values():
        if not row['packages']:
            row['status'] = 'absent'
    require(all(row['status'] != 'blocked' for row in report['families'].values()), 'unsupported_packages')
    for project in projects:
        project.prepare()
    snapshot.finish()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture', required=True, type=Path)
    parser.add_argument('--approved-sha256', required=True)
    parser.add_argument('--output', required=True, type=Path, help='New private snapshot directory')
    parser.add_argument('--report', required=True, type=Path, help='New private counts and failure report')
    args = parser.parse_args(argv)
    report = {'status': 'blocked', 'families': {
        kind: {'status': 'unverified', 'packages': 0, 'files': 0, 'bytes': 0} for kind in FAMILIES
    }}
    with private(args.report) as result:
        try:
            require(not os.path.lexists(args.output), 'destination_exists')
            with tempfile.TemporaryDirectory(dir=args.output.parent) as directory:
                temp = Path(directory)
                prepare(Snapshot(args.capture, args.approved_sha256, temp), report)
                temp.rename(args.output)
            report['status'] = 'prepared'
        except Blocked as error:
            report['code'] = str(error)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RuntimeError):
            report['code'] = 'invalid_or_missing_input'
        result.write(encode(report))
    return int(report['status'] != 'prepared')


if __name__ == '__main__':
    raise SystemExit(main())
