import argparse
from hashlib import sha256
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import daily_termination_acceptance as acceptance
import run_daily_terminations as daily


RELEASE_ID = '2026-10-26-daily-20261026T131500Z-1234abcd'


class DailyTests(unittest.TestCase):
    def exercise(self, fail=None, publish=True, historical=False, *, reference_match=False,
                 data_warning=False, coverage_warning=True, summary_release=RELEASE_ID,
                 review_config=None, review_response=201, alert_delivered=True, grant_snapshot=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        website = root / 'scimap' / 'scripts'
        website.mkdir(parents=True)
        for name in ('build_termination_release.py', 'publish_termination_release.py', 'select_termination_release.py'):
            (website / name).touch()
        args = argparse.Namespace(as_of='2026-10-26', scimap=website.parent, output=root / 'run',
            notify=True, release_id=RELEASE_ID, source_snapshot=None, source_baseline=root,
            county_commute=root / 'county', district_commute=root / 'district', reference_output=root,
            release_python='python', publish=publish, historical=historical)
        calls = []
        commands = []

        def executor(command, log, credentials):
            calls.append((log.stem, credentials))
            commands.append((log.stem, list(map(str, command))))
            if log.stem == fail:
                raise RuntimeError('Institution Example has material loss with zero grants')
            if log.stem == 'science':
                (root / 'run/analysis').mkdir()
                outputs = {}
                if grant_snapshot:
                    for spec in daily.grant_diff.FIELDS:
                        row = {'grant_id': 'demo', 'date_status': 'termination_date', 'date': '2026-10-01',
                               'earliest_date_impacted': '2026-10-01', 'latest_date_impacted': '2026-10-01'}
                        columns = spec.required_columns
                        body = (','.join(columns) + '\n' + ','.join(row.get(c, '') for c in columns) + '\n').encode()
                        (root / 'run/analysis' / spec.filename).write_bytes(body)
                        outputs[spec.filename] = {'sha256': sha256(body).hexdigest()}
                (root / 'run/analysis/run-report.json').write_text(json.dumps({
                    'outputs': outputs,
                    'status': 'passed',
                    'validation': {'mode': 'enforce', 'status': 'passed', 'errors': [],
                                   'warnings': ['Example warning'] if data_warning else [], 'checks': []},
                    'comparison': {'files': {'states.csv': {
                        'keys_added': 0, 'keys_removed': 0, 'coordinate_keys_changed': 0,
                        'changed_values': 0 if reference_match else 1,
                    }}},
                }))
            if log.stem == 'build':
                (root / 'run/release').mkdir()
                manifest = {
                    'release_id': RELEASE_ID,
                    'as_of': '2026-10-26',
                    'reporting_week': '2026-10-23',
                    'sources': {'freshness': {
                        'nih_v3_terminations.csv': {'latest_event_on_or_before_as_of': '2026-10-22', 'rows': 5736},
                        'nsf_terminations.csv': {'latest_event_on_or_before_as_of': '2026-05-13', 'rows': 2018},
                    }},
                    'release_validation': {'status': 'passed',
                                           'warnings': ['Guam missing geometry'] if coverage_warning else []},
                }
                if summary_release is not None:
                    manifest['review_summary'] = {'schema_version': 1, 'release_id': summary_release}
                (root / 'run/release/manifest.json').write_text(json.dumps(manifest))
            if log.stem == 'publish':
                (root / 'run/upload-record.json').write_text(json.dumps({
                    'status': 'published', 'release_id': RELEASE_ID,
                    'manifest_sha256': sha256((root / 'run/release/manifest.json').read_bytes()).hexdigest(),
                }))
        publish_env = {}
        if publish:
            publish_env = {
                'R2_ACCESS_KEY_ID': 'test-access',
                'R2_SECRET_ACCESS_KEY': 'test-secret',
                'R2_ENDPOINT': 'https://example.invalid',
            }
        publish_env.update(SCIMAP_OPERATIONS_URL='', SCIMAP_REVIEW_API_TOKEN='', SCIMAP_REVIEW_CARDS_ENABLED='true')
        publish_env.update(review_config if review_config is not None else {
            'SCIMAP_OPERATIONS_URL': 'https://ops.example.org', 'SCIMAP_REVIEW_API_TOKEN': 'test-review-token',
        })
        output = root / 'github-output'
        publish_env.update(GITHUB_OUTPUT=str(output), GITHUB_SERVER_URL='https://github.com',
                           GITHUB_REPOSITORY='scienceimpacts/SciMap_Maps', GITHUB_RUN_ID='123')
        with (patch.dict(daily.os.environ, publish_env),
              patch.object(daily.grant_diff, 'build_opener') as baseline,
              patch.object(daily.alerts, 'webhook_from_env', return_value='test'),
              patch.object(daily.alerts, 'send', return_value=alert_delivered) as send,
              patch.object(daily.reviews, 'build_opener') as opener):
            baseline.return_value.open.side_effect = getattr(self, 'public_read', OSError('offline'))
            self.requests = []
            response = opener.return_value.open.return_value
            response.__enter__.return_value.status = 201

            def post(request, *, timeout):
                self.assertEqual(calls[-1][0], 'latest')
                self.requests.append(request)
                if review_response != 201:
                    raise HTTPError(request.full_url, review_response, 'refused', {},
                                    io.BytesIO(b'{"error":"invalid_comparison_url"}'))
                return response

            opener.return_value.open.side_effect = post
            if fail:
                with self.assertRaises(RuntimeError):
                    daily.run(args, executor)
            elif review_response != 201:
                with self.assertRaises(daily.reviews.ReviewRequestError):
                    daily.run(args, executor)
            else:
                daily.run(args, executor)
            if not publish:
                baseline.assert_not_called()
            self.messages = [call.args[1] for call in send.call_args_list if call.args[1]]
            if fail:
                self.assertIn('Hold publication', self.messages[-1])
                self.assertNotIn('Institution Example', self.messages[-1])
        self.slack_output = output.read_text() if output.exists() else ''
        report = json.loads((root / 'run/daily-report.json').read_text())
        if self.requests:
            self.manifest_sha = sha256((root / 'run/release/manifest.json').read_bytes()).hexdigest()
        return calls, commands, report

    def test_account_only_historical_upload_compares_live_snapshot_without_selecting(self):
        diff = daily.grant_diff
        old = json.dumps({spec.agency: [['old', 'termination_date' if spec.agency == 'NSF' else None,
                                        {field.name: None for field in spec.fields}]]
                          for spec in diff.FIELDS}).encode()
        manifest = json.dumps({'schema_version': 1, 'release_id': 'live', 'reporting_week': '2026-10-23',
                               'grant_diff': {'schema_version': 1, 'candidate_release_id': 'live',
                                              'snapshot_sha256': sha256(old).hexdigest()}}).encode()
        url = 'https://data.scienceimpacts.org/terminations/releases/live/manifest.json'
        selection = json.dumps({'schema_version': 1, 'release_id': 'live', 'manifest_url': url,
                                'manifest_sha256': sha256(manifest).hexdigest()}).encode()
        self.public_read = lambda request, timeout: io.BytesIO({
            'https://scienceimpacts.org/termination-selection.json': selection, url: manifest}[request.full_url])
        endpoint = 'https://abc123.r2.cloudflarestorage.com'

        def get(command, **kwargs):
            self.assertEqual(command[2:5], ['get-object', '--bucket', 'scimap-private-inputs'])
            self.assertEqual(command[command.index('--endpoint-url') + 1], endpoint)
            self.assertEqual(command[-2], 'records/releases/live/grant-review-v1.json')
            Path(command[-1]).write_bytes(old)
            return argparse.Namespace(returncode=0, stdout='{}')

        with patch('subprocess.run', side_effect=get):
            calls, commands, _ = self.exercise(historical=True, grant_snapshot=True,
                                               review_config={'R2_ENDPOINT': '', 'R2_ACCOUNT_ID': 'abc123'})
        self.assertNotIn(('latest', True), calls)
        self.assertFalse(self.requests)
        retain = dict(commands)['retain-grant-diff']
        self.assertEqual(retain[3:7], ['--bucket', 'scimap-private-inputs', '--key',
                                      f'records/releases/{RELEASE_ID}/grant-diff-v1.json'])
        self.assertIn(endpoint, retain)
        self.assertEqual(len(json.loads(Path(retain[8]).read_bytes())['grants']), 4)
        public = json.loads((Path(dict(commands)['publish'][2]) / 'manifest.json').read_bytes())['grant_diff']
        self.assertEqual(public['counts'], {'insertions': 2, 'deletions': 2, 'modifications': 0})
        self.assertIsNone(public['grants'])

    def test_grant_snapshot_is_retained_privately_before_publication(self):
        calls, commands, _ = self.exercise(grant_snapshot=True)
        self.assertEqual(calls[3:5], [('retain-grant-review', True), ('publish', True)])
        retain = dict(commands)['retain-grant-review']
        self.assertEqual(retain[3:7], ['--bucket', 'scimap-private-inputs', '--key',
                                      f'records/releases/{RELEASE_ID}/grant-review-v1.json'])
        manifest_path = Path(dict(commands)['publish'][2]) / 'manifest.json'
        diff = json.loads(manifest_path.read_text())['grant_diff']
        self.assertEqual(diff['status'], 'not_available')
        self.assertEqual(diff['snapshot_sha256'], sha256(Path(retain[8]).read_bytes()).hexdigest())
        self.assertFalse((manifest_path.parent / 'grant-review-v1.json').exists())

    def test_private_snapshot_failure_prevents_publication(self):
        calls, _, report = self.exercise(grant_snapshot=True, fail='retain-grant-review')
        self.assertEqual(report['failed_stage'], 'retain-grant-review')
        self.assertNotIn(('publish', True), calls)

    def run_with(self, executor, publish_env, publish=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        website = root / 'scimap' / 'scripts'
        website.mkdir(parents=True)
        for name in ('build_termination_release.py', 'publish_termination_release.py', 'select_termination_release.py'):
            (website / name).touch()
        args = argparse.Namespace(as_of='2026-10-26', scimap=website.parent, output=root / 'run',
            notify=True, release_id='test', source_snapshot=None, source_baseline=root,
            county_commute=root / 'county', district_commute=root / 'district', reference_output=root,
            release_python='python', publish=publish, historical=False)
        with patch.dict(daily.os.environ, publish_env), patch.object(daily.alerts, 'webhook_from_env', return_value='test'), patch.object(daily.alerts, 'send') as send:
            with self.assertRaises(RuntimeError):
                daily.run(args, executor)
            message = [call.args[1] for call in send.call_args_list if call.args[1]][-1]
        report = json.loads((root / 'run/daily-report.json').read_text())
        self.assertFalse((root / 'run/upload-record.json').exists())
        self.assertFalse((root / 'run/selection-record.json').exists())
        return report, message

    def test_success_publishes_then_advances_latest_only(self):
        calls, commands, report = self.exercise()
        self.assertEqual([name for name, _ in calls], ['capture', 'science', 'build', 'publish', 'retain-upload-record', 'latest'])
        self.assertEqual([credentials for _, credentials in calls], [False, False, False, True, True, True])
        self.assertEqual(report['status'], 'passed')
        self.assertFalse(report['website_selection_changed'])
        self.assertEqual(report['review_request'], 'sent')
        self.assertEqual(report['stages'][-1], {'stage': 'review-request', 'status': 'passed'})
        self.assertEqual(self.slack_output, '')
        self.assertEqual(self.messages, [])
        request, = self.requests
        self.assertEqual(request.full_url, 'https://ops.example.org/v1/reviews')
        self.assertEqual(request.method, 'POST')
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-review-token')
        self.assertEqual(request.get_header('Content-type'), 'application/json')
        self.assertEqual(json.loads(request.data), {
            'releaseId': RELEASE_ID,
            'manifestSha256': self.manifest_sha,
            'dataCutoff': '2026-10-26',
            'previewUrl': f'https://terminations-candidate.scimap.pages.dev/grants?release={RELEASE_ID}',
            'comparisonUrl': f'https://scienceimpacts.org/review/{RELEASE_ID}',
            'sources': {
                'nih': {'latestEventDate': '2026-10-22', 'rows': 5736},
                'nsf': {'latestEventDate': '2026-05-13', 'rows': 2018},
            },
        })
        by_stage = dict(commands)
        publish = by_stage['publish']
        self.assertTrue(publish[1].endswith('publish_termination_release.py'))
        self.assertEqual(publish[3:5], ['--record', publish[4]])
        self.assertTrue(publish[4].endswith('upload-record.json'))
        self.assertEqual(publish[5:], ['--scientific-report', str(Path(publish[2]).parent / 'analysis/run-report.json')])
        self.assertEqual(dict(commands)['science'][-6:-2], ['--comparison-mode', 'report', '--validation', 'enforce'])
        retain = by_stage['retain-upload-record']
        self.assertEqual(retain[:12], ['aws', 's3api', 'put-object', '--bucket', 'scimap-private-inputs',
                                      '--key', f'records/releases/{RELEASE_ID}/upload-record.json', '--body', publish[4],
                                      '--if-none-match', '*', '--content-md5'])
        latest = by_stage['latest']
        self.assertTrue(latest[1].endswith('select_termination_release.py'))
        self.assertEqual(latest[2:6], ['--upload-record', publish[4], '--pointer', 'latest-validated'])
        self.assertEqual(latest[6:8], ['--apply', '--record'])
        self.assertTrue(latest[8].endswith('selection-record.json'))

    def test_each_failure_blocks_every_downstream_stage_and_alerts(self):
        sequence = ['capture', 'science', 'build', 'publish', 'retain-upload-record', 'latest']
        for index, stage in enumerate(sequence):
            with self.subTest(stage=stage):
                calls, _, report = self.exercise(fail=stage)
                self.assertEqual([name for name, _ in calls], sequence[:index + 1])
                self.assertEqual(report['failed_stage'], stage)
                self.assertEqual(report['status'], 'failed')
                self.assertFalse(report['website_selection_changed'])
                self.assertNotIn('/review/', '\n'.join(self.messages))
                self.assertEqual(self.requests, [])

    def test_historical_publication_skips_pointer(self):
        calls, _, report = self.exercise(historical=True, coverage_warning=False)
        self.assertEqual(calls[-2:], [('publish', True), ('retain-upload-record', True)])
        self.assertEqual(self.requests, [])
        self.assertNotIn('review_request', report)
        self.assertEqual(self.messages, [])

    def test_local_default_never_publishes(self):
        calls, _, _ = self.exercise(publish=False)
        self.assertEqual(calls[-1][0], 'build')
        self.assertIn('test build finished', self.messages[-1])
        self.assertNotIn('/review/', '\n'.join(self.messages))
        self.assertEqual(self.requests, [])

    def test_published_candidate_without_its_own_summary_omits_review_link(self):
        for summary_release in (None, 'different-release'):
            with self.subTest(summary_release=summary_release):
                self.exercise(summary_release=summary_release, coverage_warning=False)
                self.assertEqual(self.messages, [])
                request, = self.requests
                self.assertNotIn('comparisonUrl', json.loads(request.data))

    def test_review_cards_require_explicit_opt_in_even_with_credentials(self):
        for value in ('', 'false', 'TRUE', ' true '):
            with self.subTest(value=value):
                calls, _, report = self.exercise(review_config={
                    'SCIMAP_OPERATIONS_URL': 'https://ops.example.org',
                    'SCIMAP_REVIEW_API_TOKEN': 'test-review-token',
                    'SCIMAP_REVIEW_CARDS_ENABLED': value,
                })
                self.assertEqual(calls[-1][0], 'latest')
                self.assertEqual(report['status'], 'passed')
                self.assertEqual(report['review_request'], 'skipped_disabled')
                self.assertEqual(self.requests, [])
                self.assertEqual(self.messages, [])

    def test_review_skips_when_either_setting_missing(self):
        for config in ({'SCIMAP_OPERATIONS_URL': 'https://ops.example.org'},
                       {'SCIMAP_REVIEW_API_TOKEN': 'test-review-token'}):
            with self.subTest(config=config):
                _, _, report = self.exercise(review_config=config, coverage_warning=False)
                self.assertEqual(self.requests, [])
                self.assertEqual(report['status'], 'passed')
                self.assertEqual(report['review_request'], 'skipped_unconfigured')
                self.assertEqual(report['stages'][-1], {'stage': 'review-request', 'status': 'skipped'})
                self.assertEqual(self.messages, [])
                self.assertEqual(self.slack_output, '')

    def test_review_refusal_fails_the_run_without_undoing_publish(self):
        for delivered in (True, False):
            with self.subTest(delivered=delivered):
                _, _, report = self.exercise(review_response=400, coverage_warning=False, alert_delivered=delivered)
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(report['status'], 'failed')
                self.assertEqual(report['failed_stage'], 'review-request')
                self.assertEqual(report['stages'][-2:], [
                    {'stage': 'latest', 'status': 'passed', 'log': 'latest.log'},
                    {'stage': 'review-request', 'status': 'failed'},
                ])
                self.assertEqual(report['review_request'], 'failed')
                self.assertIn('HTTP 400 (invalid_comparison_url)', report['review_request_error'])
                message, = self.messages
                self.assertIn('review card could not be posted', message)
                self.assertIn(RELEASE_ID, message)
                self.assertIn('The candidate was published', message)
                self.assertIn('https://github.com/scienceimpacts/SciMap_Maps/actions/runs/123|Open GitHub run', message)
                self.assertEqual(self.slack_output, 'slack_reported=true\n' if delivered else '')

    def test_reference_match_still_uploads_and_advances_candidate_preview(self):
        calls, _, _ = self.exercise(reference_match=True, coverage_warning=False)
        self.assertEqual(calls[-1][0], 'latest')
        self.assertEqual(self.messages, [])
        self.assertEqual(len(self.requests), 1)

    def test_data_and_coverage_warnings_do_not_post_to_slack(self):
        _, _, report = self.exercise(data_warning=True, coverage_warning=True)
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(report['review_request'], 'sent')
        self.assertEqual(self.messages, [])
        self.assertEqual(self.slack_output, '')

    def test_credentials_only_reach_publishing_children(self):
        with patch.dict(daily.os.environ, {
            'RCLONE_CONFIG_R2_SECRET_ACCESS_KEY': 'inbound-rclone',
            'AWS_ACCESS_KEY_ID': 'inbound-aws',
            'AWS_SECRET_ACCESS_KEY': 'inbound-aws-secret',
            'R2_ACCESS_KEY_ID': 'access',
            'R2_SECRET_ACCESS_KEY': 'secret',
            'R2_ENDPOINT': 'https://example.r2.cloudflarestorage.com',
            'SCIMAP_ALERT_WEBHOOK_URL': 'https://hooks.slack.com/services/example',
            'SCIMAP_REVIEW_API_TOKEN': 'test-review-token',
        }):
            plain = daily.child_environment()
            publishing = daily.child_environment(True)
        for name in ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY', 'R2_ENDPOINT',
                     'AWS_ACCESS_KEY_ID', 'RCLONE_CONFIG_R2_SECRET_ACCESS_KEY', 'SCIMAP_ALERT_WEBHOOK_URL'):
            self.assertNotIn(name, plain)
        self.assertNotIn('SCIMAP_ALERT_WEBHOOK_URL', publishing)
        self.assertNotIn('SCIMAP_REVIEW_API_TOKEN', plain)
        self.assertNotIn('SCIMAP_REVIEW_API_TOKEN', publishing)
        self.assertNotIn('AWS_ACCESS_KEY_ID', publishing)
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', publishing)
        self.assertEqual(publishing['R2_ACCESS_KEY_ID'], 'access')
        self.assertEqual(publishing['R2_SECRET_ACCESS_KEY'], 'secret')
        self.assertEqual(publishing['R2_ENDPOINT'], 'https://example.r2.cloudflarestorage.com')
        self.assertFalse(any(name.startswith('RCLONE_') for name in publishing))

    def test_only_publisher_uses_pool_and_selector_uses_aws_cli(self):
        captured = {}

        def fake_popen(command, stdout=None, stderr=None, env=None):
            captured['env'] = env

            class Proc:
                def wait(self, timeout=None):
                    return 0

                def poll(self):
                    return 0

            Proc.stdout = io.BytesIO(b'')
            return Proc()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(daily.os.environ, {
            'R2_ACCESS_KEY_ID': 'access',
            'R2_SECRET_ACCESS_KEY': 'secret',
            'R2_ENDPOINT': 'https://example.invalid',
        }), patch.object(daily.subprocess, 'Popen', fake_popen):
            work = Path(tmp)
            daily.execute(['python3', 'publish_termination_release.py'], work / 'publish.log', publish=True)
            publishing = captured['env']
            daily.execute(['aws', 's3api', 'put-object'], work / 'retain-upload-record.log', publish=True)
            retaining = captured['env']
            daily.execute(['python3', 'select_termination_release.py'], work / 'latest.log', publish=True)
            selecting = captured['env']
            self.assertEqual(selecting['PATH'], daily.os.environ['PATH'])
        self.assertEqual(publishing['SCIMAP_PUBLISH_CONCURRENCY'], '32')
        self.assertEqual(publishing['SCIMAP_PUBLISH_POOL_DIR'], str(work / 'publish-pool'))
        self.assertTrue(publishing['PATH'].startswith(str(daily.PUBLISHER_AWS) + daily.os.pathsep))
        self.assertNotIn('SCIMAP_PUBLISH_POOL_DIR', retaining)
        self.assertNotIn('SCIMAP_PUBLISH_POOL_DIR', selecting)
        self.assertEqual(retaining['PATH'], publishing['PATH'])
        self.assertEqual(retaining['R2_ACCESS_KEY_ID'], 'access')
        self.assertEqual(retaining['AWS_ACCESS_KEY_ID'], 'access')
        self.assertEqual(retaining['AWS_SECRET_ACCESS_KEY'], 'secret')
        for other in (publishing, selecting):
            self.assertNotIn('AWS_ACCESS_KEY_ID', other)
            self.assertNotIn('AWS_SECRET_ACCESS_KEY', other)
        self.assertEqual(selecting['R2_ACCESS_KEY_ID'], 'access')
        self.assertFalse(any(name.startswith('RCLONE_') for name in selecting))

    def test_receipt_child_reaches_shim_with_mapped_credentials(self):
        """Real execute() -> aws shim boundary, offline: credential names must arrive."""
        with tempfile.TemporaryDirectory() as tmp, patch.dict(daily.os.environ, {
            'AWS_ACCESS_KEY_ID': 'inherited-aws',
            'AWS_SECRET_ACCESS_KEY': 'inherited-aws-secret',
            'R2_ACCESS_KEY_ID': 'synthetic-access',
            'R2_SECRET_ACCESS_KEY': 'synthetic-secret',
            'R2_ENDPOINT': 'offline://receipt.invalid',
        }):
            work = Path(tmp)
            body = work / 'upload-record.json'
            body.write_text('{"status":"published","release_id":"test"}')
            log = work / 'retain-upload-record.log'
            command = ['aws', 's3api', 'put-object', '--bucket', 'scimap-private-inputs',
                       '--key', 'records/releases/test/upload-record.json', '--body', body,
                       '--if-none-match', '*', '--content-md5', 'AAAAAAAAAAAAAAAAAAAAAA==',
                       '--endpoint-url', 'offline://receipt.invalid', '--region', 'auto']
            with self.assertRaises(RuntimeError):
                daily.execute(command, log, publish=True)
            output = log.read_text()
        # The invalid endpoint stops the shim after credential validation, before any connection.
        self.assertNotIn('missing AWS_ACCESS_KEY_ID', output)
        self.assertIn('endpoint must be an http(s) URL', output)
        self.assertNotIn('synthetic-secret', output)

    def test_bad_concurrency_fails_before_capture(self):
        calls = []

        def executor(command, log, credentials):
            calls.append(log.stem)

        report, message = self.run_with(executor, {
            'R2_ACCESS_KEY_ID': 'access',
            'R2_SECRET_ACCESS_KEY': 'secret',
            'R2_ENDPOINT': 'https://example.invalid',
            'SCIMAP_PUBLISH_CONCURRENCY': '128',
        })
        self.assertEqual(calls, [])
        self.assertEqual(report['failed_stage'], 'publish')
        self.assertIn('SCIMAP_PUBLISH_CONCURRENCY', report['error'])
        self.assertIn('The public website selection stayed the same.', message)
        self.assertFalse(report['website_selection_changed'])

    def test_account_id_can_supply_the_endpoint(self):
        with patch.dict(daily.os.environ, {
            'R2_ACCESS_KEY_ID': 'access',
            'R2_SECRET_ACCESS_KEY': 'secret',
            'R2_ENDPOINT': '',
            'R2_ACCOUNT_ID': 'abc123',
        }):
            missing, _, _, endpoint = daily.publication_settings()
            self.assertEqual(missing, [])
            self.assertEqual(endpoint, 'https://abc123.r2.cloudflarestorage.com')
            publishing = daily.child_environment(True)
        self.assertEqual(publishing['R2_ENDPOINT'], 'https://abc123.r2.cloudflarestorage.com')
        self.assertEqual(publishing['R2_ACCOUNT_ID'], 'abc123')

    def test_missing_credentials_do_not_publish_or_move_pointers(self):
        calls = []

        def executor(command, log, credentials):
            calls.append(log.stem)
        report, message = self.run_with(executor, {name: '' for name in daily.PUBLICATION_NAMES})
        self.assertEqual(calls, [])
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['failed_stage'], 'publish')
        self.assertFalse(report['website_selection_changed'])
        self.assertIn('Missing publication credentials', report['error'])
        self.assertIn('latest-validated and website-release were not changed', report['error'])
        self.assertIn('stopped while preparing or uploading the candidate', message)
        self.assertIn('The public website selection stayed the same.', message)

    def test_workflow_accepts_candidate_environment_bindings_and_gates(self):
        checks = acceptance.workflow_checks(acceptance.WORKFLOW.read_text())
        for name in ('website_pin', 'hosted_runner', 'unalerted_failure', 'private_inputs', 'aws_cli_check',
                     'r2_env', 'r2_endpoint_pin', 'review_gate', 'schedule_gate', 'runtime_gate',
                     'diagnostics_retention', 'publish_default_off', 'historical_input'):
            with self.subTest(name=name):
                self.assertEqual(checks[name]['status'], 'passed', checks[name]['detail'])

    def test_workflow_rejects_one_misbound_r2_consumer(self):
        text = acceptance.WORKFLOW.read_text()
        for step_name, key, wrong_binding in (
            ('Fetch approved commuter inputs', 'R2_ACCESS_KEY_ID', '${{ secrets.R2_RECEIPTS_ACCESS_KEY_ID }}'),
            ('Run daily candidate pipeline', 'R2_SECRET_ACCESS_KEY', '${{ vars.R2_SECRET_ACCESS_KEY }}'),
            ('Retain full diagnostics in private records', 'R2_ENDPOINT', 'https://hard-coded.example.org'),
        ):
            with self.subTest(step=step_name):
                workflow = acceptance.load_workflow(text)
                step = next(step for step in workflow['jobs']['candidate']['steps'] if step.get('name') == step_name)
                step['env'][key] = wrong_binding
                checks = acceptance.workflow_checks(json.dumps(workflow))
                self.assertEqual(checks['r2_env']['status'], 'failed')

    def test_workflow_checks_reject_unenforced_gates(self):
        def mutated(job, step_key, change):
            workflow = acceptance.load_workflow(acceptance.WORKFLOW.read_text())
            step = next(step for step in workflow['jobs'][job]['steps'] if step_key in (step.get('id'), step.get('name')))
            change(step)
            return acceptance.workflow_checks(json.dumps(workflow))

        def replace_run(old, new):
            def change(step):
                self.assertIn(old, step['run'])
                step['run'] = step['run'].replace(old, new)
            return change

        for check, job, step_key, change in (
            ('private_inputs', 'candidate', 'inputs',
             lambda step: step['env'].update(SCIMAP_OSF_DISTRICT_URL='https://wrong.invalid/')),
            ('private_inputs', 'candidate', 'inputs',
             lambda step: step['env'].update(SCIMAP_PRIVATE_BUCKET='scimap-data')),
            ('aws_cli_check', 'candidate', 'Check pinned runtime',
             replace_run('aws s3api put-object help', '# aws s3api put-object help')),
            ('runtime_gate', 'preflight', 'Require operations acceptance before a hosted run',
             replace_run('test "$READY" = true', 'true')),
            ('publish_default_off', 'candidate', 'daily',
             replace_run('flags=()', 'flags=(--publish)')),
            ('diagnostics_retention', 'candidate', acceptance.DIAGNOSTICS_STEP,
             replace_run('python3 scripts/retain_daily_diagnostics.py', '# python3 scripts/retain_daily_diagnostics.py')),
            ('diagnostics_retention', 'candidate', acceptance.DIAGNOSTICS_STEP,
             lambda step: step.update({'if': 'success()'})),
            ('r2_endpoint_pin', 'candidate', 'r2_endpoint',
             replace_run('test "$R2_ENDPOINT" =', 'test -n "$R2_ENDPOINT" || test "$R2_ENDPOINT" =')),
            ('r2_endpoint_pin', 'candidate', 'r2_endpoint',
             lambda step: step.update({'continue-on-error': True})),
        ):
            with self.subTest(check=check, step=step_key):
                self.assertEqual(mutated(job, step_key, change)[check]['status'], 'failed')

    def test_workflow_pins_publisher_and_private_inputs(self):
        workflow = acceptance.load_workflow(acceptance.WORKFLOW.read_text())
        jobs = workflow['jobs']
        self.assertEqual({job['runs-on'] for job in jobs.values()}, {'ubuntu-latest'})
        self.assertEqual(jobs['candidate']['timeout-minutes'], 180)
        self.assertEqual(workflow['permissions']['actions'], 'write')
        self.assertEqual(jobs['report-unalerted-failure']['if'],
                         "(failure() || cancelled()) && needs.candidate.outputs.slack_reported != 'true'")
        steps = jobs['candidate']['steps']
        website, = [step['with'] for step in steps if step.get('with', {}).get('repository') == 'clvcooke/scimap']
        self.assertEqual(website['ref'], '9c138a1c69db053a6492606fb70d1b43191a5cbb')
        inputs = next(step for step in steps if step.get('id') == 'inputs')['env']
        self.assertEqual(inputs['SCIMAP_PRIVATE_BUCKET'], 'scimap-private-inputs')
        self.assertEqual(inputs['SCIMAP_PRIVATE_KEY'], 'inputs/county_commute_NIH.csv')

    def test_hosted_public_artifact_allowlist_and_private_capture(self):
        workflow = acceptance.load_workflow(acceptance.WORKFLOW.read_text())
        uploads = [(name, [line.strip() for line in step['with']['path'].splitlines() if line.strip()])
                   for name, job in workflow['jobs'].items() for step in job['steps']
                   if step.get('uses', '').partition('@')[0].lower() == 'actions/upload-artifact']
        self.assertEqual(uploads, [('candidate', [
            '${{ runner.temp }}/termination-${{ github.run_id }}-${{ github.run_attempt }}/release/inputs/scientific-run.json',
        ])])
        steps = workflow['jobs']['candidate']['steps']
        for identifier, stage in (('inputs', 'inputs'), ('daily', 'candidate')):
            step = next(step for step in steps if step.get('id') == identifier)
            code, calls = acceptance.run_steps([step], {'INPUT_DIR': '/inputs', 'PUBLISH': 'true', 'HISTORICAL': 'true'},
                                               private_log=f'daily-{stage}-1-1.log')
            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 1)

    def test_private_log_cannot_also_be_streamed_to_actions(self):
        for stream in ('', '>&2'):
            step = {'run': f'python3 fetch 2>&1 | tee "$RUNNER_TEMP/private.log" {stream}'}
            with self.subTest(stream=stream), self.assertRaisesRegex(AssertionError, 'public log'):
                acceptance.run_steps([step], {}, private_log='private.log')

    def test_failed_validation_does_not_publish_or_move_pointers(self):
        calls = []

        def executor(command, log, credentials):
            calls.append(log.stem)
            if log.stem != 'science':
                return
            analysis = log.parent / 'analysis'
            analysis.mkdir()
            analysis.joinpath('run-report.json').write_text(json.dumps({
                'status': 'failed',
                'validation': {
                    'mode': 'enforce',
                    'status': 'failed',
                    'errors': ['source_schema:nih_v3_terminations.csv'],
                    'warnings': [],
                    'checks': [],
                },
            }))
        report, message = self.run_with(executor, {
            'R2_ACCESS_KEY_ID': 'test-access',
            'R2_SECRET_ACCESS_KEY': 'test-secret',
            'R2_ENDPOINT': 'https://example.invalid',
        })
        self.assertEqual(calls, ['capture', 'science'])
        self.assertEqual(report['failed_stage'], 'science')
        self.assertFalse(report['website_selection_changed'])
        self.assertIn('enforced validation', report['error'])
        self.assertIn('stopped while checking the NIH and NSF data', message)
        self.assertIn('The public website selection stayed the same.', message)


    def test_execute_keeps_the_stage_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'capture.log'
            daily.execute(['/bin/echo', 'hello-stage'], log, publish=False)
            self.assertEqual(log.read_text().strip(), 'hello-stage')

    def test_execute_failure_keeps_the_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'publish.log'
            with self.assertRaises(RuntimeError) as caught:
                daily.execute(['/bin/sh', '-c', 'echo boom; exit 7'], log, publish=False)
            self.assertIn('Exit 7', str(caught.exception))
            self.assertIn('boom', str(caught.exception))
            self.assertIn('boom', log.read_text())

    def test_slack_reported_marker_writes_the_step_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'output')
            with patch.dict(daily.os.environ, {'GITHUB_OUTPUT': path}):
                daily.mark_slack_reported()
            self.assertEqual(Path(path).read_text(), 'slack_reported=true\n')


if __name__ == '__main__':
    unittest.main()
