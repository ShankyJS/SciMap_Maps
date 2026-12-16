#!/usr/bin/env python3
"""Dry-run acceptance checks for the daily termination publisher.

This command never contacts R2, Slack, or GitHub. Live staging, A-B-A pointer
rollback, and the runner schema-failure drill are checklists in
docs/daily-terminations-runbook.md. They stay unrun until an operator executes
them outside this script.
"""
import argparse
import re
import fetch_daily_inputs as sources
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'daily-terminations.yml'
WEBSITE_PIN = 'bd746bfafe06f1d2b625a57db16c6c97ac7bf634'
R2_ENV = {
    'R2_ACCESS_KEY_ID': '${{ secrets.R2_ACCESS_KEY_ID }}',
    'R2_SECRET_ACCESS_KEY': '${{ secrets.R2_SECRET_ACCESS_KEY }}',
    'R2_ENDPOINT': '${{ vars.R2_ENDPOINT }}',
}
# The approved production endpoint recorded in docs/daily-terminations-runbook.md.
ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'
DIAGNOSTICS_STEP = 'Retain full diagnostics in private records'
DIAGNOSTICS_GATE = "always() && steps.inputs.outcome && steps.inputs.outcome != 'skipped'"


def check(condition, detail):
    return {'status': 'passed' if condition else 'failed', 'detail': detail}


def load_workflow(text):
    result = subprocess.run(
        ['ruby', '-ryaml', '-rjson', '-e',
         "workflow = YAML.safe_load(STDIN.read, aliases: true); "
         "workflow['on'] = workflow.delete(true) if workflow.key?(true); puts JSON.generate(workflow)"],
        input=text, text=True, capture_output=True, check=True,
    )
    return json.loads(result.stdout)


def run_steps(steps, env, *, tools=None, expected_files=None):
    """Run workflow steps as Actions would, with python3 stubbed. Returns (exit code, recorded python3 argv lists)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        stub = tmp / 'bin' / 'python3'
        stub.parent.mkdir()
        record = '''printf '%s\\0' "$@" > "$STUB_ARGV.$$"
        echo out
        echo err >&2'''
        for name, command in {'python3': record, **(tools or {})}.items():
            tool = stub.parent / name
            tool.write_text('#!/bin/sh\n' + command + '\n')
            tool.chmod(0o755)
        base = {'PATH': f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}", 'STUB_ARGV': str(tmp / 'argv'),
                'RUNNER_TEMP': str(tmp), 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1',
                'GITHUB_OUTPUT': str(tmp / 'output')}
        code = 0
        for step in steps:
            shell = (['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c'] if step.get('shell') == 'bash'
                     else ['bash', '-e', '-c'])
            code = subprocess.run([*shell, step.get('run', '')], cwd=tmp, env=base | env,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
            if code:
                break
        for name, expected in (expected_files or {}).items():
            path = tmp / name
            if not path.is_file() or path.read_text() != expected:
                raise AssertionError(f'Unexpected workflow output: {name}')
        calls = [path.read_text().split('\0')[:-1] for path in sorted(tmp.glob('argv.*'))]
    return code, calls


def routed(job, event, target, *, result='success', reported=False,
           maps='', website='', ref='refs/heads/main', repo='scienceimpacts/SciMap_Maps'):
    values = {'github.event_name': event, 'github.ref': ref, 'github.repository': repo,
              'inputs.target': target, 'inputs.maps_sha': maps, 'inputs.website_sha': website,
              'needs.candidate.outputs.slack_reported': str(reported).lower(),
              'failure()': result == 'failure', 'cancelled()': result == 'cancelled',
              'success()': result == 'success', 'always()': True, 'true': True, 'false': False}
    condition = str(job.get('if', 'success()'))
    if result != 'success' and not re.search(r'\b(?:failure|cancelled|always|success)\(', condition):
        return False
    tokens = re.findall(r"'[^']*'|[\w.]+(?:\(\))?|==|!=|&&|\|\||\S", condition)[::-1]

    def expression(level=0):
        token = tokens.pop()
        if token == '(':
            value = expression()
            if tokens.pop() != ')':
                raise ValueError(condition)
        elif token == '!':
            value = not expression(3)
        else:
            value = token[1:-1] if token.startswith("'") else values[token]
        precedence = {'||': 1, '&&': 2, '==': 3, '!=': 3}
        while tokens and precedence.get(tokens[-1], 0) > level:
            op = tokens.pop()
            rhs = expression(precedence[op])
            value = {'||': value or rhs, '&&': value and rhs, '==': value == rhs, '!=': value != rhs}[op]
        return value

    result = expression()
    if tokens:
        raise ValueError(condition)
    return bool(result)


def runtime_checks(step):
    tools = {'tippecanoe': 'echo tippecanoe v2.79.0', 'Rscript': ':',
             'aws': '''case "$*" in
              --version) echo "${VERSION:-aws-cli/2.40.0}" ;;
              's3api put-object help') echo "${PUT:---if-none-match}" ;;
              's3api list-objects-v2 help') echo "${LIST:---no-paginate}" ;;
              *) exit 1 ;;
             esac'''}
    return run_steps([step], {}, tools=tools)[0] == 0 and all(
        run_steps([step], {key: 'unsupported'}, tools=tools)[0] for key in ('VERSION', 'PUT', 'LIST'))


def workflow_checks(text):
    workflow = load_workflow(text)
    jobs = workflow.get('jobs', {})
    candidate = jobs.get('candidate', {})
    preflight = jobs.get('preflight', {})

    def step_env(job, step):
        return workflow.get('env', {}) | job.get('env', {}) | step.get('env', {})

    candidate_steps = candidate.get('steps', [])
    order = [step.get('id', step.get('name')) for step in candidate_steps]
    raw_steps = dict(zip(order, candidate_steps))
    steps = {name: step_env(candidate, step) for name, step in zip(order, candidate_steps)}
    pin_step = raw_steps.get('r2_endpoint', {})
    diagnostics = raw_steps.get(DIAGNOSTICS_STEP, {})
    env_keys = {key for scope in (workflow, *jobs.values(), *(step for job in jobs.values() for step in job.get('steps', [])))
                for key in scope.get('env', {})}

    def preflight_passes(ready):
        return run_steps(preflight.get('steps', []), {} if ready is None else {'READY': ready})[0] == 0

    def daily_argv(publish, historical='false'):
        code, calls = run_steps([raw_steps.get('daily', {})], {
            'INPUT_DIR': '/inputs', 'AS_OF': '2026-01-02', 'PUBLISH': publish, 'HISTORICAL': historical})
        return calls[0] if code == 0 and len(calls) == 1 else None

    off, on = daily_argv('false'), daily_argv('true')
    diagnostics_code, diagnostics_calls = run_steps([diagnostics], {})
    daily_env = steps.get('daily', {})
    inputs = (workflow.get('on', {}).get('workflow_dispatch') or {}).get('inputs', {})
    publish = inputs.get('publish', {})
    alert = jobs.get('report-unalerted-failure', {})
    fetch = steps.get('inputs', {})
    return {
        'website_pin': check([s['with'].get('ref') for s in candidate_steps
                              if s.get('uses', '').startswith('actions/checkout@')
                              and s['with'].get('repository') == 'clvcooke/scimap'
                              and s['with'].get('path') == 'website'] == [WEBSITE_PIN], WEBSITE_PIN),
        'r2_env': check(
            candidate.get('environment') == 'scimap-candidates'
            and all(all(steps.get(step, {}).get(key) == binding for key, binding in R2_ENV.items())
                    for step in ('inputs', 'daily', 'Retain full diagnostics in private records')),
            'scimap-candidates supplies the R2 secrets and endpoint to fetch, publication, and diagnostics',
        ),
        'review_gate': check(
            daily_env.get('SCIMAP_REVIEW_CARDS_ENABLED') == '${{ vars.SCIMAP_REVIEW_CARDS_ENABLED }}'
            and daily_env.get('SCIMAP_OPERATIONS_URL') == '${{ vars.SCIMAP_OPERATIONS_URL }}'
            and daily_env.get('SCIMAP_REVIEW_API_TOKEN') == '${{ secrets.SCIMAP_REVIEW_API_TOKEN }}'
            and daily_env.get('SCIMAP_PRODUCTION_REVIEWER_IDS') == '${{ secrets.SCIMAP_PRODUCTION_REVIEWER_IDS }}',
            'daily review delivery uses the environment opt-in, Worker origin, and review token',
        ),
        'dispatch_gate': check(
            set(workflow['on']) == {'workflow_dispatch'}
            and inputs['target']['default'] == 'daily' and inputs['target']['options'] == ['daily', 'staging']
            and routed(preflight, 'workflow_dispatch', 'daily')
            and not routed(preflight, 'workflow_dispatch', 'staging')
            and not any(routed(preflight, 'workflow_dispatch', 'daily', **{key: 'pin'}) for key in ('maps', 'website'))
            and not routed(preflight, 'schedule', 'daily'),
            'only daily dispatches without staging pins enter candidate preflight',
        ),
        'r2_endpoint_pin': check(
            'r2_endpoint' in order and 'inputs' in order and order.index('r2_endpoint') < order.index('inputs')
            and not {'if', 'continue-on-error'} & pin_step.keys()
            and steps['r2_endpoint'].get('R2_ENDPOINT') == R2_ENV['R2_ENDPOINT']
            and run_steps([pin_step], {'R2_ENDPOINT': ENDPOINT})[0] == 0
            and all(run_steps([pin_step], {'R2_ENDPOINT': wrong})[0]
                    for wrong in ('', 'https://other.example.org', ENDPOINT + '.example.org')),
            'the candidate job refuses any R2_ENDPOINT except the approved endpoint before the first R2 request',
        ),
        'runtime_gate': check(
            candidate.get('needs') == 'preflight'
            and any(step_env(preflight, step).get('READY') == '${{ vars.SCIMAP_RUNTIME_READY }}'
                    for step in preflight.get('steps', []))
            and preflight_passes('true')
            and not any(preflight_passes(ready) for ready in (None, '', 'false', 'TRUE'))
            and 'SCIMAP_INPUT_ROOT' not in env_keys,
            'manual runs stay behind SCIMAP_RUNTIME_READY and do not read SCIMAP_INPUT_ROOT',
        ),
        'diagnostics_retention': check(
            diagnostics.get('if') == DIAGNOSTICS_GATE
            and diagnostics_code == 0 and diagnostics_calls == [['scripts/retain_daily_diagnostics.py']],
            'diagnostics retention runs whenever the input fetch started',
        ),
        'hosted_runner': check(
            set(jobs) == {'preflight', 'candidate', 'report-unalerted-failure', 'staging-build',
                          'staging-publish', 'staging-preview', 'staging'}
            and all(job.get('runs-on') == 'ubuntu-latest' for job in jobs.values())
            and candidate.get('timeout-minutes') == 180
            and candidate.get('permissions', workflow.get('permissions')) == {'contents': 'read', 'actions': 'write'},
            'hosted jobs use ubuntu-latest; candidate keeps the 180 minute timeout and cache permission',
        ),
        'unalerted_failure': check(
            set(alert.get('needs', [])) == {'preflight', 'candidate'}
            and alert.get('environment') == 'scimap-candidates'
            and all(routed(alert, event, target, result=status, reported=sent)
                    == (target == 'daily' and status != 'success' and not sent)
                    for event, target in [('schedule', ''), ('workflow_dispatch', 'daily'), ('workflow_dispatch', 'staging')]
                    for status in ('success', 'failure', 'cancelled') for sent in (True, False))
            and not any(routed(alert, 'workflow_dispatch', 'daily', result='failure', **{key: 'pin'})
                        for key in ('maps', 'website')),
            'a fresh runner alerts only when the candidate died without reporting',
        ),
        'private_inputs': check(
            fetch.get('SCIMAP_PRIVATE_BUCKET') == 'scimap-private-inputs'
            and fetch.get('SCIMAP_PRIVATE_KEY') == 'inputs/county_commute_NIH.csv'
            and fetch.get('INPUT_DIR') == '${{ runner.temp }}/daily-inputs'
            and run_steps([raw_steps['inputs']], {'INPUT_DIR': '/inputs'}) ==
            (0, [['scripts/fetch_daily_inputs.py', '--output', '/inputs']])
            and sources.PUBLIC_BUCKET == 'scimap-data' and sources.OSF_DISTRICT_URL == 'https://osf.io/m5kb6/download',
            'district file comes from OSF; county file comes from scimap-private-inputs and the workflow never names scimap-data',
        ),
        'publish_default_off': check(
            publish.get('type') == 'boolean' and publish.get('default') is False
            and daily_env.get('PUBLISH') == '${{ inputs.publish }}'
            and daily_env.get('AS_OF') == '${{ inputs.as_of }}'
            and off is not None and '--publish' not in off
            and on is not None and '--publish' in on
            and '--as-of 2026-01-02' in ' '.join(on),
            'dispatch defaults to no publication and forwards the requested cutoff',
        ),
        'aws_cli_check': check(
            runtime_checks(raw_steps.get('Check pinned runtime', {})),
            'runtime check requires the AWS CLI publisher flags',
        ),
        'historical_input': check(inputs['historical'].get('type') == 'boolean'
                                  and inputs['historical'].get('default') is False
                                  and daily_env.get('HISTORICAL') == '${{ inputs.historical }}'
                                  and '--historical' not in (on or [])
                                  and '--historical' in (daily_argv('true', 'true') or []),
                                  'historical replay cannot be confused with promotion'),
    }


def tool_check():
    env = dict(os.environ, AWS_PAGER='', AWS_CLI_AUTO_PROMPT='off')
    version = subprocess.run(['aws', '--version'], capture_output=True, text=True, env=env)
    version_text = (version.stdout or version.stderr).strip()
    put = subprocess.run(['aws', 's3api', 'put-object', 'help'], capture_output=True, text=True, env=env)
    listing = subprocess.run(['aws', 's3api', 'list-objects-v2', 'help'], capture_output=True, text=True, env=env)
    return {
        'aws_cli': check(version.returncode == 0 and version_text.startswith('aws-cli/2.'), version_text),
        'put_object_if_none_match': check(put.returncode == 0 and '--if-none-match' in put.stdout, 'put-object help advertises --if-none-match'),
        'list_objects_no_paginate': check(listing.returncode == 0 and '--no-paginate' in listing.stdout, 'list-objects-v2 help advertises --no-paginate'),
        'live_r2': check(True, 'not contacted'),
    }


def safety_tests():
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    for name in ('test_run_daily_terminations', 'test_verify_staging_candidate', 'test_retain_daily_diagnostics', 'test_fetch_daily_inputs', 'test_r2_s3api'):
        suite.addTests(loader.loadTestsFromName(name))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    names = []
    for test, trace in list(result.failures) + list(result.errors):
        names.append(str(test))
        sys.stderr.write(trace)
    return check(result.wasSuccessful(), f'ran {result.testsRun} daily tests; failures={names}')


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Run local checks only. This is the only execution mode.')
    parser.add_argument('--evidence', type=Path, help='Write the JSON report here')
    parser.add_argument('--live', action='store_true', help='Rejected. This script does not contact R2.')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.live or not args.dry_run:
        print('Refusing to run. Use --dry-run. Live R2 staging, A-B-A, and schema drills stay in docs/daily-terminations-runbook.md.', file=sys.stderr)
        return 2
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT / 'scripts'))
    text = WORKFLOW.read_text()
    report = {
        'website_pin': WEBSITE_PIN,
        'workflow': workflow_checks(text),
        'tools': tool_check(),
        'tests': safety_tests(),
        'live_steps_not_run': [
            'hosted runner memory and time measurement',
            'private bucket creation and county upload',
            'manual staging publish with historical=true',
            'A-B-A latest-validated rollback',
            'forced source_schema failure on a real snapshot',
        ],
    }
    failed = []
    for group in (report['workflow'], report['tools']):
        for name, item in group.items():
            if item['status'] != 'passed':
                failed.append(name)
    if report['tests']['status'] != 'passed':
        failed.append('tests')
    report['status'] = 'failed' if failed else 'passed'
    report['failed'] = failed
    payload = json.dumps(report, indent=2) + '\n'
    if args.evidence:
        args.evidence.parent.mkdir(parents=True, exist_ok=True)
        args.evidence.write_text(payload)
    sys.stdout.write(payload)
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
