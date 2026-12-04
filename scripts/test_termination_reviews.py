import io
from hashlib import sha256
import unittest
from unittest.mock import MagicMock, Mock
from urllib.error import HTTPError, URLError

import termination_reviews as reviews

MANIFEST = b'{"release_id":"daily-1","as_of":"2026-10-26"}\n'
RECEIPT = {'release_id': 'daily-1', 'manifest_sha256': sha256(MANIFEST).hexdigest()}
CONFIG = {'SCIMAP_OPERATIONS_URL': 'https://ops.example.org', 'SCIMAP_REVIEW_API_TOKEN': 'test-token'}


class ReviewDeliveryTests(unittest.TestCase):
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
