"""Request Slack review of an immutable candidate authorized for staging."""
import json
import os
from pathlib import Path
import tempfile

from select_published_termination_release import PUBLIC_BASE, TARGETS, receipt_for
from termination_grant_diff import fetch
from termination_notifications import release_name
import termination_reviews as reviews


def request_review(release_id):
    target = TARGETS['staging']
    if (not release_name(release_id) or len(release_id) > 128
            or os.environ.get('SCIMAP_REVIEW_CARDS_ENABLED') != 'true'
            or os.environ.get(reviews.OPERATIONS_URL_ENV) != target.operations_origin
            or not os.environ.get(reviews.TOKEN_ENV, '').strip()):
        raise ValueError('Invalid staging review configuration or release ID')
    with tempfile.TemporaryDirectory() as tmp:
        receipt = json.loads(receipt_for(release_id, None, Path(tmp), target).read_bytes())
    if receipt.get('status') != 'published' or receipt.get('transport') != 'aws-cli':
        raise ValueError('Expected a published staging receipt')
    manifest = fetch(f'{PUBLIC_BASE}/releases/{release_id}/manifest.json')
    reviews.send(manifest, receipt, staging=True)


if __name__ == '__main__':
    try:
        request_review(os.environ['RELEASE_ID'])
    except Exception:
        raise SystemExit('Staging review failed; verify protected settings, receipt, manifest and Worker.') from None
