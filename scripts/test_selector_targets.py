import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import select_published_termination_release as staging
from test_select_published_termination_release import ENV, FakeOperations, FakeResponse, MANIFEST, REQUEST


PRODUCTION_ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'
ENDPOINT = 'https://06044e3b62abc41231b5a29a84ac7061.r2.cloudflarestorage.com'
SELECTIONS = 'scimap-staging-selection'
RECEIPTS = 'scimap-staging-receipts'
KEY = 'terminations/staging-release.json'
PUBLIC_URL = 'https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/terminations/staging-release.json'
PUBLIC_RELEASES = 'https://data.scienceimpacts.org/terminations/releases'
WORKER = 'https://scimap-release-approval-staging.scimap.workers.dev'


def dispatch_args(path, scimap, output, release='release-B', request=REQUEST, digest=MANIFEST):
    path.write_text(json.dumps({'inputs': {'target': 'staging', 'release_id': release, 'publish_request_id': request,
                                          'expected_manifest_sha256': digest, 'pointer': 'default', 'dry_run': 'false'}}))
    return [f'--dispatch-event={path}', f'--scimap={scimap}', f'--output={output}']


class TargetBoundaryTests(unittest.TestCase):
    def test_workflow_resolves_environment_and_secrets_before_entering_protected_job(self):
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'outputs'
        event = output.with_name('event.json')
        env = {'GITHUB_OUTPUT': str(output), 'GITHUB_EVENT_PATH': str(event),
               'GITHUB_REPOSITORY': 'ShankyJS/SciMap_Maps', 'GITHUB_REF': 'refs/heads/main'}
        for target in ('typo', 'staging'):
            event.write_text(json.dumps({'inputs': {'target': target}}))
            with self.subTest(target=target), self.assertRaises(ValueError):
                staging.workflow_config(env)
            self.assertFalse(output.exists())
        for target, environment, prefix, receipts, token, public, endpoint in (
            ('production', 'scimap-candidates', 'R2_', 'R2_', 'PUBLISH_EXECUTOR_TOKEN', 'true', PRODUCTION_ENDPOINT),
            ('staging', 'scimap-staging-publish', 'R2_STAGING_', 'R2_STAGING_RECEIPTS_', 'STAGING_PUBLISH_EXECUTOR_TOKEN', 'false', ENDPOINT),
        ):
            output.write_text('')
            event.write_text(json.dumps({'inputs': {'target': target}}))
            staging.workflow_config({**env, 'GITHUB_REPOSITORY': 'scienceimpacts/SciMap_Maps'})
            config = dict(line.split('=', 1) for line in output.read_text().splitlines())
            self.assertEqual((config['environment'], config['credentials'], config['receipt_credentials'],
                              config['executor_token'], config['public_audit'], config['endpoint']),
                             (environment, prefix, receipts, token, public, endpoint))
        self.assertEqual(staging.ENDPOINT, PRODUCTION_ENDPOINT)
        self.assertIsNone(staging.TARGETS['production'].endpoint)
        self.assertEqual(staging.TARGETS['staging'].endpoint, ENDPOINT)
        self.assertEqual(staging.TARGETS['staging'].public_base, PUBLIC_URL.removesuffix('/staging-release.json'))
        self.assertEqual(staging.TARGETS['staging'].audit_bucket, RECEIPTS)

    def test_workflow_permissions_follow_normalized_dispatch_inputs(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        event, output = root / 'event.json', root / 'outputs'
        env = {'GITHUB_OUTPUT': str(output), 'GITHUB_EVENT_PATH': str(event),
               'GITHUB_REPOSITORY': 'scienceimpacts/SciMap_Maps', 'GITHUB_REF': 'refs/heads/main'}
        cli = [f'--dispatch-event={event}', '--scimap=website', '--output=out']
        for target, legacy, request, parsed, route in (
            ('production', ' 1234 ', ' \t ', ('1234', ''), ('true', 'false')),
            ('production', ' \t ', '', ('', ''), ('false', 'false')),
            ('production', '1234', f' {REQUEST} ', ('1234', REQUEST), ('false', 'true')),
            ('staging', '', REQUEST, ('', REQUEST), ('false', 'true')),
            ('staging', ' 1234 ', ' \t ', (' 1234 ', ' \t '), ('false', 'true')),
        ):
            with self.subTest(target=target, legacy=legacy, request=request):
                event.write_text(json.dumps({'inputs': {'target': target, 'release_id': 'release-A', 'pointer': 'default',
                                                        'legacy_run_id': legacy, 'publish_request_id': request}}))
                output.write_text('')
                staging.workflow_config(env)
                config = dict(line.split('=', 1) for line in output.read_text().splitlines())
                self.assertEqual((config['legacy_receipt'], config['slack_publish']), route)
                args = staging.parse_args(cli)
                self.assertEqual((args.legacy_run_id, args.publish_request_id), parsed)

    def test_production_dispatch_keeps_dry_run_default_and_explicit_apply(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = [f'--dispatch-event={event}', '--scimap=website', '--output=out']
        for inputs, apply in (({}, False), ({'dry_run': 'true'}, False),
                              ({'dry_run': 'false'}, True), ({'dry_run': False}, True)):
            event.write_text(json.dumps({'inputs': {'target': 'production', 'release_id': 'release-A', **inputs}}))
            args = staging.parse_args(cli)
            self.assertEqual(args.target, 'production')
            self.assertEqual(args.apply, apply)
        for inputs in ({'release_id': 'release-A'}, {'target': 'typo', 'release_id': 'release-A'}):
            event.write_text(json.dumps({'inputs': inputs}))
            with self.subTest(inputs=inputs), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                staging.parse_args(cli)

    def test_production_dispatch_preserves_pointer_overrides_and_trims_slack_identity(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = [f'--dispatch-event={event}', '--scimap=website', '--output=out']
        for supplied, selected in (('default', 'website-release'), ('website-release', 'website-release'),
                                   ('latest-validated', 'latest-validated')):
            event.write_text(json.dumps({'inputs': {'target': 'production', 'release_id': 'release-B',
                                                    'pointer': supplied, 'publish_request_id': f' {REQUEST} ',
                                                    'expected_manifest_sha256': f' {MANIFEST} '}}))
            args = staging.parse_args(cli)
            self.assertEqual((args.pointer, args.publish_request_id, args.expected_manifest_sha256),
                             (selected, REQUEST, MANIFEST))

    def test_workflow_dispatch_rejects_manual_flags_even_at_their_defaults(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        for target, cli in (
            ('staging', dispatch_args(event, 'website', 'out')),
            ('production', [f'--dispatch-event={event}', '--scimap=website', '--output=out']),
        ):
            event.write_text(json.dumps({'inputs': {'target': target, 'release_id': 'release-B', 'pointer': 'default',
                                                      'dry_run': 'false', 'publish_request_id': REQUEST,
                                                      'expected_manifest_sha256': MANIFEST}}))
            for flag in ('--release-id=release-B', '--pointer=website-release', '--pointer=latest-validated',
                         '--approved-by=', '--reason=', '--legacy-run-id=', '--publish-request-id=',
                         '--expected-manifest-sha256=', '--apply', '--e='):
                with self.subTest(target=target, flag=flag), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    staging.parse_args([*cli, flag])

    def test_dispatch_event_requires_the_full_flag_for_both_targets(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        args = ['--scimap=website', '--output=out']
        flag = '--dispatch-event'
        for target in ('staging', 'production'):
            event.write_text(json.dumps({'inputs': {'target': target, 'release_id': 'release-B', 'pointer': 'default',
                                                    'publish_request_id': REQUEST, 'expected_manifest_sha256': MANIFEST,
                                                    'dry_run': 'false'}}))
            for option in ([flag, str(event)], [f'{flag}={event}']):
                parsed = staging.parse_args([*option, *args])
                self.assertEqual(parsed.target, target)
                self.assertTrue(parsed.apply)
            for end in range(3, len(flag)):
                for option in ([flag[:end], str(event)], [f'{flag[:end]}={event}']):
                    with self.subTest(target=target, option=option), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        staging.parse_args([*option, *args])

    def test_dispatch_help_lists_only_dispatch_options(self):
        with contextlib.redirect_stdout(io.StringIO()) as stdout, self.assertRaises(SystemExit) as error:
            staging.parse_args(['--dispatch-event', 'event.json', '--help'])
        self.assertEqual(error.exception.code, 0)
        self.assertEqual(set(re.findall(r'--[a-z][a-z-]*', stdout.getvalue())),
                         {'--help', '--dispatch-event', '--scimap', '--output'})

    def test_staging_runs_only_from_a_dispatch_event(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            staging.parse_args(['--target=staging', '--release-id=release-B', '--scimap=website', '--output=out'])
        args = staging.parse_args(['--release-id=release-B', '--scimap=website', '--output=out'])
        self.assertEqual(args.target, 'production')

    def test_unexpected_error_during_staging_handoff_setup_stays_private(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        with patch.object(sys, 'argv', ['selector', *dispatch_args(event, 'website', 'out')]), \
             patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token'}, clear=True), \
             patch.object(staging.alerts, 'raise_on_sigterm'), \
             patch.object(staging, 'build_opener', side_effect=ValueError('private detail')), \
             patch.object(staging, 'aws_s3') as aws, patch.object(staging.PublishHandoff, 'post') as post:
            with self.assertRaises(SystemExit) as error:
                staging.main()
            self.assertEqual(str(error.exception),
                             'Private publish failed. Reconcile the request with the Worker and pointer before retrying.')
            aws.assert_not_called()
            post.assert_not_called()

    def test_production_and_shared_targets_are_rejected_before_s3(self):
        with patch.object(staging, 'aws_s3') as aws:
            for remote in ('r2:scimap-data', 'r2:scimap-staging-selection'):
                for pointer in ('website-release', 'latest-validated'):
                    target = f'{remote}/terminations/{pointer}.json'
                    with self.subTest(target=target), self.assertRaises(ValueError):
                        staging.selector_transport('copyto', 'source', target, '--header-upload', 'Cache-Control: no-cache',
                                                   '--header-upload', 'Content-Type: application/json', target=staging.TARGETS['staging'])
            with self.assertRaises(ValueError):
                staging.selector_transport('copyto', 'source', 'r2:scimap-data/terminations/selections/' + 'a' * 32 + '.json',
                                           target=staging.TARGETS['staging'])
            aws.assert_not_called()

    def test_staging_writer_has_no_production_credential_or_endpoint_fallback(self):
        env = {'R2_ACCESS_KEY_ID': 'production', 'R2_SECRET_ACCESS_KEY': 'production-secret',
               'R2_ENDPOINT': 'https://production.invalid', 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'executor'}
        with patch.dict(os.environ, env, clear=True), patch('select_published_termination_release.subprocess.run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')) as aws:
            def listing():
                staging.selector_transport('lsf', f'r2:{SELECTIONS}/terminations/', '--max-depth', '1', target=staging.TARGETS['staging'])

            with self.assertRaisesRegex(RuntimeError, 'R2_STAGING_ACCESS_KEY_ID'):
                listing()
            aws.assert_not_called()
            with patch.dict(os.environ, {'R2_STAGING_ACCESS_KEY_ID': 'staging', 'R2_STAGING_SECRET_ACCESS_KEY': 'stage-secret'}):
                listing()
            command, child = aws.call_args.args[0], aws.call_args.kwargs['env']
            self.assertEqual(command[command.index('--endpoint-url') + 1], ENDPOINT)
            self.assertEqual(command[command.index('--bucket') + 1], SELECTIONS)
            self.assertEqual(command[12:], ['--prefix', KEY])
            self.assertEqual(child['AWS_ACCESS_KEY_ID'], 'staging')
            self.assertEqual(child['AWS_MAX_ATTEMPTS'], '1')
            self.assertFalse(set(env) & child.keys())

    def test_staging_never_writes_non_pointer_keys_to_the_selection_bucket(self):
        history = 'terminations/selections/' + ('ab' * 16) + '.json'
        env = {'R2_ACCESS_KEY_ID': 'production', 'R2_SECRET_ACCESS_KEY': 'production-secret',
               'R2_ENDPOINT': 'https://production.invalid', 'R2_STAGING_ACCESS_KEY_ID': 'writer',
               'R2_STAGING_SECRET_ACCESS_KEY': 'writer-secret', 'R2_STAGING_RECEIPTS_ACCESS_KEY_ID': 'receipt',
               'R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY': 'receipt-secret'}
        with patch.dict(os.environ, env, clear=True), patch('select_published_termination_release.subprocess.run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')) as aws:
            staging.selector_transport('copyto', 'history.json', f'r2:{SELECTIONS}/{history}', target=staging.TARGETS['staging'])
            staging.selector_transport('copyto', 'pointer.json', f'r2:{SELECTIONS}/{KEY}', '--header-upload', 'Cache-Control: no-cache',
                                       '--header-upload', 'Content-Type: application/json', target=staging.TARGETS['staging'])
            staging.selector_transport('copyto', 'history.json', f'r2:scimap-data/{history}')
        def invoked(index):
            command = aws.call_args_list[index].args[0]
            return command, aws.call_args_list[index].kwargs['env']

        history_command, history_env = invoked(0)
        self.assertEqual(history_command[history_command.index('--bucket') + 1], RECEIPTS)
        self.assertEqual(history_command[history_command.index('--key') + 1], history)
        self.assertEqual(history_command[history_command.index('--endpoint-url') + 1], ENDPOINT)
        self.assertEqual(history_env['AWS_ACCESS_KEY_ID'], 'receipt')
        self.assertIn('--if-none-match', history_command)
        pointer_command, pointer_env = invoked(1)
        self.assertEqual(pointer_command[pointer_command.index('--bucket') + 1], SELECTIONS)
        self.assertEqual(pointer_command[pointer_command.index('--key') + 1], KEY)
        self.assertEqual(pointer_command[pointer_command.index('--endpoint-url') + 1], ENDPOINT)
        self.assertEqual(pointer_env['AWS_ACCESS_KEY_ID'], 'writer')
        self.assertNotIn('production', pointer_env.values())
        production_command, production_env = invoked(2)
        self.assertEqual(production_command[production_command.index('--bucket') + 1], 'scimap-data')
        self.assertEqual(production_command[production_command.index('--key') + 1], history)
        self.assertEqual(production_command[production_command.index('--endpoint-url') + 1], 'https://production.invalid')
        self.assertEqual(production_env['AWS_ACCESS_KEY_ID'], 'production')
        selection_keys = []
        for call in aws.call_args_list:
            command = call.args[0]
            if command[command.index('--bucket') + 1] == SELECTIONS:
                selection_keys.append(command[command.index('--key') + 1])
        self.assertEqual(selection_keys, [KEY])

    def test_public_readback_rejects_shared_urls_and_redirects(self):
        fetch = Mock()
        nonce = 'a' * 32
        with patch.object(staging, 'build_opener') as opener:
            opener.return_value.open.return_value = FakeResponse(200, b'pointer')
            base = 'https://data.scienceimpacts.org/terminations'
            target = f'{base}/staging-release.json?verify={nonce}'
            self.assertEqual(staging.selector_fetch(fetch, staging.TARGETS['staging'], 'release-B', 'staging-release', target), b'pointer')
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, f'{PUBLIC_URL}?verify={nonce}')
            self.assertEqual(req.get_header('Cache-control'), 'no-cache')
            handler = opener.call_args.args[1]
            self.assertIsNone(handler.redirect_request(None, None, 302, '', {}, base))
            for pointer in ('website-release', 'latest-validated'):
                with self.assertRaises(ValueError):
                    staging.selector_fetch(fetch, staging.TARGETS['staging'], 'release-B', 'staging-release',
                                           f'{base}/{pointer}.json?verify={nonce}')
            fetch.assert_not_called()

    def test_slack_dispatch_dry_runs_do_not_contact_the_worker_or_storage(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = dispatch_args(event, 'website', 'out')
        inputs = json.loads(event.read_text())['inputs']
        del inputs['dry_run']
        with patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token'}, clear=True), \
             patch.object(staging, 'aws_s3') as aws, patch.object(staging.PublishHandoff, 'post') as post:
            for target in ('staging', 'production'):
                for dry_run in ({}, *({'dry_run': value} for value in ('true', True, 0, 0.0, '0', 'false ', None))):
                    event.write_text(json.dumps({'inputs': inputs | {'target': target} | dry_run}))
                    with self.subTest(target=target, dry_run=dry_run), self.assertRaisesRegex(
                            staging.PreflightGuidance, 'dry_run=false'):
                        staging.run(staging.parse_args(cli))
            aws.assert_not_called()
            post.assert_not_called()

    def test_staging_dispatch_only_accepts_the_workflow_pointer_default(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = dispatch_args(event, 'website', 'out')
        self.assertEqual(staging.parse_args(cli).pointer, 'staging-release')
        inputs = json.loads(event.read_text())['inputs']
        for pointer in ('staging-release', 'website-release', 'latest-validated', '', ' default '):
            event.write_text(json.dumps({'inputs': inputs | {'pointer': pointer}}))
            with self.subTest(pointer=pointer), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                staging.parse_args(cli)

    def test_staging_dispatch_does_not_trim_slack_identity(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = dispatch_args(event, 'website', 'out')
        inputs = json.loads(event.read_text())['inputs']
        with patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token'}, clear=True), \
             patch.object(staging, 'aws_s3') as aws, patch.object(staging.PublishHandoff, 'post') as post:
            for field in ('publish_request_id', 'expected_manifest_sha256'):
                for value in (f' {inputs[field]}', f'{inputs[field]} '):
                    event.write_text(json.dumps({'inputs': inputs | {field: value}}))
                    with self.subTest(field=field, value=value), self.assertRaisesRegex(staging.PreflightGuidance, field):
                        staging.run(staging.parse_args(cli))
            aws.assert_not_called()
            post.assert_not_called()

    def test_dispatch_cannot_bypass_approval(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        mandatory = dispatch_args(event, 'website', 'out')
        with patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token'}, clear=True), \
             patch.object(staging, 'aws_s3') as aws, patch.object(staging.PublishHandoff, 'post') as post:
            inputs = json.loads(event.read_text())['inputs']
            for overrides in ({'legacy_run_id': '1'}, {'publish_request_id': ''}, {'expected_manifest_sha256': ''}):
                event.write_text(json.dumps({'inputs': inputs | overrides}))
                with self.subTest(overrides=overrides), self.assertRaises(staging.PreflightGuidance):
                    staging.run(staging.parse_args(mandatory))
            args = staging.parse_args(mandatory)
            args.target = 'unknown'
            with self.assertRaisesRegex(ValueError, 'Unknown selector target'):
                staging.run(args)
            aws.assert_not_called()
            post.assert_not_called()

    def test_missing_or_invalid_token_names_staging_setting(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        args = staging.parse_args(dispatch_args(event, 'website', 'out'))
        for token in ('', 'two words'):
            with self.subTest(token=token), patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': token}, clear=True):
                with self.assertRaisesRegex(staging.PreflightGuidance, r'needs STAGING_PUBLISH_EXECUTOR_TOKEN$'):
                    staging.run(args)

    def test_preflight_messages_reach_the_job_without_reconciliation(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        cli = dispatch_args(event, 'website', 'out')
        inputs = json.loads(event.read_text())['inputs']
        env = {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token'}
        private = 'private input'
        cases = (
            ({'dry_run': 'true'}, {}, 'dry_run=false'),
            ({}, {'STAGING_PUBLISH_EXECUTOR_TOKEN': ''}, 'STAGING_PUBLISH_EXECUTOR_TOKEN'),
            ({'publish_request_id': ''}, {}, 'requires a Slack publish request'),
            ({'publish_request_id': private}, {}, 'publish_request_id is not a valid publish request ID'),
            ({'expected_manifest_sha256': ''}, {}, 'expected_manifest_sha256 must be 64 lowercase hex characters'),
            ({'expected_manifest_sha256': private}, {}, 'expected_manifest_sha256 must be 64 lowercase hex characters'),
            ({'release_id': private}, {}, 'Invalid release ID'),
            ({}, {'GITHUB_RUN_ID': private}, 'needs the GitHub run ID and attempt'),
            ({}, {'GITHUB_RUN_ATTEMPT': ''}, 'needs the GitHub run ID and attempt'),
            ({'approved_by': private}, {}, 'takes no legacy_run_id, approved_by or reason'),
            ({'reason': private}, {}, 'takes no legacy_run_id, approved_by or reason'),
            ({'legacy_run_id': '1'}, {}, 'takes no legacy_run_id, approved_by or reason'),
        )
        for overrides, env_overrides, expected in cases:
            event.write_text(json.dumps({'inputs': inputs | overrides}))
            with self.subTest(inputs=overrides, environment=env_overrides), patch.object(sys, 'argv', ['selector', *cli]), \
                 patch.object(staging.alerts, 'raise_on_sigterm'), patch.dict(os.environ, env | env_overrides, clear=True), \
                 patch.object(staging, 'aws_s3') as aws, patch.object(staging.PublishHandoff, 'post') as post:
                with self.assertRaises(SystemExit) as error:
                    staging.main()
                message = str(error.exception)
                self.assertIn(expected, message)
                self.assertNotIn('Reconcile', message)
                self.assertNotIn('Private publish failed', message)
                self.assertNotIn(private, message)
                aws.assert_not_called()
                post.assert_not_called()


@unittest.skipUnless(os.environ.get('TERMINATION_SELECTOR_CHECKOUT'), 'requires the pinned website checkout')
class PinnedSelectorTests(unittest.TestCase):
    def setUp(self):
        checkout = os.environ['TERMINATION_SELECTOR_CHECKOUT']
        self.assertTrue((Path(checkout) / 'scripts/select_termination_release.py').is_file())
        self.checkout = checkout
        self.manifests = {}
        self.receipts = {}
        artifact = {'path': 'data.parquet', 'sha256': 'a' * 64}
        for release, day in [('release-A', '2026-07-01'), ('release-B', '2026-07-08')]:
            manifest = {
                'schema_version': 1, 'release_id': release, 'as_of': day, 'reporting_week': day,
                'validation': {'status': 'passed'}, 'release_validation': {'status': 'passed'},
                'approval_candidate': True, 'code': {repo: {'dirty': False} for repo in ('scimap', 'SciMap_Maps')},
                'institution_points': {'minimum_current_loss_dollars': 0.005, 'requires_positive_current_grant_count': True},
                'artifacts': {'tables': {}, 'downloads': {}, 'institutions': artifact, 'state_totals': artifact},
            }
            body = json.dumps(manifest, indent=2).encode()
            self.manifests[release] = body
            self.receipts[release] = {
                'release_id': release, 'status': 'published', 'public_url': f'{PUBLIC_RELEASES}/{release}',
                'manifest_sha256': hashlib.sha256(body).hexdigest(), 'public_samples': [{**artifact, 'matches': True}],
            }
        self.initial = {'release_id': 'release-A', 'manifest_sha256': self.receipts['release-A']['manifest_sha256']}
        self.production = b'{"release_id":"production-A"}'
        self.selection_puts = []
        self.store = {KEY: json.dumps(self.initial).encode(), 'terminations/website-release.json': self.production}
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def exercise(self, release='release-B', *, attempt=1, grant=True, receipt_failure=None, writer_failure=None,
                 stale_readback=None, public_reply=None, lost_put_response=False, audit_failure=False,
                 truncate_audit=False, results=((200, {'state': 'published'}),), error=None, retained_audit=None):
        events = []
        previous = self.store[KEY]
        upload = self.receipts[release]
        digest = upload['manifest_sha256']
        request_id = f'staging-request-{attempt}'
        ops = FakeOperations(events, execution=[(200, {
            'authorized': True, 'request': {'id': request_id, 'releaseId': release, 'manifestSha256': digest},
        }) if grant else (409, {'error': 'private_worker_code'})], result=results)
        final_key = f'records/selections/staging-release/9001-{attempt}.json'

        def read_pointer(boundary):
            current = self.store[KEY]
            if boundary == stale_readback:
                pointer = json.loads(current)
                prior = json.loads(previous)
                self.assertEqual(pointer['release_id'], prior['release_id'])
                self.assertNotEqual(pointer['reason'], prior['reason'])
                return json.dumps(pointer | {'reason': prior['reason']}).encode()
            return current

        def aws(command, *, env, **kwargs):
            operation, bucket = command[2], command[4]
            self.assertEqual(command[:12], ['aws', 's3api', operation, '--bucket', bucket, '--endpoint-url', ENDPOINT,
                                           '--region', 'auto', '--output', 'json', '--no-cli-pager'])
            flags = command[12:]
            self.assertFalse(any(name.startswith(('R2_', 'RCLONE_')) for name in env))
            self.assertTrue({'STAGING_PUBLISH_EXECUTOR_TOKEN', 'PUBLISH_EXECUTOR_TOKEN'}.isdisjoint(env))
            self.assertEqual(env['AWS_MAX_ATTEMPTS'], '1')
            if bucket == RECEIPTS and operation == 'get-object':
                self.assertEqual((env['AWS_ACCESS_KEY_ID'], env['AWS_SECRET_ACCESS_KEY']), ('receipt', 'receipt-secret'))
                self.assertEqual(flags[:-1], ['--key', f'records/releases/{release}/upload-record.json'])
                events.append(('receipt',))
                if receipt_failure == 'missing':
                    return subprocess.CompletedProcess(command, 254, '', '(NoSuchKey) private detail')
                private_fields = {
                    'id': {'release_id': 'private release'}, 'hash': {'manifest_sha256': 'f' * 64},
                    'samples': {'public_samples': []},
                }
                body = json.dumps(upload | private_fields.get(receipt_failure, {}))
                Path(flags[-1]).write_text('invalid JSON' if receipt_failure == 'json' else body)
                return subprocess.CompletedProcess(command, 0, '{}', '')
            if bucket == RECEIPTS:
                self.assertEqual(operation, 'put-object')
                self.assertEqual((env['AWS_ACCESS_KEY_ID'], env['AWS_SECRET_ACCESS_KEY']), ('receipt', 'receipt-secret'))
            else:
                self.assertEqual(bucket, SELECTIONS)
                self.assertEqual((env['AWS_ACCESS_KEY_ID'], env['AWS_SECRET_ACCESS_KEY']), ('writer', 'writer-secret'))
                if operation == writer_failure:
                    events.append(('storage failure', operation))
                    return subprocess.CompletedProcess(command, 254, '', '(AccessDenied) private storage detail')
                if operation == 'list-objects-v2':
                    events.append(('list', KEY))
                    self.assertEqual(flags, ['--prefix', KEY])
                    return subprocess.CompletedProcess(command, 0, json.dumps({'Contents': [{'Key': KEY}]}), '')
            self.assertEqual(flags[0], '--key')
            key = flags[1]
            if bucket == SELECTIONS and operation == 'get-object':
                self.assertEqual(flags[:2], ['--key', KEY])
                self.assertEqual(len(flags), 3)
                body = read_pointer('authenticated') if ('write', key) in events else previous
                events.append(('read', key))
                Path(flags[-1]).write_bytes(body)
            else:
                self.assertEqual(operation, 'put-object')
                if bucket == SELECTIONS:
                    self.assertEqual(key, KEY)
                    self.selection_puts.append(key)
                else:
                    self.assertRegex(key, r'^(terminations/selections/[0-9a-f]{32}\.json|records/selections/staging-release/[0-9]+-[0-9]+\.json)$')
                self.assertEqual(flags[2], '--body')
                self.assertEqual(flags[4:], ['--content-type', 'application/json', *(
                    ['--cache-control', 'no-cache'] if key == KEY else ['--if-none-match', '*'])])
                if key != KEY:
                    self.assertNotIn(key, self.store)
                events.append(('write', key))
                if audit_failure and key == final_key:
                    return subprocess.CompletedProcess(command, 254, '', '(AccessDenied) private audit detail')
                self.store[key] = Path(flags[3]).read_bytes()
                if lost_put_response and key == KEY:
                    return subprocess.CompletedProcess(command, 254, '', 'Connection reset')
            return subprocess.CompletedProcess(command, 0, '{}', '')

        def manifest(request, timeout):
            self.assertEqual(request.full_url, f'{PUBLIC_RELEASES}/{release}/manifest.json')
            events.append(('manifest',))
            body = self.manifests[release]
            return FakeResponse(200, body + b'\n' if receipt_failure == 'manifest bytes' else body)

        def readback(request, timeout):
            self.assertRegex(request.full_url, re.escape(PUBLIC_URL) + r'\?verify=[0-9a-f]{32}$')
            events.append(('public',))
            if isinstance(public_reply, Exception):
                raise public_reply
            return FakeResponse(200, read_pointer('public') if public_reply is None else public_reply)

        output = self.root / str(attempt)
        write_text = Path.write_text

        def write_record(path, data, *args, **kwargs):
            if truncate_audit and path == output / 'selection-record.json' and json.loads(data)['status'] == 'selected':
                write_text(path, '{"status": "selected"')
                raise OSError('interrupted final audit write')
            return write_text(path, data, *args, **kwargs)

        stdout, stderr = io.StringIO(), io.StringIO()
        argv = ['selector', *dispatch_args(self.root / 'event.json', self.checkout, output, release, request_id, digest)]
        exit_message = ''
        with patch.object(sys, 'argv', argv), patch.object(staging.alerts, 'raise_on_sigterm'), patch.dict(os.environ, {**ENV, 'GITHUB_RUN_ATTEMPT': str(attempt),
                'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token', 'R2_ENDPOINT': 'https://not-staging.invalid',
                'R2_STAGING_ACCESS_KEY_ID': 'writer', 'R2_STAGING_SECRET_ACCESS_KEY': 'writer-secret',
                'R2_STAGING_RECEIPTS_ACCESS_KEY_ID': 'receipt', 'R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY': 'receipt-secret',
        }, clear=True), patch.dict(sys.modules), patch.object(sys, 'path', sys.path.copy()), \
                patch('select_published_termination_release.subprocess.run', side_effect=aws), \
                patch.object(staging, 'build_opener') as opener, \
                patch.object(staging, 'CALLBACK_RETRY_SECONDS', 0), \
                patch('urllib.request.urlopen', side_effect=manifest), patch.object(Path, 'write_text', write_record), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            opener.return_value.open.side_effect = lambda req, timeout: (
                ops(req, timeout) if req.full_url.startswith(WORKER) else readback(req, timeout))
            if error:
                with self.assertRaises(SystemExit) as exit_error:
                    staging.main()
                exit_message = str(exit_error.exception.code)
                self.assertRegex(exit_message, error)
                self.assertIn('Reconcile the request with the Worker and pointer', exit_message)
                if retained_audit is not None:
                    (self.assertIn if retained_audit else self.assertNotIn)('retained private audit', exit_message)
            else:
                staging.main()
        self.assertEqual(self.store['terminations/website-release.json'], self.production)
        identity = {'releaseId': release, 'manifestSha256': digest, 'runId': '9001', 'runAttempt': str(attempt)}
        for call in ops.calls:
            self.assertEqual(call.url, f'{WORKER}/v1/publish-requests/{request_id}/{call.call}')
            self.assertEqual(call.auth, 'Bearer staging-token')
            self.assertEqual({key: value for key, value in call.body.items() if key != 'outcome'}, identity)
        public_messages = stdout.getvalue() + stderr.getvalue() + exit_message
        for private in (release, digest, request_id, 'private_worker_code', 'private_worker_state',
                        'private audit detail', 'private endpoint detail', '"previous"', '"selection"'):
            self.assertNotIn(private, public_messages)
        return events, stderr.getvalue()

    def test_a_to_b_to_a_archives_both_previous_pointers_and_verifies_readback(self):
        previous = self.initial
        for attempt, release in enumerate(('release-B', 'release-A'), 1):
            with self.subTest(release=release):
                events, _ = self.exercise(release, attempt=attempt)
                history_key = events[5][1]
                final_key = f'records/selections/staging-release/9001-{attempt}.json'
                self.assertRegex(history_key, r'^terminations/selections/[0-9a-f]{32}\.json$')
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), ('manifest',), ('list', KEY), ('read', KEY),
                                          ('write', history_key), ('write', KEY), ('read', KEY), ('public',),
                                          ('write', final_key), ('callback', 'result', 'selected')])
                history = json.loads(self.store[history_key])
                final = json.loads(self.store[final_key])
                pointer = json.loads(self.store[KEY])
                self.assertEqual(history, {'status': 'prepared', 'pointer': 'staging-release',
                                           'previous': previous, 'selection': pointer})
                self.assertEqual(final, history | {'status': 'selected'})
                self.assertEqual(pointer['release_id'], release)
                self.assertEqual(pointer['manifest_url'], f'{PUBLIC_RELEASES}/{release}/manifest.json')
                self.assertEqual(pointer['manifest_sha256'], self.receipts[release]['manifest_sha256'])
                self.assertEqual(pointer['approved_by'], 'SCIMaP Slack approval')
                self.assertEqual(pointer['reason'], f'scimap-operations publish request staging-request-{attempt}')
                previous = pointer
        self.assertEqual(self.selection_puts, [KEY, KEY])

    def test_staging_selection_bucket_keeps_history_and_audit_private(self):
        self.exercise()
        self.exercise('release-A', attempt=2)
        self.assertEqual(self.selection_puts, [KEY, KEY])
        private = [key for key in self.store if key not in (KEY, 'terminations/website-release.json')]
        self.assertTrue(any(key.startswith('terminations/selections/') for key in private))
        self.assertTrue(any(key.startswith('records/selections/staging-release/') for key in private))
        self.assertTrue(set(private).isdisjoint(self.selection_puts))

    def test_receipt_failures_and_different_manifest_bytes_never_write(self):
        receipt_error = ('^Could not verify the release; check the authorized durable receipt in scimap-staging-receipts, '
                         'the public manifest, and R2_STAGING_RECEIPTS_ACCESS_KEY_ID')
        for attempt, failure in enumerate(('missing', 'id', 'hash', 'json', 'samples', 'manifest bytes'), 1):
            with self.subTest(failure=failure):
                events, _ = self.exercise(attempt=attempt, receipt_failure=failure, error=receipt_error)
                manifest = [('manifest',)] if failure in ('samples', 'manifest bytes') else []
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), *manifest,
                                          ('callback', 'result', 'failed_before_write')])
                self.assertEqual(json.loads(self.store[KEY]), self.initial)

    def test_writer_failures_name_selection_storage_not_the_receipt(self):
        for attempt, operation in enumerate(('list-objects-v2', 'get-object'), 1):
            with self.subTest(operation=operation):
                events, _ = self.exercise(attempt=attempt, writer_failure=operation,
                                          error=f'^Selection storage {operation} failed; check scimap-staging-selection '
                                                'access and R2_STAGING_ACCESS_KEY_ID')
                listing = [('list', KEY)] if operation == 'get-object' else []
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), ('manifest',), *listing,
                                          ('storage failure', operation), ('callback', 'result', 'failed_before_write')])
                self.assertEqual(json.loads(self.store[KEY]), self.initial)

    def test_refused_claim_reads_no_private_storage_and_writes_nothing(self):
        events, stderr = self.exercise(grant=False, results=[(409, {'error': 'private_worker_code'})], error='refused',
                                       retained_audit=False)
        self.assertEqual(events, [('callback', 'execution', None), ('callback', 'result', 'failed_before_write')])
        self.assertEqual(json.loads(self.store[KEY]), self.initial)
        self.assertIn('reconcile the request with the Worker and pointer', stderr)
        self.assertNotIn('selection record', stderr)
        self.assertNotIn('retained private audit', stderr)

    def test_lost_pointer_put_response_is_not_retried(self):
        events, _ = self.exercise(lost_put_response=True, error='^Selection storage put-object failed')
        self.assertEqual(events.count(('write', KEY)), 1)
        self.assertEqual(events[-1], ('callback', 'result', 'unconfirmed'))
        self.assertEqual(json.loads(self.store[KEY])['release_id'], 'release-B')
        self.assertEqual(json.loads(self.store['records/selections/staging-release/9001-1.json'])['status'], 'unconfirmed')

    def test_same_release_with_stale_request_reason_is_unconfirmed_at_either_readback(self):
        self.exercise()
        for attempt, (boundary, error) in enumerate((
            ('authenticated', '^Authenticated R2 pointer differs after write'),
            ('public', '^Public pointer verification failed'),
        ), 2):
            with self.subTest(boundary=boundary):
                events, _ = self.exercise(attempt=attempt, stale_readback=boundary, error=error)
                self.assertEqual(events.count(('write', KEY)), 1)
                after_put = events[events.index(('write', KEY)) + 1:]
                key = f'records/selections/staging-release/9001-{attempt}.json'
                public = [('public',)] if boundary == 'public' else []
                self.assertEqual(after_put, [('read', KEY), *public, ('write', key),
                                             ('callback', 'result', 'unconfirmed')])
                self.assertEqual(json.loads(self.store[key])['status'], 'unconfirmed')

    def test_public_fetch_failure_is_sanitized_and_reports_unconfirmed_without_retry(self):
        replies = (HTTPError(PUBLIC_URL, 503, 'private endpoint detail', {}, None),
                   TimeoutError('private endpoint detail'), b'x' * 65537)
        for attempt, reply in enumerate(replies, 1):
            with self.subTest(attempt=attempt):
                events, _ = self.exercise(attempt=attempt, public_reply=reply,
                                          error='^Could not fetch the public pointer after write', retained_audit=True)
                self.assertEqual(events.count(('write', KEY)), 1)
                key = f'records/selections/staging-release/9001-{attempt}.json'
                self.assertEqual(events[events.index(('write', KEY)) + 1:], [
                    ('read', KEY), ('public',), ('write', key), ('callback', 'result', 'unconfirmed')])
                self.assertEqual(json.loads(self.store[key])['status'], 'unconfirmed')

    def test_audit_failure_does_not_replace_readback_failure(self):
        self.exercise()
        events, stderr = self.exercise(attempt=2, stale_readback='public', audit_failure=True,
                                       error='^Public pointer verification failed', retained_audit=False)
        self.assertIn('::warning::Could not retain the selection audit in R2', stderr)
        self.assertEqual(events.count(('write', KEY)), 1)
        self.assertEqual(events[-2:], [('write', 'records/selections/staging-release/9001-2.json'),
                                       ('callback', 'result', 'unconfirmed')])

    def test_staging_truncated_record_is_retained_and_reported_unconfirmed(self):
        events, _ = self.exercise(truncate_audit=True, error='^Private publish failed', retained_audit=True)
        key = 'records/selections/staging-release/9001-1.json'
        self.assertEqual(self.store[key], b'{"status": "selected"')
        self.assertEqual(events[-2:], [('write', key), ('callback', 'result', 'unconfirmed')])

    def test_audit_failure_alone_fails_but_reports_the_verified_selection(self):
        events, _ = self.exercise(audit_failure=True, error='^Could not retain the private audit in scimap-staging-receipts')
        self.assertEqual(events[-1], ('callback', 'result', 'selected'))

    def test_result_retries_on_503_without_reading_the_stalled_body_or_rewriting(self):
        class StalledBody(io.BytesIO):
            def read(self, *args):
                raise TimeoutError('stalled Worker error body')

        body = StalledBody()
        unavailable = HTTPError(WORKER, 503, 'Service Unavailable', {}, body)
        events, _ = self.exercise(results=[unavailable, (200, {'state': 'published'})])
        self.assertTrue(body.closed)
        self.assertEqual(events.count(('write', KEY)), 1)
        self.assertEqual(events[-2:], [('callback', 'result', 'selected')] * 2)

    def test_selected_is_not_success_without_worker_confirmation(self):
        _, stderr = self.exercise(results=[(200, {'state': 'private_worker_state'})], error='^Private publish failed',
                                 retained_audit=True)
        self.assertIn('not confirmed by scimap-operations', stderr)
        self.assertIn('retained private audit', stderr)
