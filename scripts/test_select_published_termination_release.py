from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import select_published_termination_release as selection

# The approved production endpoint recorded in docs/daily-terminations-runbook.md.
PRODUCTION_ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'

class SelectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.receipt = self.root / 'upload-record.json'
        self.receipt.write_text('{"release_id":"release-B","status":"published"}')
        self.args = selection.parse_args(['--release-id=release-B', f'--scimap={self.root}',
                                          f'--output={self.root / "audit"}', '--approved-by=Operator', '--reason=Review'])

    def test_receipts_use_an_exact_private_key(self):
        credentials = {'R2_ACCESS_KEY_ID': 'writer', 'R2_SECRET_ACCESS_KEY': 'writer-secret',
                       'R2_RECEIPTS_ACCESS_KEY_ID': 'reader', 'R2_RECEIPTS_SECRET_ACCESS_KEY': 'reader-secret',
                       'R2_ENDPOINT': PRODUCTION_ENDPOINT}
        with patch.dict(os.environ, credentials, clear=True), patch.object(selection.subprocess, 'run',
                return_value=subprocess.CompletedProcess([], 0, '{}', '')) as aws:
            self.assertEqual(selection.receipt_for('release-B', '1234', self.root), self.receipt)
            command, child = aws.call_args.args[0], aws.call_args.kwargs['env']
            self.assertEqual(command[2:5], ['get-object', '--bucket', 'scimap-private-inputs'])
            self.assertEqual(command[-3:], ['--key', 'records/releases/release-B/upload-record.json', str(self.receipt)])
            self.assertEqual((child['AWS_ACCESS_KEY_ID'], child['AWS_SECRET_ACCESS_KEY']), ('reader', 'reader-secret'))
            with self.assertRaisesRegex(ValueError, 'does not match'):
                selection.receipt_for('other', '', self.root)
            with self.assertRaisesRegex(ValueError, 'Invalid release ID'):
                selection.receipt_for('../release-B', '', self.root)
            del os.environ['R2_RECEIPTS_ACCESS_KEY_ID']
            aws.reset_mock()
            with self.assertRaisesRegex(RuntimeError, 'R2_RECEIPTS_ACCESS_KEY_ID'):
                selection.receipt_for('release-B', '1234', self.root)
            aws.assert_not_called()

    def test_legacy_download_is_only_used_for_a_missing_receipt(self):
        def download(command, **kwargs):
            folder = Path(command[-1]) / 'termination-1234-1'
            folder.mkdir(parents=True)
            (folder / 'upload-record.json').write_bytes(self.receipt.read_bytes())

        with patch.dict(os.environ, {'GITHUB_REPOSITORY': 'owner/repo', 'R2_SECRET_ACCESS_KEY': 'secret'}), \
             patch.object(selection, 'aws_s3', side_effect=selection.MissingObject('missing')), \
             patch.object(selection.subprocess, 'run', side_effect=download) as gh:
            path = selection.receipt_for('release-B', '1234', self.root)
            self.assertEqual(path.parent.name, 'termination-1234-1')
            self.assertEqual(gh.call_args.args[0][0:9],
                             ['gh', 'run', 'download', '1234', '--repo', 'owner/repo', '--pattern', 'termination-1234-*', '--dir'])
            self.assertNotIn('R2_SECRET_ACCESS_KEY', gh.call_args.kwargs['env'])
        with patch.object(selection, 'aws_s3', side_effect=RuntimeError('forbidden')), \
             patch.object(selection.subprocess, 'run') as gh:
            with self.assertRaisesRegex(RuntimeError, 'forbidden'):
                selection.receipt_for('release-B', '1234', self.root)
            gh.assert_not_called()

    def test_missing_default_endpoint_names_production_settings(self):
        with patch.dict(os.environ, {'R2_ACCESS_KEY_ID': 'access', 'R2_SECRET_ACCESS_KEY': 'secret'}, clear=True), \
             patch.object(selection.subprocess, 'run') as aws:
            with self.assertRaisesRegex(RuntimeError,
                                        '^R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY and R2_ENDPOINT are required$'):
                selection.aws_s3('get-object', 'scimap-private-inputs', '--key', 'receipt')
            aws.assert_not_called()

    def test_production_refuses_another_r2_endpoint_before_any_request(self):
        credentials = {'R2_ACCESS_KEY_ID': 'writer', 'R2_SECRET_ACCESS_KEY': 'writer-secret',
                       'R2_RECEIPTS_ACCESS_KEY_ID': 'reader', 'R2_RECEIPTS_SECRET_ACCESS_KEY': 'reader-secret'}
        for endpoint in ('https://example.invalid', PRODUCTION_ENDPOINT + '.example.org'):
            with self.subTest(endpoint=endpoint), patch.dict(os.environ, credentials | {'R2_ENDPOINT': endpoint}, clear=True), \
                 patch.object(selection.subprocess, 'run') as aws:
                with self.assertRaisesRegex(RuntimeError, 'R2_ENDPOINT does not match the selector target'):
                    selection.receipt_for('release-B', '', self.root)
                with self.assertRaisesRegex(RuntimeError, 'R2_ENDPOINT does not match the selector target'):
                    selection.selector_transport('lsf', 'r2:scimap-data/terminations/', '--max-depth', '1')
                aws.assert_not_called()

    def test_missing_object_detection_and_no_automatic_put_retries(self):
        with patch.dict(os.environ, {'R2_ACCESS_KEY_ID': 'access', 'R2_SECRET_ACCESS_KEY': 'secret',
                                     'R2_ENDPOINT': 'https://example.invalid', 'GH_TOKEN': 'token',
                                     'PUBLISH_EXECUTOR_TOKEN': 'executor'}), \
             patch.object(selection.subprocess, 'run', return_value=subprocess.CompletedProcess([], 254, '',
                          'An error occurred (NoSuchKey) when calling the GetObject operation')) as aws:
            with self.assertRaises(selection.MissingObject):
                selection.aws_s3('get-object', selection.RECORDS_BUCKET, '--key', 'missing')
            self.assertEqual(aws.call_args.kwargs['env']['AWS_MAX_ATTEMPTS'], '1')
            self.assertNotIn('GH_TOKEN', aws.call_args.kwargs['env'])
            self.assertNotIn('PUBLISH_EXECUTOR_TOKEN', aws.call_args.kwargs['env'])

    def test_website_selection_requires_actual_approval_even_for_dry_run(self):
        self.args.approved_by = ''
        with patch.object(selection.alerts, 'send') as send, patch.object(selection, 'aws_s3') as aws:
            with self.assertRaisesRegex(ValueError, 'requires non-empty'):
                selection.run(self.args, 'webhook')
            self.assertIn('Website selection needs attention', send.call_args.args[1])
            aws.assert_not_called()

    def exercise_selector(self, apply, fail=False, latest=False, audit_failure=False):
        if latest:
            self.args.pointer = 'latest-validated'
        self.args.apply = apply
        record = Path(self.args.output) / 'selection-record.json'
        audit = {'status': 'unconfirmed' if fail else ('selected' if apply else 'prepared'),
                 'previous': None if latest else {'release_id': 'release-A'},
                 'selection': {'release_id': 'release-B'}}
        audit_bytes = json.dumps(audit).encode()
        uploaded = []

        def upload(_operation, _bucket, *flags, **kwargs):
            uploaded.append(Path(flags[flags.index('--body') + 1]).read_bytes())
            if audit_failure:
                raise RuntimeError('audit upload failed')

        def select(args):
            self.assertEqual(args.apply, apply)
            self.assertEqual(args.pointer, 'latest-validated' if latest else 'website-release')
            self.assertEqual(args.upload_record, self.receipt)
            self.assertEqual(args.remote, 'r2:scimap-data')
            print('selection preview')
            if apply:
                self.assertEqual(args.record, record)
                record.write_bytes(audit_bytes)
            if fail:
                raise RuntimeError('Public pointer verification failed')
            return audit

        selector = SimpleNamespace(remote=None, fetch=None, select=select)
        with patch.dict(os.environ, {'GITHUB_RUN_ID': '123', 'GITHUB_RUN_ATTEMPT': '2',
                                     'GITHUB_SERVER_URL': 'https://github.com', 'GITHUB_REPOSITORY': 'owner/repo'}), \
             patch.dict(sys.modules, {'select_termination_release': selector}), patch.object(sys, 'path', sys.path.copy()), \
             patch.object(selection, 'receipt_for', return_value=self.receipt), \
             patch.object(selection, 'open', create=True, side_effect=PermissionError('output sink is unavailable')), \
             patch.object(selection, 'aws_s3', side_effect=upload) as aws, patch.object(selection.alerts, 'send') as send, \
             redirect_stdout(io.StringIO()) as stdout:
            if fail or audit_failure:
                with self.assertRaisesRegex(RuntimeError, 'audit upload failed' if audit_failure else 'verification failed'):
                    selection.run(self.args, 'webhook')
            else:
                selection.run(self.args, 'webhook')
            self.assertEqual(stdout.getvalue(), 'selection preview\n')
            if apply:
                self.assertEqual(uploaded, [audit_bytes])
                aws.assert_called_once_with('put-object', 'scimap-private-inputs', '--key',
                                            'records/selections/website-release/123-2.json', '--body', record,
                                            '--content-type', 'application/json', '--if-none-match', '*', credential_prefix='R2_RECEIPTS_', endpoint=PRODUCTION_ENDPOINT)
            else:
                self.assertFalse(record.exists())
                aws.assert_not_called()
            message = send.call_args.args[1]
            self.assertIn('Release: `release-B`', message)
            self.assertIn('<https://github.com/owner/repo/actions/runs/123|Open GitHub run>', message)
            self.assertNotIn('Operator', message)
            self.assertNotIn('Public pointer verification failed', message)
            if fail:
                self.assertIn('could not confirm which release is selected', message)
            elif apply:
                self.assertIn('Website dataset selection verified', message)
            else:
                self.assertIn('selection check finished', message)
                self.assertIn('No release selected' if latest else 'release-A', message)

    def test_dry_run_keeps_r2_read_only(self):
        self.exercise_selector(apply=False)

    def test_latest_checked_preview_without_previous_release(self):
        self.exercise_selector(apply=False, latest=True)

    def test_verified_selection_retains_record_and_alerts(self):
        self.exercise_selector(apply=True)

    def test_readback_failure_fails_run_but_retains_audit(self):
        self.exercise_selector(apply=True, fail=True)

    def test_production_audit_upload_failure_takes_precedence_over_readback_failure(self):
        self.exercise_selector(apply=True, fail=True, audit_failure=True)

    def test_pointer_transport_sets_json_and_no_cache(self):
        with patch.object(selection, 'aws_s3') as aws:
            selection.selector_transport('copyto', self.receipt, 'r2:scimap-data/terminations/website-release.json',
                                         '--header-upload', 'Cache-Control: no-cache', '--header-upload', 'Content-Type: application/json')
            aws.assert_called_once_with('put-object', 'scimap-data', '--key', 'terminations/website-release.json',
                                        '--body', self.receipt, '--content-type', 'application/json', '--cache-control', 'no-cache',
                                        credential_prefix='R2_', endpoint=PRODUCTION_ENDPOINT)


MANIFEST = 'a' * 64
TOKEN = 'synthetic-executor-token'
REQUEST = 'pub-0001'
ENV = {'GITHUB_RUN_ID': '9001', 'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SERVER_URL': 'https://github.com',
       'GITHUB_REPOSITORY': 'owner/repo', 'SCIMAP_OPERATIONS_URL': 'https://ops.example.org',
       'PUBLISH_EXECUTOR_TOKEN': TOKEN, 'R2_ENDPOINT': PRODUCTION_ENDPOINT,
       'R2_ACCESS_KEY_ID': 'writer', 'R2_SECRET_ACCESS_KEY': 'writer-secret',
       'R2_RECEIPTS_ACCESS_KEY_ID': 'receipt', 'R2_RECEIPTS_SECRET_ACCESS_KEY': 'receipt-secret'}
GRANT = {'authorized': True, 'request': {'id': REQUEST, 'releaseId': 'release-B', 'manifestSha256': MANIFEST},
         'approvedBy': 'SCIMaP Slack approval', 'reason': f'scimap-operations publish request {REQUEST}'}


class FakeResponse(io.BytesIO):
    def __init__(self, status, body):
        super().__init__(body)
        self.status = status


class FakeOperations:
    """Scripted scimap-operations endpoints. Each reply is (status, body) or an exception to raise."""

    def __init__(self, events, execution=(), result=()):
        self.events, self.calls = events, []
        self.replies = {'execution': list(execution) or [(200, GRANT)], 'result': list(result) or [(200, {'state': 'published'})]}

    def __call__(self, request, timeout):
        call = request.full_url.rsplit('/', 1)[1]
        body = json.loads(request.data)
        self.calls.append(SimpleNamespace(url=request.full_url, call=call, body=body,
                                          auth=request.get_header('Authorization'), timeout=timeout))
        self.events.append(('callback', call, body.get('outcome')))
        replies = self.replies[call]
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, BaseException):
            raise reply
        status, payload = reply
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if status >= 300:
            raise HTTPError(request.full_url, status, 'error', {}, io.BytesIO(raw))
        return FakeResponse(status, raw)


class FakeStore:
    """In-memory R2 for the AWS CLI calls, recording every write in order."""

    def __init__(self, events, pointer, fail_pointer=False):
        self.events, self.fail_pointer = events, fail_pointer
        self.objects = {('scimap-data', 'terminations/website-release.json'): json.dumps(pointer)}

    def __call__(self, operation, bucket, *flags, **credentials):
        flags = list(map(str, flags))
        if operation == 'list-objects-v2':
            self.events.append(('list', bucket, tuple(flags)))
            prefix = flags[flags.index('--prefix') + 1]
            keys = [key for (name, key) in self.objects if name == bucket and key.startswith(prefix)]
            return json.dumps({'Contents': [{'Key': key} for key in keys]})
        if operation == 'get-object':
            key = flags[flags.index('--key') + 1]
            self.events.append(('read', bucket, key))
            Path(flags[-1]).write_text(self.objects[(bucket, key)])
            return '{}'
        if operation == 'put-object':
            key = flags[flags.index('--key') + 1]
            self.events.append(('write', bucket, key))
            if self.fail_pointer and key.endswith('website-release.json'):
                raise RuntimeError('R2 put-object on scimap-data failed: connection reset')
            self.objects[(bucket, key)] = Path(flags[flags.index('--body') + 1]).read_text()
            return '{}'
        raise AssertionError(operation)


def synthetic_selector(public_ok=True):
    """Follows the pinned website selector's order: reads, prepared record, audit copy, pointer, readbacks."""
    module = SimpleNamespace(remote=None, fetch=None)

    def select(args):
        receipt = json.loads(args.upload_record.read_text())
        selection = {'release_id': receipt['release_id'], 'manifest_sha256': receipt['manifest_sha256'],
                     'manifest_url': f"https://data.scienceimpacts.org/terminations/releases/{receipt['release_id']}/manifest.json",
                     'approved_by': args.approved_by, 'reason': args.reason}
        target = f'{args.remote}/terminations/{args.pointer}.json'
        names = module.remote('lsf', f'{args.remote}/terminations/', '--max-depth', '1').splitlines()
        old = json.loads(module.remote('cat', target)) if f'{args.pointer}.json' in names else None
        audit = {'status': 'prepared', 'pointer': args.pointer, 'previous': old, 'selection': selection}
        if not args.apply:
            return audit
        record = args.record
        with record.open('x') as output:
            json.dump(audit, output)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                history, pointer = Path(tmp) / 'audit.json', Path(tmp) / 'pointer.json'
                history.write_text(json.dumps(audit))
                module.remote('copyto', history, f'{args.remote}/terminations/selections/' + 'f' * 32 + '.json')
                pointer.write_text(json.dumps(selection))
                audit['status'] = 'write_started'
                record.write_text(json.dumps(audit))
                module.remote('copyto', pointer, target, '--header-upload', 'Cache-Control: no-cache',
                              '--header-upload', 'Content-Type: application/json')
                if json.loads(module.remote('cat', target)) != selection or not public_ok:
                    raise RuntimeError('Public pointer verification failed')
            audit['status'] = 'selected'
        except BaseException:
            audit['status'] = 'unconfirmed' if audit['status'] == 'write_started' else 'failed_before_write'
            raise
        finally:
            record.write_text(json.dumps(audit))
        return audit

    module.select = select
    return module


class SlackPublishRequestTests(unittest.TestCase):
    """Slack publish requests against fake transports and synthetic identities only: no R2, GitHub or network."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.receipt = self.root / 'upload-record.json'
        self.receipt.write_text(json.dumps({'release_id': 'release-B', 'status': 'published', 'manifest_sha256': MANIFEST}))
        self.events = []
        self.store = FakeStore(self.events, {'release_id': 'release-A', 'reason': 'earlier selection'})
        self.operations = FakeOperations(self.events)
        self.selector = synthetic_selector()

    def args(self, *extra):
        return selection.parse_args(['--release-id=release-B', f'--scimap={self.root}', f'--output={self.root / "audit"}',
                                     f'--publish-request-id={REQUEST}', f'--expected-manifest-sha256={MANIFEST}',
                                     '--apply', *extra])

    def publish(self, args=None, env=ENV, error=None):
        real_handoff = selection.PublishHandoff
        operations = self.operations

        def handoff(*positional, **keywords):
            return real_handoff(*positional, **{**keywords, 'opener': operations, 'sleep': lambda seconds: None})

        def receipt_for(*args):
            self.events.append(('receipt',))
            return self.receipt

        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env, clear=True), \
             patch.dict(sys.modules, {'select_termination_release': self.selector}), patch.object(sys, 'path', sys.path.copy()), \
             patch.object(selection, 'PublishHandoff', side_effect=handoff), \
             patch.object(selection, 'receipt_for', side_effect=receipt_for), \
             patch.object(selection, 'aws_s3', side_effect=self.store), \
             patch.object(selection.alerts, 'send', return_value=True) as send, \
             redirect_stdout(out), redirect_stderr(err):
            if error:
                with self.assertRaisesRegex(Exception, error):
                    selection.run(args or self.args(), 'webhook')
            else:
                selection.run(args or self.args(), 'webhook')
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        self.output = out.getvalue() + err.getvalue()
        return send.call_args.args[1]

    def public_writes(self):
        return [event for event in self.events if event[0] == 'write' and event[1] == 'scimap-data']

    def outcomes(self):
        return [call.body['outcome'] for call in self.operations.calls if call.call == 'result']

    def test_claim_precedes_the_first_write_and_the_pointer_names_the_request(self):
        message = self.publish()
        self.assertEqual(self.events, [
            ('receipt',),
            ('list', 'scimap-data', ('--prefix', 'terminations/', '--delimiter', '/')),
            ('read', 'scimap-data', 'terminations/website-release.json'),
            ('callback', 'execution', None),
            ('write', 'scimap-data', 'terminations/selections/' + 'f' * 32 + '.json'),
            ('write', 'scimap-data', 'terminations/website-release.json'),
            ('read', 'scimap-data', 'terminations/website-release.json'),
            ('write', 'scimap-private-inputs', 'records/selections/website-release/9001-1.json'),
            ('callback', 'result', 'selected'),
        ])
        claim, result = self.operations.calls
        self.assertEqual(claim.url, f'https://ops.example.org/v1/publish-requests/{REQUEST}/execution')
        self.assertEqual(result.url, f'https://ops.example.org/v1/publish-requests/{REQUEST}/result')
        self.assertEqual(claim.auth, f'Bearer {TOKEN}')
        self.assertEqual(claim.body, {'releaseId': 'release-B', 'manifestSha256': MANIFEST, 'runId': '9001', 'runAttempt': '1'})
        self.assertEqual(result.body, {**claim.body, 'outcome': 'selected'})
        pointer = json.loads(self.store.objects[('scimap-data', 'terminations/website-release.json')])
        self.assertEqual(pointer['approved_by'], 'SCIMaP Slack approval')
        self.assertEqual(pointer['reason'], f'scimap-operations publish request {REQUEST}')
        self.assertIn('Website dataset selection verified', message)
        self.assertIn('scimap-operations recorded published', self.output)

    def test_wrong_receipt_hash_is_refused_before_the_claim_or_any_write(self):
        self.receipt.write_text(json.dumps({'release_id': 'release-B', 'status': 'published', 'manifest_sha256': 'b' * 64}))
        message = self.publish(error='does not match the approved manifest')
        self.assertEqual(self.public_writes(), [])
        self.assertEqual(self.events, [('receipt',), ('callback', 'result', 'failed_before_write')])
        self.assertIn('needs attention', message)

    def test_manifest_verification_failure_does_not_claim_or_write(self):
        with patch.object(self.selector, 'select', side_effect=ValueError('public manifest did not verify')):
            self.publish(error='public manifest did not verify')
        self.assertEqual(self.events, [('receipt',), ('callback', 'result', 'failed_before_write')])

    def test_refused_stale_or_unauthorized_claims_do_not_write_public_objects(self):
        for status, body in [(409, {'error': 'execution_refused'}), (409, {'error': 'already_claimed'}),
                             (409, {'error': 'identity_mismatch'}), (409, {'error': 'not_dispatched'}),
                             (401, {'error': 'unauthorized'}), (404, {'error': 'not_found'}),
                             (503, {'error': 'service_unconfigured'}), (302, b''), (500, b'<html>')]:
            with self.subTest(status=status, body=body):
                self.setUp()
                self.operations.replies['execution'] = [(status, body)]
                self.publish(error=f'refused the publish request \\(HTTP {status}')
                self.assertEqual(self.public_writes(), [])
                self.assertEqual([call.call for call in self.operations.calls], ['execution', 'result'])
                self.assertEqual(self.outcomes(), ['failed_before_write'])

    def test_malformed_grants_write_nothing(self):
        other = {**GRANT['request'], 'manifestSha256': 'b' * 64}
        for body in [{**GRANT, 'authorized': False}, {**GRANT, 'authorized': 'true'}, {**GRANT, 'request': other},
                     {**GRANT, 'request': {**GRANT['request'], 'id': 'pub-0002'}}, {**GRANT, 'reason': 'something else'},
                     {**GRANT, 'approvedBy': 'U012345'}, {'authorized': True}, b'not json', b'[true]', b'x' * 70000]:
            with self.subTest(body=body if len(body) < 100 else 'oversized'):
                self.setUp()
                self.operations.replies['execution'] = [(200, body)]
                self.publish(error='unexpected grant')
                self.assertEqual(self.public_writes(), [])
                self.assertEqual(self.outcomes(), ['failed_before_write'])

    def test_lost_claim_response_is_repeated_for_the_same_run_attempt_only(self):
        self.operations.replies['execution'] = [TimeoutError('timed out'), ConnectionResetError(), (200, GRANT)]
        self.publish()
        claims = [call for call in self.operations.calls if call.call == 'execution']
        self.assertEqual(len(claims), 3)
        self.assertTrue(all(call.body == claims[0].body for call in claims))
        self.assertEqual(len([event for event in self.public_writes() if event[2].endswith('website-release.json')]), 1)
        self.assertEqual(self.outcomes(), ['selected'])

    def test_unreachable_operations_service_does_not_write_public_objects(self):
        self.operations.replies['execution'] = [OSError('network unreachable')]
        self.operations.replies['result'] = [OSError('network unreachable')]
        message = self.publish(error='no response')
        self.assertEqual(self.public_writes(), [])
        self.assertEqual(len(self.operations.calls), 6)
        self.assertIn('needs attention', message)
        self.assertIn('Do not publish again; reconcile the request with the Worker and pointer and selection-record.json.', self.output)

    def test_unreported_receipt_failure_does_not_point_to_a_missing_record(self):
        self.receipt.write_text('{}')
        self.operations.replies['result'] = [OSError('network unreachable')]
        self.publish(error='does not match the approved manifest')
        self.assertIn('Do not publish again; reconcile the request with the Worker and pointer.', self.output)
        self.assertNotIn('selection-record.json', self.output)

    def test_one_claim_per_run_even_with_two_writes(self):
        self.publish()
        self.assertEqual([call.call for call in self.operations.calls], ['execution', 'result'])

    def test_uncertain_pointer_write_reports_unconfirmed_without_retrying(self):
        self.store.fail_pointer = True
        message = self.publish(error='connection reset')
        writes = [event for event in self.public_writes() if event[2].endswith('website-release.json')]
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.outcomes(), ['unconfirmed'])
        self.assertIn('could not confirm which release is selected', message)

    def test_failed_public_readback_reports_unconfirmed(self):
        self.selector = synthetic_selector(public_ok=False)
        self.publish(error='Public pointer verification failed')
        self.assertEqual(self.outcomes(), ['unconfirmed'])

    def test_result_is_repeated_while_readback_is_unavailable(self):
        self.operations.replies['result'] = [(503, {'error': 'readback_unavailable'}), TimeoutError(), (200, {'state': 'published'})]
        self.publish()
        self.assertEqual(self.outcomes(), ['selected'] * 3)

    def test_unrecorded_result_fails_the_run_after_a_verified_selection(self):
        for reply in [(200, {'state': 'unconfirmed'}), (200, {}), (409, {'error': 'not_executing'}),
                      (503, {'error': 'readback_unavailable'}), OSError('down')]:
            with self.subTest(reply=reply):
                self.setUp()
                self.operations.replies['result'] = [reply]
                message = self.publish(error='Publish result was not recorded')
                self.assertEqual(len([event for event in self.public_writes() if event[2].endswith('website-release.json')]), 1)
                attempts = 3 if isinstance(reply, OSError) or reply[0] == 503 else 1
                self.assertEqual(self.outcomes(), ['selected'] * attempts)
                self.assertIn('needs attention', message)
                self.assertIn('verified the selection and saved its record', message)
                self.assertIn('scimap-operations did not confirm the Slack publish', message)
                self.assertNotIn('failed while saving its record', message)
                self.assertIn('Wait before retrying', message)
                self.assertIn('reconcile the request with the Worker and pointer and selection-record.json', self.output)

    def test_an_unreadable_selection_record_is_reported_as_unconfirmed(self):
        record = self.root / 'selection-record.json'
        self.assertIsNone(selection.recorded_status(record, None))
        self.assertEqual(selection.recorded_status(record, {'status': 'prepared'}), 'prepared')
        for text, status in [('{"status": "write_started"', 'unconfirmed'), ('[]', 'unconfirmed'), ('{}', 'unconfirmed'),
                             ('{"status": "failed_before_write"}', 'failed_before_write')]:
            record.write_text(text)
            self.assertEqual(selection.recorded_status(record, None), status)

    def test_production_truncated_record_fails_decoding_and_reports_unconfirmed(self):
        select = self.selector.select

        def interrupted(args):
            select(args)
            args.record.write_text('{"status": "write_started"')
            raise RuntimeError('interrupted after the pointer write')

        self.selector.select = interrupted
        self.publish(error="Expecting ',' delimiter")
        self.assertNotIn(('write', 'scimap-private-inputs', 'records/selections/website-release/9001-1.json'), self.events)
        self.assertEqual(self.outcomes(), ['unconfirmed'])

    def test_manual_cli_pointer_and_abbreviations_match_the_original_interface(self):
        base = ['--release-id=release-B', f'--scimap={self.root}', f'--output={self.root / "audit"}']
        self.assertEqual(selection.parse_args(base).pointer, 'website-release')
        self.assertEqual(selection.parse_args([*base, f'--e={MANIFEST}']).expected_manifest_sha256, MANIFEST)
        for pointer in ('', 'staging-release', 'default'):
            with self.subTest(pointer=pointer), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                selection.parse_args([*base, f'--pointer={pointer}'])

    def test_legacy_slack_dry_run_has_no_worker_callbacks_or_storage_access(self):
        args = selection.parse_args(['--release-id=release-B', f'--scimap={self.root}', f'--output={self.root / "audit"}',
                                     f'--publish-request-id={REQUEST}', f'--expected-manifest-sha256={MANIFEST}'])
        self.publish(args, error='requires --apply;')
        self.assertEqual(self.events, [])

    def test_slack_requests_only_apply_the_website_pointer_without_free_text(self):
        for extra, args in [('latest', self.args('--pointer=latest-validated')),
                            ('legacy', self.args('--legacy-run-id=1234')),
                            ('approver', self.args('--approved-by=U012345')),
                            ('reason', self.args('--reason=free text'))]:
            with self.subTest(extra):
                self.setUp()
                self.publish(args, error='A Slack publish request')
                self.assertEqual(self.events, [('callback', 'result', 'failed_before_write')])

    def test_invalid_production_token_raises_value_error_in_both_cli_modes(self):
        event = self.root / 'event.json'
        event.write_text(json.dumps({'inputs': {'target': 'production', 'release_id': 'release-B', 'pointer': 'default',
                                                'publish_request_id': REQUEST, 'expected_manifest_sha256': MANIFEST,
                                                'dry_run': 'false'}}))
        modes = (
            ['--release-id=release-B', f'--publish-request-id={REQUEST}', f'--expected-manifest-sha256={MANIFEST}', '--apply'],
            ['--dispatch-event', str(event)],
        )
        with patch.object(selection.alerts, 'raise_on_sigterm'), patch.object(selection.alerts, 'webhook_from_env', return_value=None), \
             patch.object(selection.PublishHandoff, 'post') as post, patch.object(selection, 'aws_s3') as aws:
            for mode in modes:
                for token in ('', 'a b'):
                    argv = ['selector', *mode, f'--scimap={self.root}', f'--output={self.root / "audit"}']
                    with self.subTest(mode=mode[0], token=token), patch.object(sys, 'argv', argv), \
                         patch.dict(os.environ, {**ENV, 'PUBLISH_EXECUTOR_TOKEN': token}, clear=True):
                        with self.assertRaisesRegex(ValueError, r'needs PUBLISH_EXECUTOR_TOKEN$'):
                            selection.main()
            post.assert_not_called()
            aws.assert_not_called()

    def test_invalid_request_configuration_never_calls_back_or_reads_storage(self):
        cases = {
            'run': {**ENV, 'GITHUB_RUN_ATTEMPT': ''},
            'url missing': {**ENV, 'SCIMAP_OPERATIONS_URL': ''},
            'http': {**ENV, 'SCIMAP_OPERATIONS_URL': 'http://ops.example.org'},
            'path': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://ops.example.org/proxy'},
            'userinfo': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://user:pw@ops.example.org'},
            'query': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://ops.example.org?next=https://evil.example'},
            'fragment': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://ops.example.org#x'},
            'port': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://ops.example.org:8443'},
            'newline': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://ops.example\\n.org'.replace('\\\\n', '\\n')},
            'ipv6': {**ENV, 'SCIMAP_OPERATIONS_URL': 'https://[::1]'},
        }
        for name, env in cases.items():
            with self.subTest(name):
                self.setUp()
                self.publish(env=env, error='needs|must be')
                self.assertEqual(self.events, [])
        for name, extra in [('id', '--publish-request-id=../x'), ('id length', '--publish-request-id=' + 'a' * 82),
                            ('hash', '--expected-manifest-sha256=' + 'A' * 64), ('missing hash', '--expected-manifest-sha256=')]:
            with self.subTest(name):
                self.setUp()
                self.publish(self.args(extra), error='publish request ID|lowercase hex')
                self.assertEqual(self.events, [])

    def test_missing_production_slack_storage_settings_do_not_call_back(self):
        for name in ('R2_ENDPOINT', 'R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY',
                     'R2_RECEIPTS_ACCESS_KEY_ID', 'R2_RECEIPTS_SECRET_ACCESS_KEY'):
            with self.subTest(name=name):
                self.publish(env={**ENV, name: ''}, error=name)
                self.assertEqual(self.events, [])

    def test_manual_runs_ignore_the_operations_service(self):
        args = selection.parse_args(['--release-id=release-B', f'--scimap={self.root}', f'--output={self.root / "audit"}',
                                     '--approved-by=Operator', '--reason=Review', '--apply'])
        message = self.publish(args, env={k: v for k, v in ENV.items() if k.startswith(('GITHUB_', 'R2_'))})
        self.assertNotIn('needs attention', message)
        self.assertEqual(self.operations.calls, [])
        pointer = json.loads(self.store.objects[('scimap-data', 'terminations/website-release.json')])
        self.assertEqual((pointer['approved_by'], pointer['reason']), ('Operator', 'Review'))

    def test_a_manifest_without_a_publish_request_is_refused_before_reading_storage(self):
        for name, pointer, apply in [('manual apply', 'website-release', ['--apply']),
                                     ('manual dry run', 'website-release', []),
                                     ('latest', 'latest-validated', ['--apply'])]:
            with self.subTest(name):
                self.setUp()
                args = selection.parse_args(['--release-id=release-B', f'--scimap={self.root}',
                                             f'--output={self.root / "audit"}', f'--pointer={pointer}',
                                             '--approved-by=Operator', '--reason=Review',
                                             f'--expected-manifest-sha256={MANIFEST}', *apply])
                self.publish(args, env={k: v for k, v in ENV.items() if k.startswith('GITHUB_')},
                             error='only for a Slack publish request')
                self.assertEqual(self.events, [])
                self.assertEqual(self.operations.calls, [])


class RedirectHandler(BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        RedirectHandler.seen.append((self.path, self.headers.get('Authorization')))
        self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.send_response(307)
        self.send_header('Location', '/landing')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args):
        pass


class CallbackTransportTests(unittest.TestCase):
    def test_the_real_opener_never_follows_a_redirect_with_the_token(self):
        server = HTTPServer(('127.0.0.1', 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        RedirectHandler.seen = []
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://127.0.0.1:9', 'http_proxy': 'http://127.0.0.1:9'}):
            handoff = selection.PublishHandoff(REQUEST, 'release-B', MANIFEST, ENV, sleep=lambda seconds: None)
        handoff.base = f'http://127.0.0.1:{server.server_address[1]}/v1/publish-requests/{REQUEST}'
        with self.assertRaisesRegex(selection.CallbackError, 'HTTP 307'):
            handoff.claim()
        self.assertEqual(RedirectHandler.seen, [(f'/v1/publish-requests/{REQUEST}/execution', f'Bearer {TOKEN}')])
        with self.assertRaisesRegex(selection.CallbackError, 'was not granted'):
            handoff.claim()
        self.assertEqual(len(RedirectHandler.seen), 1)

    def test_the_token_is_not_in_the_handoff_representation(self):
        handoff = selection.PublishHandoff(REQUEST, 'release-B', MANIFEST, ENV)
        self.assertNotIn(TOKEN, repr(handoff))
        self.assertEqual(handoff.base, f'https://ops.example.org/v1/publish-requests/{REQUEST}')


if __name__ == '__main__':
    unittest.main()
