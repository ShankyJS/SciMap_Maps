"""Create a Slack review for one verified, published termination candidate."""
import json
import os
import re
import time
from hashlib import sha256
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from select_published_termination_release import (
    MANIFEST_SHA256, OPERATIONS_URL_ENV, RefuseRedirects, TARGETS, operations_origin,
)
import termination_grant_diff as grant_diff
import termination_notifications as notifications

TOKEN_ENV = 'SCIMAP_REVIEW_API_TOKEN'


class ReviewRequestError(RuntimeError):
    pass


def review_body(manifest_bytes, receipt, *, staging_digest=None):
    digest = receipt.get('manifest_sha256', '')
    if not (isinstance(digest, str) and MANIFEST_SHA256.fullmatch(digest)
            and sha256(manifest_bytes).hexdigest() == digest):
        raise ReviewRequestError('Published manifest SHA-256 does not match the upload receipt')
    manifest = json.loads(manifest_bytes)
    release_id = receipt['release_id']
    if (not notifications.release_name(release_id) or len(release_id) > 128
            or manifest.get('release_id') != release_id):
        raise ReviewRequestError('Published manifest release ID does not match the upload receipt')
    body = {
        'releaseId': release_id,
        'manifestSha256': digest,
        'dataCutoff': manifest['as_of'],
        'previewUrl': notifications.preview_url(release_id),
    }
    comparison = notifications.comparison_url(manifest, release_id)
    if staging_digest is not None:
        origin = 'https://terminations-staging.scimap.pages.dev'
        body['previewUrl'] = f'{origin}/grants?release={release_id}'
        if not comparison:
            raise ReviewRequestError('Missing matching release review summary')
        result = grant_diff.require_comparison(manifest)
        if result['details_sha256'] != staging_digest:
            raise ReviewRequestError('Missing or mismatched reviewer export digest')
        if (result['baseline_release_id'], result['baseline_manifest_sha256']) != grant_diff.live_selection():
            raise ReviewRequestError('Grant comparison baseline is no longer live')
        comparison = f'{origin}/review/{release_id}'
    if comparison:
        body['comparisonUrl'] = comparison
    freshness = (manifest.get('sources') or {}).get('freshness') or {}
    sources = {}
    for agency, filename in (('nih', 'nih_v3_terminations.csv'), ('nsf', 'nsf_terminations.csv')):
        entry = freshness.get(filename) or {}
        latest, rows = entry.get('latest_event_on_or_before_as_of'), entry.get('rows')
        if latest is not None and rows is not None:
            sources[agency] = {'latestEventDate': latest, 'rows': rows}
    if sources:
        body['sources'] = sources
    return body


def send(manifest_bytes, receipt, *, environ=os.environ, opener=None, sleep=time.sleep, staging=False):
    origin = environ.get(OPERATIONS_URL_ENV, '').strip()
    token = environ.get(TOKEN_ENV, '').strip()
    if not origin or not token:
        return False
    if not re.fullmatch(r'[\x21-\x7e]{1,505}', token):
        raise ReviewRequestError(f'Invalid {TOKEN_ENV}')
    try:
        origin = operations_origin(origin)
        if staging != (origin == TARGETS['staging'].operations_origin):
            raise ReviewRequestError('Review Worker does not match the publication target')
        url = f'{origin}/v1/reviews'
        body = review_body(manifest_bytes, receipt, staging_digest=environ.get('DETAILS_SHA256', '') if staging else None)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ReviewRequestError('Invalid operations origin or published manifest data') from None
    request = Request(url, data=json.dumps(body).encode(), method='POST', headers={
        'Authorization': f'Bearer {token}', 'Content-Type': 'application/json', 'Accept': 'application/json',
        'User-Agent': 'scimap-daily-terminations/1.0 (+https://github.com/scienceimpacts/SciMap_Maps)',
    })
    open_request = opener or build_opener(ProxyHandler({}), RefuseRedirects()).open
    for attempt in range(1, 4):
        try:
            with open_request(request, timeout=30) as response:
                if response.status in (200, 201):
                    return True
                raise ReviewRequestError(f'Review service returned HTTP {response.status}')
        except HTTPError as error:
            raw = b''
            with error:
                try:
                    raw = error.read(4096)
                    payload = json.loads(raw)
                except (OSError, ValueError, HTTPException):
                    payload = None
            code = payload.get('error') if isinstance(payload, dict) else None
            detail = f'Review service returned HTTP {error.code}'
            if code in ('invalid_preview_url', 'invalid_comparison_url', 'conflict', 'slack_post_failed'):
                detail += f' ({code})'
            elif error.code == 403 and isinstance(payload, dict):
                cf_code = payload.get('error_code')
                if payload.get('cloudflare_error') is True and type(cf_code) is int and 1000 <= cf_code <= 1999:
                    detail += f' (Cloudflare Error {cf_code})'
            elif error.code == 403:
                match = re.search(rb'(?:\bError\s+(?:code\s+)?|class="cf-error-code">\s*)(1[0-9]{3})\b', raw, re.I)
                if match:
                    detail += f' (Cloudflare Error {match[1].decode("ascii")})'
            retry = error.code == 502 and code == 'slack_post_failed'
        except (OSError, HTTPException):
            detail, retry = 'No response from review service', True
        if not retry or attempt == 3:
            raise ReviewRequestError(detail)
        # The service deduplicates only if all creation fields stay identical.
        sleep(attempt)
