"""Read-only check of an independently approved staging review receipt."""
import hashlib
import json
import math
import re
import time
from datetime import date
from decimal import Decimal
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from compare_termination_rows import AGENCIES
from select_published_termination_release import PUBLIC_BASE, RefuseRedirects, STAGING_PUBLIC_BASE, TARGETS
from termination_notifications import release_name
from termination_reviews import staging_links
from validate_termination_outputs import reporting_week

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
MANIFEST_KEYS = set('approval_candidate artifacts as_of code created_at grant_diff institution_points limitations '
                    'metrics release_id release_validation reporting_week schema_version sources status validation'.split())
AGENCY = {spec.agency: spec for spec in AGENCIES}
FIELDS = {spec.agency: {field.name for field in spec.fields} | {'org_name'} for spec in AGENCIES}
MONETARY = {spec.agency: {field.name for field in spec.fields if field.kind == 'money'} for spec in AGENCIES}
TOTAL = {'grants': int, 'dollars': r'-?[0-9]+\.[0-9]{2}'}
TOTALS = {agency: {'current': TOTAL, 'cumulative': TOTAL} for agency in (*AGENCY, 'combined')}


def nullable_text(value):
    return value is None or isinstance(value, str)


def money(value):
    return value is None or matches(value, r'-?[0-9]+(?:\.[0-9]+)?')


IMPACT = {'institutions': [lambda value: isinstance(value, str)], 'current': bool, 'cumulative': bool,
          'current_dollars': money, 'cumulative_dollars': money}
PUBLIC_RUN = {
    'schema_version': int, 'report_sha256': SHA, 'status': 'passed', 'as_of': DATE,
    'code': {'revision': '[0-9a-f]{40}', 'dirty': bool},
    'validation': {'mode': 'enforce', 'status': 'passed', 'errors': lambda errors: errors == [], 'warnings': [CHECK],
                   'checks': [{'name': CHECK, 'status': 'passed|info|warning', 'problem_count': int}]},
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
    require(diff['baseline_release_id'] == before and diff['baseline_manifest_sha256'] == baseline['manifest_sha256'])
    comparison(manifest, lambda path: fetch(f'{STAGING_RELEASES}/{after}/{path}'))
    check_code(manifest, inputs)
    links = staging_links(receipt['deployment'], after)
    checked(fetch(links['previewUrl']), receipt['grants_sha256'])
    checked(fetch(links['comparisonUrl']), receipt['review_sha256'])
    selections()
    now = time.time()
    require(type(receipt['expires']) is int and now < receipt['expires'] <= now + 86400)
    return raw, candidate, receipt['deployment']


def finite(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def nullable_number(value):
    return value is None or finite(value)


def check_public_json(name, data, artifacts):
    if name == 'inputs/analysis-files.json':
        downloads = artifacts['downloads']
        expected = {entry['path'].split('/')[-1]: {key: entry[key] for key in FILE} for entry in downloads.values()}
        require(len(downloads) == len(expected) == 9 and matches(data, (NAME, FILE)) and data == expected)
    elif name == 'institutions.json':
        require(matches(data, {'GRANT_LOSSES': [{
            'org_name': lambda value: isinstance(value, str), 'lat': finite, 'lon': finite,
            'terminated_loss': finite, 'terminated_loss_noself': finite, 'nih_loss': finite, 'nsf_loss': finite,
            'terminated_num': int, 'nih_num': int, 'nsf_num': int}]}))
    elif name == 'state-total-losses.json':
        require(matches(data, {'STATE_LOSSES': (NAME, {
            'state_code': NAME, 'term_loss': nullable_number, 'term_job_loss': nullable_number,
            'idc_loss': lambda value: finite(value) and value == 0,
            'idc_job_loss': lambda value: finite(value) and value == 0})}))
        require(all(code == row['state_code'] for code, row in data['STATE_LOSSES'].items()))
    else:
        require(name in ('tables/states.json', 'tables/counties.json', 'tables/districts.json'))
        columns = {f'{agency}_{kind}_loss': nullable_number for agency in ('nih', 'nsf', 'total')
                   for kind in ('econ', 'funding', 'job')}
        require(matches(data, [{'id': lambda value: isinstance(value, str),
                                'name': lambda value: isinstance(value, str), **columns}]))


def check_evidence(validation):
    checks = validation['checks']
    require(checks and validation.get('warnings', []) == [item['name'] for item in checks if item['status'] == 'warning'])
    for item in checks:
        if item['status'] != 'info':
            require((item['problem_count'] > 0) == (item['status'] == 'warning'))


def check_manifest(manifest, report):
    require(manifest.keys() == MANIFEST_KEYS and manifest['status'] == 'validated')
    require(type(manifest['schema_version']) is int
            and manifest['reporting_week'] == reporting_week(date.fromisoformat(manifest['as_of'])).isoformat()
            and isinstance(manifest['created_at'], str))
    require(matches(manifest['code'], {repo: PUBLIC_RUN['code'] for repo in ('scimap', 'SciMap_Maps')}))
    validation = manifest['validation']
    require(validation.items() <= report['validation'].items())
    release = manifest['release_validation']
    require(release.keys() <= {'status', 'errors', 'warnings', 'checks'} and release.get('errors', []) == []
            and matches(release.get('warnings', []), [lambda item: isinstance(item, str)]))
    if 'checks' in release:
        require(matches(release['checks'], PUBLIC_RUN['validation']['checks']))
        check_evidence(release)
    require(isinstance(manifest['sources'], dict) and manifest['sources'].items() <= report['sources'].items())
    require(matches(manifest['limitations'], [lambda item: isinstance(item, str)]))
    points = manifest['institution_points']
    require(isinstance(points, dict) and points.keys() <= {'minimum_current_loss_dollars', 'requires_positive_current_grant_count'}
            and type(points.get('minimum_current_loss_dollars', 0)) in (float, int)
            and type(points.get('requires_positive_current_grant_count', True)) is bool)
    require(matches(manifest['metrics'], (NAME, metric)))
    for entry in artifact_entries(manifest):
        require(isinstance(entry, dict) and {'path', 'sha256'} <= entry.keys() <= {'path', 'sha256', 'bytes', 'file_count', 'rows'}
                and matches(entry['sha256'], SHA) and isinstance(entry['path'], str)
                and all(matches(entry[key], int) for key in entry.keys() - {'path', 'sha256'}))


def artifact_entries(manifest):
    for group in manifest['artifacts'].values():
        require(isinstance(group, dict))
        if 'path' in group:
            yield group
        else:
            yield from group.values()


def metric(value):
    return finite(value) or (bool(value) and matches(value, (NAME, metric)))


def check_release(manifest, release_id, read, *, baseline=False):
    require(manifest['release_id'] == release_id and manifest['approval_candidate'] is True
            and manifest['validation']['status'] == manifest['release_validation']['status'] == 'passed')
    run = manifest['artifacts']['inputs']['scientific_run']
    require(run['path'] == 'inputs/scientific-run.json'
            or (baseline and run['path'] == 'inputs/scientific-run-report.json'))
    report = parse(checked(read(run['path']), run['sha256']))
    if run['path'] == 'inputs/scientific-run.json':
        require(matches(report, PUBLIC_RUN) and report['as_of'] == manifest['as_of'])
        require(all(spec.filename in report['outputs'] for spec in AGENCIES))
        check_evidence(report['validation'])
    if not baseline:
        check_manifest(manifest, report)
    require(report['status'] == 'passed' and report['code'] == manifest['code']['SciMap_Maps'])
    return report


def component_ok(spec, component):
    if spec.allowed_kinds is None:
        return nullable_text(component)
    return isinstance(component, str) and component in spec.allowed_kinds


def check_snapshot(snapshot):
    require(isinstance(snapshot, dict) and snapshot.keys() == AGENCY.keys())
    index = {}
    for agency, rows in snapshot.items():
        require(isinstance(rows, list) and rows)
        index[agency] = {}
        for row in rows:
            require(isinstance(row, list) and len(row) == 3)
            grant, component, values = row
            require(isinstance(grant, str) and grant.strip() and component_ok(AGENCY[agency], component))
            components = index[agency].setdefault(grant, {})
            require(component not in components)
            components[component] = values
            require(isinstance(values, dict) and values.keys() == FIELDS[agency]
                    and all(nullable_text(value) for value in values.values()))
            for field in MONETARY[agency]:
                require(money(values[field]))
                if values[field] == '-0.00':
                    values[field] = '0.00'
        if agency == 'NSF':
            require(all('termination_date' in components for components in index[agency].values()))
    return index


def check_records(row, components):
    agency, records = row['agency'], row['records']
    require(bool(components) == (row['category'] != 'deletion'))
    spec = AGENCY[agency]
    identity = spec.key[1]
    seen = set()
    require(isinstance(records, list) and records)
    for record in records:
        require(isinstance(record, dict) and record.keys() == {'identity', 'changes'}
                and isinstance(record['identity'], dict) and record['identity'].keys() == {identity}
                and component_ok(spec, record['identity'][identity]))
        component = record['identity'][identity]
        require(component not in seen)
        seen.add(component)
        values = components.get(component, {})
        require(isinstance(record['changes'], list) and record['changes'])
        fields = set()
        for change in record['changes']:
            require(isinstance(change, dict) and change.keys() == {'field', 'before', 'after', 'delta'}
                    and isinstance(change['field'], str) and change['field'] in FIELDS[agency]
                    and all(nullable_text(change[key]) for key in ('before', 'after', 'delta')))
            field = change['field']
            before, after, delta = change['before'], change['after'], change['delta']
            require(field not in fields and after == values.get(field))
            require(row['category'] != 'insertion' or before is None)
            monetary = field in MONETARY[agency]
            require(not monetary or money(before))
            if monetary and before is not None and after is not None:
                require(delta is not None and money(delta) and Decimal(delta) == Decimal(after) - Decimal(before))
            else:
                require(delta is None)
            fields.add(field)
    if row['category'] == 'insertion':
        require(seen == components.keys())


def comparison(manifest, read):
    """Require the public grant comparison: its pinned row file must agree with the manifest."""
    diff = manifest['grant_diff']
    require(diff.keys() == {'schema_version', 'baseline_release_id', 'baseline_manifest_sha256', 'candidate_release_id',
                            'status', 'reason', 'counts', 'totals'}
            and type(diff['schema_version']) is int and diff['schema_version'] == 1
            and diff['status'] == 'compared' and diff['reason'] is None and matches(diff['baseline_manifest_sha256'], SHA)
            and matches(diff['totals'], {'before': TOTALS, 'after': TOTALS})
            and release_name(diff['baseline_release_id'])
            and diff['baseline_release_id'] != diff['candidate_release_id'] == manifest['release_id'])
    files = {}
    for name in ('grant_changes', 'grant_review'):
        entry = manifest['artifacts']['tables'][name]
        require(matches(entry, {'path': re.escape(f'tables/{name}.json'), **FILE}))
        files[name] = checked(read(entry['path']), entry['sha256'])
        require(len(files[name]) == entry['bytes'])
    snapshot = check_snapshot(parse(files['grant_review']))
    for side in ('before', 'after'):
        for scope in ('current', 'cumulative'):
            totals = {}
            for agency in ('NIH', 'NSF', 'combined'):
                total = diff['totals'][side][agency][scope]
                totals[agency] = total['grants'], int(total['dollars'].replace('.', ''))
            (nih, nih_cents), (nsf, nsf_cents), (grants, cents) = totals.values()
            # Each dollar total is rounded separately, so the sum may be one cent off.
            require(grants == nih + nsf and abs(cents - nih_cents - nsf_cents) <= 1)
    rows = parse(files['grant_changes'])
    require(isinstance(rows, list))
    counts = {'insertions': 0, 'deletions': 0, 'modifications': 0}
    seen = set()
    unchanged = {agency: len(grants) for agency, grants in snapshot.items()}
    remaining = {side: {agency: {scope: total['grants'] for scope, total in totals[agency].items()}
                        for agency in AGENCY} for side, totals in diff['totals'].items()}
    balances = {side: {agency: {scope: Decimal(total['dollars']) for scope, total in scopes.items()}
                       for agency, scopes in totals.items()} for side, totals in diff['totals'].items()}
    for row in rows:
        require(isinstance(row, dict) and row.keys() == {'agency', 'grant_id', 'category', 'before', 'after', 'records'})
        key = row['agency'], row['grant_id']
        require(key[0] in ('NIH', 'NSF') and isinstance(key[1], str) and key[1].strip() and key not in seen)
        seen.add(key)
        agency, grant = key
        check_records(row, snapshot[agency].get(grant, {}))
        if grant in snapshot[agency]:
            unchanged[agency] -= 1
        category = row['category']
        require(category + 's' in counts)
        counts[category + 's'] += 1
        for side, absent in (('before', 'insertion'), ('after', 'deletion')):
            require(row[side] is None if category == absent else matches(row[side], IMPACT))
            if row[side] is not None:
                for scope in ('current', 'cumulative'):
                    remaining[side][agency][scope] -= row[side][scope]
                    amount = row[side][scope + '_dollars']
                    for group in (agency, 'combined'):
                        balance = balances[side][group][scope]
                        if balance is not None:
                            balances[side][group][scope] = None if amount is None else balance - Decimal(amount)
        # A title or date edit changes the records but not the impact summary in before/after.
        require(category != 'modification' or row['before'] != row['after'] or any(
            change['before'] != change['after'] for record in row['records'] for change in record['changes']))
    require(all(type(count) is int for count in diff['counts'].values()) and counts == diff['counts'])
    require(remaining['before'] == remaining['after'])
    for agency, scopes in remaining['after'].items():
        require(all(0 <= count <= unchanged[agency] for count in scopes.values()))
    unchanged['combined'] = sum(unchanged.values())
    for agency in unchanged:
        for scope in ('current', 'cumulative'):
            before = balances['before'][agency][scope]
            after = balances['after'][agency][scope]
            if before is not None and after is not None:
                require(abs(after - before) <= Decimal('0.01'))
            if not unchanged[agency]:
                require(all(value is None or abs(value) <= Decimal('0.01') for value in (before, after)))


def check_code(manifest, inputs):
    for name, key in (('SciMap_Maps', 'maps_sha'), ('scimap', 'website_sha')):
        code = manifest['code'][name]
        require(code['revision'] == inputs[key] and code['dirty'] is False)
