"""Read-only check of an independently approved staging review receipt."""
import hashlib
import json
import re
import time
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from select_published_termination_release import PUBLIC_BASE, RefuseRedirects, STAGING_PUBLIC_BASE, TARGETS
from termination_notifications import release_name
from termination_reviews import staging_links

MAPS = 'scienceimpacts/SciMap_Maps'
WEBSITE = 'clvcooke/scimap'
SITE = 'https://scienceimpacts.org/termination-selection.json'
PRODUCTION = f'{PUBLIC_BASE}/website-release.json'
LATEST = f'{PUBLIC_BASE}/latest-validated.json'
STAGING_RELEASES = STAGING_PUBLIC_BASE.removesuffix('/terminations') + '/releases'
MAX_BYTES = 64 * 1024 * 1024

# The public projection written by the website's validate_termination_release.py. The full
# run report has other fields and free text, so it never matches.
# dict: exact keys; tuple: (key pattern, value); list: every item; str: whole-value pattern.
SHA = '[0-9a-f]{64}'
DATE = r'\d{4}-\d{2}-\d{2}'
NAME = '[A-Za-z0-9][A-Za-z0-9_.-]*'
CHECK = r'[a-z][a-z0-9_]*(:[a-z0-9][a-z0-9_.-]*\.csv)?'
FILE = {'bytes': int, 'sha256': SHA}
PUBLIC_RUN = {
    'schema_version': int, 'report_sha256': SHA, 'status': 'passed', 'as_of': DATE,
    'code': {'revision': '[0-9a-f]{40}', 'dirty': bool},
    'validation': {'mode': 'enforce', 'status': 'passed', 'errors': [CHECK], 'warnings': [CHECK],
                   'checks': [{'name': CHECK, 'status': 'passed|info|warning|error', 'problem_count': int}]},
    'outputs': (NAME, FILE),
    'sources': {'snapshot_files': ('source-snapshot/' + NAME, FILE), 'freshness': (NAME, (
        'latest_event_on_or_before_as_of|events_after_as_of|rows|required_data_changed',
        lambda value: value is None or type(value) in (int, bool) or matches(value, DATE)))},
}


def require(condition):
    if not condition:
        raise ValueError('Staging verification failed')


def get(url):
    request = Request(url, headers={'Cache-Control': 'no-cache', 'User-Agent': 'scimap-staging-verifier'})
    with build_opener(ProxyHandler({}), RefuseRedirects()).open(request, timeout=20) as response:
        require(response.status == 200)
        data = response.read(MAX_BYTES + 1)
        require(0 < len(data) <= MAX_BYTES)
        return data


def checked(data, digest):
    require(hashlib.sha256(data).hexdigest() == digest)
    return data


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique)


def matches(value, shape):
    if isinstance(shape, type):
        return type(value) is shape and value >= 0
    if isinstance(shape, str):
        return isinstance(value, str) and bool(re.fullmatch(shape, value))
    if isinstance(shape, list):
        return isinstance(value, list) and all(matches(item, shape[0]) for item in value)
    if callable(shape):
        return shape(value)
    if not isinstance(value, dict):
        return False
    if isinstance(shape, tuple):
        return all(matches(key, shape[0]) and matches(item, shape[1]) for key, item in value.items())
    return value.keys() == shape.keys() and all(matches(value[key], item) for key, item in shape.items())


def release(record, fetch, *, baseline=False):
    require(set(record) == {'release_id', 'manifest_sha256', 'nih_sha256', 'nsf_sha256'})
    release_id = record['release_id']
    require(release_name(release_id) and len(release_id) <= 128)
    base = f"{PUBLIC_BASE + '/releases' if baseline else STAGING_RELEASES}/{release_id}/"
    raw = checked(fetch(base + 'manifest.json'), record['manifest_sha256'])
    manifest = parse(raw)
    report = check_release(manifest, release_id, lambda path: fetch(base + path), baseline=baseline)
    for agency in ('nih', 'nsf'):
        digest = report['outputs'][f'{agency}_terminations_clean.csv']['sha256']
        require(re.fullmatch('[0-9a-f]{64}', digest) and digest == record[f'{agency}_sha256'])
    return manifest, raw


def verify(env, inputs, fetch=get):
    require(set(inputs) == {'maps_sha', 'website_sha'})
    receipt = parse(checked(env['STAGING_RECEIPT'].encode(), env['APPROVED_SHA256']))
    require(set(receipt) == {MAPS, WEBSITE, 'main_sha', 'channel', 'operations', 'staging_route_verified',
                             'preview_verified', 'live_url', 'diff_sha256', 'deployment', 'expires',
                             'site_sha256', 'production_sha256', 'latest_sha256', 'baseline',
                             'candidate', 'grants_sha256', 'review_sha256'})
    require(receipt['main_sha'] == env['GITHUB_SHA']
            and receipt['channel'] == '#scimap-alerts-staging'
            and receipt['operations'] == TARGETS['staging'].operations_origin
            and receipt['staging_route_verified'] is True and receipt['preview_verified'] is True
            and receipt['live_url'] in (SITE, PRODUCTION)
            and re.fullmatch('[0-9a-f]{64}', receipt['diff_sha256'])
            and re.fullmatch('[0-9a-f]{8}', receipt['deployment']))
    for repo, revision in ((MAPS, inputs['maps_sha']), (WEBSITE, inputs['website_sha'])):
        require(re.fullmatch('[0-9a-f]{40}', revision) and revision == receipt[repo])
        require(parse(fetch(f'https://api.github.com/repos/{repo}/commits/{revision}'))['sha'] == revision)

    def selections():
        values = {}
        for url, key in ((SITE, 'site_sha256'), (PRODUCTION, 'production_sha256'), (LATEST, 'latest_sha256')):
            values[url] = checked(fetch(f'{url}?verify={uuid4().hex}'), receipt[key])
        return parse(values[receipt['live_url']])

    live = selections()
    baseline = receipt['baseline']
    candidate = receipt['candidate']
    before, after = baseline['release_id'], candidate['release_id']
    require(live['schema_version'] == 1 and live['release_id'] == before != after
            and live['manifest_url'] == f'{PUBLIC_BASE}/releases/{before}/manifest.json'
            and live['manifest_sha256'] == baseline['manifest_sha256'])
    release(baseline, fetch, baseline=True)
    manifest, raw = release(candidate, fetch)
    diff = manifest['grant_diff']
    checked(json.dumps(diff, sort_keys=True, separators=(',', ':'), allow_nan=False).encode(), receipt['diff_sha256'])
    require(diff['baseline_release_id'] == before)
    comparison(manifest, lambda path: fetch(f'{STAGING_RELEASES}/{after}/{path}'))
    check_code(manifest, inputs)
    links = staging_links(receipt['deployment'], after)
    checked(fetch(links['previewUrl']), receipt['grants_sha256'])
    checked(fetch(links['comparisonUrl']), receipt['review_sha256'])
    selections()
    now = time.time()
    require(type(receipt['expires']) is int and now < receipt['expires'] <= now + 86400)
    return raw, candidate, receipt['deployment']


def check_release(manifest, release_id, read, *, baseline=False):
    require(manifest['release_id'] == release_id and manifest['approval_candidate'] is True
            and manifest['validation']['status'] == manifest['release_validation']['status'] == 'passed')
    run = manifest['artifacts']['inputs']['scientific_run']
    require(run['path'] == 'inputs/scientific-run.json'
            or (baseline and run['path'] == 'inputs/scientific-run-report.json'))
    report = parse(checked(read(run['path']), run['sha256']))
    require(run['path'] != 'inputs/scientific-run.json' or matches(report, PUBLIC_RUN))
    require(report['status'] == 'passed' and report['code'] == manifest['code']['SciMap_Maps'])
    return report


def comparison(manifest, read):
    """Require the public grant comparison: its pinned row file must agree with the manifest."""
    diff = manifest['grant_diff']
    require(diff['schema_version'] == 1 and diff['status'] == 'compared' and 'grants' not in diff
            and release_name(diff['baseline_release_id'])
            and diff['baseline_release_id'] != diff['candidate_release_id'] == manifest['release_id'])
    files = {}
    for name in ('grant_changes', 'grant_review'):
        entry = manifest['artifacts']['tables'][name]
        require(entry['path'] == f'tables/{name}.json')
        files[name] = checked(read(entry['path']), entry['sha256'])
        require(len(files[name]) == entry['bytes'])
    for side in ('before', 'after'):
        for scope in ('current', 'cumulative'):
            totals = {}
            for agency in ('NIH', 'NSF', 'combined'):
                total = diff['totals'][side][agency][scope]
                require(type(total['grants']) is int and total['grants'] >= 0
                        and re.fullmatch(r'-?[0-9]+\.[0-9]{2}', total['dollars']))
                totals[agency] = total['grants'], int(total['dollars'].replace('.', ''))
            (nih, nih_cents), (nsf, nsf_cents), (grants, cents) = totals.values()
            # Each dollar total is rounded separately, so the sum may be one cent off.
            require(grants == nih + nsf and abs(cents - nih_cents - nsf_cents) <= 1)
    rows = parse(files['grant_changes'])
    require(isinstance(rows, list))
    counts = {'insertions': 0, 'deletions': 0, 'modifications': 0}
    seen = set()
    for row in rows:
        key = row['agency'], row['grant_id']
        require(key[0] in ('NIH', 'NSF') and isinstance(key[1], str) and key[1].strip() and key not in seen)
        seen.add(key)
        category = row['category']
        require(category + 's' in counts)
        counts[category + 's'] += 1
        for side, absent in (('before', 'insertion'), ('after', 'deletion')):
            require(row[side] is None if category == absent else isinstance(row[side], dict) and row[side])
        # A title or date edit changes the records but not the impact summary in before/after.
        require(category != 'modification' or row['before'] != row['after'] or any(
            change['before'] != change['after'] for record in row['records'] for change in record['changes']))
    require(all(type(count) is int for count in diff['counts'].values()) and counts == diff['counts'])


def check_code(manifest, inputs):
    for name, key in (('SciMap_Maps', 'maps_sha'), ('scimap', 'website_sha')):
        code = manifest['code'][name]
        require(code['revision'] == inputs[key] and code['dirty'] is False)
