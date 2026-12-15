import io
import json
import os
from pathlib import Path
from hashlib import sha256
import unittest
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError

import request_staging_review as staging
import termination_reviews as reviews

MANIFEST = b'{"release_id":"daily-1","as_of":"2026-10-26"}\n'
RECEIPT = {'release_id': 'daily-1', 'manifest_sha256': sha256(MANIFEST).hexdigest()}
CONFIG = {'SCIMAP_OPERATIONS_URL': 'https://ops.example.org', 'SCIMAP_REVIEW_API_TOKEN': 'test-token'}


class ReviewDeliveryTests(unittest.TestCase):
    def test_staging_only_posts_verified_candidate_to_staging_worker(self):
        worker = 'https://scimap-release-approval-staging.scimap.workers.dev'
        config = dict(CONFIG, SCIMAP_OPERATIONS_URL=worker, SCIMAP_REVIEW_CARDS_ENABLED='true',
                      R2_ENDPOINT='https://06044e3b62abc41231b5a29a84ac7061.r2.cloudflarestorage.com',
                      R2_RECEIPTS_ACCESS_KEY_ID='staging', R2_RECEIPTS_SECRET_ACCESS_KEY='secret')
        def organization_totals(combined_grants=2, combined_dollars='50.01'):
            return {agency: {model: {'grants': grants, 'dollars': dollars} for model in ('current', 'cumulative')}
                    for agency, grants, dollars in (('NIH', 1, '25.00'), ('NSF', 1, '25.00'),
                                                    ('combined', combined_grants, combined_dollars))}

        totals = organization_totals()
        row = {'agency': 'NIH', 'grant_id': 'demo', 'category': 'insertion'}
        rows = json.dumps([row]).encode()

        def tables(rows):
            return {'tables': {
                'grant_review': {'path': 'tables/grant_review.json', 'bytes': 2, 'sha256': 'c' * 64},
                'grant_changes': {'path': 'tables/grant_changes.json', 'bytes': len(rows),
                                  'sha256': sha256(rows).hexdigest()}}}

        comparison = {'schema_version': 1, 'candidate_release_id': 'daily-1', 'baseline_release_id': 'live',
                      'baseline_manifest_sha256': 'a' * 64, 'status': 'compared', 'reason': None,
                      'counts': {'insertions': 1, 'deletions': 0, 'modifications': 0},
                      'totals': {'before': totals, 'after': totals}}
        manifest = dict(json.loads(MANIFEST), schema_version=1, grant_diff=comparison,
                        artifacts=tables(rows),
                        review_summary={'schema_version': 1, 'release_id': 'daily-1'})
        body = json.dumps(manifest).encode()
        receipt = dict(RECEIPT, status='published', transport='aws-cli', manifest_sha256=sha256(body).hexdigest())

        def get(command, **kwargs):
            self.assertEqual(command[2:5], ['get-object', '--bucket', 'scimap-staging-receipts'])
            self.assertEqual(command[-2], 'records/releases/daily-1/upload-record.json')
            Path(command[-1]).write_text(json.dumps(receipt))
            return Mock(returncode=0, stdout='{}')

        with (patch.dict(os.environ, config, clear=True), patch('subprocess.run', side_effect=get) as storage,
              patch.object(staging, 'fetch', return_value=body) as read,
              patch.object(reviews.grant_diff, 'fetch', return_value=rows) as read_rows,
              patch.object(reviews.grant_diff, 'live_selection', return_value=('live', 'a' * 64)),
              patch.object(reviews, 'build_opener') as opener):
            post = opener.return_value.open
            post.return_value.__enter__.return_value.status = 201
            os.environ.update(CONFIG)
            with self.assertRaises(ValueError):
                staging.request_review('daily-1')
            storage.assert_not_called()
            os.environ.update(config)
            staging.request_review('daily-1')
            read.assert_called_once_with('https://data.scienceimpacts.org/terminations/releases/daily-1/manifest.json')
            read_rows.assert_called_once_with(
                'https://data.scienceimpacts.org/terminations/releases/daily-1/tables/grant_changes.json')
            request = post.call_args.args[0]
            self.assertEqual(request.full_url, worker + '/v1/reviews')
            payload = json.loads(request.data)
            self.assertEqual(payload['previewUrl'], 'https://terminations-staging.scimap.pages.dev/grants?release=daily-1')
            self.assertEqual(payload['comparisonUrl'], 'https://terminations-staging.scimap.pages.dev/review/daily-1')
            read.return_value = body + b' '
            with self.assertRaises(reviews.ReviewRequestError):
                staging.request_review('daily-1')
            self.assertEqual(set(payload), {'releaseId', 'manifestSha256', 'dataCutoff', 'previewUrl', 'comparisonUrl'})
            read.return_value = json.dumps({k: v for k, v in manifest.items() if k != 'grant_diff'}).encode()
            receipt['manifest_sha256'] = sha256(read.return_value).hexdigest()
            with self.assertRaises(reviews.ReviewRequestError):
                staging.request_review('daily-1')
            for changes in ({'status': 'not_available'}, {'baseline_manifest_sha256': 'd' * 64},
                            {'grants': [row]}, {'counts': dict(comparison['counts'], deletions=-1)},
                            {'totals': {'before': totals, 'after': dict(totals, NSF=None)}},
                            {'totals': {'before': totals, 'after': organization_totals(combined_grants=3)}},
                            {'totals': {'before': organization_totals(combined_dollars='50.02'), 'after': totals}}):
                with self.subTest(changes=changes):
                    read.return_value = json.dumps(dict(manifest, grant_diff=comparison | changes)).encode()
                    receipt['manifest_sha256'] = sha256(read.return_value).hexdigest()
                    with self.assertRaises(reviews.ReviewRequestError):
                        staging.request_review('daily-1')
            two = {'insertions': 2, 'deletions': 0, 'modifications': 0}
            for served, declared, counts in (
                (json.dumps([dict(row, grant_id='other')]).encode(), rows, comparison['counts']),
                (b'[]', b'[]', comparison['counts']),
                (b'{}', b'{}', {'insertions': 0, 'deletions': 0, 'modifications': 0}),
                (*[json.dumps([row, row]).encode()] * 2, two),
                (*[json.dumps([dict(row, agency='NASA')]).encode()] * 2, comparison['counts']),
                (*[json.dumps([dict(row, grant_id=7)]).encode()] * 2, comparison['counts']),
            ):
                with self.subTest(served=served, declared=declared):
                    read_rows.return_value = served
                    read.return_value = json.dumps(dict(manifest, artifacts=tables(declared),
                                                        grant_diff=dict(comparison, counts=counts))).encode()
                    receipt['manifest_sha256'] = sha256(read.return_value).hexdigest()
                    with self.assertRaises(reviews.ReviewRequestError):
                        staging.request_review('daily-1')
            read_rows.return_value = rows
            without_rows = dict(manifest, artifacts={'tables': {'grant_review': tables(rows)['tables']['grant_review']}})
            read.return_value = json.dumps(without_rows).encode()
            receipt['manifest_sha256'] = sha256(read.return_value).hexdigest()
            with self.assertRaises(reviews.ReviewRequestError):
                staging.request_review('daily-1')
            post.assert_called_once()

    def test_retries_identical_bytes_until_service_returns_existing_review(self):
        slack_unavailable = HTTPError('https://ops.example.org/v1/reviews', 502, '', {},
                                     io.BytesIO(b'{"error":"slack_post_failed"}'))
        response = MagicMock()
        response.__enter__.return_value.status = 200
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
