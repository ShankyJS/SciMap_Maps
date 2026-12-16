"""Read-only check of an independently approved staging review receipt."""
import csv
import hashlib
import io
import json
import math
import re
import time
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from compare_termination_rows import AGENCIES, CENT, _identity
from select_published_termination_release import PUBLIC_BASE, RefuseRedirects, STAGING_PUBLIC_BASE, TARGETS
from termination_notifications import release_name
from termination_reviews import staging_links
from validate_termination_outputs import (
    AGENCIES as SUFFIXES, BASE_MEASURES, GEO_MEASURES, LEVEL_KEYS, ORG_KEY, SOURCE_CONTRACT, close, reporting_week,
)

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
DATES = {spec.agency: {field.name for field in spec.fields if field.kind == 'date'} for spec in AGENCIES}
TOTAL = {'grants': int, 'dollars': r'-?[0-9]+\.[0-9]{2}'}
TOTALS = {agency: {'current': TOTAL, 'cumulative': TOTAL} for agency in (*AGENCY, 'combined')}


ENFORCED = {
    'grant_rows_unique_after_joins', 'nsf_grant_rows_unique_after_joins', 'common_reporting_week',
    'institution_identity', 'combined_institution_reconciliation', 'source_freshness',
    *(f'source_schema:{name}' for name in SOURCE_CONTRACT),
    *(f'{agency}_{check}' for agency in SUFFIXES for check in (
        'output_structure', 'series_validity', 'geographic_reconciliation', 'geographic_identifiers',
        'institution_series_validity', 'allocation_conserves_dollars')),
}
DOWNLOADS = {f'terminations_{level}{suffix}.csv': (level, agency.upper())
             for agency, suffix in SUFFIXES.items() for level in ('state', 'county', 'district', 'org')}
DOWNLOADS['terminations_org_combined.csv'] = ('org', 'combined')
PUBLIC_JSON = {'inputs/scientific-run.json', 'inputs/analysis-files.json', 'institutions.json', 'state-total-losses.json',
               'tables/states.json', 'tables/counties.json', 'tables/districts.json',
               'tables/grant_changes.json', 'tables/grant_review.json'}
PUBLIC_FILES = PUBLIC_JSON | {'downloads/' + name for name in DOWNLOADS}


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
    'sources': {'snapshot_files': ('source-snapshot/' + NAME, FILE), 'freshness': (NAME, lambda item: isinstance(item, dict))},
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


def release(release_id, digest, fetch, *, baseline=False):
    require(release_name(release_id) and len(release_id) <= 128)
    base = f"{PUBLIC_BASE + '/releases' if baseline else STAGING_RELEASES}/{release_id}/"
    raw = checked(fetch(base + 'manifest.json'), digest)
    manifest = parse(raw)
    report = check_release(manifest, release_id, lambda path: fetch(base + path), baseline=baseline)
    return manifest, raw, report


def check_receipt_outputs(record, report):
    require(set(record) == {'release_id', 'manifest_sha256', 'nih_sha256', 'nsf_sha256'})
    for agency in ('nih', 'nsf'):
        digest = report['outputs'][f'{agency}_terminations_clean.csv']['sha256']
        require(matches(digest, SHA) and digest == record[f'{agency}_sha256'])


def live_selection(fetch, release_id, digest):
    raw = fetch(f'{SITE}?verify={uuid4().hex}')
    live = parse(raw)
    require(type(live['schema_version']) is int and live['schema_version'] == 1
            and live['release_id'] == release_id
            and live['manifest_url'] == f'{PUBLIC_BASE}/releases/{release_id}/manifest.json'
            and live['manifest_sha256'] == digest)
    return raw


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
            and receipt['live_url'] == SITE
            and re.fullmatch('[0-9a-f]{64}', receipt['diff_sha256'])
            and re.fullmatch('[0-9a-f]{8}', receipt['deployment']))
    for repo, revision in ((MAPS, inputs['maps_sha']), (WEBSITE, inputs['website_sha'])):
        require(re.fullmatch('[0-9a-f]{40}', revision) and revision == receipt[repo])
        require(parse(fetch(f'https://api.github.com/repos/{repo}/commits/{revision}'))['sha'] == revision)

    baseline = receipt['baseline']
    candidate = receipt['candidate']
    before, after = baseline['release_id'], candidate['release_id']
    require(before != after)

    def selections():
        checked(live_selection(fetch, before, baseline['manifest_sha256']), receipt['site_sha256'])
        for url, key in ((PRODUCTION, 'production_sha256'), (LATEST, 'latest_sha256')):
            checked(fetch(f'{url}?verify={uuid4().hex}'), receipt[key])

    selections()
    manifest, raw, report = release(after, candidate['manifest_sha256'], fetch)
    check_receipt_outputs(candidate, report)
    diff = manifest['grant_diff']
    checked(json.dumps(diff, sort_keys=True, separators=(',', ':'), allow_nan=False).encode(), receipt['diff_sha256'])
    require(diff['baseline_release_id'] == before and diff['baseline_manifest_sha256'] == baseline['manifest_sha256'])
    prior_report = comparison(manifest, lambda path: fetch(f'{STAGING_RELEASES}/{after}/{path}'), fetch)
    check_receipt_outputs(baseline, prior_report)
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


def check_downloads(root, manifest, report):
    index = parse((root / 'inputs/analysis-files.json').read_bytes())
    downloads = manifest['artifacts']['downloads']
    require(matches(index, (NAME, FILE)) and index.keys() == DOWNLOADS.keys() and len(downloads) == len(index))
    require({entry['path'] for entry in downloads.values()} == {'downloads/' + name for name in index})
    sums = {}
    for entry in downloads.values():
        path = root / entry['path']
        require(index[path.name] == report['outputs'].get(path.name) == {key: entry.get(key) for key in FILE})
        with path.open(encoding='utf-8', newline='') as source:
            sums[DOWNLOADS[path.name]] = check_download(source, path.name, manifest['reporting_week'],
                                                        manifest['grant_diff']['totals']['after'])
    for agency in AGENCY:
        for field in BASE_MEASURES:
            org = sums['org', agency][field]
            state = sums['state', agency][field]
            require(close(state, org))
            for level in ('county', 'district'):
                amount = sums[level, agency][field]
                require(close(amount, state) and close(amount, org))


def check_download(source, name, week, totals):
    level, agency = DOWNLOADS[name]
    keys = ORG_KEY if level == 'org' else LEVEL_KEYS[level]
    measures = GEO_MEASURES
    if level == 'org':
        measures += ('current_grant_loss', 'overall_grant_loss')
    parts = ('NIH', 'NSF', 'combined') if agency == 'combined' else (agency,)
    suffixes = {part: '.' + part.lower() if agency == 'combined' else '' for part in parts}
    numeric = {field + suffix for field in measures for suffix in suffixes.values()}
    if level == 'org':
        numeric.update(('lat', 'lon'))
    columns = {*keys, 'week', *numeric}
    sums = dict.fromkeys(numeric, Decimal(0))
    reader = csv.DictReader(source, strict=True)
    require(reader.fieldnames and len(reader.fieldnames) == len(columns) and set(reader.fieldnames) == columns)
    latest = ''
    for row in reader:
        require(None not in row and None not in row.values() and matches(row['week'], DATE))
        require(reporting_week(date.fromisoformat(row['week'])).isoformat() == row['week'])
        latest = max(latest, row['week'])
        require(all(math.isfinite(float(row[key])) for key in numeric))
        if row['week'] == week:
            for key in numeric:
                sums[key] += Decimal(row[key])
    require(latest == week)
    if level == 'org':
        for part, suffix in suffixes.items():
            for scope, prefix in (('current', 'current'), ('cumulative', 'overall')):
                total = totals[part][scope]
                require(sums[prefix + '_grant_loss' + suffix] == total['grants'])
                require(sums[prefix + '_loss' + suffix].quantize(CENT, rounding=ROUND_HALF_UP) == Decimal(total['dollars']))
    return sums


def check_public_json(name, data):
    if name == 'institutions.json':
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


def check_freshness(sources, cutoff):
    for item in sources.get('freshness', {}).values():
        require('latest_event_on_or_before_as_of' in item
                and item.keys() <= {'rows', 'events_after_as_of', 'required_data_changed', 'latest_event_on_or_before_as_of'}
                and matches(item.get('rows'), int) and matches(item.get('events_after_as_of'), int)
                and type(item.get('required_data_changed', False)) is bool)
        latest = item['latest_event_on_or_before_as_of']
        require(latest is None or (matches(latest, DATE) and date.fromisoformat(latest) <= cutoff))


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
    check_freshness(manifest['sources'], date.fromisoformat(manifest['as_of']))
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
        statuses = {item['name']: item['status'] for item in report['validation']['checks']}
        require(len(statuses) == len(report['validation']['checks']))
        require(all(statuses.get(name) == 'passed' for name in ENFORCED))
        require(statuses.get('nih_unmatched_locations') in ('passed', 'warning'))
        sources = report['sources']
        require(sources['freshness'].keys() == SOURCE_CONTRACT.keys())
        require(all('source-snapshot/' + name in sources['snapshot_files'] for name in SOURCE_CONTRACT))
        check_freshness(sources, date.fromisoformat(report['as_of']))
    if not baseline:
        check_manifest(manifest, report)
    require(report['status'] == 'passed' and report['code'] == manifest['code']['SciMap_Maps'])
    return report


def check_identity(spec, grant, component):
    require(isinstance(grant, str) and nullable_text(component))
    key, _ = _identity(spec, {'grant_id': grant, spec.key[1]: component or ''})
    require(key == (grant, component))


def amount_value(value):
    require(money(value))
    return Decimal(value) if value is not None else None


def check_date(value):
    require(value is None or date.fromisoformat(value).isoformat() == value)


def check_snapshot(snapshot):
    require(isinstance(snapshot, dict) and snapshot.keys() == AGENCY.keys())
    index = {}
    for agency, rows in snapshot.items():
        require(isinstance(rows, list) and rows)
        index[agency] = {}
        for row in rows:
            require(isinstance(row, list) and len(row) == 3)
            grant, component, values = row
            check_identity(AGENCY[agency], grant, component)
            components = index[agency].setdefault(grant, {})
            require(component not in components)
            components[component] = values
            require(isinstance(values, dict) and values.keys() == FIELDS[agency]
                    and all(nullable_text(value) for value in values.values()))
            for field in DATES[agency]:
                check_date(values[field])
            for field in MONETARY[agency]:
                values[field] = amount_value(values[field])
        if agency == 'NSF':
            require(all('termination_date' in components for components in index[agency].values()))
    return index


def contribution(agency, components, scope, cutoff):
    def reached(event):
        return event is not None and date.fromisoformat(event) <= cutoff

    if agency == 'NIH':
        if scope == 'current':
            active = [item for item in components.values() if reached(item.get('latest_date_impacted'))
                      and not reached(item.get('date_reinstated'))]
        else:
            active = [item for item in components.values() if reached(item.get('earliest_date_impacted'))]
        units = len(active)
        amounts = [item.get('current_loss') for item in active]
    else:
        events = {key: item for key, item in components.items() if reached(item['date'])}
        if scope == 'cumulative':
            events.pop('reinstatement_date', None)
        units = int('termination_date' in events and 'reinstatement_date' not in events)
        amounts = [item['total_loss'] for item in events.values()]
    known = [value for value in amounts if value is not None]
    return units, sum(known, Decimal(0)) if known or not amounts else None


def grant_table(manifest, name, read):
    entry = manifest['artifacts']['tables'][name]
    require(matches(entry, {'path': re.escape(f'tables/{name}.json'), **FILE}))
    raw = checked(read(entry['path']), entry['sha256'])
    require(len(raw) == entry['bytes'])
    return parse(raw)


def check_records(row, components, live):
    agency, records = row['agency'], row['records']
    require(bool(components) == (row['category'] != 'deletion'))
    spec = AGENCY[agency]
    identity = spec.key[1]
    previous = components.copy()
    seen = set()
    require(isinstance(records, list) and records)
    for record in records:
        require(isinstance(record, dict) and record.keys() == {'identity', 'changes'}
                and isinstance(record['identity'], dict) and record['identity'].keys() == {identity})
        component = record['identity'][identity]
        check_identity(spec, row['grant_id'], component)
        require(component not in seen)
        seen.add(component)
        values = components.get(component, {})
        if live is not None:
            require(component in components or component in live)
        require(isinstance(record['changes'], list) and record['changes'])
        fields = {}
        for change in record['changes']:
            require(isinstance(change, dict) and change.keys() == {'field', 'before', 'after', 'delta'}
                    and isinstance(change['field'], str) and change['field'] in FIELDS[agency]
                    and all(nullable_text(change[key]) for key in ('before', 'after', 'delta')))
            field = change['field']
            before, after, delta = change['before'], change['after'], change['delta']
            monetary = field in MONETARY[agency]
            if monetary:
                before, after = amount_value(before), amount_value(after)
            elif field in DATES[agency]:
                check_date(before)
                check_date(after)
            require(field not in fields and after == values.get(field))
            require(row['category'] != 'insertion' or before is None)
            if live is not None:
                require(before == live.get(component, {}).get(field))
            if monetary and before is not None and after is not None:
                require(amount_value(delta) == after - before)
            else:
                require(delta is None)
            fields[field] = before
        if (live is not None and component not in live) or (
                live is None and fields.keys() == FIELDS[agency] and all(value is None for value in fields.values())):
            previous.pop(component, None)
        else:
            previous[component] = values | fields
    if row['category'] == 'insertion':
        require(seen == components.keys())
        previous = {}
    if live is not None:
        require(live.keys() == previous.keys())
        for component, values in previous.items():
            require(values.items() <= live[component].items())
        previous = live
    require(bool(previous) == (row['category'] != 'insertion'))
    return previous


def impact_units(agency, components, scope, cutoff, impact):
    amount = impact[scope + '_dollars']
    declared = Decimal(amount) if amount is not None else None
    field = AGENCY[agency].loss_field
    dates = {'date'} if agency == 'NSF' else (
        {'latest_date_impacted', 'date_reinstated'} if scope == 'current' else {'earliest_date_impacted'})
    if all(dates | {field} <= values.keys() for values in components.values()):
        units, dollars = contribution(agency, components, scope, cutoff)
        require(bool(units) == impact[scope] and declared == dollars)
        return units
    if agency == 'NSF' and 'termination_date' in components and all(field in v for v in components.values()):
        events = [components['termination_date']]
        if scope == 'current' and not impact[scope] and 'reinstatement_date' in components:
            events.append(components['reinstatement_date'])
        known = [v[field] for v in events if v[field] is not None]
        require(declared == (sum(known) if known else None))
    elif agency == 'NIH' and not impact[scope]:
        require(declared == 0)
    elif len(components) == 1 and impact[scope]:
        values = next(iter(components.values()))
        if field in values:
            require(declared == values[field])
    return int(impact[scope])


def comparison(manifest, read, fetch):
    """Require the public grant comparison: its pinned row file must agree with the manifest."""
    diff = manifest['grant_diff']
    require(diff.keys() == {'schema_version', 'baseline_release_id', 'baseline_manifest_sha256', 'candidate_release_id',
                            'status', 'reason', 'counts', 'totals'}
            and type(diff['schema_version']) is int and diff['schema_version'] == 1
            and diff['status'] == 'compared' and diff['reason'] is None and matches(diff['baseline_manifest_sha256'], SHA)
            and matches(diff['totals'], {'before': TOTALS, 'after': TOTALS})
            and diff['baseline_release_id'] != diff['candidate_release_id'] == manifest['release_id'])
    before = diff['baseline_release_id']
    previous_manifest, _, prior_report = release(before, diff['baseline_manifest_sha256'], fetch, baseline=True)
    previous_cutoff = date.fromisoformat(previous_manifest['as_of'])
    base = f'{PUBLIC_BASE}/releases/{before}/'
    baseline = None
    if 'grant_review' in previous_manifest['artifacts'].get('tables', {}):
        baseline = check_snapshot(grant_table(previous_manifest, 'grant_review', lambda path: fetch(base + path)))
    else:
        downloads = previous_manifest['artifacts']['downloads']
        entries = {entry['path']: entry for entry in downloads.values()}
        require(len(entries) == len(downloads))
        for name, (level, _) in DOWNLOADS.items():
            if level == 'org':
                path = 'downloads/' + name
                entry = entries[path]
                raw = checked(fetch(base + path), entry['sha256'])
                require(len(raw) == entry['bytes'])
                with io.TextIOWrapper(io.BytesIO(raw), encoding='utf-8', newline='') as source:
                    check_download(source, name, previous_manifest['reporting_week'], diff['totals']['before'])
    rows = grant_table(manifest, 'grant_changes', read)
    snapshot = check_snapshot(grant_table(manifest, 'grant_review', read))
    for side in ('before', 'after'):
        for scope in ('current', 'cumulative'):
            totals = {}
            for agency in ('NIH', 'NSF', 'combined'):
                total = diff['totals'][side][agency][scope]
                totals[agency] = total['grants'], int(total['dollars'].replace('.', ''))
            (nih, nih_cents), (nsf, nsf_cents), (grants, cents) = totals.values()
            # Each dollar total is rounded separately, so the sum may be one cent off.
            require(grants == nih + nsf and abs(cents - nih_cents - nsf_cents) <= 1)
    require(isinstance(rows, list))
    counts = {'insertions': 0, 'deletions': 0, 'modifications': 0}
    seen = set()
    cutoff = date.fromisoformat(manifest['as_of'])
    remaining = {side: {agency: {scope: total['grants'] for scope, total in totals[agency].items()}
                        for agency in AGENCY} for side, totals in diff['totals'].items()}
    balances = {side: {agency: {scope: Decimal(total['dollars']) for scope, total in scopes.items()}
                       for agency, scopes in totals.items()} for side, totals in diff['totals'].items()}
    for row in rows:
        require(isinstance(row, dict) and row.keys() == {'agency', 'grant_id', 'category', 'before', 'after', 'records'})
        key = row['agency'], row['grant_id']
        require(key[0] in AGENCY and isinstance(key[1], str) and key not in seen)
        seen.add(key)
        agency, grant = key
        components = snapshot[agency].pop(grant, {})
        live = baseline[agency].pop(grant, {}) if baseline is not None else None
        previous = check_records(row, components, live)
        category = row['category']
        require(category + 's' in counts)
        counts[category + 's'] += 1
        for side, absent in (('before', 'insertion'), ('after', 'deletion')):
            require(row[side] is None if category == absent else matches(row[side], IMPACT))
            impact = row[side]
            if impact is not None:
                records, as_of = (components, cutoff) if side == 'after' else (previous, previous_cutoff)
                if all('org_name' in v for v in records.values()):
                    require(impact['institutions'] == sorted({v['org_name'] for v in records.values() if v['org_name']}))
                for scope in ('current', 'cumulative'):
                    amount = impact[scope + '_dollars']
                    units = impact_units(agency, records, scope, as_of, impact)
                    remaining[side][agency][scope] -= units
                    if amount is not None:
                        for group in (agency, 'combined'):
                            balances[side][group][scope] -= Decimal(amount)
        require(category != 'modification' or previous != components)
    require(all(type(count) is int for count in diff['counts'].values()) and counts == diff['counts'])
    require(baseline is None or baseline == snapshot)
    for scope in ('current', 'cumulative'):
        for side, as_of in (('after', cutoff), ('before', previous_cutoff)):
            sums = {}
            for agency, grants in snapshot.items():
                contributions = [contribution(agency, components, scope, as_of) for components in grants.values()]
                count = sum(units for units, _ in contributions)
                require(count == remaining[side][agency][scope])
                sums[agency] = sum(amount for _, amount in contributions if amount is not None)
            sums['combined'] = sum(sums.values())
            for group, expected in sums.items():
                balances[side][group][scope] -= expected
                require(abs(balances[side][group][scope]) <= CENT)
        for group in TOTALS:
            require(abs(balances['after'][group][scope] - balances['before'][group][scope]) <= CENT)
    return prior_report


def check_code(manifest, inputs):
    for name, key in (('SciMap_Maps', 'maps_sha'), ('scimap', 'website_sha')):
        code = manifest['code'][name]
        require(code['revision'] == inputs[key] and code['dirty'] is False)
