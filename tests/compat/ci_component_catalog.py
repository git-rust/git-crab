"""Compare catalog version selection on CE and Forge with Git and the official Runner."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import time
from urllib.parse import urlsplit
from uuid import uuid4

from ci_rules import run_job
from run import PIN, api, git, disposable_server, smoke


def exercise(args, root, env, base, owner, token):
    label = 'catalog-' + uuid4().hex[:8]
    tag_job = {'tags': [label], 'script': ['test -f consumer.txt']}

    def call(path, method='GET', payload=None, expected=200):
        status, body = api(base, token, path, method, payload)
        assert status == expected, (method, path, status, expected)
        return body

    with ExitStack() as cleanup:
        def project(suffix):
            entry = call('/projects', 'POST', {
                'name': label + suffix, 'visibility': 'private', 'default_branch': 'main',
                'description': 'Fixture for CI component catalog', 'auto_devops_enabled': False,
            }, 201)
            scope = f"/projects/{entry['id']}"
            cleanup.callback(call, scope, 'DELETE', expected=202)
            assert entry['cicd_catalog_enabled'] is False
            assert call(scope)['cicd_catalog_enabled'] is False
            return entry, scope

        def commit(work, message):
            smoke.git(env, 'add', '--all', cwd=work)
            smoke.git(env, '-c', 'user.name=CI Catalog QA', '-c', 'user.email=qa@example.invalid',
                      'commit', '-m', message, cwd=work)
            return git(work, 'rev-parse', 'HEAD')

        def push(work, entry, *refs):
            smoke.git(env, 'push', '-o', 'ci.skip', f"{base}/{entry['path_with_namespace']}.git", *refs, cwd=work,
                      credentials=smoke.auth(owner, token))

        library, library_api = project('-library')
        consumer, consumer_api = project('-consumer')
        authority = urlsplit(base).netloc
        source = library['path_with_namespace']
        library_work = root / 'library'
        smoke.git(env, 'init', '-b', 'main', library_work)
        (library_work / 'README.md').write_text('# CI Catalog fixture\n')
        templates = library_work / 'templates'
        templates.mkdir()

        def component(marker, version):
            data = {**tag_job, 'variables': {
                'MARKER': marker,
                'REQUESTED_VERSION': '$[[ component.reference ]]',
                'MATCHED_VERSION': "$[[ component.version | default('none') ]]",
                'COMPONENT_SHA': '$[[ component.sha ]]',
                'EXPECTED_VERSION': version,
            }, 'script': [
                *tag_job['script'],
                f'test "$MARKER" = "{marker}"',
                'test "$REQUESTED_VERSION" = "$EXPECTED_REFERENCE"',
                'test "$MATCHED_VERSION" = "$EXPECTED_VERSION"',
                'test "$COMPONENT_SHA" = "$EXPECTED_SHA"',
            ]}
            text = 'spec:\n  component: [reference, version, sha]\n---\n'
            (templates / 'check.yml').write_text(text + json.dumps({marker: data}))

        component('pre_catalog', 'none')
        original = commit(library_work, 'Ordinary release before opting into the catalog')
        push(library_work, library, 'HEAD:refs/heads/main', 'HEAD:refs/tags/9.1.0')
        call(library_api + '/releases', 'POST', {'tag_name': '9.1.0'}, 201)

        work = root / 'consumer'
        smoke.git(env, 'init', '-b', 'main', work)
        (work / 'consumer.txt').write_text('Build runs in the consumer checkout.\n')
        (work / '.gitlab-ci.yml').write_text(json.dumps({'root_job': tag_job}))
        commit(work, 'Initial consumer checkout')
        push(work, consumer, 'HEAD:refs/heads/main')

        def configuration(ref, sha):
            return {'include': {'component': f'{authority}/{source}/check@{ref}'},
                    'root_job': tag_job,
                    'variables': {'EXPECTED_REFERENCE': ref, 'EXPECTED_SHA': sha}}

        def lint(ref, sha=''):
            payload = {'content': json.dumps(configuration(ref, sha)),
                       'ref': 'refs/heads/main', 'include_jobs': True, 'dry_run': True}
            deadline = time.monotonic() + 25
            while True:
                result = call(consumer_api + '/ci/lint', 'POST', payload)
                if result['errors'] != ['Reference not found'] or time.monotonic() >= deadline:
                    return result
                time.sleep(.25)

        def error(ref, reason):
            result = lint(ref)
            assert not result['valid'] and result['errors'] == [
                f"Component '{authority}/{source}/check@{ref}' - {reason}"
            ], (ref, result['errors'])

        def selected(ref, rev, marker, version):
            result = lint(ref, rev)
            assert result['valid'], (ref, result['errors'])
            assert {entry['name'] for entry in result['jobs']} == {marker, 'root_job'}
            metadata, = result['includes']
            assert metadata['blob'] == f'{base}/{source}/-/blob/{rev}/templates/check.yml', metadata
            merged = result['merged_yaml']
            assert f'EXPECTED_VERSION: {version}' in merged, (ref, version)

        error('~latest', 'The ~latest version reference is not supported for non-catalog resources. '
              'Use a tag, branch, or commit SHA instead.')
        selected('9.1.0', original, 'pre_catalog', 'none')
        assert call(library_api, 'PUT', {'cicd_catalog_enabled': True})['cicd_catalog_enabled']
        assert call(library_api)['cicd_catalog_enabled'] is True
        error('~latest', 'content not found')

        releases = {}
        for version, marker, matched in [
            ('v1.2.10', 'v1_2_10', 'v1.2.10'),
            ('1.2.9', 'v1_2_9', '1.2.9'),
            ('1.3.0', 'v1_3_0', '1.3.0'),
            ('2.0.0-rc.1', 'v2_rc', '2.0.0-rc.1'),
        ]:
            component(marker, matched)
            revision = commit(library_work, f'Publish {version}')
            push(library_work, library, 'HEAD:refs/heads/main', f'HEAD:refs/tags/{version}')
            call(library_api + '/releases', 'POST', {'tag_name': version}, 201)
            releases[version] = (revision, marker, matched)

        component('unreleased', 'none')
        head = commit(library_work, 'Unpublished tag must not enter range selection')
        push(library_work, library, 'HEAD:refs/heads/main', 'HEAD:refs/tags/8.9.0')
        matches = {'~latest': '1.3.0', '1': '1.3.0', '1.2': 'v1.2.10',
                   'v1.2.10': 'v1.2.10', '2.0.0-rc.1': '2.0.0-rc.1'}
        for ref, tag in matches.items():
            selected(ref, *releases[tag])
        selected('8.9.0', head, 'unreleased', 'none')
        selected('9.1.0', original, 'pre_catalog', 'none')
        error('2', 'content not found')

        ref = '1.2'
        revision, marker, _ = releases[matches[ref]]
        (work / '.gitlab-ci.yml').write_text(json.dumps(configuration(ref, revision)))
        commit(work, 'Use the newest published stable 1.2 patch')
        push(work, consumer, 'HEAD:refs/heads/main', 'HEAD:refs/heads/component-topic')
        deadline = time.monotonic() + 25
        while api(base, token, consumer_api + '/repository/branches/component-topic')[0] != 200:
            assert time.monotonic() < deadline, 'consumer branch did not become visible'
            time.sleep(.25)
        pipeline = call(consumer_api + '/pipeline', 'POST', {'ref': 'refs/heads/component-topic'}, 201)
        expected = {marker, 'root_job'}
        assert run_job(root, env, base, token, consumer['id'], 'component-topic', label, args.runner,
                       expected, trace_marker=None, pipeline_source='api')
        jobs = call(consumer_api + f"/pipelines/{pipeline['id']}/jobs")
        assert {entry['name'] for entry in jobs if entry['status'] == 'success'} == expected

        call(library_api + '/releases/v1.2.10', 'DELETE', expected=200)
        selected('1.2', *releases['1.2.9'])
        assert not call(library_api, 'PUT', {'cicd_catalog_enabled': False})['cicd_catalog_enabled']
        assert call(library_api)['cicd_catalog_enabled'] is False
        error('1', 'The partial semantic version reference is not supported for non-catalog '
              'resources. Use a tag, branch, or commit SHA instead.')
        assert call(library_api, 'PUT', {'cicd_catalog_enabled': True})['cicd_catalog_enabled']
        assert call(library_api)['cicd_catalog_enabled'] is True
        error('~latest', 'content not found')
        return {
            'matched_versions': matches,
            'exact_unpublished_tag_and_release_before_catalog_have_no_component_version': True,
            'prereleases_are_excluded_from_short_versions': True,
            'release_deletion_moves_range_to_previous_release': True,
            'disabling_catalog_removes_published_versions': True,
            'official_runner_successful_jobs': sorted(expected),
        }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Disposable stock CE using QA_USERNAME and QA_TOKEN')
    for name in ('upstream', 'runner', 'output'):
        parser.add_argument('--' + name, required=True, type=Path)
    args = parser.parse_args()
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    args.runner = args.runner.resolve()
    with disposable_server(args.base, prefix='ci-component-catalog-') as (root, env, base, owner, token):
        result = exercise(args, root, env, base, owner, token)
    args.output.write_text(json.dumps(result, indent=2) + '\n')
