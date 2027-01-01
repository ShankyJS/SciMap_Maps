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
from urllib.error import HTTPError

import daily_termination_acceptance as acceptance
import run_daily_terminations as daily


RELEASE_ID = '2026-10-26-daily-20261026T131500Z-1234abcd'


class DailyTests(unittest.TestCase):
    def exercise(self, fail=None, publish=True, historical=False, *, reference_match=False,
                 data_warning=False, coverage_warning=True, summary_release=None,
                 review_config=None, review_response=201, review_body=b'', alert_delivered=True, grant_snapshot=True,
                 compare_live=False, review_failure=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        website = root / 'scimap' / 'scripts'
        website.mkdir(parents=True)
        for name in ('build_termination_release.py', 'publish_termination_release.py', 'select_termination_release.py'):
            (website / name).touch()
        public_read = self.public_snapshot(root / 'run/release')
        flags = [flag for flag, enabled in (('--publish', publish), ('--historical', historical),
                                            ('--compare-live', compare_live)) if enabled]
        args = daily.parse_args(['--as-of', '2026-10-26', '--scimap', str(website.parent),
            '--output', str(root / 'run'), '--notify', '--release-id', RELEASE_ID,
            '--source-baseline', str(root), '--county-commute', str(root / 'county'),
            '--district-commute', str(root / 'district'), '--reference-output', str(root),
            '--release-python', 'python', *flags])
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
                    'schema_version': 1, 'release_id': RELEASE_ID,
                    'as_of': '2026-10-26',
                    'reporting_week': '2026-10-23',
                    'artifacts': {'tables': {}},
                    'sources': {'freshness': {
                        'nih_v3_terminations.csv': {'latest_event_on_or_before_as_of': '2026-10-22', 'rows': 5736},
                        'nsf_terminations.csv': {'latest_event_on_or_before_as_of': '2026-05-13', 'rows': 2018},
                    }},
                    'release_validation': {'status': 'passed',
                                           'warnings': ['Guam missing geometry'] if coverage_warning else []},
                }
                if summary_release is not None:
                    manifest['review_summary'] = {'schema_version': 1, 'release_id': summary_release}
                self.builder_manifest = json.dumps(manifest).encode()
                (root / 'run/release/manifest.json').write_bytes(self.builder_manifest)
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
        publish_env.update(SCIMAP_OPERATIONS_URL='', SCIMAP_REVIEW_API_TOKEN='', SCIMAP_REVIEW_CARDS_ENABLED='true',
                           SCIMAP_PRODUCTION_REVIEWER_IDS='U33333333,U11111111,U22222222', GITHUB_EVENT_NAME='workflow_dispatch')
        publish_env.update(review_config if review_config is not None else {
            'SCIMAP_OPERATIONS_URL': 'https://ops.example.org', 'SCIMAP_REVIEW_API_TOKEN': 'test-review-token',
        })
        output = root / 'github-output'
        publish_env.update(GITHUB_OUTPUT=str(output), GITHUB_SERVER_URL='https://github.com',
                           GITHUB_REPOSITORY='scienceimpacts/SciMap_Maps', GITHUB_RUN_ID='123')
        with (patch.dict(daily.os.environ, publish_env),
              patch.object(daily.grant_diff, 'build_opener') as baseline,
              patch.object(daily.grant_diff, 'sleep'),
              patch.object(daily.grant_diff, 'org_totals', return_value={
                  agency: {model: {'grants': 0, 'dollars': '0.00'} for model in ('current', 'cumulative')}
                  for agency in daily.grant_diff.ORG_DOWNLOADS}),
              patch.object(daily.alerts, 'webhook_from_env', return_value='test'),
              patch.object(daily.alerts, 'send', return_value=alert_delivered) as send,
              patch.object(daily.reviews, 'build_opener') as opener):
            baseline.return_value.open.side_effect = public_read
            self.requests = []
            response = opener.return_value.open.return_value
            response.__enter__.return_value.status = review_response
            response.__enter__.return_value.read.return_value = review_body

            def post(request, *, timeout):
                self.assertEqual(calls[-1][0], 'latest')
                self.requests.append(request)
                if review_response not in (200, 201):
                    raise HTTPError(request.full_url, review_response, 'refused', {},
                                    io.BytesIO(b'{"error":"invalid_comparison_url"}'))
                return response

            opener.return_value.open.side_effect = post
            if fail:
                with self.assertRaises(RuntimeError):
                    daily.run(args, executor)
            elif review_response not in (200, 201) or review_failure:
                with self.assertRaises(daily.reviews.ReviewRequestError):
                    daily.run(args, executor)
            else:
                daily.run(args, executor)
            if (not publish or historical) and not compare_live:
                baseline.assert_not_called()
                if not fail:
                    self.assertEqual((root / 'run/release/manifest.json').read_bytes(), self.builder_manifest)
            self.messages = [call.args[1] for call in send.call_args_list if call.args[1]]
            if fail:
                self.assertIn('Hold publication', self.messages[-1])
                self.assertNotIn('Institution Example', self.messages[-1])
        self.slack_output = output.read_text() if output.exists() else ''
        report = json.loads((root / 'run/daily-report.json').read_text())
        if self.requests:
            self.manifest_sha = sha256((root / 'run/release/manifest.json').read_bytes()).hexdigest()
        return calls, commands, report

    def public_snapshot(self, release):
        diff = daily.grant_diff
        old = json.dumps({spec.agency: [['old', 'termination_date' if spec.agency == 'NSF' else None,
                                        {field.name: None for field in spec.fields}]]
                          for spec in diff.FIELDS}).encode()
        manifest = json.dumps({'schema_version': 1, 'release_id': 'live', 'reporting_week': '2026-10-23',
                               'as_of': '2026-10-24',
                               'grant_diff': {'schema_version': 1}, 'artifacts': {'tables': {'grant_review': {
                                   'path': 'tables/grant_review.json', 'bytes': len(old),
                                   'sha256': sha256(old).hexdigest()}}}}).encode()
        base = 'https://data.scienceimpacts.org/terminations/releases/live'
        selection = json.dumps({'schema_version': 1, 'release_id': 'live', 'manifest_url': f'{base}/manifest.json',
                                'manifest_sha256': sha256(manifest).hexdigest()}).encode()
        bodies = {'https://scienceimpacts.org/termination-selection.json': selection,
                  f'{base}/manifest.json': manifest, f'{base}/tables/grant_review.json': old}

        def public_read(request, timeout):
            prefix = f'{diff.PUBLIC_BASE}/releases/{RELEASE_ID}/'
            body = ((release / request.full_url[len(prefix):]).read_bytes()
                    if request.full_url.startswith(prefix) else bodies[request.full_url])
            response = io.BytesIO(body)
            response.headers = {'Content-Length': str(len(body))}
            return response

        return public_read

    def test_compare_live_builds_public_tables_without_publishing(self):
        calls, commands, report = self.exercise(publish=False, compare_live=True)
        self.assertEqual(calls, [('capture', False), ('science', False), ('build', False)])
        self.assertFalse(report['publish'])
        self.assertFalse(self.requests)
        self.assertIn('test build finished', self.messages[-1])
        self.assert_grant_tables(Path(dict(commands)['build'][-1]))

    def test_account_only_historical_upload_explicitly_compares_without_selecting(self):
        calls, commands, _ = self.exercise(historical=True, compare_live=True,
                                           review_config={'R2_ENDPOINT': '', 'R2_ACCOUNT_ID': 'abc123'})
        self.assertNotIn(('latest', True), calls)
        self.assertFalse(self.requests)
        self.assertIn('https://abc123.r2.cloudflarestorage.com', dict(commands)['retain-upload-record'])
        self.assert_grant_tables(Path(dict(commands)['publish'][2]))

    def assert_grant_tables(self, release):
        manifest = json.loads((release / 'manifest.json').read_bytes())
        public = manifest['grant_diff']
        self.assertEqual(public['counts'], {'insertions': 2, 'deletions': 2, 'modifications': 0})
        self.assertEqual(len(json.loads((release / 'tables/grant_changes.json').read_bytes())), 4)
        self.assertEqual(manifest['artifacts']['tables']['grant_review']['sha256'],
                         sha256((release / 'tables/grant_review.json').read_bytes()).hexdigest())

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
            release_python='python', publish=publish, historical=False, compare_live=False)
        with patch.dict(daily.os.environ, publish_env), patch.object(daily.alerts, 'webhook_from_env', return_value='test'), patch.object(daily.alerts, 'send') as send:
            with self.assertRaises(RuntimeError):
                daily.run(args, executor)
            message = [call.args[1] for call in send.call_args_list if call.args[1]][-1]
        report = json.loads((root / 'run/daily-report.json').read_text())
        self.assertFalse((root / 'run/upload-record.json').exists())
        self.assertFalse((root / 'run/selection-record.json').exists())
        return report, message

    def test_daily_dispatch_publishes_then_advances_latest_only(self):
        calls, commands, report = self.exercise()
        self.assert_grant_tables(Path(dict(commands)['publish'][2]))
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
            'reviewerIds': ['U33333333', 'U11111111', 'U22222222'],
            'dataCutoff': '2026-10-26',
            'previewUrl': f'https://terminations-candidate.scimap.pages.dev/grants?release={RELEASE_ID}',
            'comparisonUrl': f'https://scienceimpacts.org/review/{RELEASE_ID}',
            'sources': {
                'changes': {'publicCutoff': '2026-10-24', 'modified': 0, 'added': 2, 'removed': 2, 'spendingUpdated': 0},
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
        calls, commands, report = self.exercise(historical=True, coverage_warning=False)
        self.assertFalse((Path(dict(commands)['publish'][2]) / 'tables').exists())
        self.assertEqual(calls[-2:], [('publish', True), ('retain-upload-record', True)])
        self.assertEqual(self.requests, [])
        self.assertNotIn('review_request', report)
        self.assertEqual(self.messages, [])

    def test_local_default_never_publishes(self):
        calls, commands, _ = self.exercise(publish=False, grant_snapshot=True)
        tables = Path(dict(commands)['build'][-1]) / 'tables'
        for name in ('grant_changes.json', 'grant_review.json'):
            self.assertFalse((tables / name).exists())
        self.assertEqual(calls[-1][0], 'build')
        self.assertIn('test build finished', self.messages[-1])
        self.assertNotIn('/review/', '\n'.join(self.messages))
        self.assertEqual(self.requests, [])

    def test_review_requires_matching_summary_if_present_and_valid_grant_tables(self):
        for options in ({'summary_release': 'other'}, {'grant_snapshot': False}):
            with self.subTest(options=options):
                _, _, report = self.exercise(review_failure=True, **options)
                self.assertEqual(report['failed_stage'], 'review-request')
                self.assertFalse(self.requests)

    def test_review_refuses_changed_live_baseline(self):
        original = daily.grant_diff.live_selection
        with patch.object(daily.grant_diff, 'live_selection',
                          side_effect=lambda get=None: original(get) if get else ('live', 'b' * 64)):
            _, _, report = self.exercise(review_failure=True)
        self.assertFalse(self.requests)
        self.assertIn('no longer live', report['review_request_error'])

    def test_active_release_suppresses_only_the_card(self):
        with patch.object(daily, 'note') as note:
            calls, _, report = self.exercise(review_response=200,
                review_body=b'{"suppressed":true,"reason":"active_release"}')
        self.assertEqual(calls[-1][0], 'latest')
        self.assertEqual(report['status'], 'passed')
        self.assertEqual(report['review_request'], 'suppressed')
        self.assertEqual(report['review_request_reason'], 'active_release')
        self.assertEqual(report['stages'][-1], {'stage': 'review-request', 'status': 'suppressed'})
        note.assert_any_call('Slack review request suppressed: active_release')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.messages, [])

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

    def test_enabled_review_fails_when_either_setting_missing(self):
        for config in ({'SCIMAP_OPERATIONS_URL': 'https://ops.example.org'},
                       {'SCIMAP_REVIEW_API_TOKEN': 'test-review-token'}):
            with self.subTest(config=config):
                _, _, report = self.exercise(review_config=config, review_failure=True)
                self.assertFalse(self.requests)
                self.assertEqual(report['failed_stage'], 'review-request')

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
            'SCIMAP_PRODUCTION_REVIEWER_IDS': 'private',
        }):
            plain = daily.child_environment()
            publishing = daily.child_environment(True)
        for name in ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY', 'R2_ENDPOINT',
                     'AWS_ACCESS_KEY_ID', 'RCLONE_CONFIG_R2_SECRET_ACCESS_KEY', 'SCIMAP_ALERT_WEBHOOK_URL'):
            self.assertNotIn(name, plain)
        self.assertNotIn('SCIMAP_ALERT_WEBHOOK_URL', publishing)
        self.assertNotIn('SCIMAP_REVIEW_API_TOKEN', plain)
        self.assertNotIn('SCIMAP_REVIEW_API_TOKEN', publishing)
        self.assertNotIn(daily.reviews.REVIEWERS_ENV, plain)
        self.assertNotIn(daily.reviews.REVIEWERS_ENV, publishing)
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
        for name in checks:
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

    def test_staging_jobs_do_not_inherit_daily_publication_or_failure_alerts(self):
        workflow = acceptance.load_workflow(acceptance.WORKFLOW.read_text())
        jobs = workflow['jobs']
        build, publish, review = jobs['staging-build'], jobs['staging-publish'], jobs['staging']
        manual = 'workflow_dispatch'
        self.assertTrue(acceptance.routed(build, manual, 'staging'))
        self.assertFalse(acceptance.routed(build, manual, 'daily'))
        self.assertFalse(acceptance.routed(build, 'schedule', 'staging'))
        self.assertFalse(acceptance.routed(build, manual, 'staging', ref='refs/heads/topic'))
        self.assertFalse(acceptance.routed(build, manual, 'staging', repo='fork/maps'))
        self.assertEqual(publish['needs'], 'staging-build')
        preview = jobs['staging-preview']
        self.assertEqual(preview['needs'], ['staging-build', 'staging-publish'])
        self.assertEqual(review['needs'], ['staging-build', 'staging-preview'])
        for job, target in [(publish, 'staging'), (preview, 'staging'), (review, 'staging'), (jobs['candidate'], 'daily')]:
            for result in ('success', 'skipped', 'failure', 'cancelled'):
                self.assertEqual(acceptance.routed(job, manual, target, result=result), result == 'success')
        self.assertFalse(workflow.get('env'))
        for job in (build, publish, preview, review):
            self.assertEqual(job['permissions'], {'contents': 'read'})
            self.assertEqual(job['environment'], 'scimap-staging-publish')
            self.assertFalse(job.get('env'))
            for step in job['steps']:
                self.assertNotIn('if', step)
                self.assertFalse(step.get('continue-on-error'))
        trusted, pins, python, pip, r, tools, maps, website, generate, check, upload = build['steps']
        main, download, recheck, store, retain = publish['steps']
        checkout, driver, render = preview['steps']
        self.assertNotIn('secrets.', str(preview))
        self.assertIn('--staging-preview', render['run'])
        self.assertEqual(render['id'], 'preview')
        self.assertEqual(preview['outputs'], {key: '${{ steps.preview.outputs.' + key + ' }}' for key in ('digest', 'evidence')})
        reviewer, send = review['steps']
        self.assertEqual(reviewer['uses'], main['uses'])
        self.assertEqual(reviewer['with'], {'persist-credentials': False, 'sparse-checkout': 'scripts'})
        for step in (trusted, main, maps, website):
            self.assertEqual(step['uses'].split('@')[0], 'actions/checkout')
            self.assertFalse(step['with']['persist-credentials'])
        self.assertEqual(trusted['with'], {'path': 'trusted', 'persist-credentials': False})
        self.assertFalse(main['with']['sparse-checkout-cone-mode'])
        self.assertCountEqual(main['with']['sparse-checkout'].splitlines(), [
            '/scripts/', '/external-inputs.lock.csv', '/data/states.csv', '/data/state_and_county_fips_master.csv'])
        self.assertEqual(maps['with'], {'path': 'analysis', 'ref': '${{ inputs.maps_sha }}', 'persist-credentials': False})
        self.assertEqual(website['with'], {'repository': 'clvcooke/scimap', 'path': 'website',
                                          'ref': '${{ inputs.website_sha }}', 'persist-credentials': False})
        for step in (trusted, maps, website, python, pip, r, upload, main, download):
            self.assertFalse(step.get('env'))
        self.assertEqual(python['with'], {'python-version': '3.12'})
        self.assertEqual(r['uses'].split('@')[0], 'r-lib/actions/setup-r')
        record = '''printf '%s\\0' "$@" > "$STUB_ARGV.$$"'''
        self.assertEqual(acceptance.run_steps([pip], {}, tools={'python': record}),
                         (0, [['-m', 'pip', 'install', '-r', 'trusted/requirements-daily.txt']]))
        self.assertEqual(tools['env'], {'R_LIBS_USER': '${{ runner.temp }}/R-library'})
        setup = '''mkdir trusted
        export R_LIBS_USER="$RUNNER_TEMP/R-library"
        bash() { python3 "$@"; }
        '''
        code, calls = acceptance.run_steps([{'run': setup + tools['run']}], {}, tools={'Rscript': record})
        self.assertEqual(code, 0)
        self.assertIn(['scripts/install_locked_r_packages.R', 'r-packages.lock.csv'], calls)
        self.assertEqual([c[0] for c in calls if len(c) == 2 and c[1].endswith('/daily-tools')],
                         ['trusted/scripts/install_daily_toolchain.sh'])
        self.assertEqual(generate['env'], {'MAPS_SHA': '${{ inputs.maps_sha }}', 'WEBSITE_SHA': '${{ inputs.website_sha }}'})
        self.assertNotIn('working-directory', generate)
        self.assertEqual(build['outputs'], {'manifest': '${{ steps.build.outputs.manifest }}',
                                            'cutoff': '${{ steps.build.outputs.cutoff }}'})
        self.assertEqual(generate['id'], 'build')
        approved = {'APPROVED_MAPS_SHA': '${{ vars.SCIMAP_STAGING_MAPS_SHA }}',
                    'APPROVED_WEBSITE_SHA': '${{ vars.SCIMAP_STAGING_WEBSITE_SHA }}'}
        endpoint = {'R2_ENDPOINT': '${{ vars.R2_ENDPOINT }}'}
        self.assertEqual(pins['env'], {**approved, **endpoint, **{
            name: '${{ secrets.' + name + ' }}' for name in ('R2_RECEIPTS_ACCESS_KEY_ID', 'R2_RECEIPTS_SECRET_ACCESS_KEY')}})
        self.assertEqual(pins['working-directory'], 'trusted')
        self.assertEqual(check['working-directory'], 'trusted')
        self.assertNotIn('working-directory', recheck)
        built = '${{ needs.staging-build.outputs.manifest }}'
        for step, source in [(check, 'steps.build'), (recheck, 'needs.staging-build')]:
            self.assertEqual(step['env'], dict(approved, BUILT_MANIFEST_SHA256='${{ ' + source + '.outputs.manifest }}',
                             REQUESTED_CUTOFF='${{ ' + source + '.outputs.cutoff }}',
                             PUBLIC_RELEASE_PATHS='${{ vars.SCIMAP_STAGING_PUBLIC_RELEASE_PATHS }}',
                             PUBLIC_TILE_LAYERS='${{ vars.SCIMAP_STAGING_PUBLIC_TILE_LAYERS }}'))
        self.assertEqual(store['env'], {**approved, **endpoint, 'BUILT_MANIFEST_SHA256': built, **{
            name: '${{ secrets.' + name + ' }}' for name in ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY')}})
        self.assertEqual(retain['env'], dict(pins['env'], BUILT_MANIFEST_SHA256=built))
        self.assertEqual(render['env'], dict(approved, BUILT_MANIFEST_SHA256=built,
                                             STAGING_DEPLOYMENT='${{ vars.SCIMAP_STAGING_DEPLOYMENT }}'))
        self.assertEqual(send['env'], {**render['env'],
            'STAGING_EVIDENCE': '${{ needs.staging-preview.outputs.evidence }}',
            'EVIDENCE_SHA256': '${{ needs.staging-preview.outputs.digest }}',
            'SCIMAP_OPERATIONS_URL': '${{ vars.SCIMAP_OPERATIONS_URL }}',
            'SCIMAP_STAGING_CHANNEL_ID': '${{ vars.SCIMAP_STAGING_CHANNEL_ID }}',
            'SCIMAP_STAGING_REVIEW_API_TOKEN': '${{ secrets.SCIMAP_STAGING_REVIEW_API_TOKEN }}',
            'SCIMAP_STAGING_REVIEW_CARDS_ENABLED': '${{ vars.SCIMAP_STAGING_REVIEW_CARDS_ENABLED }}'})
        runner = 'scripts/run_daily_terminations.py'
        for step, argv in [(pins, [runner, '--staging-inputs']), (check, ['-Es', runner, '--staging-handoff']),
                           (recheck, ['-Es', runner, '--staging-handoff']),
                           (retain, ['-Es', runner, '--staging-record']),
                           (store, ['-Es', runner, '--staging-publish']), (send, [runner, '--staging-review'])]:
            self.assertEqual(acceptance.run_steps([step], {}), (0, [argv]))
        name = 'staging-${{ github.run_id }}-${{ github.run_attempt }}'
        path = '${{ runner.temp }}/' + name
        self.assertEqual(upload['uses'], 'actions/upload-artifact@v4')
        self.assertEqual(upload['with'], {'name': name, 'path': path + '/public', 'if-no-files-found': 'error', 'retention-days': 1})
        self.assertEqual(download, {'uses': 'actions/download-artifact@v4', 'with': {'name': name, 'path': path + '/release'}})

    def test_staging_build_emits_requested_cutoff_and_existing_manifest_digest(self):
        steps = acceptance.load_workflow(acceptance.WORKFLOW.read_text())['jobs']['staging-build']['steps']
        step = next(s for s in steps if s.get('id') == 'build')
        git = 'echo "$2"'
        env = {'MAPS_SHA': 'analysis', 'WEBSITE_SHA': 'website', 'GITHUB_WORKSPACE': '/work', 'SECRET': 'x'}
        record = '''printf '%s\\0' "$@" > "$STUB_ARGV.$$"'''
        for key in ('MAPS_SHA', 'WEBSITE_SHA'):
            self.assertEqual(acceptance.run_steps([step], {**env, key: 'wrong'}, tools={'git': git, 'docker': record}), (1, []))
        self.assertNotEqual(acceptance.run_steps([step], env, tools={'git': git, 'docker': record})[0], 0)
        stub = record + """
        mkdir -p "$RUNNER_TEMP/sandbox/staging-1-1/release"
        printf 'fixture' > "$RUNNER_TEMP/sandbox/staging-1-1/release/manifest.json" """
        utc = '''test "$*" = "-u +%F" && mkdir "$RUNNER_TEMP/date-read" && echo 2026-12-15'''
        code, calls = acceptance.run_steps([step], env, tools={'git': git, 'docker': stub, 'date': utc},
            expected_files={'output': 'manifest=' + sha256(b'fixture').hexdigest() + '\ncutoff=2026-12-15\n'})
        self.assertEqual(code, 0)
        [argv] = calls
        split = argv.index('python3')
        box, command = argv[:split], argv[split + 1:]
        self.assertEqual(command[0], 'scripts/run_daily_terminations.py')
        self.assertIn('--compare-live', command)
        command.remove('--compare-live')
        args = daily.parse_args(command[1:])
        self.assertFalse(args.notify or args.publish or args.historical)
        self.assertEqual(args.release_id, 'staging-1-1')
        self.assertEqual(args.as_of, '2026-12-15')
        temp = Path(args.output).parents[1]
        self.assertEqual(Path(args.output), temp / 'sandbox/staging-1-1')
        self.assertEqual(Path(args.county_commute), temp / 'staging-inputs/county_commute_NIH.csv')
        self.assertEqual(Path(args.district_commute), temp / 'staging-inputs/home_119_workTR.csv')
        mounts = [box[i + 1] for i, flag in enumerate(box) if flag == '-v']
        readonly = ['/usr', '/opt', '/etc/alternatives', '/etc/ssl/certs', '/etc/ld.so.cache',
                    temp / 'R-library', temp / 'daily-tools', temp / 'staging-inputs']
        writable = ['/work/analysis', '/work/website', temp / 'sandbox']
        self.assertCountEqual(mounts, [f'{path}:{path}:ro' for path in readonly] + [f'{path}:{path}' for path in writable])
        passed = [box[i + 1].split('=')[0] for i, flag in enumerate(box) if flag == '-e']
        self.assertEqual(passed, ['PATH', 'R_LIBS_USER', 'HOME', 'TMPDIR', 'LANG', 'TZ'])

    @unittest.skipUnless(sys.platform == 'linux' and os.environ.get('GITHUB_ACTIONS'), 'runs the real container on hosted Linux')
    def test_candidate_cannot_reach_the_trusted_checkout_tools_or_environment(self):
        steps = acceptance.load_workflow(acceptance.WORKFLOW.read_text())['jobs']['staging-build']['steps']
        step = next(s for s in steps if s.get('id') == 'build')
        candidate = """
import json, os, sys
from pathlib import Path
found = [name for name in os.environ if name.startswith(('GITHUB', 'ACTIONS', 'RUNNER', 'R2_', 'SECRET'))]
targets = json.loads(Path('targets.json').read_text())
readable = {path: Path(path).read_text() for path in targets['canaries'] if os.access(path, os.R_OK)}
for target in targets['canaries'] + targets['tools']:
    try:
        with open(target, 'a') as handle:
            handle.write('tampered')
        found.append(target)
    except OSError:
        pass
release = Path(sys.argv[sys.argv.index('--output') + 1]) / 'release'
release.mkdir(parents=True)
(release / 'manifest.json').write_text(json.dumps({'found': found, 'readable': readable, 'processes': len([p for p in os.listdir('/proc') if p.isdigit()])}))
"""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp).resolve()
            for name in ('bin', 'R-library', 'daily-tools', 'staging-inputs', 'trusted', 'website', 'analysis/scripts'):
                (tmp / name).mkdir(parents=True)
            hidden = ['trusted/check.py', 'github_env', 'github_path', 'output']
            visible = ['R-library/package', 'daily-tools/tool', 'staging-inputs/county']
            protected = [tmp / name for name in hidden + visible]
            for path in protected:
                path.write_text(f'canary-{path.name}\n')
            targets = {'canaries': list(map(str, protected)),
                       'tools': [sys.executable, '/usr/bin/tampered', '/opt/tampered', '/etc/ssl/certs/tampered']}
            (tmp / 'analysis/targets.json').write_text(json.dumps(targets))
            (tmp / 'analysis/scripts/run_daily_terminations.py').write_text(candidate)
            (tmp / 'bin/git').write_text('#!/bin/sh\necho "$2"\n')
            (tmp / 'bin/git').chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp / 'bin'}:{os.environ['PATH']}", RUNNER_TEMP=str(tmp), GITHUB_WORKSPACE=str(tmp),
                       GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='1', GITHUB_OUTPUT=str(tmp / 'output'), SECRET='x',
                       GITHUB_ENV=str(tmp / 'github_env'), GITHUB_PATH=str(tmp / 'github_path'),
                       MAPS_SHA='analysis', WEBSITE_SHA='website')
            result = subprocess.run(['bash', '-e', '-c', step['run']], cwd=tmp, env=env, capture_output=True, text=True)
            log = tmp / 'staging-build.log'
            self.assertEqual(result.returncode, 0, result.stderr + (log.read_text() if log.exists() else ''))
            seen = json.loads((tmp / 'staging-1-1/release/manifest.json').read_text())
            expected = {str(tmp / name): f'canary-{Path(name).name}\n' for name in visible}
            self.assertEqual(seen, {'found': [], 'readable': expected, 'processes': 1})
            for path in protected:
                self.assertNotIn('tampered', path.read_text())

    def test_hosted_public_artifact_allowlist_and_private_capture(self):
        jobs = acceptance.load_workflow(acceptance.WORKFLOW.read_text())['jobs']
        uploads = [(name, step['with']['path']) for name, job in jobs.items() for step in job['steps']
                   if step.get('uses', '').startswith('actions/upload-artifact@')]
        self.assertCountEqual(uploads, [
            ('candidate', '${{ runner.temp }}/termination-${{ github.run_id }}-${{ github.run_attempt }}/release/inputs/scientific-run.json'),
            ('staging-build', '${{ runner.temp }}/staging-${{ github.run_id }}-${{ github.run_attempt }}/public')])
        for stage, key in [('inputs', 'inputs'), ('candidate', 'daily')]:
            step = next(s for s in jobs['candidate']['steps'] if s.get('id') == key)
            code, _ = acceptance.run_steps([step], {'INPUT_DIR': '/inputs', 'PUBLISH': 'false', 'HISTORICAL': 'false'},
                                          expected_files={f'daily-{stage}-1-1.log': 'out\nerr\n'})
            self.assertEqual(code, 0)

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
