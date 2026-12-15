#!/usr/bin/env python3
"""Dry-run acceptance checks for the daily termination publisher.

This command never contacts R2, Slack, or GitHub. Live staging, A-B-A pointer
rollback, and the runner schema-failure drill are checklists in
docs/daily-terminations-runbook.md. They stay unrun until an operator executes
them outside this script.
"""
import argparse
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import fetch_daily_inputs

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'daily-terminations.yml'
WEBSITE_PIN = '9c138a1c69db053a6492606fb70d1b43191a5cbb'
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


def run_steps(steps, env, *, private_log=None, tools=None):
    """Run workflow steps as Actions would, with python3 stubbed. Returns (exit code, recorded python3 argv lists)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        stub = tmp / 'bin' / 'python3'
        stub.parent.mkdir()
        scripts = {'python3': ''} | (tools or {})
        scripts['python3'] += '\nprintf \'%s\\0\' "$@" > "$STUB_ARGV.$$"\n'
        if private_log:
            scripts['python3'] += 'echo private-output\necho private-error >&2\n'
        for name, body in scripts.items():
            tool = stub.parent / name
            tool.write_text('#!/bin/sh\n' + body)
            tool.chmod(0o755)
        base = {'PATH': f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}", 'STUB_ARGV': str(tmp / 'argv'),
                'RUNNER_TEMP': str(tmp), 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1'}
        code = 0
        for step in steps:
            shell = (['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c'] if step.get('shell') == 'bash'
                     else ['bash', '-e', '-c'])
            with tempfile.TemporaryFile() as public:
                code = subprocess.run([*shell, step.get('run', '')], cwd=tmp, env=base | env,
                                      stdin=subprocess.DEVNULL, stdout=public, stderr=subprocess.STDOUT).returncode
                if private_log:
                    public.seek(0)
                    output = public.read()
                    if b'private-output' in output or b'private-error' in output:
                        raise AssertionError('Private diagnostics reached the public log')
            if code:
                break
        if private_log and (tmp / private_log).read_text().splitlines() != ['private-output', 'private-error']:
            raise AssertionError('Private command output was not captured')
        calls = [path.read_text().split('\0')[:-1] for path in sorted(tmp.glob('argv.*'))]
    return code, calls


def aws_gate(step):
    tools = {'Rscript': 'exit 0', 'tippecanoe': 'echo tippecanoe v2.79.0', 'aws': '''
case "$*" in
    --version) echo "$VERSION" ;;
    's3api put-object help') echo "$PUT" ;;
    's3api list-objects-v2 help') echo "$LIST" ;;
    *) exit 1 ;;
esac
'''}
    capabilities = {'VERSION': 'aws-cli/2.40.0', 'PUT': '--if-none-match', 'LIST': '--no-paginate'}
    return (not {'if', 'continue-on-error'} & step.keys()
            and run_steps([step], capabilities, tools=tools)[0] == 0
            and all(run_steps([step], capabilities | missing, tools=tools)[0] != 0
                    for missing in ({'VERSION': 'aws-cli/1.0'}, {'PUT': ''}, {'LIST': ''})))


def private_inputs(step, env):
    if {'if', 'continue-on-error'} & step.keys():
        return False
    requests = []

    def district(request, timeout):
        requests.append(request.full_url)
        return io.BytesIO(b'district')

    def county(command, **kwargs):
        requests.append(command[1:7])
        Path(command[-1]).write_bytes(b'county')
        return subprocess.CompletedProcess(command, 0)

    with tempfile.TemporaryDirectory() as tmp:
        settings = dict(env, INPUT_DIR=tmp, R2_ENDPOINT=ENDPOINT)
        code, calls = run_steps([step], settings, tools={'python3': 'env > "$INPUT_DIR/env"'})
        if code or calls != [['scripts/fetch_daily_inputs.py', '--output', tmp]]:
            return False
        effective = dict(line.split('=', 1) for line in (Path(tmp) / 'env').read_text().splitlines())
        lock = Path(tmp) / 'lock.csv'
        lock.write_text('Input,Bytes,SHA256\n'
                        f'home_119_workTR.csv,8,{sha256(b"district").hexdigest()}\n'
                        f'county_commute_NIH.csv,6,{sha256(b"county").hexdigest()}\n')
        with patch.dict(os.environ, effective, clear=True):
            args = fetch_daily_inputs.parse_args(calls[0][1:])
            try:
                fetch_daily_inputs.fetch(args.output, lock, args.bucket, args.key, args.district_url, district, county)
            except RuntimeError:
                return False
        return requests == ['https://osf.io/m5kb6/download', ['s3api', 'get-object', '--bucket',
                            'scimap-private-inputs', '--key', 'inputs/county_commute_NIH.csv']]


def fallback_alert(step, env):
    if ('if' in step or env.get('SCIMAP_ALERT_WEBHOOK_URL') != '${{ secrets.SCIMAP_ALERT_WEBHOOK_URL }}'
            or env.get('CANDIDATE_RESULT') != '${{ needs.candidate.result }}'
            or env.get('PREFLIGHT_RESULT') != '${{ needs.preflight.result }}'):
        return False
    webhook = 'https://hooks.slack.com/offline'
    transport = '''
message=$("$PYTHON" -c '
import alerts, sys
from unittest.mock import patch
with patch.object(alerts, "send", return_value=True) as send:
    exec(sys.stdin.read())
send.assert_called_once()
url, text = send.call_args.args
assert url == alerts.webhook_from_env()
print(text)
') || exit 1
set -- "$message"
'''
    for candidate, preflight, expected in (('failure', 'success', 'ended early'),
                                           ('cancelled', 'success', 'was cancelled'),
                                           ('skipped', 'failure', 'setting up the run')):
        code, calls = run_steps([step], {
            'PYTHON': sys.executable, 'PYTHONPATH': str(ROOT / 'scripts'), 'SCIMAP_ALERT_WEBHOOK_URL': webhook,
            'CANDIDATE_RESULT': candidate, 'PREFLIGHT_RESULT': preflight,
        }, tools={'python3': transport})
        if code or len(calls) != 1 or len(calls[0]) != 1 or expected not in calls[0][0] or 'Hold publication' not in calls[0][0]:
            return False
    return True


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
    replay = daily_argv('true', 'true')
    diagnostics_code, diagnostics_calls = run_steps([diagnostics], {})
    daily_env = steps.get('daily', {})
    inputs = (workflow.get('on', {}).get('workflow_dispatch') or {}).get('inputs', {})
    publish = inputs.get('publish', {})
    alert = jobs.get('report-unalerted-failure', {})
    website = [step for step in candidate_steps if step.get('with', {}).get('path') == 'website']
    runtime = 'Check pinned runtime'
    return {
        'website_pin': check(
            len(website) == 1 and website[0].get('uses', '').partition('@')[0] == 'actions/checkout'
            and not {'if', 'continue-on-error'} & website[0].keys()
            and website[0]['with'].get('repository') == 'clvcooke/scimap'
            and website[0]['with'].get('ref') == WEBSITE_PIN, WEBSITE_PIN),
        'r2_env': check(
            candidate.get('environment') == 'scimap-candidates'
            and all(all(steps.get(step, {}).get(key) == binding for key, binding in R2_ENV.items())
                    for step in ('inputs', 'daily', 'Retain full diagnostics in private records')),
            'scimap-candidates supplies the R2 secrets and endpoint to fetch, publication, and diagnostics',
        ),
        'review_gate': check(
            daily_env.get('SCIMAP_REVIEW_CARDS_ENABLED') == '${{ vars.SCIMAP_REVIEW_CARDS_ENABLED }}'
            and daily_env.get('SCIMAP_OPERATIONS_URL') == '${{ vars.SCIMAP_OPERATIONS_URL }}'
            and daily_env.get('SCIMAP_REVIEW_API_TOKEN') == '${{ secrets.SCIMAP_REVIEW_API_TOKEN }}',
            'daily review delivery uses the environment opt-in, Worker origin, and review token',
        ),
        'schedule_gate': check(
            preflight.get('if') == "github.event_name == 'workflow_dispatch' || vars.SCIMAP_DAILY_ENABLED == 'true'",
            'schedule stays behind SCIMAP_DAILY_ENABLED',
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
            set(jobs) == {'preflight', 'candidate', 'report-unalerted-failure'}
            and all(job.get('runs-on') == 'ubuntu-latest' for job in jobs.values())
            and candidate.get('timeout-minutes') == 180
            and candidate.get('permissions', workflow.get('permissions', {})).get('actions') == 'write',
            'hosted jobs use ubuntu-latest; candidate keeps the 180 minute timeout and cache permission',
        ),
        'unalerted_failure': check(
            set(alert.get('needs', [])) == {'preflight', 'candidate'}
            and alert.get('if') == "(failure() || cancelled()) && needs.candidate.outputs.slack_reported != 'true'"
            and candidate.get('outputs', {}).get('slack_reported') == '${{ steps.daily.outputs.slack_reported || steps.early_alert.outputs.slack_reported }}'
            and any(fallback_alert(step, step_env(alert, step)) for step in alert.get('steps', [])),
            'a fresh runner alerts only when the candidate died without reporting',
        ),
        'private_inputs': check(
            'inputs' in order and 'daily' in order and order.index('inputs') < order.index('daily')
            and steps['inputs'].get('INPUT_DIR') == daily_env.get('INPUT_DIR') == '${{ runner.temp }}/daily-inputs'
            and private_inputs(raw_steps['inputs'], steps['inputs']),
            'district file comes from OSF; county file comes from scimap-private-inputs',
        ),
        'publish_default_off': check(
            publish.get('type') == 'boolean' and publish.get('default') is False
            and daily_env.get('PUBLISH') == "${{ github.event_name == 'schedule' || inputs.publish }}"
            and off is not None and '--publish' not in off
            and on is not None and '--publish' in on,
            'manual publish defaults to false and omits --publish; scheduled runs publish',
        ),
        'aws_cli_check': check(
            runtime in order and 'inputs' in order and order.index(runtime) < order.index('inputs')
            and aws_gate(raw_steps[runtime]),
            'runtime check requires the AWS CLI publisher flags',
        ),
        'historical_input': check(
            inputs.get('historical', {}).get('type') == 'boolean'
            and inputs['historical'].get('default') is False
            and daily_env.get('HISTORICAL') == '${{ inputs.historical }}'
            and on is not None and '--historical' not in on
            and replay is not None and '--publish' in replay and '--historical' in replay,
            'historical publication passes the no-selection flag',
        ),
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
    for name in ('test_run_daily_terminations', 'test_retain_daily_diagnostics', 'test_fetch_daily_inputs', 'test_r2_s3api'):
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
