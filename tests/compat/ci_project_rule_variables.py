"""Check GitLab CI configuration-time access to protected and scoped project variables."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import quote, urlencode
import uuid

from run import api, server, smoke


def exercise(root, env, base, username, token, existing):
    label = 'rule-context-' + uuid.uuid4().hex[:8]
    if existing:
        status, project = api(base, token, '/projects/' + quote(existing, safe=''))
        assert status == 200, status
    else:
        status, project = api(base, token, '/projects', 'POST', {
            'name': label, 'visibility': 'private', 'auto_devops_enabled': False,
            'ci_pipeline_variables_minimum_override_role': 'developer',
            'default_branch': 'main', 'initialize_with_readme': True,
        })
        assert status == 201, status
    assert project['visibility'] == 'private'
    scope = f"/projects/{project['id']}"
    variables = scope + '/variables'
    suffix = uuid.uuid4().hex[:10].upper()
    gate, protected, scoped = 'GATE_' + suffix, 'PROTECTED_' + suffix, 'SCOPED_' + suffix
    active, secure = label + '-open', label + '-protected'
    # The first ref pushed into an empty repository can become the protected default.
    default = project.get('default_branch')
    if not default or project.get('empty_repo') or default in (active, secure):
        raise ValueError('This comparison requires an initialized project with a separate default branch')
    work = root / 'repo'
    smoke.git(env, 'init', '-b', 'main', work)
    config = f'''
default:
  tags: [{label}]
variables:
  {gate}: local-default
workflow:
  rules:
    - if: '${gate} == "enabled" || ${gate} == "overridden"'
      variables: {{WORKFLOW_ENABLED: "yes"}}
ordinary:
  rules:
    - if: '$WORKFLOW_ENABLED == "yes"'
  script: echo ordinary
project_value:
  rules:
    - if: '${gate} == "enabled"'
  script: echo enabled
override_value:
  rules:
    - if: '${gate} == "overridden"'
  script: echo overridden
protected_value:
  rules:
    - if: '${protected} == "active"'
  script: echo protected value allowed
environment_value:
  rules:
    - if: '${scoped} == "active"'
  script: echo scoped value allowed
'''
    (work / '.gitlab-ci.yml').write_text(config)
    smoke.git(env, 'add', '.gitlab-ci.yml', cwd=work)
    smoke.git(env, '-c', 'user.name=CI QA', '-c', 'user.email=qa@example.test',
              'commit', '-m', 'Evaluate project-level variables in rules', cwd=work)
    remote = base + '/' + project['path_with_namespace'] + '.git'

    def jobs(ref, source, expected):
        stop = time.monotonic() + 30
        while time.monotonic() < stop:
            code, pipelines = api(base, token, scope + '/pipelines?' + urlencode({'ref': ref, 'source': source}))
            assert code == 200, code
            if pipelines:
                pipeline, = pipelines
                code, entries = api(base, token, scope + f"/pipelines/{pipeline['id']}/jobs")
                assert code == 200
                names = sorted(job['name'] for job in entries)
                if names == sorted(expected):
                    return names
            time.sleep(.25)
        raise AssertionError(f'CI jobs for {source} on {ref} differ')

    rule_created = False
    cleanup = []
    try:
        for key, value, env_scope, is_protected in [(gate, 'enabled', '*', False),
                                                    (protected, 'active', '*', True),
                                                    (scoped, 'active', 'review/app', False)]:
            code, _ = api(base, token, variables, 'POST', {
                'key': key, 'value': value, 'environment_scope': env_scope, 'protected': is_protected,
            })
            assert code == 201, code
            cleanup.append(f'{variables}/{key}?' + urlencode({'filter[environment_scope]': env_scope}))
        code, _ = api(base, token, scope + '/protected_branches', 'POST', {
            'name': secure, 'push_access_level': 40, 'merge_access_level': 40,
        })
        assert code == 201, code
        rule_created = True
        smoke.git(env, 'push', remote, f'HEAD:refs/heads/{active}', f'HEAD:refs/heads/{secure}', cwd=work,
                  credentials=smoke.auth(username, token))
        report = {'unprotected_push': jobs(active, 'push', ['ordinary', 'project_value']),
                  'protected_push': jobs(secure, 'push', ['ordinary', 'project_value', 'protected_value'])}
        code, _ = api(base, token, scope + '/pipeline', 'POST', {
            'ref': active, 'variables': [{'key': gate, 'value': 'overridden'}],
        })
        assert code == 201, code
        report['api_override'] = jobs(active, 'api', ['ordinary', 'override_value'])
        code, lint = api(base, token, scope + '/ci/lint', 'POST', {
            'ref': secure, 'dry_run': True, 'include_jobs': True, 'content': config,
        })
        assert code == 200 and lint['valid']
        report['lint'] = sorted(job['name'] for job in lint['jobs'])
        assert report['lint'] == report['protected_push']
        return report
    finally:
        for uri in cleanup:
            code, _ = api(base, token, uri, 'DELETE')
            assert code == 204
        if rule_created:
            code, _ = api(base, token, scope + '/protected_branches/' + quote(secure, safe=''), 'DELETE')
            assert code == 204
        code, current = api(base, token, scope)
        assert code == 200 and current['default_branch'] == default
        for name in (active, secure):
            code, _ = api(base, token, scope + '/repository/branches/' + quote(name, safe=''), 'DELETE')
            assert code in (204, 404)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base')
    parser.add_argument('--project')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='ci-project-rules-') as directory:
        with server(Path(directory), os.environ.copy(), args.base) as (base, username, token):
            report = exercise(Path(directory), os.environ.copy(), base, username, token, args.project)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print('PASS: project variables in rules, protection, configured scope, pipeline override and CI lint')
