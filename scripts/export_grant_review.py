"""Export a verified private grant comparison for local import on the review page."""
import argparse
import json
import os
from pathlib import Path
import tempfile

from select_published_termination_release import (
    PRODUCTION, PUBLIC_BASE, RECEIPT_PREFIX, aws_s3, receipt_for,
)
from termination_grant_diff import fetch, require_comparison, review_key, verified
from termination_notifications import release_name


def export(release_id, output):
    if not release_name(release_id) or len(release_id) > 128:
        raise ValueError('Invalid release ID')
    with tempfile.TemporaryDirectory() as tmp:
        receipt = json.loads(receipt_for(release_id, None, Path(tmp)).read_bytes())
        if receipt['status'] != 'published' or receipt['transport'] != 'aws-cli':
            raise ValueError('Expected a published receipt')
        body = fetch(f'{PUBLIC_BASE}/releases/{release_id}/manifest.json')
        manifest = json.loads(verified(body, receipt['manifest_sha256']))
        if manifest['release_id'] != release_id:
            raise ValueError('Wrong release')
        result = require_comparison(manifest)
        path = Path(tmp) / 'grant-diff-v1.json'
        aws_s3('get-object', PRODUCTION.receipts_bucket, '--key', review_key(release_id, path.name), path,
               credential_prefix=RECEIPT_PREFIX, endpoint=PRODUCTION.endpoint)
        data = verified(path.read_bytes(), result['details_sha256'])
    private = json.loads(data)
    grants = private.pop('grants')
    if not isinstance(grants, list) or dict(private, grants=None, details_sha256=result['details_sha256']) != result:
        raise ValueError('Grant summary mismatch')
    counts = {'insertions': 0, 'deletions': 0, 'modifications': 0}
    for grant in grants:
        counts[grant['category'] + 's'] += 1
    if counts != result['counts']:
        raise ValueError('Grant counts mismatch')
    with os.fdopen(os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as handle:
        handle.write(data)
    return result['details_sha256']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release_id')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        print(export(args.release_id, args.output))
    except Exception:
        raise SystemExit('Private export failed; check access, release, comparison and destination.') from None
