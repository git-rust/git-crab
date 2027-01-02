"""Compare project Runner status, paused, tag and version filters with stock CE."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import subprocess
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from ci_deployments import wait_for
from run import PIN, api, disposable_server, git, smoke


def age_runners(env, container, project, label, runners):
    project_id = int(project['id'])
    ages = [(int(runners['offline']['id']), 24, 3),
            (int(runners['stale-contacted']['id']), 192, 192),
            (int(runners['stale-unseen']['id']), 192, None)]
    if container:
        script = f"""
project = Project.find({project_id})
abort 'not a disposable private fixture' unless project.private? && project.path == {json.dumps(label)}
ages = Gitlab::Json.parse({json.dumps(json.dumps(ages))})
runners = Ci::Runner.belonging_to_project(project.id).where(id: ages.map(&:first)).index_by(&:id)
abort 'unexpected runner fixtures' unless runners.size == ages.size
ages.each do |id, created_hours, contacted_hours|
  runner = runners.fetch(id)
  abort 'unexpected runner contacts' unless runner.contacted_at.present? == contacted_hours.present?
  seen = contacted_hours&.hours&.ago
  runner.update_columns(created_at: created_hours.hours.ago, contacted_at: seen)
  runner.merge_cache_attributes(contacted_at: seen)
end
"""
        subprocess.run(['docker', 'exec', '-i', container, '/opt/gitlab/bin/gitlab-rails', 'runner', '-'],
                       input=script, text=True, capture_output=True, check=True, timeout=90)
    else:
        def sql(query):
            return smoke.run('psql', '-XqAt', env['DATABASE_URL'], '-v', 'ON_ERROR_STOP=1', '-c',
                             query, env=env).stdout.strip()

        for runner_id, created_hours, contacted_hours in ages:
            scope = (f"r.id={runner_id} AND p.id=r.project_id AND p.api_id={project_id} "
                     f"AND p.name='{label}' AND p.visibility='private'")
            assert sql('UPDATE ci_project_runners r '
                       f"SET created_at=now()-interval '{created_hours} hours' FROM forge_projects p "
                       f'WHERE {scope} RETURNING r.id') == str(runner_id).encode()
            if contacted_hours is None:
                assert sql('SELECT count(*) FROM ci_runner_managers m, ci_project_runners r, forge_projects p '
                           f'WHERE m.runner_id=r.id AND {scope}') == b'0'
            else:
                assert sql('UPDATE ci_runner_managers m '
                           f"SET contacted_at=now()-interval '{contacted_hours} hours' "
                           'FROM ci_project_runners r, forge_projects p '
                           f'WHERE m.runner_id=r.id AND {scope} RETURNING m.runner_id') == str(runner_id).encode()


def project_fixture(call, cleanup, args, label, **settings):
    options = {'name': label, 'visibility': 'private', **settings}
    if args.base:
        options['shared_runners_enabled'] = False
    project = call('/projects', 'POST', options, 201)
    cleanup.callback(call, f"/projects/{project['id']}", 'DELETE', status=202)
    return project


def register(args, root, env, base, name, token):
    runner_env = {'PATH': env['PATH'], 'LANG': 'C.UTF-8', 'HOME': str(root),
                  'CONFIG_FILE': str(root / f'{name}.toml'), 'CI_SERVER_URL': base,
                  'CI_SERVER_TOKEN': token}
    result = subprocess.run([args.runner, 'register', '--non-interactive', '--executor', 'shell',
                             '--name', name], cwd=root, env=runner_env, capture_output=True, timeout=35)
    assert result.returncode == 0, (name, result.returncode)


def read_list(base, token, scope, query):
    req = Request(f'{base}/api/v4{scope}/runners{query}', headers={'PRIVATE-TOKEN': token})
    with urlopen(req, timeout=30) as response:
        assert response.status == 200
        return response.headers['X-Total'], json.load(response)


def check_status(args, root, env, base, token, call):
    label = 'runner-status-' + uuid4().hex[:8]

    with ExitStack() as cleanup:
        project = project_fixture(call, cleanup, args, label)
        scope = f"/projects/{project['id']}"

        expected = {
            'fresh': ['never_contacted', None],
            'fresh-paused': ['never_contacted', None],
            'online': ['online', True],
            'online-paused': ['paused', True],
            'offline': ['offline', False],
            'stale-contacted': ['stale', False],
            'stale-unseen': ['stale', None],
        }
        paused = {'fresh-paused', 'online-paused'}
        runners = {}
        names_by_id = {}
        for name, (_, online) in expected.items():
            runner = call('/user/runners', 'POST', {
                'runner_type': 'project_type', 'project_id': project['id'],
                'description': name, 'run_untagged': True, 'paused': name in paused,
            }, 201)
            runners[name] = runner
            names_by_id[runner['id']] = name
            cleanup.callback(call, f"/runners/{runner['id']}", 'DELETE', status=204)
            if online is not None:
                register(args, root, env, base, name, runner['token'])
        age_runners(env, args.ce_container, project, label, runners)

        def listing(query, total):
            observed, rows = read_list(base, token, scope, query)
            assert observed == str(total), (query, observed, total)
            selected = {}
            for row in rows:
                name = names_by_id[row['id']]
                assert row['paused'] is (name in paused) and row['active'] is (name not in paused), name
                selected[name] = [row['status'], row['online']]
                assert selected[name] == expected[name], (query, name, selected[name])
            return selected

        membership = {
            'online': ['online', 'online-paused'],
            'offline': ['offline', 'stale-contacted'],
            'stale': ['stale-contacted', 'stale-unseen'],
            'never_contacted': ['fresh', 'fresh-paused', 'stale-unseen'],
            'active': sorted(expected.keys() - paused),
            'paused': sorted(paused),
        }
        for status, names in membership.items():
            assert sorted(listing('?status=' + status, len(names))) == names
        assert listing('', len(expected)) == expected
        assert sorted(listing('?status=online&paused=true', 1)) == ['online-paused']
        assert sorted(listing('?status=online&paused=false', 1)) == ['online']
        assert listing('?status=paused&paused=false', 0) == {}
        call(scope + '/runners?status=unknown', status=400)

        for aliases, names in (
            (('true', 'True', 'TRUE', '1', 'on', 'On', 'ON', 't', 'T', 'y', 'Y', 'yes', 'Yes', 'YES'),
             membership['paused']),
            (('false', 'False', 'FALSE', '0', 'off', 'Off', 'OFF', 'f', 'F', 'n', 'N', 'no', 'No', 'NO', ''),
             membership['active']),
        ):
            for value in aliases:
                assert sorted(listing('?paused=' + value, len(names))) == names, value
        for value in ('invalid', 'tRuE'):
            call(scope + '/runners?paused=' + value, status=400)

        for query, names in (('status=offline', membership['offline']), ('paused=true', membership['paused'])):
            page = '?' + query + '&per_page=1&page='
            first = listing(page + '1', len(names))
            second = listing(page + '2', len(names))
            assert len(first) == len(second) == 1 and sorted(first | second) == names, query
            assert listing(page + '3', len(names)) == {}, query

        return {'status_filter_membership': membership, 'rest_status_and_online': expected,
                'paused_filter_combines_with_status': True, 'filtered_total_and_distinct_pages': [2, 1, 1],
                'invalid_status_http': 400, 'boolean_aliases_and_empty_match': True, 'invalid_boolean_status': 400,
                'paused_total_and_distinct_pages': [2, 1, 1, 0]}


def check_tags(args, root, env, base, token, call):
    label = 'runner-tags-' + uuid4().hex[:8]

    with ExitStack() as cleanup:
        project = project_fixture(call, cleanup, args, label)
        scope = f"/projects/{project['id']}"

        expected = {
            'fast': ['linux', 'docker'], 'paused': ['linux', 'docker'], 'linux-only': ['linux'],
            'docker-only': ['docker'], 'uppercase': ['Linux'], 'zone': ['zone, east'],
        }
        names_by_id = {}
        for name, tags in expected.items():
            tag_list = ['"zone, east"'] if args.base and name == 'zone' else tags
            runner = call('/user/runners', 'POST', {
                'runner_type': 'project_type', 'project_id': project['id'], 'description': name,
                'tag_list': tag_list, 'run_untagged': False, 'paused': name == 'paused',
            }, 201)
            route = f"/runners/{runner['id']}"
            names_by_id[runner['id']] = name
            cleanup.callback(call, route, 'DELETE', status=204)
            assert sorted(call(route)['tag_list']) == sorted(tags)
            if name == 'fast':
                register(args, root, env, base, name, runner['token'])

        def listing(query, total):
            observed, rows = read_list(base, token, scope, '?' + urlencode(query))
            assert observed == str(total), (query, observed, total)
            return sorted(names_by_id[row['id']] for row in rows)

        both = [('tag_list', 'linux,docker')]
        assert listing(both, 2) == ['fast', 'paused']
        assert listing([('tag_list[]', 'linux'), ('tag_list[]', 'docker')], 2) == ['fast', 'paused']
        assert listing([('tag_list[]', 'linux,docker')], 2) == ['fast', 'paused']
        assert listing([('tag_list', ' linux, linux, , docker ')], 2) == ['fast', 'paused']
        assert listing([('tag_list', 'linux'), ('tag_list', 'docker')], 3) == ['docker-only', 'fast', 'paused']
        assert listing([('tag_list', 'Linux')], 1) == ['uppercase']
        assert listing([('tag_list', 'missing,linux')], 0) == []
        assert listing([('tag_list', ', ,')], len(expected)) == sorted(expected)
        assert listing([('tag_list', '"zone, east"')], 1) == ['zone']
        assert listing([('tag_list', "'zone,east'")], 1) == ['zone']
        assert listing(both + [('paused', 'false')], 1) == ['fast']
        assert listing(both + [('status', 'online')], 1) == ['fast']
        first = listing(both + [('per_page', '1'), ('page', '1')], 2)
        second = listing(both + [('per_page', '1'), ('page', '2')], 2)
        assert len(first) == len(second) == 1 and sorted(first + second) == ['fast', 'paused']
        return {'all_tags': ['fast', 'paused'], 'csv_array_trim_and_duplicate_forms_match': True,
                'repeated_scalar_uses_last': True, 'case_sensitive_empty_and_missing': True,
                'quoted_literal_comma_matches': True, 'combined_with_paused_and_online': ['fast'],
                'filtered_total_and_distinct_pages': [2, 1, 1]}


def check_version(args, root, env, base, owner, token, call):
    label = 'runner-version-' + uuid4().hex[:8]

    with ExitStack() as cleanup:
        project = project_fixture(call, cleanup, args, label, auto_devops_enabled=False)
        scope = f"/projects/{project['id']}"
        runners = {}
        for name in ['official', 'later-minor', 'zero-padded-patch', 'later-major', 'uncontacted']:
            runner = call('/user/runners', 'POST', {
                'runner_type': 'project_type', 'project_id': project['id'], 'description': name,
                'tag_list': [label] if name == 'official' else [label + '-other'],
                'run_untagged': False, 'paused': name == 'later-minor',
            }, 201)
            runners[name] = runner
            cleanup.callback(call, f"/runners/{runner['id']}", 'DELETE', status=204)
        names_by_id = {runner['id']: name for name, runner in runners.items()}

        work = root / 'checkout'
        smoke.git(env, 'init', '-b', 'main', work)
        (work / '.gitlab-ci.yml').write_text(json.dumps({'version-probe': {
            'tags': [label], 'script': 'test "$CI_RUNNER_VERSION" = 19.6.0',
        }}))
        smoke.git(env, 'add', '.', cwd=work)
        smoke.git(env, '-c', 'user.name=Runner QA', '-c', 'user.email=qa@example.test',
                  'commit', '-m', 'Test the official Runner version', cwd=work)
        sha = git(work, 'rev-parse', 'HEAD')
        remote = base + '/' + project['path_with_namespace'] + '.git'
        smoke.git(env, 'push', remote, 'HEAD:refs/heads/version-test', cwd=work,
                  credentials=smoke.auth(owner, token))

        def pending():
            rows = call(scope + f'/pipelines?sha={sha}')
            return rows[0] if rows and rows[0]['status'] == 'pending' else None

        pipeline = wait_for(pending, 'Git push did not enqueue the Runner version job')
        config = root / 'config.toml'
        config.touch(mode=0o600)
        config.write_text(f"[[runners]]\nname = \"version-fixture\"\nurl = {json.dumps(base)}\n"
                          f"token = {json.dumps(runners['official']['token'])}\nexecutor = \"shell\"\n")
        runner_env = {'PATH': env['PATH'], 'LANG': 'C.UTF-8', 'HOME': str(root),
                      'CONFIG_FILE': str(config), 'RUNNER_BUILDS_DIR': str(root / 'builds'),
                      'RUNNER_CACHE_DIR': str(root / 'cache')}
        result = subprocess.run([args.runner, 'run-single', '-r', 'version-fixture', '--max-builds', '1',
                                 '--wait-timeout', '25'], cwd=root, env=runner_env, capture_output=True, timeout=60)
        assert result.returncode == 0, result.returncode
        wait_for(lambda: call(scope + f"/pipelines/{pipeline['id']}")['status'] == 'success',
                 'official Runner did not complete the version fixture')

        def contact(name, version):
            status, _ = smoke.api(base, '/api/v4/jobs/request', None, 'POST', {
                'token': runners[name]['token'], 'system_id': 's_' + uuid4().hex[:12],
                'info': {'name': 'gitlab-runner', 'version': version, 'platform': 'linux',
                         'architecture': 'amd64', 'executor': 'shell'},
            })
            assert status == 204, status

        contact('later-minor', '19.60.0')
        contact('zero-padded-patch', '19.6.00')
        contact('later-major', '190.6.0')

        def listing(version, extra=()):
            query = [('version_prefix', version), *extra]
            total, rows = read_list(base, token, scope, '?' + urlencode(query))
            return int(total), sorted(names_by_id[row['id']] for row in rows)

        major = listing('19')
        assert major == (3, ['later-minor', 'official', 'zero-padded-patch']), major
        assert listing('19.') == (3, ['later-minor', 'official', 'zero-padded-patch'])
        assert listing('19.6') == (2, ['official', 'zero-padded-patch'])
        assert listing('19.6.') == (2, ['official', 'zero-padded-patch'])
        assert listing('19.6.0') == (1, ['official'])
        assert listing('19.6.0.') == (0, [])
        assert listing('19unknown') == (0, [])
        assert listing('20') == (0, [])
        call(scope + '/runners?version_prefix=v19', status=400)
        assert listing('19', [('paused', 'true')]) == (1, ['later-minor'])
        assert listing('19', [('tag_list', label)]) == (1, ['official'])
        total_first, first = listing('19.6', [('per_page', '1'), ('page', '1')])
        total_second, second = listing('19.6', [('per_page', '1'), ('page', '2')])
        assert total_first == total_second == 2
        assert len(first) == len(second) == 1 and sorted(first + second) == ['official', 'zero-padded-patch']
        contact('official', '19.6.0')
        total_managers, rows_managers = listing('19.6.0')
        assert total_managers == 2 and rows_managers == ['official', 'official']
        return {'official_runner_executed_version_job': True, 'major_matches': 3, 'minor_matches': 2,
                'exact_patch_matches': 1, 'invalid_initial_prefix_http': 400,
                'unknown_accepted_prefix_is_empty': True, 'combines_with_paused_and_tags': True,
                'filtered_total_and_distinct_pages': [2, 1, 1],
                'rows_for_two_matching_managers': total_managers}


def exercise(args, root, env, base, owner, token):
    def call(path, method='GET', body=None, status=200):
        observed, payload = api(base, token, path, method, body)
        assert observed == status, (method, path, observed, status)
        return payload

    for directory in ('status', 'tags', 'version'):
        (root / directory).mkdir()
    return {
        'status': check_status(args, root / 'status', env, base, token, call),
        'tags': check_tags(args, root / 'tags', env, base, token, call),
        'version': check_version(args, root / 'version', env, base, owner, token, call),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--ce-container')
    parser.add_argument('--upstream', required=True, type=Path)
    parser.add_argument('--runner', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if bool(args.base) != bool(args.ce_container):
        parser.error('--base and --ce-container must be used together for disposable CE fixtures')
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    args.runner = args.runner.resolve()
    with disposable_server(args.base, prefix='forge-runner-filters-') as (root, env, base, owner, token):
        report = exercise(args, root, env, base, owner, token)
    args.output.write_text(json.dumps(report, indent=2) + '\n')
