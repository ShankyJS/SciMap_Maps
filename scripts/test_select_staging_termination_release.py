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
import traceback
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import select_staging_termination_release as staging
from test_select_published_termination_release import ENV, FakeOperations, FakeResponse, MANIFEST, REQUEST


ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'
SELECTIONS = 'scimap-staging-selection'
RECEIPTS = 'scimap-staging-receipts'
KEY = 'terminations/staging-release.json'
PUBLIC_URL = 'https://data-staging.scienceimpacts.org/terminations/staging-release.json'
PUBLIC_RELEASES = 'https://data.scienceimpacts.org/terminations/releases'
WORKER = 'https://scimap-release-approval-staging.scimap.workers.dev'


def dispatch_args(path, scimap, output, release='release-B', request=REQUEST, digest=MANIFEST):
    path.write_text(json.dumps({'inputs': {'release_id': release, 'publish_request_id': request,
                                          'expected_manifest_sha256': digest}}))
    return [f'--event={path}', f'--scimap={scimap}', f'--output={output}']


class StagingBoundaryTests(unittest.TestCase):
    def test_production_and_shared_targets_are_rejected_before_s3(self):
        with patch.object(staging, 'aws_s3') as aws:
            for remote in ('r2:scimap-data', 'r2:scimap-staging-selection'):
                for pointer in ('website-release', 'latest-validated'):
                    target = f'{remote}/terminations/{pointer}.json'
                    with self.subTest(target=target), self.assertRaises(ValueError):
                        staging.staging_transport('copyto', 'source', target, '--header-upload',
                                                  'Cache-Control: no-cache', '--header-upload', 'Content-Type: application/json')
            with self.assertRaises(ValueError):
                staging.staging_transport('copyto', 'source', 'r2:scimap-data/terminations/selections/' + 'a' * 32 + '.json')
            aws.assert_not_called()

    def test_staging_writer_has_no_production_credential_or_endpoint_fallback(self):
        env = {'R2_ACCESS_KEY_ID': 'production', 'R2_SECRET_ACCESS_KEY': 'production-secret',
               'R2_ENDPOINT': 'https://production.invalid', 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'executor'}
        with patch.dict(os.environ, env, clear=True), patch('select_published_termination_release.subprocess.run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')) as aws:
            with self.assertRaisesRegex(RuntimeError, 'R2_STAGING_ACCESS_KEY_ID'):
                staging.staging_s3('get-object', '--key', KEY, 'out')
            aws.assert_not_called()
            with patch.dict(os.environ, {'R2_STAGING_ACCESS_KEY_ID': 'staging', 'R2_STAGING_SECRET_ACCESS_KEY': 'stage-secret'}):
                staging.staging_s3('get-object', '--key', KEY, 'out')
            command, child = aws.call_args.args[0], aws.call_args.kwargs['env']
            self.assertEqual(command[command.index('--endpoint-url') + 1], ENDPOINT)
            self.assertEqual(command[command.index('--bucket') + 1], SELECTIONS)
            self.assertEqual(child['AWS_ACCESS_KEY_ID'], 'staging')
            self.assertEqual(child['AWS_MAX_ATTEMPTS'], '1')
            self.assertFalse(set(env) & child.keys())

    def test_public_readback_rejects_shared_urls_and_redirects(self):
        fetch = Mock()
        nonce = 'a' * 32
        with patch.object(staging, 'build_opener') as opener:
            opener.return_value.open.return_value = FakeResponse(200, b'pointer')
            base = 'https://data.scienceimpacts.org/terminations'
            target = f'{base}/staging-release.json?verify={nonce}'
            self.assertEqual(staging.staging_fetch(fetch, 'release-B', target), b'pointer')
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, f'{PUBLIC_URL}?verify={nonce}')
            self.assertEqual(req.get_header('Cache-control'), 'no-cache')
            handler = opener.call_args.args[1]
            self.assertIsNone(handler.redirect_request(None, None, 302, '', {}, base))
            for pointer in ('website-release', 'latest-validated'):
                with self.assertRaises(ValueError):
                    staging.staging_fetch(fetch, 'release-B', f'{base}/{pointer}.json?verify={nonce}')
            fetch.assert_not_called()

    def test_dispatch_cannot_supply_a_pointer_or_bypass_approval(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        mandatory = dispatch_args(event, 'website', 'out')
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            for extra in ('--pointer=website-release', '--pointer=latest-validated', '--legacy-run-id=1', '--apply'):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    staging.parse_args([*mandatory, extra])
            with self.assertRaises(SystemExit):
                staging.parse_args(mandatory[1:])
            event.write_text(json.dumps({'inputs': {'release_id': 'private-release', 'publish_request_id': REQUEST}}))
            with self.assertRaises(SystemExit):
                staging.parse_args(mandatory)
        self.assertNotIn('private-release', stderr.getvalue())
        self.assertNotIn(REQUEST, stderr.getvalue())

    def test_missing_or_invalid_token_names_staging_setting(self):
        event = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'event.json'
        args = staging.parse_args(dispatch_args(event, 'website', 'out'))
        for token in ('', 'two words'):
            with self.subTest(token=token), patch.dict(os.environ, {**ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': token}, clear=True):
                with self.assertRaisesRegex(ValueError, r'needs STAGING_PUBLISH_EXECUTOR_TOKEN$'):
                    staging.run(args)


@unittest.skipUnless(os.environ.get('STAGING_SELECTOR_CHECKOUT'), 'requires the staging workflow website checkout')
class PinnedSelectorTests(unittest.TestCase):
    def setUp(self):
        checkout = os.environ['STAGING_SELECTOR_CHECKOUT']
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
        self.store = {KEY: json.dumps(self.initial).encode()}
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def exercise(self, release='release-B', *, attempt=1, grant=True, receipt_failure=None, writer_failure=None,
                 stale_readback=None, audit_failure=False, results=((200, {'state': 'published'}),), error=None):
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
            if bucket == RECEIPTS:
                self.assertEqual((env['AWS_ACCESS_KEY_ID'], env['AWS_SECRET_ACCESS_KEY']), ('receipt', 'receipt-secret'))
                self.assertEqual(operation, 'get-object')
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
            else:
                self.assertEqual(bucket, SELECTIONS)
                self.assertEqual((env['AWS_ACCESS_KEY_ID'], env['AWS_SECRET_ACCESS_KEY']), ('writer', 'writer-secret'))
                if operation == writer_failure:
                    events.append(('storage failure', operation))
                    return subprocess.CompletedProcess(command, 254, '', '(AccessDenied) private storage detail')
                if operation == 'list-objects-v2':
                    self.assertEqual(flags, ['--prefix', KEY])
                    return subprocess.CompletedProcess(command, 0, json.dumps({'Contents': [{'Key': KEY}]}), '')
                self.assertEqual(flags[0], '--key')
                key = flags[1]
                if operation == 'get-object':
                    self.assertEqual(flags[:2], ['--key', KEY])
                    self.assertEqual(len(flags), 3)
                    body = read_pointer('authenticated') if ('write', key) in events else previous
                    events.append(('read', key))
                    Path(flags[-1]).write_bytes(body)
                else:
                    self.assertEqual(operation, 'put-object')
                    self.assertEqual(flags[2], '--body')
                    self.assertEqual(flags[4:], ['--content-type', 'application/json', *(
                        ['--cache-control', 'no-cache'] if key == KEY else ['--if-none-match', '*'])])
                    if key != KEY:
                        self.assertNotIn(key, self.store)
                    events.append(('write', key))
                    if audit_failure and key == final_key:
                        return subprocess.CompletedProcess(command, 254, '', '(AccessDenied) private audit detail')
                    self.store[key] = Path(flags[3]).read_bytes()
            return subprocess.CompletedProcess(command, 0, '{}', '')

        def manifest(request, timeout):
            self.assertEqual(request.full_url, f'{PUBLIC_RELEASES}/{release}/manifest.json')
            events.append(('manifest',))
            body = self.manifests[release]
            return FakeResponse(200, body + b'\n' if receipt_failure == 'manifest bytes' else body)

        def readback(request, timeout):
            self.assertRegex(request.full_url, re.escape(PUBLIC_URL) + r'\?verify=[0-9a-f]{32}$')
            events.append(('public',))
            return FakeResponse(200, read_pointer('public'))

        stdout, stderr = io.StringIO(), io.StringIO()
        args = staging.parse_args(dispatch_args(self.root / 'event.json', self.checkout, self.root / str(attempt),
                                               release, request_id, digest))
        diagnostic = ''
        with patch.dict(os.environ, {**ENV, 'GITHUB_RUN_ATTEMPT': str(attempt),
                'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token', 'R2_ENDPOINT': 'https://not-staging.invalid',
                'R2_STAGING_ACCESS_KEY_ID': 'writer', 'R2_STAGING_SECRET_ACCESS_KEY': 'writer-secret',
                'R2_STAGING_RECEIPTS_ACCESS_KEY_ID': 'receipt', 'R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY': 'receipt-secret',
        }, clear=True), patch.dict(sys.modules), patch.object(sys, 'path', sys.path.copy()), \
                patch('select_published_termination_release.subprocess.run', side_effect=aws), \
                patch('select_published_termination_release.build_opener') as worker, \
                patch('select_published_termination_release.CALLBACK_RETRY_SECONDS', 0), \
                patch('urllib.request.urlopen', side_effect=manifest), patch.object(staging, 'build_opener') as cdn, \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            worker.return_value.open.side_effect = ops
            cdn.return_value.open.side_effect = readback
            if error:
                with self.assertRaisesRegex(RuntimeError, error) as failure:
                    staging.run(args)
                diagnostic = ''.join(traceback.format_exception(failure.exception))
                if receipt_failure or writer_failure:
                    self.assertEqual(diagnostic, f'RuntimeError: {failure.exception}\n')
            else:
                staging.run(args)
        identity = {'releaseId': release, 'manifestSha256': digest, 'runId': '9001', 'runAttempt': str(attempt)}
        for call in ops.calls:
            self.assertEqual(call.url, f'{WORKER}/v1/publish-requests/{request_id}/{call.call}')
            self.assertEqual(call.auth, 'Bearer staging-token')
            self.assertEqual({key: value for key, value in call.body.items() if key != 'outcome'}, identity)
        public_messages = stdout.getvalue() + stderr.getvalue() + diagnostic
        for private in (release, digest, request_id, 'private_worker_code', 'private_worker_state',
                        'private audit detail', '"previous"', '"selection"'):
            self.assertNotIn(private, public_messages)
        return events, stderr.getvalue()

    def test_a_to_b_to_a_archives_both_previous_pointers_and_verifies_readback(self):
        previous = self.initial
        for attempt, release in enumerate(('release-B', 'release-A'), 1):
            with self.subTest(release=release):
                events, _ = self.exercise(release, attempt=attempt)
                history_key = events[4][1]
                final_key = f'records/selections/staging-release/9001-{attempt}.json'
                self.assertRegex(history_key, r'^terminations/selections/[0-9a-f]{32}\.json$')
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), ('manifest',), ('read', KEY),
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

    def test_receipt_failures_and_different_manifest_bytes_never_write(self):
        for attempt, failure in enumerate(('missing', 'id', 'hash', 'json', 'samples', 'manifest bytes'), 1):
            with self.subTest(failure=failure):
                events, _ = self.exercise(attempt=attempt, receipt_failure=failure,
                                          error='^Could not verify the staging release; check the authorized durable receipt, '
                                                'public manifest, and R2_STAGING_RECEIPTS_ACCESS_KEY_ID / '
                                                'R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY$')
                manifest = [('manifest',)] if failure in ('samples', 'manifest bytes') else []
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), *manifest,
                                          ('callback', 'result', 'failed_before_write')])
                self.assertEqual(self.store, {KEY: json.dumps(self.initial).encode()})

    def test_writer_failures_name_selection_storage_not_the_receipt(self):
        for attempt, operation in enumerate(('list-objects-v2', 'get-object'), 1):
            with self.subTest(operation=operation):
                events, _ = self.exercise(attempt=attempt, writer_failure=operation,
                                          error=f'^Staging selection storage {operation} failed; check '
                                                'scimap-staging-selection access and R2_STAGING_ACCESS_KEY_ID / '
                                                'R2_STAGING_SECRET_ACCESS_KEY$')
                self.assertEqual(events, [('callback', 'execution', None), ('receipt',), ('manifest',),
                                          ('storage failure', operation), ('callback', 'result', 'failed_before_write')])
                self.assertEqual(self.store, {KEY: json.dumps(self.initial).encode()})

    def test_refused_claim_reads_no_receipt_and_writes_no_audit(self):
        events, stderr = self.exercise(grant=False, results=[(409, {'error': 'private_worker_code'})], error='refused')
        self.assertEqual(events, [('callback', 'execution', None), ('callback', 'result', 'failed_before_write')])
        self.assertNotIn('selection record', stderr)
        self.assertEqual(self.store, {KEY: json.dumps(self.initial).encode()})

    def test_same_release_with_stale_request_reason_is_unconfirmed_at_either_readback(self):
        self.exercise()
        for attempt, (boundary, error) in enumerate((
            ('authenticated', 'Object-store pointer differs after write'),
            ('public', 'Public pointer verification failed'),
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

    def test_audit_failure_does_not_replace_readback_failure(self):
        self.exercise()
        events, stderr = self.exercise(attempt=2, stale_readback='public', audit_failure=True,
                                       error='Public pointer verification failed')
        self.assertIn('::warning::Could not retain the private staging audit', stderr)
        self.assertEqual(events.count(('write', KEY)), 1)
        self.assertEqual(events[-2:], [('write', 'records/selections/staging-release/9001-2.json'),
                                       ('callback', 'result', 'unconfirmed')])

    def test_audit_failure_alone_fails_but_reports_the_verified_selection(self):
        events, _ = self.exercise(audit_failure=True, error='^Could not retain the private staging audit:')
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
        self.exercise(results=[(200, {'state': 'private_worker_state'})], error='not confirmed by scimap-operations')
