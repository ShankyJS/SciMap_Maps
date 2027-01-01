"""Project exact termination releases into the allowlisted grant review schema."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal, DecimalException
import csv
from hashlib import sha256
import io
import json
import re
import sys
from pathlib import Path
from http.client import HTTPException, IncompleteRead
from time import sleep
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from compare_termination_rows import AGENCIES, Field, InputUnavailable, _parse_value, _render, read_rows
from select_published_termination_release import (
    MANIFEST_SHA256, PUBLIC_BASE, RefuseRedirects,
)
from termination_notifications import release_name

SCHEMA_VERSION = 1
# Match the live /grants default until VITE_TERMINATION_SELECTION_URL cuts over.
PUBLIC_SELECTION = 'https://scienceimpacts.org/termination-selection.json'
# The release that was live when grant_diff was introduced has no published snapshot.
# Its review fields are committed here, pinned to that exact release and manifest.
LEGACY_BASELINE = {
    'release_id': '2026-10-23-s01-reviewed-20261118-guam-local',
    'manifest_sha256': 'df3631b90a466bd1793d9b0cc3d9c71963ba806267b786abeb852092e4fcccd6',
    'snapshot_sha256': 'a9da92b7ccb7a15b670d9885bd8f435e5b6087eacce9c63178af80b02e452ed7',
}
LEGACY_SNAPSHOT = Path(__file__).resolve().parent / 'baselines' / f"{LEGACY_BASELINE['release_id']}.json"
FIELDS = tuple(replace(spec, fields=spec.fields + (Field('org_name', 'text', 'institution'),))
               for spec in AGENCIES)
ORG_DOWNLOADS = {'NIH': ('terminations_org.csv', ''), 'NSF': ('terminations_org_nsf.csv', ''),
                 'combined': ('terminations_org_combined.csv', '.combined')}
INPUT_ERRORS = (OSError, ValueError, InputUnavailable, KeyError, TypeError, AttributeError,
                DecimalException, csv.Error, HTTPException)


def log_unavailable(what, error):
    # The exception type only; the message may quote source data.
    print(f'grant comparison: {what} unavailable ({type(error).__name__})', file=sys.stderr, flush=True)


def snapshot(analysis, as_of, reporting_week, outputs):
    """Keep only the allowlisted review fields; the raw CSV columns are never published."""
    cutoff = min(date.fromisoformat(as_of), date.fromisoformat(reporting_week) + timedelta(days=6))
    result = {}
    for spec in FIELDS:
        records = {}
        seen = set()
        path = analysis / spec.filename
        verified(path.read_bytes(), outputs[spec.filename]['sha256'])
        for row in read_rows(spec, path, 'candidate'):
            if row.problems or row.key is None or row.key in seen:
                raise InputUnavailable(f'{spec.agency} contains unusable or duplicate review records')
            seen.add(row.key)
            values = row.values
            if spec.agency == 'NIH':
                first = values['earliest_date_impacted']
                if first is None:
                    raise InputUnavailable('NIH review record lacks an initial disruption date')
                if first > cutoff:
                    continue
                for field in ('latest_date_impacted', 'date_reinstated'):
                    if values[field] is not None and values[field] > cutoff:
                        values[field] = None
            else:
                if values['date'] is None:
                    raise InputUnavailable('NSF review event has no date')
                if values['date'] > cutoff:
                    continue
            records[row.key] = {field.name: _render(values[field.name]) for field in spec.fields}
        if not records:
            raise InputUnavailable(f'{spec.agency} has no review records at the cutoff')
        if spec.agency == 'NSF' and any((grant, 'termination_date') not in records for grant, _ in records):
            raise InputUnavailable('NSF restoration lacks a matched termination')
        result[spec.agency] = [[*key, values] for key, values in sorted(
            records.items(), key=lambda entry: (entry[0][0], entry[0][1] or ''))]
    return result


def _group(spec, records):
    if not isinstance(records, list) or not records:
        raise InputUnavailable('Missing agency snapshot')
    awards = {}
    required = {field.name for field in spec.fields}
    for grant_id, component, values in records:
        if (not isinstance(grant_id, str) or not grant_id
                or (component is not None and not isinstance(component, str))
                or (spec.allowed_kinds and component not in spec.allowed_kinds)
                or not isinstance(values, dict) or values.keys() != required
                or any(v is not None and not isinstance(v, str) for v in values.values())):
            raise InputUnavailable('Invalid grant review snapshot')
        components = awards.setdefault(grant_id, {})
        if component in components:
            raise InputUnavailable('Duplicate composite identity in snapshot')
        components[component] = {
            field.name: '0.00' if field.kind == 'money' and values[field.name] == '-0.00' else values[field.name]
            for field in spec.fields
        }
    return awards


def _sum_known(values):
    return None if None in values else _render(sum(values, Decimal('0.00')))


def _impact(agency, records):
    if not records:
        return None
    institutions = sorted({values['org_name'] for values in records.values() if values['org_name']})
    current, cumulative = [], []
    active = False
    if agency == 'NIH':
        for row in records.values():
            loss = _parse_value('money', row['current_loss'] or '')
            cumulative.append(loss)
            if row['latest_date_impacted'] and not row['date_reinstated']:
                active = True
                current.append(loss)
    else:
        termination = records.get('termination_date')
        reinstatement = records.get('reinstatement_date')
        if termination:
            loss = _parse_value('money', termination['total_loss'] or '')
            cumulative.append(loss)
            current.append(loss)
            active = reinstatement is None
        if reinstatement:
            current.append(_parse_value('money', reinstatement['total_loss'] or ''))
    return {'institutions': institutions, 'current': active, 'cumulative': bool(cumulative),
            'current_dollars': _sum_known(current), 'cumulative_dollars': _sum_known(cumulative)}


def changes(before, after):
    """Match composite records, then report each agency + grant ID only once."""
    for spec in FIELDS:
        old, new = _group(spec, before[spec.agency]), _group(spec, after[spec.agency])
        for grant_id in sorted(old.keys() | new.keys()):
            baseline, candidate = old.get(grant_id, {}), new.get(grant_id, {})
            records = []
            for component in sorted(baseline.keys() | candidate.keys(), key=lambda k: k or ''):
                a, b = baseline.get(component), candidate.get(component)
                if a == b:
                    continue
                fields = []
                for field in spec.fields:
                    previous, following = (a or {}).get(field.name), (b or {}).get(field.name)
                    if a is not None and b is not None and previous == following:
                        continue
                    delta = (_render(Decimal(following) - Decimal(previous))
                             if field.kind == 'money' and None not in (previous, following) else None)
                    fields.append({'field': field.name, 'before': previous, 'after': following, 'delta': delta})
                records.append({'identity': {spec.key[1]: component}, 'changes': fields})
            if records:
                yield {'agency': spec.agency, 'grant_id': grant_id,
                       'category': 'insertion' if not baseline else 'deletion' if not candidate else 'modification',
                       'before': _impact(spec.agency, baseline), 'after': _impact(spec.agency, candidate),
                       'records': records}


def verified(body, expected):
    if not isinstance(expected, str) or sha256(body).hexdigest() != expected:
        raise ValueError('Release content checksum mismatch')
    return body


def org_totals(manifest, read):
    """Sum the published organization series at the manifest's exact reporting week."""
    results = {}
    week = manifest['reporting_week']
    date.fromisoformat(week)
    for agency, (filename, suffix) in ORG_DOWNLOADS.items():
        try:
            entry = manifest['artifacts']['downloads'][filename]
            if entry['path'] != f'downloads/{filename}':
                raise ValueError('Unexpected organization artifact path')
            body = verified(read(entry['path']), entry['sha256'])
            rows = [row for row in csv.DictReader(io.StringIO(body.decode('utf-8-sig'), newline=''))
                    if row['week'] == week]
            if not rows:
                raise ValueError('Reporting week not found')
            results[agency] = {}
            for model, label in (('current', 'current'), ('overall', 'cumulative')):
                amounts = [Decimal(row[f'{model}_loss{suffix}']) for row in rows]
                counts = [Decimal(row[f'{model}_grant_loss{suffix}']) for row in rows]
                if (not all(n.is_finite() for n in amounts)
                        or not all(n.is_finite() and n >= 0 and n == n.to_integral_value() for n in counts)):
                    raise ValueError('Invalid organization totals')
                results[agency][label] = {'grants': int(sum(counts)),
                                          'dollars': _render(_parse_value('money', str(sum(amounts))))}
        except INPUT_ERRORS as error:
            log_unavailable(f'{agency} organization totals', error)
            results[agency] = None
    return results if any(value is not None for value in results.values()) else None


def fetch(url):
    request = Request(url, headers={'Cache-Control': 'no-cache', 'Accept': '*/*',
                                    'User-Agent': 'scimap-release-selector'})
    for attempt in range(1, 4):
        try:
            with build_opener(ProxyHandler({}), RefuseRedirects()).open(request, timeout=20) as response:
                # shortcut: bounded in memory, stream if releases outgrow this cap
                limit = 64 * 1024 * 1024
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ValueError('Release file exceeds the review read limit')
                length = response.headers.get('Content-Length')
                if length is not None and len(body) < int(length):
                    raise IncompleteRead(body, int(length) - len(body))
                return body
        except (OSError, HTTPException) as error:
            refused = isinstance(error, HTTPError) and error.code < 500 and error.code != 429
            if refused or attempt == 3:
                raise
        sleep(attempt)


def live_selection(get=fetch):
    selection = json.loads(get(PUBLIC_SELECTION))
    release_id = selection.get('release_id')
    digest = selection.get('manifest_sha256')
    if (selection.get('schema_version') != 1 or not isinstance(release_id, str)
            or not release_name(release_id) or len(release_id) > 128
            or not isinstance(digest, str) or not MANIFEST_SHA256.fullmatch(digest)):
        raise ValueError('Invalid public selection')
    base = f'{PUBLIC_BASE}/releases/{release_id}'
    if selection.get('manifest_url') != f'{base}/manifest.json':
        raise ValueError('Unexpected selected manifest URL')
    return release_id, digest


def baseline_manifest(release_id, digest, get):
    base = f'{PUBLIC_BASE}/releases/{release_id}'
    manifest = json.loads(verified(get(f'{base}/manifest.json'), digest))
    if manifest.get('release_id') != release_id or manifest.get('schema_version') != 1:
        raise ValueError('Selected manifest identity does not match the public selection')
    return manifest


def load_baseline(get=fetch):
    """Pin the public selection once, and verify both its manifest and artifacts."""
    release_id, digest = live_selection(get)
    manifest = baseline_manifest(release_id, digest, get)
    base = f'{PUBLIC_BASE}/releases/{release_id}'
    totals = org_totals(manifest, lambda path: get(f'{base}/{path}'))
    records = None
    try:
        if 'grant_diff' in manifest:
            if manifest['grant_diff']['schema_version'] == SCHEMA_VERSION:
                records = read_table(manifest, 'grant_review', lambda path: get(f'{base}/{path}'))
        elif (release_id, digest) == (LEGACY_BASELINE['release_id'], LEGACY_BASELINE['manifest_sha256']):
            records = json.loads(verified(LEGACY_SNAPSHOT.read_bytes(), LEGACY_BASELINE['snapshot_sha256']))
    except INPUT_ERRORS as error:
        log_unavailable('baseline snapshot', error)
    return release_id, digest, totals, records


def table_entry(manifest, name):
    entry = manifest['artifacts']['tables'][name]
    if entry['path'] != f'tables/{name}.json' or not MANIFEST_SHA256.fullmatch(entry['sha256']):
        raise ValueError('Invalid grant table entry')
    return entry


def read_table(manifest, name, read):
    entry = table_entry(manifest, name)
    body = verified(read(entry['path']), entry['sha256'])
    if entry['bytes'] != len(body):
        raise ValueError('Grant table size mismatch')
    return json.loads(body)


def write_table(release, manifest, name, value):
    # The pinned publisher uploads and verifies every declared table.
    body = json.dumps(value, separators=(',', ':'), ensure_ascii=False).encode()
    path = f'tables/{name}.json'
    target = release / path
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(body)
    manifest['artifacts']['tables'][name] = {'path': path, 'bytes': len(body), 'sha256': sha256(body).hexdigest()}


def count_categories(grants):
    return {category + 's': sum(row['category'] == category for row in grants)
            for category in ('modification', 'insertion', 'deletion')}


def require_comparison(manifest, read):
    """Verify the manifest summary and the published rows it declares."""
    result = manifest['grant_diff']
    baseline = result['baseline_release_id']
    if (manifest['schema_version'] != 1 or result['schema_version'] != SCHEMA_VERSION
            or result['candidate_release_id'] != manifest['release_id']
            or not release_name(baseline) or len(baseline) > 128 or baseline == manifest['release_id']
            or result['status'] != 'compared' or result['reason'] is not None or 'grants' in result
            or not MANIFEST_SHA256.fullmatch(result['baseline_manifest_sha256'])):
        raise ValueError('Incomplete grant comparison')
    table_entry(manifest, 'grant_review')
    grants = read_table(manifest, 'grant_changes', read)
    if (not isinstance(grants, list)
            or any(row['agency'] not in ('NIH', 'NSF') or not isinstance(row['grant_id'], str) or not row['grant_id']
                   for row in grants)):
        raise ValueError('Invalid grant change rows')
    identities = {(row['agency'], row['grant_id']) for row in grants}
    if (len(identities) != len(grants) or result['counts'] != count_categories(grants)
            or sum(result['counts'].values()) != len(grants)):
        raise ValueError('Invalid grant change counts')
    for side in ('before', 'after'):
        for agency in ORG_DOWNLOADS:
            for model in ('current', 'cumulative'):
                item = result['totals'][side][agency][model]
                if (type(item['grants']) is not int or item['grants'] < 0
                        or not re.fullmatch(r'-?[0-9]+\.[0-9]{2}', item['dollars'])):
                    raise ValueError('Incomplete grant totals')
        for model in ('current', 'cumulative'):
            nih, nsf, combined = (result['totals'][side][agency][model] for agency in ('NIH', 'NSF', 'combined'))
            # Each total is rounded separately, so dollars may differ by one cent.
            if (combined['grants'] != nih['grants'] + nsf['grants']
                    or abs(Decimal(combined['dollars']) - Decimal(nih['dollars']) - Decimal(nsf['dollars']))
                    > Decimal('0.01')):
                raise ValueError('Combined totals do not match NIH and NSF')
    return result, grants


def prepare(analysis: Path, release: Path, outputs):
    """Augment the built manifest before the existing publisher hashes it."""
    path = release / 'manifest.json'
    manifest = json.loads(path.read_text())
    candidate = None
    old_id, old_digest, before_totals, before = None, None, None, None
    try:
        old_id, old_digest, before_totals, before = load_baseline()
    except INPUT_ERRORS as error:
        log_unavailable('public baseline', error)
    try:
        candidate = snapshot(analysis, manifest['as_of'], manifest['reporting_week'], outputs)
    except INPUT_ERRORS as error:
        log_unavailable('candidate snapshot', error)
    result = {
        'schema_version': SCHEMA_VERSION, 'baseline_release_id': old_id,
        'baseline_manifest_sha256': old_digest,
        'candidate_release_id': manifest['release_id'], 'status': 'not_available',
        'reason': ('candidate_snapshot_unavailable' if candidate is None else
                   'baseline_snapshot_unavailable' if old_id else 'public_baseline_unavailable'),
        'totals': {'before': before_totals, 'after': org_totals(manifest, lambda p: (release / p).read_bytes())},
        'counts': None,
    }
    if candidate is not None:
        write_table(release, manifest, 'grant_review', candidate)
    if before is not None and candidate is not None:
        try:
            grants = list(changes(before, candidate))
        except INPUT_ERRORS as error:
            log_unavailable('row comparison', error)
            result['reason'] = 'baseline_snapshot_unavailable'
        else:
            write_table(release, manifest, 'grant_changes', grants)
            result.update(status='compared', reason=None, counts=count_categories(grants))
    manifest['grant_diff'] = result
    path.write_text(json.dumps(manifest, separators=(',', ':'), ensure_ascii=False) + '\n')
