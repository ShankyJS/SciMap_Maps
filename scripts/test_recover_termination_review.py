from hashlib import sha256
from io import BytesIO
import json
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

import recover_termination_review as recovery


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.env = {'SCIMAP_OPERATIONS_URL': recovery.ORIGIN, 'SCIMAP_REVIEW_CARDS_ENABLED': 'true',
                    'SCIMAP_REVIEW_API_TOKEN': 'test', 'SCIMAP_PRODUCTION_REVIEWER_IDS': 'U11111111,U22222222,U33333333',
                    'SEND': 'true'}
        passed = {'status': 'passed'}
        raw = json.dumps({'release_id': recovery.RELEASE, 'approval_candidate': True, 'status': 'candidate',
                          'validation': passed, 'release_validation': passed, 'as_of': '2026-12-16',
                          'grant_diff': {'schema_version': 1, 'candidate_release_id': recovery.RELEASE}}).encode()
        digest = sha256(raw).hexdigest()
        self.enterContext(patch.object(recovery, 'DIGEST', digest))
        self.receipt = dict(release_id=recovery.RELEASE, manifest_sha256=digest, status='published',
                            public_url=recovery.BASE)
        self.latest = dict(schema_version=1, release_id=recovery.RELEASE, manifest_sha256=digest,
                           manifest_url=f'{recovery.BASE}/manifest.json')
        self.enterContext(patch.object(recovery, 'fetch', side_effect=lambda url: {
            self.latest['manifest_url']: raw,
            f'{recovery.PUBLIC_BASE}/latest-validated.json': json.dumps(self.latest).encode(),
        }[url]))
        self.verify = self.enterContext(patch.object(recovery.reviews, 'require_production_comparison'))
        self.open = self.enterContext(patch.object(recovery, 'build_opener')).return_value.open

    def missing(self):
        return HTTPError('', 404, '', {}, BytesIO(b'{"error":"not_found"}'))

    def test_check_only_then_single_submission(self):
        response = MagicMock()
        response.__enter__.return_value.status = 201
        self.open.side_effect = [self.missing(), self.missing(), response]
        recovery.recover(self.receipt, dict(self.env, SEND='false'))
        self.open.assert_called_once()
        self.verify.assert_called_once()
        recovery.recover(self.receipt, self.env)
        check, duplicate, post = [call.args[0] for call in self.open.call_args_list]
        self.assertEqual([r.get_method() for r in (check, duplicate, post)],
                         ['GET', 'GET', 'POST'])
        self.assertEqual(post.full_url, recovery.ORIGIN + '/v1/reviews')
        self.assertEqual(duplicate.full_url, f'{post.full_url}?releaseId={recovery.RELEASE}&manifestSha256={recovery.DIGEST}')
        self.assertEqual(json.loads(post.data)['reviewerIds'], self.env['SCIMAP_PRODUCTION_REVIEWER_IDS'].split(','))

    def test_existing_or_uncertain_review_stops_without_retry(self):
        for replies in ([MagicMock()], [TimeoutError()], [HTTPError('', 404, '', {}, BytesIO(b'{}'))],
                        [self.missing(), TimeoutError()]):
            self.open.reset_mock()
            self.open.side_effect = replies
            with self.assertRaises((ValueError, OSError)):
                recovery.recover(self.receipt, self.env)
            self.assertEqual(self.open.call_count, len(replies))

    def test_wrong_receipt_route_or_latest_never_contacts_worker(self):
        with self.assertRaises(ValueError):
            recovery.recover(dict(self.receipt, manifest_sha256='a' * 64), self.env)
        with self.assertRaises(ValueError):
            recovery.recover(self.receipt, dict(self.env, SCIMAP_OPERATIONS_URL='https://other.example.org'))
        self.latest['release_id'] = 'newer'
        with self.assertRaises(ValueError):
            recovery.recover(self.receipt, self.env)
        self.open.assert_not_called()
