"""Rehearse the E7 nested OCI fixture in an empty private Distribution directory."""

import argparse
from dataclasses import dataclass
import gzip
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile

TREE = Path('registry/blobs/docker/registry/v2')
MANIFEST = 'application/vnd.oci.image.manifest.v1+json'
CONFIG = 'application/vnd.oci.image.config.v1+json'
LAYER = 'application/vnd.oci.image.layer.v1.tar+gzip'
LIMIT = 8 * 1024 * 1024


class Blocked(Exception):
    """Fixed, redacted failure reason."""


def require(condition, reason):
    if not condition:
        raise Blocked(reason)


@dataclass(frozen=True)
class Identity:
    source_instance: str
    freeze_id: str
    metadata_store: str
    blob_store: str
    backend: str

    def __post_init__(self):
        require(all(re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', value) for value in vars(self).values())
                and self.backend in ('filesystem', 'bucket'), 'invalid_identity')


def sha(data):
    return sha256(data).hexdigest()


def digest(data):
    return 'sha256:' + sha(data)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def read(path):
    require(path.resolve() == path.absolute(), 'linked_object')
    info = path.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_size <= LIMIT, 'unsupported_object')
    with path.open('rb') as source:
        data = source.read(LIMIT + 1)
    require(len(data) == info.st_size, 'object_changed')
    return data


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as output:
        output.write(data)


def load(path):
    return json.loads(read(path))


def blob(root, ref):
    require(re.fullmatch('sha256:[0-9a-f]{64}', ref), 'invalid_digest')
    return root / TREE / 'blobs/sha256' / ref[7:9] / ref[7:] / 'data'


def content(root, ref, size=None):
    path = blob(root, ref)
    require(path.is_file(), 'missing_blob')
    data = read(path)
    require(digest(data) == ref and (size is None or size == len(data)), 'digest_mismatch')
    return data


def tags(repo):
    return {folder.name: read(folder / 'current/link').decode()
            for folder in (repo / '_manifests/tags').iterdir()}


def inventory(root):
    tree = root / TREE
    entries = {}
    for path in tree.rglob('*'):
        require(not path.is_symlink(), 'linked_object')
        if not path.is_dir():
            entries[path.relative_to(tree).as_posix()] = sha(read(path))
    return sha(encode(entries))


def descriptor(media, data):
    return {'mediaType': media, 'digest': digest(data), 'size': len(data)}


def image(revision, layer, diff_id):
    config = encode({'architecture': 'amd64', 'os': 'linux',
                     'config': {'Labels': {'fixture': revision}},
                     'rootfs': {'type': 'layers', 'diff_ids': [diff_id]}})
    manifest = encode({'schemaVersion': 2, 'mediaType': MANIFEST,
                       'config': descriptor(CONFIG, config), 'layers': [descriptor(LAYER, layer)]})
    return config, manifest


def fixture(root, identity, project):
    """A synthetic single-platform filesystem snapshot or local mirror of a bucket."""
    require(re.fullmatch(r'[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*', project), 'invalid_project')
    root.mkdir(mode=0o700)
    repo_name = project + '/tools/cache'
    repo = root / TREE / 'repositories' / repo_name
    raw = BytesIO()
    with tarfile.open(fileobj=raw, mode='w', format=tarfile.USTAR_FORMAT) as archive:
        payload = b'E7 shared layer\n'
        item = tarfile.TarInfo('payload.bin')
        item.size = len(payload)
        archive.addfile(item, BytesIO(payload))
    layer, diff_id = gzip.compress(raw.getvalue(), mtime=0), digest(raw.getvalue())
    write(blob(root, digest(layer)), layer)
    paths = repo / '_manifests'
    heads = {}
    for tag in ('stable', 'latest'):
        config, manifest = image(tag, layer, diff_id)
        ref = digest(manifest)
        heads[tag] = ref
        for data in (config, manifest):
            write(blob(root, digest(data)), data)
        for data in (config, layer):
            link = repo / '_layers/sha256' / sha(data) / 'link'
            if not link.exists():
                write(link, digest(data).encode())
        for path in (paths / 'revisions/sha256' / ref[7:], paths / 'tags' / tag / 'current',
                     paths / 'tags' / tag / 'index/sha256' / ref[7:]):
            write(path / 'link', ref.encode())
    # The moved tag retains its old index link. The deleted manifest has no live revision.
    old = heads['stable']
    write(paths / 'tags/latest/index/sha256' / old[7:] / 'link', old.encode())
    deleted = digest(image('deleted', layer, diff_id)[1])
    rails = {'id': 91, 'project_id': 42, 'name': 'tools/cache', 'created_at': '2026-01-02T03:04:05Z'}
    metadata = {'identity': vars(identity), 'cleanup': {'enabled': False}, 'project': project,
                'rails': rails, 'distribution': {'id': 8001, 'path': repo_name, 'tags': heads,
                                                'moved_from': old, 'deleted': deleted}}
    write(root / 'registry-repositories.ndjson', encode(rails) + b'\n')
    write(root / 'metadata.json', encode(metadata))
    write(root / 'blob-store.json', encode(vars(identity)))
    capture = encode({'format_version': 1, 'identity': vars(identity),
                      'metadata_sha256': sha(encode(metadata)), 'tree_sha256': inventory(root)})
    write(root / 'capture.json', capture)
    return sha(capture)


def check(root, identity, approved):
    raw = read(root / 'capture.json')
    require(sha(raw) == approved, 'unapproved')
    capture = json.loads(raw)
    require(capture['format_version'] == 1 and capture['identity'] == vars(identity), 'wrong_checkpoint')
    require(load(root / 'blob-store.json') == vars(identity), 'wrong_blob_store')
    raw = read(root / 'metadata.json')
    require(sha(raw) == capture['metadata_sha256'], 'metadata_changed')
    metadata = json.loads(raw)
    require(metadata['identity'] == vars(identity), 'wrong_metadata_store')
    require(metadata.get('cleanup') == {'enabled': False}, 'cleanup_not_paused')
    require(load(root / 'registry-repositories.ndjson') == metadata['rails'], 'rails_inventory')
    source = metadata['distribution']
    expected = source['tags']
    require(re.fullmatch(r'[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*', metadata['project'])
            and metadata['rails']['name'] == 'tools/cache'
            and source['path'] == metadata['project'] + '/tools/cache', 'wrong_repository')
    repo = root / TREE / 'repositories' / source['path']
    manifests = repo / '_manifests'
    require(set(expected) == {'latest', 'stable'} and tags(repo) == expected, 'tags_differ')
    old = source['moved_from']
    require(old == expected['stable'] and old != expected['latest']
            and re.fullmatch('sha256:[a-f0-9]{64}', old)
            and read(manifests / 'tags/latest/index/sha256' / old[7:] / 'link').decode() == old,
            'moved_tag')
    deleted = source['deleted']
    require(re.fullmatch('sha256:[a-f0-9]{64}', deleted) and deleted not in expected.values()
            and not (manifests / 'revisions/sha256' / deleted[7:] / 'link').exists(), 'deleted_manifest')
    layers = set()
    for tag, ref in expected.items():
        manifest = json.loads(content(root, ref))
        for path in (manifests / 'tags' / tag / 'index/sha256', manifests / 'revisions/sha256'):
            require(read(path / ref[7:] / 'link').decode() == ref, 'manifest_link')
        require(manifest['schemaVersion'] == 2 and manifest['mediaType'] == MANIFEST
                and len(manifest['layers']) == 1, 'unsupported_manifest')
        config, layer = manifest['config'], manifest['layers'][0]
        require(config['mediaType'] == CONFIG and layer['mediaType'] == LAYER, 'unsupported_descriptor')
        layers.add(layer['digest'])
        for item in (config, layer):
            data = content(root, item['digest'], item['size'])
            require(read(repo / '_layers/sha256' / item['digest'][7:] / 'link').decode() == item['digest'],
                    'dependency_link')
            if item is config:
                rootfs = json.loads(data)['rootfs']
            else:
                with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
                    expanded = stream.read(LIMIT + 1)
                require(len(expanded) <= LIMIT and rootfs == {'type': 'layers', 'diff_ids': [digest(expanded)]},
                        'layer_content')
    require(len(layers) == 1, 'missing_shared_layer')
    require(inventory(root) == capture['tree_sha256'], 'tree_changed')
    return {'status': 'storage_verified', 'tags': len(expected), 'unique_layers': len(layers),
            'cleanup_paused': True, 'client_verified': False, 'capture_sha256': approved}


def restore(root, identity, approved, destination):
    require(not os.path.lexists(destination), 'destination_exists')
    check(root, identity, approved)
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        stage = Path(stage)
        for filename in ('capture.json', 'metadata.json', 'registry-repositories.ndjson', 'blob-store.json'):
            write(stage / filename, read(root / filename))
        shutil.copytree(root / TREE, stage / TREE, symlinks=True)
        result = check(stage, identity, approved)
        stage.rename(destination)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['fixture', 'verify', 'restore', 'client'])
    parser.add_argument('--root', type=Path, required=True)
    for name in ('source-instance', 'freeze-id', 'metadata-store', 'blob-store'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--backend', required=True, choices=['filesystem', 'bucket'])
    parser.add_argument('--project', default='owner/demo')
    parser.add_argument('--approved-sha256')
    parser.add_argument('--destination', type=Path)
    parser.add_argument('--client-config', type=Path)
    parser.add_argument('--phase', choices=['registry', 'native'])
    args = parser.parse_args()
    os.umask(0o077)
    try:
        identity = Identity(args.source_instance, args.freeze_id, args.metadata_store, args.blob_store, args.backend)
        approved = args.approved_sha256
        if args.action == 'fixture':
            approved = fixture(args.root, identity, args.project)
        if args.action == 'restore':
            require(args.destination is not None, 'missing_destination')
            report = restore(args.root, identity, approved, args.destination)
        else:
            report = check(args.root, identity, approved)
        if args.action == 'client':
            from registry_client import verify
            require(args.client_config and args.phase, 'missing_client_parameters')
            verify(args.client_config, args.phase, load(args.root / 'metadata.json'))
            report.update(status='client_verified', client_verified=True, phase=args.phase)
    except Blocked as error:
        report = {'status': 'blocked', 'reason': str(error)}
    except (OSError, ValueError, TypeError, KeyError, EOFError, RuntimeError):
        report = {'status': 'blocked', 'reason': 'invalid_or_unavailable_input'}
    print(json.dumps(report, sort_keys=True))
    return int(report['status'] == 'blocked')


if __name__ == '__main__':
    raise SystemExit(main())
