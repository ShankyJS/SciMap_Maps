"""Create a Slack review for one verified, published termination candidate."""
import json
import os
import re
import time
from datetime import date
from hashlib import sha256
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener

from select_published_termination_release import (
    MANIFEST_SHA256, OPERATIONS_URL_ENV, RefuseRedirects, TARGETS, operations_origin,
)
import termination_grant_diff as grant_diff
import termination_notifications as notifications

SUPPRESSED = object()
TOKEN_ENV = 'SCIMAP_REVIEW_API_TOKEN'
REVIEWERS_ENV = 'SCIMAP_PRODUCTION_REVIEWER_IDS'
# Pin the staging channel without exposing the workspace identifier in public logs.
STAGING_CHANNEL_SHA256 = '224c1d27c1a39dfe843ed536865011e0698b0c86a12049ba6765c4789d5b8faa'


class ReviewRequestError(RuntimeError):
    pass


def review_links(manifest, staging_deployment=None):
    preview_site, comparison_site = notifications.PREVIEW_SITE, notifications.COMPARISON_SITE
    if staging_deployment is not None:
        if not re.fullmatch('[0-9a-f]{8}', staging_deployment):
            raise ReviewRequestError('Invalid staging preview')
        preview_site = comparison_site = f'https://{staging_deployment}.scimap.pages.dev'
    release_id = manifest['release_id']
    comparison = notifications.comparison_url(manifest, release_id, comparison_site)
    if not comparison:
        raise ReviewRequestError('Missing matching release comparison link')
    return {'previewUrl': notifications.preview_url(release_id, preview_site), 'comparisonUrl': comparison}


def review_body(manifest_bytes, receipt, staging_deployment=None):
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
        **review_links(manifest, staging_deployment),
    }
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


def spending_updates(grants):
    fields = {spec.agency: {field.name for field in spec.fields} for spec in grant_diff.FIELDS}
    count = 0
    for grant in grants:
        if grant['category'] != 'modification':
            continue
        updated = False
        records = grant['records']
        if not isinstance(records, list) or not records:
            return None
        for record in records:
            changes = record['changes']
            if not isinstance(changes, list) or not changes:
                return None
            for change in changes:
                field = change['field']
                if field not in fields[grant['agency']] or 'before' not in change or 'after' not in change:
                    return None
                if field == 'spent_at_disruption':
                    before, after = change['before'], change['after']
                    if any(v is not None and not re.fullmatch(r'-?\d+\.\d{2}', v) for v in (before, after)):
                        return None
                    updated |= before != after
        count += updated
    return count


def change_summary(manifest, public_cutoff, grants):
    """Project only verified comparison data, never infer changes from source totals."""
    try:
        cutoff = date.fromisoformat(public_cutoff)
        if (cutoff.year < 100 or cutoff.isoformat() != public_cutoff
                or cutoff > date.fromisoformat(manifest['as_of'])):
            return None
        counts = manifest['grant_diff']['counts']
        if not all(type(n) is int and 0 <= n <= 100_000_000 for n in counts.values()):
            return None
        summary = {'publicCutoff': public_cutoff, 'modified': counts['modifications'],
                   'added': counts['insertions'], 'removed': counts['deletions']}
    except grant_diff.INPUT_ERRORS:
        return None
    try:
        spending = spending_updates(grants)
    except grant_diff.INPUT_ERRORS:
        spending = None
    if spending is not None:
        summary['spendingUpdated'] = spending
    return summary


def public_cutoff(release_id, digest):
    # Missing optional metadata must not block an otherwise valid review.
    try:
        return grant_diff.baseline_manifest(release_id, digest, grant_diff.fetch)['as_of']
    except (*grant_diff.INPUT_ERRORS, RecursionError, OverflowError):
        return None


def require_production_comparison(manifest):
    base = f"{grant_diff.PUBLIC_BASE}/releases/{manifest['release_id']}"

    def read(path):
        return grant_diff.fetch(f'{base}/{path}')

    try:
        comparison, grants = grant_diff.require_comparison(manifest, read)
        grant_diff.read_table(manifest, 'grant_review', read)
        baseline = comparison['baseline_release_id'], comparison['baseline_manifest_sha256']
        changes = change_summary(manifest, public_cutoff(*baseline), grants)
        if baseline != grant_diff.live_selection():
            raise ReviewRequestError('Grant comparison baseline is no longer live')
    except grant_diff.INPUT_ERRORS:
        raise ReviewRequestError('Cannot verify production grant comparison') from None
    return changes


def send(manifest_bytes, receipt, *, environ=os.environ, opener=None, sleep=time.sleep, staging_deployment=None,
         staging_changes=None):
    staging = staging_deployment is not None
    if staging:
        origin = TARGETS['staging'].operations_origin
        channel = environ.get('SCIMAP_STAGING_CHANNEL_ID', '')
        if environ.get(OPERATIONS_URL_ENV) != origin or sha256(channel.encode()).hexdigest() != STAGING_CHANNEL_SHA256:
            raise ReviewRequestError('Unexpected staging route')
        token = environ.get('SCIMAP_STAGING_REVIEW_API_TOKEN', '').strip()
    else:
        origin = environ.get(OPERATIONS_URL_ENV, '').strip()
        token = environ.get(TOKEN_ENV, '').strip()
    if not origin or not token:
        return False
    if not re.fullmatch(r'[\x21-\x7e]{1,505}', token):
        raise ReviewRequestError(f'Invalid {TOKEN_ENV}')
    try:
        origin = operations_origin(origin)
        url = f'{origin}/v1/reviews'
        body = review_body(manifest_bytes, receipt, staging_deployment)
        if not staging:
            if origin.rstrip('.') == TARGETS['staging'].operations_origin:
                raise ReviewRequestError('Unexpected production route')
            ids = environ.get(REVIEWERS_ENV, '').split(',')
            if len(ids) != 3 or len(set(ids)) != 3 or not all(re.fullmatch('[UW][A-Z0-9]{8,}', i) for i in ids):
                raise ReviewRequestError(f'Expected three distinct Slack IDs in {REVIEWERS_ENV}')
            body['reviewerIds'] = ids
            changes = require_production_comparison(json.loads(manifest_bytes))
        else:
            changes = staging_changes
        if changes is not None:
            body.setdefault('sources', {})['changes'] = changes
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
                if staging and response.status == 201:
                    query = urlencode({key: body[key] for key in ('releaseId', 'manifestSha256')})
                    status = Request(f'{url}?{query}', headers=request.headers)
                    with open_request(status, timeout=30) as result:
                        review = json.loads(result.read(65537))['review']
                        return (result.status == 200 and review['slackChannelId'] == channel and bool(review['slackMessageTs'])
                                and all(review[key] == body[key] for key in ('releaseId', 'manifestSha256',
                                                                           'previewUrl', 'comparisonUrl', 'dataCutoff')))
                if not staging and response.status == 200:
                    try:
                        payload = json.loads(response.read(65537))
                    except ValueError:
                        # Existing reviews historically required no JSON receipt.
                        return True
                    if (isinstance(payload, dict) and payload.get('suppressed') is True
                            and payload.get('reason') == 'active_release'):
                        return SUPPRESSED
                    return True
                if not staging and response.status == 201:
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
        if staging or not retry or attempt == 3:
            raise ReviewRequestError(detail)
        # The service deduplicates only if all creation fields stay identical.
        sleep(attempt)
