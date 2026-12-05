import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import select_staging_termination_release as staging
from test_select_published_termination_release import ENV, FakeOperations, FakeResponse, GRANT, MANIFEST, REQUEST, TOKEN


class StagingBoundaryTests(unittest.TestCase):
    def test_production_and_shared_targets_are_rejected_before_claim_or_s3(self):
        claim = Mock()
        with patch.object(staging, 'aws_s3') as aws:
            for remote in ('r2:scimap-data', staging.REMOTE):
                for pointer in ('website-release', 'latest-validated'):
                    target = f'{remote}/terminations/{pointer}.json'
                    with self.subTest(target=target), self.assertRaises(ValueError):
                        staging.staging_transport(claim, 'copyto', 'source', target, *staging.HEADERS)
            with self.assertRaises(ValueError):
                staging.staging_transport(claim, 'copyto', 'source', 'r2:scimap-data/terminations/selections/' + 'a' * 32 + '.json')
            aws.assert_not_called()
        claim.assert_not_called()

    def test_staging_writer_has_no_production_credential_or_endpoint_fallback(self):
        env = {'R2_ACCESS_KEY_ID': 'production', 'R2_SECRET_ACCESS_KEY': 'production-secret',
               'R2_ENDPOINT': 'https://production.invalid', 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'executor'}
        with patch.dict(os.environ, env, clear=True), patch('select_published_termination_release.subprocess.run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')) as aws:
            with self.assertRaisesRegex(RuntimeError, 'R2_STAGING_ACCESS_KEY_ID'):
                staging.staging_s3('get-object', '--key', staging.KEY, 'out')
            aws.assert_not_called()
            with patch.dict(os.environ, {'R2_STAGING_ACCESS_KEY_ID': 'staging', 'R2_STAGING_SECRET_ACCESS_KEY': 'stage-secret'}):
                staging.staging_s3('get-object', '--key', staging.KEY, 'out')
            command, child = aws.call_args.args[0], aws.call_args.kwargs['env']
            self.assertEqual(command[command.index('--endpoint-url') + 1], staging.R2_ENDPOINT)
            self.assertEqual(child['AWS_ACCESS_KEY_ID'], 'staging')
            self.assertEqual(child['AWS_MAX_ATTEMPTS'], '1')
            self.assertFalse(set(env) & child.keys())

    def test_public_readback_only_goes_to_staging_and_does_not_follow_redirects(self):
        fetch = Mock(return_value=b'manifest')
        nonce = 'a' * 32
        with patch.object(staging, 'build_opener') as opener:
            opener.return_value.open.return_value = FakeResponse(200, b'pointer')
            target = f'{staging.PUBLIC_RELEASE_BASE}/staging-release.json?verify={nonce}'
            self.assertEqual(staging.staging_fetch(fetch, 'release-B', target), b'pointer')
            req = opener.return_value.open.call_args.args[0]
            self.assertEqual(req.full_url, f'{staging.PUBLIC_URL}?verify={nonce}')
            self.assertEqual(req.get_header('Cache-control'), 'no-cache')
            handler = opener.call_args.args[1]
            self.assertIsNone(handler.redirect_request(None, None, 302, '', {}, 'https://data.scienceimpacts.org'))
            for pointer in ('website-release', 'latest-validated'):
                with self.assertRaises(ValueError):
                    staging.staging_fetch(fetch, 'release-B', f'{staging.PUBLIC_RELEASE_BASE}/{pointer}.json?verify={nonce}')
            fetch.assert_not_called()
            url = f'{staging.PUBLIC_RELEASE_BASE}/releases/release-B/manifest.json'
            self.assertEqual(staging.staging_fetch(fetch, 'release-B', url), b'manifest')
            fetch.assert_called_once_with(url)

    def test_dispatch_cannot_supply_a_pointer_or_bypass_approval(self):
        mandatory = ['--release-id=release-B', '--scimap=website', '--output=out',
                     f'--publish-request-id={REQUEST}', f'--expected-manifest-sha256={MANIFEST}']
        with contextlib.redirect_stderr(io.StringIO()):
            for extra in ('--pointer=website-release', '--pointer=latest-validated', '--legacy-run-id=1', '--apply'):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    staging.parse_args([*mandatory, extra])
            with self.assertRaises(SystemExit):
                staging.parse_args(mandatory[:-1])


class StagingRunTests(unittest.TestCase):
    def exercise(self, *, receipt_hash=MANIFEST, grant=(200, GRANT), readback_ok=True, result='published', error=None):
        events = []
        ops = FakeOperations(events, execution=[grant], result=[(200, {'state': result})])
        real_handoff = staging.PublishHandoff
        store = {}

        def s3(operation, bucket, *flags, credential_prefix, endpoint):
            self.assertEqual(endpoint, staging.R2_ENDPOINT)
            if bucket == 'scimap-private-inputs':
                self.assertEqual((operation, credential_prefix), ('get-object', 'R2_RECEIPTS_'))
                self.assertEqual(flags[:2], ('--key', 'records/releases/release-B/upload-record.json'))
                flags[-1].write_text(json.dumps({'release_id': 'release-B', 'manifest_sha256': receipt_hash}))
            else:
                self.assertEqual((bucket, credential_prefix), (staging.BUCKET, 'R2_STAGING_'))
                if operation == 'put-object':
                    events.append(('write', bucket, flags[1]))
                    store[flags[1]] = flags[3].read_text()
                elif operation == 'get-object':
                    flags[-1].write_text(store[flags[1]])
                elif operation == 'list-objects-v2':
                    return json.dumps({'Contents': [{'Key': key} for key in store]})
                else:
                    self.fail(f'unexpected operation {operation}')
            return '{}'

        def select(args):
            self.assertEqual((args.pointer, args.remote, args.apply), (staging.POINTER, staging.REMOTE, True))
            self.assertEqual(args.approved_by, 'SCIMaP Slack approval')
            self.assertEqual(args.reason, f'scimap-operations publish request {REQUEST}')
            self.assertEqual(selector.remote('lsf', f'{args.remote}/terminations/', '--max-depth', '1'), '')
            args.record.write_text('{"status":"prepared"}')
            selector.remote('copyto', args.record, f'{args.remote}/terminations/selections/' + 'a' * 32 + '.json')
            args.record.write_text('{"status":"write_started"}')
            pointer = args.record.with_name('pointer.json')
            pointer.write_text(json.dumps({'reason': args.reason}))
            target = f'{args.remote}/terminations/{args.pointer}.json'
            selector.remote('copyto', pointer, target, *staging.HEADERS)
            self.assertEqual(selector.remote('cat', target), pointer.read_text())
            url = f'{staging.PUBLIC_RELEASE_BASE}/{args.pointer}.json?verify=' + 'a' * 32
            if selector.fetch(url) != pointer.read_bytes():
                args.record.write_text('{"status":"unconfirmed"}')
                raise RuntimeError('Public pointer verification failed')
            args.record.write_text('{"status":"selected"}')

        selector = SimpleNamespace(select=select, fetch=Mock())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                **ENV, 'STAGING_PUBLISH_EXECUTOR_TOKEN': 'staging-token', 'R2_ENDPOINT': 'https://not-staging.invalid',
        }, clear=True), patch.dict(sys.modules, {'select_termination_release': selector}), \
                patch.object(sys, 'path', sys.path.copy()), patch.object(staging, 'aws_s3', side_effect=s3), \
                patch.object(staging, 'build_opener') as opener, patch.object(staging, 'PublishHandoff', side_effect=(
                    lambda *args: real_handoff(*args, opener=ops, sleep=lambda _: None))), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            opener.return_value.open.side_effect = lambda *a, **k: FakeResponse(
                200, store[staging.KEY].encode() if readback_ok else b'{}')
            args = staging.parse_args(['--release-id=release-B', f'--scimap={tmp}', f'--output={tmp}/audit',
                                       f'--publish-request-id={REQUEST}', f'--expected-manifest-sha256={MANIFEST}'])
            if error:
                with self.assertRaisesRegex(Exception, error):
                    staging.run(args)
            else:
                staging.run(args)
        for call in ops.calls:
            self.assertTrue(call.url.startswith(staging.OPERATIONS_ORIGIN + '/'))
            self.assertEqual(call.auth, 'Bearer staging-token')
            self.assertNotIn(TOKEN, call.auth)
            self.assertEqual({k: call.body[k] for k in ('runId', 'runAttempt')}, {'runId': '9001', 'runAttempt': '1'})
        return events

    def test_exact_claim_before_writes_and_result_after_readback(self):
        self.assertEqual(self.exercise(), [
            ('callback', 'execution', None),
            ('write', staging.BUCKET, 'terminations/selections/' + 'a' * 32 + '.json'),
            ('write', staging.BUCKET, 'terminations/staging-release.json'),
            ('write', staging.BUCKET, 'records/selections/staging-release/9001-1.json'),
            ('callback', 'result', 'selected'),
        ])

    def test_hash_mismatch_or_refused_lease_never_puts_even_an_audit(self):
        self.assertEqual(self.exercise(receipt_hash='b' * 64, error='does not match'),
                         [('callback', 'result', 'failed_before_write')])
        self.assertEqual(self.exercise(grant=(409, {'error': 'already_claimed'}), error='refused'),
                         [('callback', 'execution', None), ('callback', 'result', 'failed_before_write')])

    def test_readback_disagreement_reports_unconfirmed_without_a_second_put(self):
        events = self.exercise(readback_ok=False, result='unknown', error='Public pointer verification failed')
        self.assertEqual(events.count(('write', staging.BUCKET, staging.KEY)), 1)
        self.assertEqual(events[-1], ('callback', 'result', 'unconfirmed'))
        self.exercise(result='unknown', error='not confirmed by scimap-operations')
