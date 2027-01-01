import io
import json
from hashlib import sha256
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

import termination_reviews as reviews

MANIFEST = (b'{"release_id":"daily-1","as_of":"2026-10-26",'
            b'"review_summary":{"release_id":"daily-1","schema_version":1}}\n')
RECEIPT = {'release_id': 'daily-1', 'manifest_sha256': sha256(MANIFEST).hexdigest()}
CONFIG = {'SCIMAP_OPERATIONS_URL': 'https://ops.example.org', 'SCIMAP_REVIEW_API_TOKEN': 'test-token',
          reviews.REVIEWERS_ENV: 'U11111111,U22222222,U33333333'}


class ReviewSummaryTests(unittest.TestCase):
    def deliver(self, grants, cutoff='2026-10-01', release='live', corrupt=False):
        diff = reviews.grant_diff
        public = json.dumps({'schema_version': 1, 'release_id': release, 'as_of': cutoff}).encode()
        digest = sha256(public).hexdigest()
        files = {'tables/grant_changes.json': json.dumps(grants).encode(), 'tables/grant_review.json': b'{}'}
        tables = {name: {'path': path, 'bytes': len(files[path]), 'sha256': sha256(files[path]).hexdigest()}
                  for name in ('grant_review', 'grant_changes') for path in [f'tables/{name}.json']}
        totals = {agency: {model: {'grants': 0, 'dollars': '0.00'} for model in ('current', 'cumulative')}
                  for agency in diff.ORG_DOWNLOADS}
        comparison = dict(schema_version=1, status='compared', reason=None, baseline_release_id='live',
                          baseline_manifest_sha256=digest, candidate_release_id='daily-1',
                          counts=diff.count_categories(grants), totals=dict(before=totals, after=totals))
        raw = json.dumps(dict(json.loads(MANIFEST), schema_version=1, grant_diff=comparison,
                              artifacts={'tables': tables})).encode()
        receipt = dict(RECEIPT, manifest_sha256=sha256(raw).hexdigest())
        urls = {f'{diff.PUBLIC_BASE}/releases/daily-1/{path}': data for path, data in files.items()}
        urls[f'{diff.PUBLIC_BASE}/releases/live/manifest.json'] = public + (b' ' if corrupt else b'')
        response = MagicMock()
        response.__enter__.return_value.status = 201
        opener = Mock(return_value=response)
        with patch.object(diff, 'fetch', side_effect=urls.__getitem__), patch.object(
                diff, 'live_selection', return_value=('live', digest)):
            self.assertTrue(reviews.send(raw, receipt, environ=CONFIG, opener=opener))
        return json.loads(opener.call_args.args[0].data)

    def test_large_comparison_counts_each_modified_grant_once(self):
        spending = {'field': 'spent_at_disruption', 'before': '1.00', 'after': '2.00'}
        other = {'field': 'current_loss', 'before': '3.00', 'after': '2.00'}
        mixed = [{'changes': [other, spending]}, {'changes': [spending]}]
        grants = [dict(agency='NIH', grant_id=str(i), category='modification',
                       records=mixed if i < 2600 else [{'changes': [other]}]) for i in range(3250)]
        for category, size in [('insertion', 2), ('deletion', 30)]:
            grants.extend(dict(agency='NIH', grant_id=f'{category}-{i}', category=category, records=mixed)
                          for i in range(size))
        body = self.deliver(grants)
        self.assertEqual(body['sources'], {'changes': {'publicCutoff': '2026-10-01', 'modified': 3250,
                                                       'added': 2, 'removed': 30, 'spendingUpdated': 2600}})

    def test_verified_zero_and_unavailable_evidence_are_distinct(self):
        self.assertEqual(self.deliver([])['sources']['changes'], {'publicCutoff': '2026-10-01', 'modified': 0,
                                                                 'added': 0, 'removed': 0, 'spendingUpdated': 0})
        for options in ({'cutoff': None}, {'cutoff': '2026-02-30'}, {'cutoff': '2026-10-27'},
                        {'release': 'other'}, {'corrupt': True}):
            with self.subTest(options=options):
                self.assertNotIn('sources', self.deliver([], **options))
        for records in (None, [], [{'changes': []}], [{'changes': [{'field': 'spent_at_disruption'}]}]):
            grant = dict(agency='NIH', grant_id='one', category='modification', records=records)
            self.assertEqual(self.deliver([grant])['sources']['changes'], {
                'publicCutoff': '2026-10-01', 'modified': 1, 'added': 0, 'removed': 0})


class ReviewDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(reviews, 'require_production_comparison', return_value=None))

    def test_no_link_for_absent_or_mismatched_grant_comparison(self):
        opener = Mock()
        staging = dict(SCIMAP_OPERATIONS_URL=reviews.TARGETS['staging'].operations_origin,
                       SCIMAP_STAGING_CHANNEL_ID='sandbox', SCIMAP_STAGING_REVIEW_API_TOKEN='staging')
        self.enterContext(patch.object(reviews, 'STAGING_CHANNEL_SHA256', sha256(b'sandbox').hexdigest()))
        valid = {'schema_version': 1, 'candidate_release_id': 'daily-1'}
        for fields in ({}, {'grant_diff': dict(valid, candidate_release_id='other')},
                       {'grant_diff': dict(valid, schema_version=2)},
                       {'grant_diff': valid, 'review_summary': {'schema_version': 1, 'release_id': 'other'}}):
            raw = json.dumps({'release_id': 'daily-1', 'as_of': '2026-10-26', **fields}).encode()
            receipt = dict(RECEIPT, manifest_sha256=sha256(raw).hexdigest())
            for config, deployment in ((CONFIG, None), (staging, '1234abcd')):
                with self.subTest(fields=fields, deployment=deployment), self.assertRaisesRegex(
                        reviews.ReviewRequestError, 'comparison link'):
                    reviews.send(raw, receipt, environ=config, opener=opener, staging_deployment=deployment)
        opener.assert_not_called()

    def test_production_requires_exactly_three_distinct_ids_and_never_routes_to_staging(self):
        opener = Mock()
        for ids in (None, '', 'U11111111', 'U11111111,U22222222', 'U11111111,U22222222,U11111111',
                    'U11111111,U22222222,C33333333', 'U11111111,U22222222,U33333333,U44444444'):
            config = CONFIG.copy()
            if ids is None:
                del config[reviews.REVIEWERS_ENV]
            else:
                config[reviews.REVIEWERS_ENV] = ids
            with self.subTest(ids=ids), self.assertRaisesRegex(reviews.ReviewRequestError, 'three distinct'):
                reviews.send(MANIFEST, RECEIPT, environ=config, opener=opener)
        config = dict(CONFIG, SCIMAP_OPERATIONS_URL=reviews.TARGETS['staging'].operations_origin)
        with self.assertRaisesRegex(reviews.ReviewRequestError, 'route'):
            reviews.send(MANIFEST, RECEIPT, environ=config, opener=opener)
        opener.assert_not_called()

    def test_only_explicit_production_suppression_changes_success(self):
        response = MagicMock()
        response.__enter__.return_value.status = 200
        opener = Mock(return_value=response)
        for body in (b'', b'{}', b'{"suppressed":1,"reason":"active_release"}', b'{"suppressed":true}'):
            response.__enter__.return_value.read.return_value = body
            self.assertIs(reviews.send(MANIFEST, RECEIPT, environ=CONFIG, opener=opener), True)

        staging = dict(SCIMAP_OPERATIONS_URL=reviews.TARGETS['staging'].operations_origin,
                       SCIMAP_STAGING_CHANNEL_ID='sandbox', SCIMAP_STAGING_REVIEW_API_TOKEN='staging')
        self.enterContext(patch.object(reviews, 'STAGING_CHANNEL_SHA256', sha256(b'sandbox').hexdigest()))
        response.__enter__.return_value.read.return_value = b'{"suppressed":true,"reason":"active_release"}'
        with self.assertRaisesRegex(reviews.ReviewRequestError, 'HTTP 200'):
            reviews.send(MANIFEST, RECEIPT, environ=staging, opener=opener, staging_deployment='1234abcd')

    def test_retries_identical_bytes_until_service_returns_existing_review(self):
        slack_unavailable = HTTPError('https://ops.example.org/v1/reviews', 502, '', {},
                                     io.BytesIO(b'{"error":"slack_post_failed"}'))
        response = MagicMock()
        response.__enter__.return_value.status = 200
        response.__enter__.return_value.read.return_value = b'{"review":{}}'
        opener = Mock(side_effect=[slack_unavailable, URLError('lost response'), response])
        self.assertTrue(reviews.send(MANIFEST, RECEIPT, environ=CONFIG, opener=opener, sleep=Mock()))
        first, second, third = (call.args[0] for call in opener.call_args_list)
        self.assertEqual(first.data, second.data)
        self.assertEqual(first.data, third.data)
        self.assertEqual(first.get_header('User-agent'),
                         'scimap-daily-terminations/1.0 (+https://github.com/scienceimpacts/SciMap_Maps)')

    def test_forbidden_reports_only_the_cloudflare_code(self):
        for body, suffix in (
            (b'Error 1010: Access denied, private data', ' (Cloudflare Error 1010)'),
            (b'<span class="cf-error-code">1010</span> private data', ' (Cloudflare Error 1010)'),
            (b'{"type":"https://developers.cloudflare.com/support/troubleshooting/http-status-codes/'
             b'cloudflare-1xxx-errors/error-1010/","title":"Error 1010: Access denied","status":403,'
             b'"detail":"private data","error_code":1010,"cloudflare_error":true}', ' (Cloudflare Error 1010)'),
            (b'{"error_code":1010,"detail":"private data"}', ''),
            (b'{"error":"forbidden","detail":"Error 1010: private data"}', ''),
            (b'Forbidden: private data', ''),
        ):
            with self.subTest(body=body):
                refusal = HTTPError('https://ops.example.org/v1/reviews', 403, '', {}, io.BytesIO(body))
                opener = Mock(side_effect=refusal)
                with self.assertRaises(reviews.ReviewRequestError) as error:
                    reviews.send(MANIFEST, RECEIPT, environ=CONFIG, opener=opener)
                self.assertEqual(str(error.exception), 'Review service returned HTTP 403' + suffix)
                opener.assert_called_once()

    def test_never_retries_conflict_or_logs_response_text(self):
        refusal = HTTPError('https://ops.example.org/v1/reviews', 409, '', {},
                            io.BytesIO(b'{"error":"conflict","detail":"private data"}'))
        opener = Mock(side_effect=refusal)
        with self.assertRaises(reviews.ReviewRequestError) as error:
            reviews.send(MANIFEST, RECEIPT, environ=CONFIG, opener=opener)
        self.assertEqual(str(error.exception), 'Review service returned HTTP 409 (conflict)')
        opener.assert_called_once()

    def test_does_not_send_metadata_from_bytes_that_disagree_with_receipt(self):
        opener = Mock()
        with self.assertRaisesRegex(reviews.ReviewRequestError, 'does not match the upload receipt'):
            reviews.send(MANIFEST + b' ', RECEIPT, environ=CONFIG, opener=opener)
        opener.assert_not_called()
