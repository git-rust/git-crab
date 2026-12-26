"""Compare typed job inputs through stock GraphQL and the official Runner."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import quote
from uuid import uuid4

from ci_deployments import wait_for
from ci_manual_job_variables import graphql
from ci_rules import run_job
from run import PIN, api, disposable_server, git, smoke

JOB_FIELDS = 'id inputs { name value } inputsSpec { name type description required default options regex }'
GET = ('query getJobInputs($fullPath: ID!, $id: JobID!) { '
       'project(fullPath: $fullPath) { id job(id: $id) { ' + JOB_FIELDS + ' } } }')
OPERATIONS = {
    'jobPlay': 'mutation Play($input: JobPlayInput!) { jobPlay(input: $input) { errors job { id } } }',
    'jobRetry': 'mutation Retry($input: JobRetryInput!) { jobRetry(input: $input) { errors job { id } } }',
}


def exercise(root, env, base, token, args):
    def call(path, method='GET', payload=None, expected=200):
        code, result = api(base, token, path, method, payload)
        assert code == expected, (method, path, code, expected)
        return result

    def graph(query, variables):
        result = graphql(base, token, query, variables)
        assert not result.get('errors'), result
        return result['data']

    with ExitStack() as cleanup:
        tag = 'typed-inputs-' + uuid4().hex[:8]
        settings = {'name': tag, 'visibility': 'private', 'default_branch': 'main',
                    'initialize_with_readme': True, 'auto_devops_enabled': False}
        if args.base:
            settings['shared_runners_enabled'] = False
        project = call('/projects', 'POST', settings, 201)
        scope = '/projects/' + str(project['id'])
        cleanup.callback(call, scope, 'DELETE', expected=202)
        specs = {
            'environment': {'default': 'staging', 'description': 'Deployment environment',
                            'options': ['staging', 'production', 'qa']},
            'replicas': {'type': 'number', 'default': 2},
            'debug': {'type': 'boolean', 'default': False},
            'labels': {'type': 'array', 'default': ['smoke']},
        }
        ci_file = json.dumps({
            'workflow': {'rules': [{'if': '$CI_PIPELINE_SOURCE == "api"'}]},
            'verify': {'when': 'manual', 'allow_failure': True, 'tags': [tag], 'inputs': specs,
                       'script': ['printf "typed-input=%s|%s|%s|%s\\n" "${{ job.inputs.environment }}" '
                                  '"${{ job.inputs.replicas }}" "${{ job.inputs.debug }}" '
                                  '"${{ job.inputs.labels[0] }}"']},
        })
        commit = call(scope + '/repository/commits', 'POST', {
            'branch': 'main', 'commit_message': 'Verify typed job inputs',
            'actions': [{'action': 'create', 'file_path': '.gitlab-ci.yml', 'content': ci_file}],
        }, 201)
        pipeline = call(scope + '/pipeline', 'POST', {'ref': 'main'}, 201)
        assert pipeline['sha'] == commit['id']
        pipeline_jobs = scope + f"/pipelines/{pipeline['id']}/jobs"
        first, = wait_for(lambda: call(pipeline_jobs), 'manual job did not appear')
        first_id = f"gid://gitlab/Ci::Build/{first['id']}"

        def job_path(id):
            return scope + '/jobs/' + id.rsplit('/', 1)[-1]

        wait_for(lambda: call(job_path(first_id))['status'] == 'manual', 'job did not become manual')

        def read(id, order=None):
            job = graph(GET, {'fullPath': project['path_with_namespace'], 'id': id})['project']['job']
            assert job['id'] == id
            if order is not None:
                assert [row['name'] for row in job['inputs']] == list(order)
            return {row['name']: row['value'] for row in job['inputs']}, job['inputsSpec']

        def mutate(name, id, inputs=None):
            payload = {'id': id}
            if inputs is not None:
                payload['inputs'] = [{'name': key, 'value': value} for key, value in inputs.items()]
            return graph(OPERATIONS[name], {'input': payload})[name]

        def accept(name, id, inputs=None):
            response = mutate(name, id, inputs)
            assert not response['errors'], response['errors']
            return response['job']['id']

        def trace(id):
            status, body = smoke.api(base, '/api/v4' + job_path(id) + '/trace', 'Bearer ' + token)
            assert status == 200, status
            return body

        def complete(id, marker):
            expected = ('typed-input=' + marker).encode()
            wait_for(lambda: call(job_path(id))['status'] == 'pending', 'input attempt did not queue')
            assert run_job(root, env, base, token, project['id'], 'main', tag, args.runner,
                           {'verify'}, expected, 'api', settle_timeout=20)
            assert call(job_path(id))['status'] == 'success'
            data = trace(id)
            assert expected in data
            return data

        observed, definition = read(first_id)
        assert observed == {}
        expected_specs = {
            name: {'name': name, 'type': spec.get('type', 'string').upper(), 'required': False,
                   'description': spec.get('description'), 'default': spec['default'],
                   'options': spec.get('options'), 'regex': None}
            for name, spec in specs.items()
        }
        order = ['debug', 'labels', 'replicas', 'environment']
        assert definition == [expected_specs[name] for name in order], definition
        errors = []
        for invalid, message in (
            ({'unknown': 'x'}, 'Unknown input: unknown'),
            ({'replicas': 'not-a-number'}, '`replicas` input: provided value is not a number'),
        ):
            denied = mutate('jobPlay', first_id, invalid)
            assert denied == {'job': None, 'errors': [message]}, (invalid, denied)
            state = (call(job_path(first_id))['status'], read(first_id)[0])
            assert state == ('manual', {}), state
            errors.append(message)

        original = {'environment': 'production', 'replicas': 4, 'debug': True, 'labels': ['full']}
        assert accept('jobPlay', first_id, original) == first_id
        first_trace = complete(first_id, 'production|4|true|full')
        second_id = accept('jobRetry', first_id)
        assert second_id != first_id and read(second_id, original) == (original, definition)
        second_trace = complete(second_id, 'production|4|true|full')

        denied = mutate('jobRetry', second_id, {'environment': 'invalid'})
        bad_option = '`environment` input: `invalid` cannot be used because it is not in the list of allowed options'
        assert denied == {'job': None, 'errors': [bad_option]}, denied
        errors.append(bad_option)
        assert call(job_path(second_id))['status'] == 'success' and read(second_id)[0] == original
        partial = {'environment': 'qa', 'replicas': '6'}
        third_id = accept('jobRetry', second_id, partial)
        assert third_id not in (first_id, second_id) and read(third_id) == (partial, definition)
        third_trace = complete(third_id, 'qa|6|false|smoke')

        fourth_id = accept('jobRetry', third_id, {'environment': 'staging'})
        assert fourth_id not in (first_id, second_id, third_id) and read(fourth_id) == (partial, definition)
        fourth_trace = complete(fourth_id, 'qa|6|false|smoke')

        explicit_default = {'environment': 'staging'}
        rest_retry = call(job_path(fourth_id) + '/retry', 'POST', {'inputs': explicit_default}, 201)
        rest_id = f"gid://gitlab/Ci::Build/{rest_retry['id']}"
        assert rest_id not in (first_id, second_id, third_id, fourth_id)
        assert read(rest_id) == (explicit_default, definition)
        complete(rest_id, 'staging|2|false|smoke')

        for id, values, stdout in ((first_id, original, first_trace), (second_id, original, second_trace),
                                   (third_id, partial, third_trace), (fourth_id, partial, fourth_trace)):
            assert read(id, values) == (values, definition) and trace(id) == stdout
        route = f"/api/v4{scope}/repository/files/.gitlab-ci.yml/raw?ref={quote(commit['id'])}"
        code, raw = smoke.api(base, route, 'Bearer ' + token)
        assert code == 200 and raw == ci_file.encode()
        return {'definition': definition, 'validation_errors': errors, 'play': original,
                'retry_inherited': original, 'retry_partial_replacement': partial,
                'retry_only_defaults_inherited': partial, 'rest_retry_explicit_default': explicit_default,
                'previous_attempts_and_config_preserved': True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', help='Disposable local GitLab CE with QA_USERNAME and QA_TOKEN')
    parser.add_argument('--runner', required=True, type=Path)
    parser.add_argument('--upstream', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    assert git(args.upstream, 'rev-parse', 'HEAD') == PIN
    args.runner = args.runner.resolve()
    version = subprocess.check_output([args.runner, '--version'], text=True, timeout=15)
    if not re.search(r'^Version:\s+19\.6\.0$', version, re.MULTILINE):
        raise AssertionError('Expected GitLab Runner 19.6.0')
    with disposable_server(args.base, prefix='typed-job-') as (root, env, base, _, token):
        report = exercise(root, env, base, token, args)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + '\n')
    print('PASS: typed input validation, GraphQL and REST retries, original configuration and five official Runner attempts')
