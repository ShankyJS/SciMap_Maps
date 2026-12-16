"""One pinned production review recovery. Never retry an uncertain submission."""
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from select_published_termination_release import PUBLIC_BASE, RefuseRedirects, receipt_for
from termination_grant_diff import fetch, verified
import termination_reviews as reviews

RELEASE = '2026-12-16-daily-20261216T174146Z-05fd2ab2'
DIGEST = 'b9cdba399437031997c087b7ef5513a1bc76653543f96906fba41df58b348a24'
BASE = f'{PUBLIC_BASE}/releases/{RELEASE}'
ORIGIN = 'https://scimap-release-approval.scimap.workers.dev'


def recover(receipt, environ):
    if (environ['SCIMAP_REVIEW_CARDS_ENABLED'] != 'true' or environ['SCIMAP_OPERATIONS_URL'] != ORIGIN
            or environ['SEND'] not in ('true', 'false')):
        raise ValueError('Unexpected recovery configuration')
    if (receipt['status'] != 'published' or receipt['release_id'] != RELEASE
            or receipt['manifest_sha256'] != DIGEST or receipt['public_url'] != BASE):
        raise ValueError('Unexpected receipt')
    raw = verified(fetch(f'{BASE}/manifest.json'), DIGEST)
    manifest = json.loads(raw)
    if (manifest['approval_candidate'] is not True or manifest['status'] != 'candidate'
            or manifest['validation']['status'] != 'passed' or manifest['release_validation']['status'] != 'passed'):
        raise ValueError('Unvalidated candidate')
    request = reviews.prepare_request(raw, receipt, environ=environ)
    if request is None or request.full_url != f'{ORIGIN}/v1/reviews':
        raise ValueError('Unexpected review route')
    body = json.loads(request.data)
    if (body['previewUrl'] != f'https://terminations-candidate.scimap.pages.dev/grants?release={RELEASE}'
            or body['comparisonUrl'] != f'https://scienceimpacts.org/review/{RELEASE}'):
        raise ValueError('Unexpected review links')
    latest = json.loads(fetch(f'{PUBLIC_BASE}/latest-validated.json'))
    if (latest['schema_version'] != 1 or latest['release_id'] != RELEASE or latest['manifest_sha256'] != DIGEST
            or latest['manifest_url'] != f'{BASE}/manifest.json'):
        raise ValueError('Candidate is no longer latest')

    opener = build_opener(ProxyHandler({}), RefuseRedirects())
    query = urlencode({'releaseId': RELEASE, 'manifestSha256': DIGEST})
    status = Request(f'{request.full_url}?{query}', headers=request.headers)
    try:
        with opener.open(status, timeout=30):
            raise ValueError('Review already exists')
    except HTTPError as error:
        with error:
            payload = error.read(4097)
            if error.code != 404 or len(payload) > 4096 or json.loads(payload) != {'error': 'not_found'}:
                raise
    if environ['SEND'] == 'true':
        with opener.open(request, timeout=30) as response:
            if response.status != 201:
                raise ValueError('Creation not confirmed')
        print('Review created.')
    else:
        print('Checks passed. No review sent.')


if __name__ == '__main__':
    try:
        scratch = Path(os.environ['RUNNER_TEMP'])
        if sys.argv[1:] == ['receipt']:
            receipt_for(RELEASE, None, scratch)
        elif sys.argv[1:] == ['review']:
            recover(json.loads((scratch / 'upload-record.json').read_bytes()), os.environ)
        else:
            raise ValueError('Unknown step')
    except Exception:
        sys.exit('Recovery stopped. Check review state privately; do not retry.')
