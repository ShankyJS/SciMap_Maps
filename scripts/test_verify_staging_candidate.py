import base64
import contextlib
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from decimal import Decimal
from functools import cache
from pathlib import Path
from hashlib import md5, sha256
from unittest.mock import Mock, patch

import run_daily_terminations as daily
import verify_staging_candidate as gate
import staging_preview

MAPS = 'scienceimpacts/SciMap_Maps'
WEBSITE = 'clvcooke/scimap'
SITE = 'https://scienceimpacts.org/termination-selection.json'
LEGACY_URL = ('https://raw.githubusercontent.com/scienceimpacts/SciMap_Maps/1eeb67ef6e34b1f6917de6673c577c25575ebb5c/'
              'scripts/baselines/2026-10-23-s01-reviewed-20261118-guam-local.json')
DATA = 'https://data.scienceimpacts.org/terminations'
STAGING = 'https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/releases/'
PRODUCTION = DATA + '/website-release.json'
LATEST = DATA + '/latest-validated.json'


# Tippecanoe polygon tiles with one synthetic string ID per website layer.
TILES = {
    'states': ('state', 7, '1a4178020a137465726d696e6174696f6e735f7374617465732880201a057374617465'),
    'counties': ('FIPS', 9, '1a4278020a157465726d696e6174696f6e735f636f756e746965732880201a0446495053'),
    'districts': ('GEOID', 9, '1a4478020a167465726d696e6174696f6e735f6469737472696374732880201a0547454f4944'),
}


def digest(data):
    return sha256(data).hexdigest()


def encode(value):
    return json.dumps(value).encode()


@cache
def science_evidence():
    from test_validate_termination_outputs import AS_OF, build_fixture
    from validate_termination_outputs import validate_run

    with tempfile.TemporaryDirectory() as work:
        run, data, source = build_fixture(Path(work))
        result = validate_run(run, data, source, AS_OF)
        snapshots = {f'source-snapshot/{path.name}': dict(bytes=path.stat().st_size, sha256=digest(path.read_bytes()))
                     for path in source.glob('*.csv')}
    freshness = next(item['sources'] for item in result['checks'] if item['name'] == 'source_freshness')
    result['checks'] = [{key: item[key] for key in ('name', 'status', 'problem_count')} for item in result['checks']]
    return dict(result, mode='enforce'), dict(snapshot_files=snapshots, freshness=freshness)


class StagingGateTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {'maps_sha': 'a' * 40, 'website_sha': 'b' * 40}
        self.responses = {}
        self.calls = []
        totals = {'NIH': (2, '10.01'), 'NSF': (3, '20.09'), 'combined': (5, '30.10')}
        self.diff = {
            'schema_version': 1, 'status': 'compared', 'reason': None, 'baseline_release_id': 'live', 'candidate_release_id': 'new',
            'counts': {'modifications': 1, 'insertions': 1, 'deletions': 1},
            'totals': {side: {agency: {scope: {'grants': count, 'dollars': amount}
                                       for scope in ('current', 'cumulative')}
                              for agency, (count, amount) in totals.items()} for side in ('before', 'after')},
        }
        nih = dict(full_award_number='B', current_status='terminated', earliest_date_impacted='2026-01-01',
                   latest_date_impacted='2026-01-01', date_reinstated=None, obligated_at_disruption=None,
                   spent_at_disruption=None, current_loss='5.00', org_name='University')
        nsf = dict(date='2026-01-01', status='terminated', total_loss='7.00', org_name='University')
        self.snapshot = {'NIH': [['insertion', None, nih], ['modification', '1', dict(nih, current_loss='5.01')]],
                         'NSF': [[str(i), 'termination_date', dict(nsf, total_loss=amount)]
                                 for i, amount in enumerate(('7.00', '7.00', '6.09'))]}
        self.grants = []
        for kind, before, after in [('insertion', None, '5.00'), ('modification', '5.00', '5.01'), ('deletion', '5.01', None)]:
            def impact(amount):
                return amount and dict(institutions=['University'], current=True, cumulative=True,
                                       current_dollars=amount, cumulative_dollars=amount)
            change = dict(field='current_loss', before=before, after=after, delta='0.01' if kind == 'modification' else None)
            self.grants.append(dict(agency='NIH', grant_id=kind, category=kind, before=impact(before), after=impact(after),
                                    records=[dict(identity={'subgrant_id': '1' if kind == 'modification' else None}, changes=[change])]))
        self.receipt = {
            MAPS: 'a' * 40, WEBSITE: 'b' * 40, 'main_sha': 'd' * 40,
            'channel': '#scimap-alerts-staging', 'operations': 'https://scimap-release-approval-staging.scimap.workers.dev',
            'deployment': '1234abcd', 'expires': int(time.time()) + 600,
            'live_url': SITE, 'grants_sha256': digest(b'grants'), 'review_sha256': digest(b'review'),
        }
        for repo in (MAPS, WEBSITE):
            revision = self.receipt[repo]
            self.responses[f'https://api.github.com/repos/{repo}/commits/{revision}'] = encode({'sha': revision})
        validation, sources = science_evidence()
        for key, name in (('baseline', 'live'), ('candidate', 'new')):
            base = self.base(name)
            code = {'revision': ('e' if key == 'baseline' else 'a') * 40, 'dirty': False}
            website = {'revision': ('f' if key == 'baseline' else 'b') * 40, 'dirty': False}
            report = encode({
                'schema_version': 1, 'report_sha256': '1' * 64, 'status': 'passed', 'as_of': '2026-12-15', 'code': code,
                'validation': validation,
                'outputs': {f'{agency}_terminations_clean.csv': {'bytes': 1, 'sha256': digest((name + agency).encode())}
                            for agency in ('nih', 'nsf')},
                'sources': sources})
            self.responses[base + 'inputs/scientific-run.json'] = report
            if key == 'candidate':
                self.diff['baseline_manifest_sha256'] = self.receipt['baseline']['manifest_sha256']
                self.receipt['diff_sha256'] = digest(json.dumps(self.diff, sort_keys=True, separators=(',', ':')).encode())
            manifest = encode({
                'schema_version': 1, 'created_at': '2026-12-15T12:00:00Z', 'status': 'candidate',
                'metrics': {
                    'overall': dict(description='Cumulative impact that does not decrease after restoration',
                                    tile_property='terminated_econ_loss'),
                    'current': dict(description='Impact still active after restorations',
                                    tile_property='terminated_current_econ_loss', tables=True, institutions=True),
                },
                'sources': sources, 'reporting_week': '2026-12-11', 'limitations': [],
                'institution_points': {
                    'minimum_current_loss_dollars': 0.005, 'requires_positive_current_grant_count': True,
                    'description': 'Suppress sub-half-cent numerical residues; never invent grant counts. Scientific CSVs are unchanged.',
                },
                'release_id': name, 'approval_candidate': True, 'as_of': '2026-12-15',
                **({'grant_diff': self.diff} if key == 'candidate' else {}),
                'validation': {'status': 'passed', 'warnings': validation['warnings']},
                'release_validation': {'status': 'passed', 'warnings': []},
                'code': {'SciMap_Maps': code, 'scimap': website},
                'artifacts': {'inputs': {'scientific_run': {'path': 'inputs/scientific-run.json',
                                                           'sha256': digest(report)}},
                              'tiles': {level: dict(path=f'tiles/{level}/{{z}}/{{x}}/{{y}}.pbf', layer=f'terminations_{level}',
                                                    id_property=identifier, min_zoom=0, max_zoom=maximum,
                                                    file_count=1, sha256='0' * 64)
                                        for level, (identifier, maximum, _) in TILES.items()},
                              'tables': self.tables(base) if key == 'candidate' else {}},
            })
            self.responses[base + 'manifest.json'] = manifest
            self.receipt[key] = {'release_id': name, 'manifest_sha256': digest(manifest),
                                 'nih_sha256': digest((name + 'nih').encode()),
                                 'nsf_sha256': digest((name + 'nsf').encode())}
        self.responses[SITE] = encode({'schema_version': 1, 'release_id': 'live',
            'manifest_url': DATA + '/releases/live/manifest.json',
            'manifest_sha256': self.receipt['baseline']['manifest_sha256']})
        self.responses[PRODUCTION] = b'different production selection'
        self.responses[LATEST] = b'latest'
        for url, key in ((SITE, 'site'), (PRODUCTION, 'production'), (LATEST, 'latest')):
            self.receipt[key + '_sha256'] = digest(self.responses[url])
        self.responses['https://1234abcd.scimap.pages.dev/grants?release=new'] = b'grants'
        self.responses['https://1234abcd.scimap.pages.dev/review/new'] = b'review'
        self.pin_organizations()
        self.pin_legacy(self.prior_snapshot())

    def pin_legacy(self, prior):
        raw = encode(prior)
        self.responses[LEGACY_URL] = raw
        self.enterContext(patch.dict(gate.LEGACY, self.receipt['baseline']))
        self.enterContext(patch.object(gate, 'LEGACY_SHA256', digest(raw)))

    def pin_organizations(self, nih='10.01,2,0,0,10.01,2,0,0', nsf='20.09,3,0,0,20.09,3,0,0',
                          combined='30.10,5,0,0,30.10,5,0,0'):
        base = self.base('live')
        manifest = json.loads(self.responses[base + 'manifest.json'])
        downloads = {}
        for suffix, values in [('', nih), ('_nsf', nsf), ('_combined', f'{nih},{nsf},{combined}')]:
            name = f'terminations_org{suffix}.csv'
            path = 'downloads/' + name
            with (Path(__file__).resolve().parents[1] / 'output' / name).open() as reference:
                header = reference.readline()
            data = (header + f"University,College Park,MD,39,-77,{manifest['reporting_week']},{values}\n").encode()
            self.responses[base + path] = data
            downloads[name] = dict(path=path, bytes=len(data), sha256=digest(data))
        manifest['artifacts']['downloads'] = downloads
        self.set_manifest('baseline', manifest)

    def base(self, name):
        return STAGING + 'new/' if name == 'new' else f'{DATA}/releases/{name}/'

    def tables(self, base):
        tables = {}
        for name, value in [('grant_changes', self.grants), ('grant_review', self.snapshot)]:
            path, raw = f'tables/{name}.json', encode(value)
            self.responses[base + path] = raw
            tables[name] = {'path': path, 'bytes': len(raw), 'sha256': digest(raw)}
        return tables

    def set_diff(self, **changes):
        manifest = json.loads(self.responses[STAGING + 'new/manifest.json'])
        diff = {**self.diff, **changes}
        manifest['artifacts']['tables'] = self.tables(STAGING + 'new/')
        self.receipt['diff_sha256'] = digest(json.dumps(diff, sort_keys=True, separators=(',', ':')).encode())
        self.set_manifest('candidate', dict(manifest, grant_diff=diff))
        return manifest, diff

    def approval(self):
        raw = encode(self.receipt)
        return {'STAGING_EVIDENCE': raw.decode(), 'EVIDENCE_SHA256': digest(raw), 'GITHUB_SHA': 'd' * 40}

    def review_env(self):
        self.enterContext(patch.object(daily.reviews, 'STAGING_CHANNEL_SHA256', digest(b'sandbox')))
        run = 'staging-1-1'
        self.responses = {key.replace('new', run): value for key, value in self.responses.items()}
        url = STAGING + run + '/manifest.json'
        manifest = json.loads(self.responses[url])
        manifest['release_id'] = manifest['grant_diff']['candidate_release_id'] = run
        self.responses[url] = encode(manifest)
        self.receipt['candidate'].update(release_id=run, manifest_sha256=digest(self.responses[url]))
        self.receipt['diff_sha256'] = digest(json.dumps(manifest['grant_diff'], sort_keys=True, separators=(',', ':')).encode())
        return dict(self.approval(), GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='1', SCIMAP_STAGING_REVIEW_CARDS_ENABLED='true',
                    SCIMAP_STAGING_REVIEW_API_TOKEN='staging', SCIMAP_REVIEW_API_TOKEN='production',
                    SCIMAP_OPERATIONS_URL=self.receipt['operations'], SCIMAP_STAGING_CHANNEL_ID='sandbox',
                    APPROVED_MAPS_SHA=self.inputs['maps_sha'], APPROVED_WEBSITE_SHA=self.inputs['website_sha'],
                    STAGING_DEPLOYMENT=self.receipt['deployment'], BUILT_MANIFEST_SHA256=digest(self.responses[url]))

    def fetch(self, url):
        self.calls.append(url)
        base, _, token = url.partition('?verify=')
        if base in (SITE, PRODUCTION, LATEST):
            self.assertTrue(token, url)
            return self.responses[base]
        return self.responses[url]

    def test_exact_gets_only_no_private_artifacts_or_logs(self):
        class Response(io.BytesIO):
            status = 200

        def request(req, timeout):
            self.assertEqual(req.get_method(), 'GET')
            self.assertIsNone(req.data)
            self.assertNotIn('Authorization', req.headers)
            return Response(self.fetch(req.full_url))

        with tempfile.TemporaryDirectory() as work:
            event = os.path.join(work, 'event.json')
            with open(event, 'wb') as file:
                file.write(encode({'inputs': dict(self.inputs, target='staging', publish='false', historical='false')}))
            env = self.review_env()
            with patch.dict(os.environ, env, GITHUB_EVENT_PATH=event), patch.object(gate, 'build_opener') as opener, \
                    patch.object(sys, 'argv', ['run_daily_terminations.py', '--staging-review']), \
                    patch.object(daily.reviews, 'build_opener') as worker, \
                    contextlib.redirect_stdout(io.StringIO()) as log, contextlib.chdir(work):
                opener.return_value.open.side_effect = request
                created = Response()
                created.status = 201
                manifest = json.loads(self.responses[STAGING + 'staging-1-1/manifest.json'])
                self.assertNotIn('review_summary', manifest)
                review = dict(releaseId='staging-1-1', manifestSha256=env['BUILT_MANIFEST_SHA256'],
                              dataCutoff=manifest['as_of'], slackChannelId='sandbox', slackMessageTs='1',
                              previewUrl='https://1234abcd.scimap.pages.dev/grants?release=staging-1-1',
                              comparisonUrl='https://1234abcd.scimap.pages.dev/review/staging-1-1')
                worker.return_value.open.side_effect = [created, Response(encode({'review': review}))]
                daily.main()
                destinations = [url.partition('?verify=')[0] for url in self.calls]
                self.assertCountEqual(destinations, [*self.responses, SITE, PRODUCTION, LATEST])
                self.assertEqual(len(set(self.calls)), len(self.calls))
                self.assertEqual(log.getvalue(), '')
                opener.return_value.open.side_effect = ValueError('restricted grant row')
                with self.assertRaises(SystemExit) as error:
                    daily.main()
                self.assertEqual(worker.return_value.open.call_count, 2)
                self.assertNotIn('restricted', str(error.exception) + log.getvalue())
                self.assertEqual(os.listdir(work), ['event.json'])

    def test_unapproved_and_injected_inputs(self):
        env = self.approval()
        for field, value in [('maps_sha', 'main'), ('website_sha', 'c' * 40),
                             ('pointer', 'latest-validated'), ('pointer', 'website-release'),
                             ('channel', '#scimap-alerts'), ('target', 'production')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                gate.verify(env, {**self.inputs, field: value}, self.fetch)
        env['STAGING_EVIDENCE'] = env['STAGING_EVIDENCE'].replace(self.receipt['diff_sha256'], 'c' * 64)
        with self.assertRaises(ValueError):
            gate.verify(env, self.inputs, self.fetch)

    def test_even_approved_invalid_handoffs_fail(self):
        for field, value in [('channel', '#scimap-alerts'), ('operations', 'https://production.example'),
                             ('main_sha', 'e' * 40), ('deployment', 'main'), ('live_url', LATEST), ('expires', 1),
                             ('staging_route_verified', True), ('preview_verified', True),
                             ('baseline', {**self.receipt['baseline'], 'release_id': 'other'}),
                             ('candidate', {**self.receipt['candidate'], 'nih_sha256': '0' * 64})]:
            with self.subTest(field=field), patch.dict(self.receipt, {field: value}), self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def test_receipt_cannot_substitute_the_production_pointer(self):
        self.responses[PRODUCTION] = self.responses[SITE]
        self.receipt.update(live_url=PRODUCTION, production_sha256=digest(self.responses[PRODUCTION]))
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, self.fetch)

    def test_valid_manifest_digest_does_not_excuse_wrong_provenance(self):
        for key, source in [('candidate', 'scimap'), ('candidate', 'SciMap_Maps'),
                            ('candidate', 'report'), ('baseline', 'report')]:
            for change in ({'dirty': True}, {'revision': 'c' * 40}):
                with self.subTest(key=key, source=source, change=change), patch.dict(self.responses), \
                        patch.object(self, 'receipt', deepcopy(self.receipt)):
                    base = self.base(self.receipt[key]['release_id'])
                    manifest = json.loads(self.responses[base + 'manifest.json'])
                    run = manifest['artifacts']['inputs']['scientific_run']
                    report = json.loads(self.responses[base + run['path']])
                    if source != 'report':
                        manifest['code'][source].update(change)
                    if source != 'scimap':
                        report['code'].update(change)
                    self.responses[base + run['path']] = encode(report)
                    run['sha256'] = digest(self.responses[base + run['path']])
                    self.set_manifest(key, manifest)
                    with self.assertRaises(ValueError):
                        gate.verify(self.approval(), self.inputs, self.fetch)

    def set_manifest(self, key, manifest):
        release = self.receipt[key]
        url = self.base(release['release_id']) + 'manifest.json'
        self.responses[url] = encode(manifest)
        release['manifest_sha256'] = digest(self.responses[url])
        if key == 'baseline':
            self.responses[SITE] = encode({**json.loads(self.responses[SITE]),
                                           'manifest_sha256': release['manifest_sha256']})
            self.receipt['site_sha256'] = digest(self.responses[SITE])
            self.diff['baseline_manifest_sha256'] = release['manifest_sha256']
            self.set_diff()

    def set_report_path(self, key, path):
        url = self.base(self.receipt[key]['release_id']) + 'manifest.json'
        manifest = json.loads(self.responses[url])
        manifest['artifacts']['inputs']['scientific_run']['path'] = path
        self.set_manifest(key, manifest)

    def test_live_legacy_report_is_digest_bound(self):
        base = DATA + '/releases/live/'
        path = 'inputs/scientific-run-report.json'
        self.set_report_path('baseline', path)
        self.pin_legacy(self.prior_snapshot())
        self.responses[base + path] = self.responses.pop(base + 'inputs/scientific-run.json')
        gate.verify(self.approval(), self.inputs, self.fetch)
        self.responses[base + path] += b' '
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, self.fetch)

    def test_no_report_path_fallback(self):
        legacy = 'inputs/scientific-run-report.json'
        for key, path in [('baseline', legacy + '?x'), ('baseline', 'inputs/../' + legacy),
                          ('baseline', 'https://example.org/' + legacy), ('candidate', legacy)]:
            with self.subTest(key=key, path=path):
                self.set_report_path('baseline', 'inputs/scientific-run.json')
                self.set_report_path(key, path)
                with self.assertRaises(ValueError):
                    gate.verify(self.approval(), self.inputs, self.fetch)

    def test_every_read_is_bound(self):
        for url, data in self.responses.items():
            changed = b'{"sha":"other"}' if url.startswith('https://api.github.com') else data + b' '
            with self.subTest(url=url), patch.dict(self.responses, {url: changed}), self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def test_commuter_input_comes_only_from_the_staging_receipts_bucket(self):
        import fetch_daily_inputs as sources
        import select_published_termination_release as selector

        inputs = dict(self.inputs, target='staging')
        endpoint = 'https://06044e3b62abc41231b5a29a84ac7061.r2.cloudflarestorage.com'
        lock = {sources.COUNTY_NAME: (6, digest(b'county')), sources.DISTRICT_NAME: (8, digest(b'district'))}
        secrets = {'R2_ENDPOINT': endpoint, 'R2_RECEIPTS_ACCESS_KEY_ID': 'receipts', 'R2_RECEIPTS_SECRET_ACCESS_KEY': 's',
                   'R2_ACCESS_KEY_ID': 'selection', 'R2_SECRET_ACCESS_KEY': 's'}

        def stage(county=b'county', pins=inputs, **changes):
            with tempfile.TemporaryDirectory() as work, patch.dict(os.environ, {**secrets, **changes}), \
                    patch.object(selector.subprocess, 'run') as aws, patch.object(sources, 'read_lock', return_value=lock), \
                    patch.object(sources, 'download_osf', side_effect=lambda url, path, _: path.write_bytes(b'district')):
                def get(command, env, **_):
                    Path(command[-1]).write_bytes(county)
                    return subprocess.CompletedProcess(command, 0, '', '')
                aws.side_effect = get
                directory = Path(work) / 'staging-inputs'
                try:
                    daily.staging_inputs(dict(RUNNER_TEMP=work, APPROVED_MAPS_SHA='a' * 40, APPROVED_WEBSITE_SHA='b' * 40,
                                              GITHUB_RUN_ATTEMPT='1'), pins)
                finally:
                    files = sorted(path.name for path in directory.glob('*'))
                    calls = aws.call_args_list
                    self.seen = files, calls
        stage()
        files, [call] = self.seen
        self.assertEqual(files, sorted(lock))
        command, env = call.args[0], call.kwargs['env']
        self.assertEqual(command[:3], ['aws', 's3api', 'get-object'])
        for flag, value in [('--bucket', 'scimap-staging-receipts'), ('--key', 'inputs/county_commute_NIH.csv'),
                            ('--endpoint-url', endpoint)]:
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertEqual(env['AWS_ACCESS_KEY_ID'], 'receipts')
        with self.assertRaisesRegex(RuntimeError, 'Checksum mismatch'):
            stage(county=b'wrong!')
        self.assertEqual(self.seen[0], [])
        for key in self.inputs:
            with self.assertRaises(ValueError):
                stage(pins={**inputs, key: 'c' * 40})
            self.assertEqual(self.seen, ([], []))
        for change in ({'R2_ENDPOINT': selector.PRODUCTION_ENDPOINT}, {'R2_RECEIPTS_ACCESS_KEY_ID': ''}):
            with self.assertRaises(RuntimeError):
                stage(**change)
            self.assertEqual(self.seen, ([], []))

    @patch('publisher_aws.r2_s3api.put_object')
    def test_upload_writes_only_new_staging_release_keys_manifest_last(self, adapter):
        import select_published_termination_release as selector

        inputs = dict(self.inputs, target='staging')
        with tempfile.TemporaryDirectory() as work, patch.dict(os.environ):
            root = Path(work) / 'staging-1-1/public'
            (root / 'tiles/states/0/0').mkdir(parents=True)
            files = {'manifest.json': b'{}', 'data.json': b'[]', 'tiles/states/0/0/0.pbf': b'tile'}
            for name, data in files.items():
                (root / name).write_bytes(data)
            env = dict(RUNNER_TEMP=work, GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='1', APPROVED_MAPS_SHA='a' * 40,
                       APPROVED_WEBSITE_SHA='b' * 40, BUILT_MANIFEST_SHA256=digest(b'{}'),
                       R2_ENDPOINT=selector.STAGING_ENDPOINT, R2_ACCESS_KEY_ID='id', R2_SECRET_ACCESS_KEY='secret')
            stored, order = {}, []

            def put(flags, bools, positionals):
                self.assertEqual((flags['--bucket'], flags['--endpoint-url'], flags['--if-none-match']),
                                 ('scimap-staging-selection', selector.STAGING_ENDPOINT, '*'))
                original = files[flags['--key'].removeprefix('releases/staging-1-1/')]
                self.assertEqual(flags['--content-md5'], base64.b64encode(md5(original, usedforsecurity=False).digest()).decode())
                stored[flags['--key']] = Path(flags['--body']).read_bytes()
                order.append(flags['--key'])

            def fetch(url):
                base, _, token = url.partition('?verify=')
                self.assertTrue(token)
                order.append(base)
                return stored[base.removeprefix(STAGING.removesuffix('releases/'))]

            adapter.side_effect = put
            with patch.object(sys, 'path', sys.path.copy()):
                paths = sys.path.copy()
                daily.staging_publish(env, inputs, fetch)
                self.assertEqual(sys.path, paths)
            self.assertEqual(stored, {'releases/staging-1-1/' + name: data for name, data in files.items()})
            self.assertEqual(order[-3:], [STAGING + 'staging-1-1/data.json', 'releases/staging-1-1/manifest.json',
                                          STAGING + 'staging-1-1/manifest.json'])
            receipt = root.parent / 'upload-record.json'
            self.assertEqual(json.loads(receipt.read_bytes()), {
                'release_id': 'staging-1-1', 'status': 'published', 'manifest_sha256': digest(b'{}'),
                'public_url': STAGING + 'staging-1-1',
                'public_samples': [dict(path='data.json', sha256=digest(b'[]'), matches=True)]})
            with patch.object(selector, 'aws_s3') as storage:
                key = 'records/releases/staging-1-1/upload-record.json'
                copy = receipt.with_suffix('.readback')
                copy.write_bytes(receipt.read_bytes())
                daily.staging_record(env, inputs)
                put_call, get_call = storage.call_args_list
                self.assertEqual(put_call.args, ('put-object', 'scimap-staging-receipts', '--key', key,
                                 '--body', receipt, '--content-type', 'application/json', '--if-none-match', '*'))
                self.assertEqual(get_call.args, ('get-object', 'scimap-staging-receipts', '--key', key, copy))
                for call in (put_call, get_call):
                    self.assertEqual(call.kwargs, dict(credential_prefix='R2_RECEIPTS_', endpoint=selector.STAGING_ENDPOINT))
                copy.write_bytes(b'wrong')
                with self.assertRaises(ValueError):
                    daily.staging_record(env, inputs)
            for change in ({'BUILT_MANIFEST_SHA256': 'f' * 64}, {'R2_ENDPOINT': selector.PRODUCTION_ENDPOINT},
                           {'APPROVED_MAPS_SHA': 'c' * 40}, {'GITHUB_RUN_ATTEMPT': '2'}, {'R2_ACCESS_KEY_ID': ''}):
                order.clear()
                with self.subTest(change=change), self.assertRaises((ValueError, RuntimeError)):
                    daily.staging_publish({**env, **change}, inputs, fetch)
                self.assertEqual(order, [])
            with self.assertRaises(ValueError):  # A wrong public copy stops before the manifest.
                daily.staging_publish(env, inputs, lambda url: b'stale')
            self.assertNotIn('releases/staging-1-1/manifest.json', order)

            adapter.side_effect = RuntimeError('HTTP 412')
            with self.assertRaisesRegex(RuntimeError, '412'):
                daily.staging_publish(env, inputs, fetch)

    def test_same_run_public_handoff_rechecks_bytes_pins_and_inventory(self):
        self.enterContext(patch.object(gate, 'get', side_effect=self.fetch))
        self.earlier_cutoff()
        self.snapshot['NSF'][0][2]['date'] = '2026-12-12'
        for scope in ('current', 'cumulative'):
            self.diff['totals']['before']['NSF'][scope].update(grants=2, dollars='13.09')
            self.diff['totals']['before']['combined'][scope].update(grants=4, dollars='23.10')
        prior = self.prior_snapshot()
        prior['NIH'][1][2]['full_award_number'] = 'A'
        self.grants[1]['records'][0]['changes'].append(dict(field='full_award_number', before='A', after='B', delta=None))
        self.pin_snapshot(prior)
        inputs = dict(self.inputs, target='staging')
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / 'staging-1-1/release'
            (root / 'inputs').mkdir(parents=True)
            base = STAGING + 'new/'
            report = 'inputs/scientific-run.json'
            (root / report).write_bytes(self.responses[base + report])
            manifest = json.loads(self.responses[base + 'manifest.json'])
            manifest['release_id'] = manifest['grant_diff']['candidate_release_id'] = 'staging-1-1'
            institution = dict(org_name='University', lat=39.5, lon=-78, terminated_loss=10.01, terminated_loss_noself=9,
                               nih_loss=8, nsf_loss=2, terminated_num=2, nih_num=1, nsf_num=1)
            institutions = encode({'GRANT_LOSSES': [institution]})
            manifest['artifacts']['institutions'] = {'path': 'institutions.json', 'sha256': digest(institutions)}
            (root / 'institutions.json').write_bytes(institutions)
            (root / 'tables').mkdir()
            for entry in manifest['artifacts']['tables'].values():
                (root / entry['path']).write_bytes(self.responses[base + entry['path']])
            extra = []

            def artifact(name, data):
                (root / name).write_bytes(data)
                extra.append(name)
                return dict(path=name, bytes=len(data), sha256=digest(data))

            state = dict(state_code='MD', term_loss=10, term_job_loss=None, idc_loss=0, idc_job_loss=0)
            manifest['artifacts']['state_totals'] = artifact('state-total-losses.json', encode({'STATE_LOSSES': {'MD': state}}))
            table = dict(id='24', name='Maryland', nih_econ_loss=5, nih_funding_loss=8, nih_job_loss=None,
                         nsf_econ_loss=None, nsf_funding_loss=2, nsf_job_loss=None, total_econ_loss=None,
                         total_funding_loss=9.99, total_job_loss=None)
            other = dict(table, id='51', name='Virginia', nih_econ_loss=None, nsf_econ_loss=5,
                         nih_job_loss=5, nsf_job_loss=0, total_job_loss=5)
            for area in ('states', 'counties', 'districts'):
                manifest['artifacts']['tables'][area] = artifact(f'tables/{area}.json', encode([table, other]))
            (root / 'downloads').mkdir()
            downloads = [f'terminations_{area}{suffix}.csv' for area in ('state', 'county', 'district', 'org')
                         for suffix in ('', '_nsf')] + ['terminations_org_combined.csv']
            nih = '10.01,2,0,0,10.01,2,0,0'
            nsf = '20.09,3,0,0,20.09,3,0,0'
            organizations = {'terminations_org.csv': nih, 'terminations_org_nsf.csv': nsf,
                             'terminations_org_combined.csv': f'{nih},{nsf},30.10,5,0.005,0,30.10,5,0.005,0'}
            index = {}
            manifest['artifacts']['downloads'] = {}
            for name in downloads:
                with (Path(__file__).resolve().parents[1] / 'output' / name).open() as reference:
                    header = reference.readline()
                if name in organizations:
                    row = 'University,College Park,MD,39,-77,2026-12-11,' + organizations[name]
                else:
                    location = {'state': 'MD', 'county': '01001', 'district': '0101'}[name.split('_')[1].split('.')[0]]
                    loss = '20.09' if name.endswith('_nsf.csv') else ('10.76' if location == 'MD' else '11.51')
                    row = f'{location},2026-12-11,{loss},0,0,{loss},0,0'
                earlier = row.replace('2026-12-11', '2026-12-04')
                data = (header + earlier + '\n' + row + '\n').encode()
                manifest['artifacts']['downloads'][name] = artifact('downloads/' + name, data)
                index[name] = dict(bytes=len(data), sha256=digest(data))
            projection = json.loads((root / report).read_bytes())
            projection['outputs'].update(index)
            (root / report).write_bytes(encode(projection))
            manifest['artifacts']['inputs']['scientific_run']['sha256'] = digest(encode(projection))
            manifest['artifacts']['inputs']['analysis_files'] = artifact('inputs/analysis-files.json', encode(index))
            tiles = manifest['artifacts']['tiles']
            layers = {}
            for level, (identifier, _, prefix) in TILES.items():
                data = bytes.fromhex(prefix + '22040a024d441218180312020000221009e4219c1e1a00e401e3010000e3010f')
                path = root / f'tiles/{level}/0/0/0.pbf'
                path.parent.mkdir(parents=True)
                path.write_bytes(gzip.compress(data))
                layers[level] = {f'terminations_{level}': {identifier: 'string'}}
                tiles[level]['sha256'] = digest(b'0/0/0.pbf\0' + sha256(path.read_bytes()).digest())
            compressed = (root / 'tiles/states/0/0/0.pbf').read_bytes()
            polygon = gzip.decompress(compressed)
            path = root / 'tiles/states/1/1/1.pbf'
            path.parent.mkdir(parents=True)
            path.write_bytes(polygon)

            def tile_digest(second):
                return digest(b'0/0/0.pbf\0' + sha256(compressed).digest() + b'1/1/1.pbf\0' + sha256(second).digest())

            tiles['states'].update(file_count=2, sha256=tile_digest(polygon))
            extra.extend(entry['path'] for entry in tiles.values())
            raw = encode(manifest)
            (root / 'manifest.json').write_bytes(raw)
            tables = ['tables/grant_changes.json', 'tables/grant_review.json']
            env = dict(RUNNER_TEMP=work, GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='1',
                       APPROVED_MAPS_SHA=inputs['maps_sha'], APPROVED_WEBSITE_SHA=inputs['website_sha'],
                       REQUESTED_CUTOFF='2026-12-15', PUBLIC_TILE_LAYERS=json.dumps(layers),
                       PUBLIC_RELEASE_PATHS=json.dumps([report, 'institutions.json', *tables, *extra]), BUILT_MANIFEST_SHA256=digest(raw))
            event = Path(work) / 'event.json'
            event.write_bytes(encode({'inputs': inputs}))
            for name in ('tiles/states/metadata.json', 'tiles/counties/unexpected.json'):
                (root / name).write_bytes(encode({'generator_options': 'private'}))
                with (patch.dict(os.environ, env, GITHUB_EVENT_PATH=str(event)),
                      patch.object(sys, 'argv', ['run', '--staging-handoff']), self.assertRaises(SystemExit) as error):
                    daily.main()
                self.assertEqual(str(error.exception),
                                 'staging-handoff failed (inventory). See docs/staging-candidate.md before retrying.')
                (root / name).unlink()
            with self.assertRaises(ValueError):
                daily.staging_handoff({**env, 'REQUESTED_CUTOFF': '2026-12-16'}, inputs)
            self.assertFalse((root.parent / 'public').exists())
            # A plausible one-cent rounding residual cannot override the organization CSV sum.
            wrong = deepcopy(manifest)
            wrong['grant_diff']['totals']['after']['combined']['cumulative']['dollars'] = '30.11'
            value = encode(wrong)
            (root / 'manifest.json').write_bytes(value)
            checks = []
            with self.assertRaises(ValueError):
                daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs, checks.append)
            self.assertEqual(checks[-1], 'downloads')
            (root / 'manifest.json').write_bytes(raw)
            baseline_urls = [self.base('live') + name for name in ('manifest.json', report, 'tables/grant_review.json')]
            live = json.loads(self.responses[SITE])
            moved = encode(dict(live, release_id='next', manifest_url=DATA + '/releases/next/manifest.json',
                                manifest_sha256='c' * 64))
            with patch.dict(self.responses, {SITE: moved}), self.assertRaises(ValueError):
                daily.staging_handoff(env, inputs)
            self.calls.clear()
            daily.staging_handoff(env, inputs)
            first_selection = self.calls[-1]
            self.assertEqual(self.calls[:-1], baseline_urls)
            self.assertEqual(first_selection.partition('?')[0], SITE)
            destination = Path(work) / 'review'
            env['RUNNER_TEMP'] = str(destination)
            root = Path(shutil.copytree(root.parent / 'public', destination / 'staging-1-1/release'))
            (destination / 'staging-2-1').mkdir()
            other = destination / 'staging-2-1/release'
            root.rename(other)
            with self.assertRaises(ValueError):
                daily.staging_handoff({**env, 'GITHUB_RUN_ID': '2'}, inputs)
            other.rename(root)
            for name in ('manifest.json', report, 'institutions.json', 'tiles/states/1/1/1.pbf', *tables):
                path = root / name
                data = path.read_bytes()
                path.write_bytes(data + b' ')
                with self.subTest(name=name), self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
                path.write_bytes(data)
            for name in ('extra.pbf', 'extra.parquet', 'extra.pmtiles', 'extra.csv', 'downloads/extra.csv'):
                path = root / name
                path.write_bytes(b'private')
                value = encode(dict(manifest, artifacts={**manifest['artifacts'], 'extra': dict(path=name, sha256=digest(b'private'))}))
                (root / 'manifest.json').write_bytes(value)
                with self.subTest(name=name), self.assertRaises(ValueError):
                    daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value),
                                           'PUBLIC_RELEASE_PATHS': json.dumps(json.loads(env['PUBLIC_RELEASE_PATHS']) + [name])}, inputs)
                path.unlink()
            for name in downloads:
                path = root / 'downloads' / name
                original = path.read_bytes()
                mutations = [(original.replace(b'\n', b'\r\n'), False), (b'county,commuters\r\n1,2\r\n', True),
                             (original.replace(b'\n', b',private\n'), True)]
                header, earlier, latest = original.splitlines()
                mutations.append((header + b'\n' + latest + b'\n', True))
                if name in organizations:
                    mutations.append((original.replace(b'University', b'Other University'), True))
                else:
                    key = earlier.split(b',')[0]
                    malformed, other = {
                        b'MD': ([b'XX'], b'VA'),
                        b'01001': ([b'1001', b'72.00', '72０01'.encode()], b'24033'),
                        b'0101': ([b'9999', b'24.0', '24０5'.encode()], b'2406'),
                    }[key]
                    mutations.extend((original.replace(key + b',', bad + b','), True) for bad in malformed)
                    mutations.extend([
                        (original.replace(key + b',', other + b',', 1), True),
                        (original.replace(latest, key + b',2026-12-11,0,0,0,0,0,0\n' + latest), True),
                    ])
                first_measure = 6 if name in organizations else 2
                for week in (1, 2):
                    for column in range(first_measure, len(header.split(b','))):
                        lines = [header, earlier, latest]
                        fields = lines[week].split(b',')
                        fields[column] = b'100.00'
                        lines[week] = b','.join(fields)
                        mutations.append((b'\n'.join(lines) + b'\n', True))
                for data, bind in mutations:
                    modified = deepcopy(manifest)
                    entry = dict(bytes=len(data), sha256=digest(data))
                    path.write_bytes(data)
                    modified['artifacts']['downloads'][name].update(entry)
                    updated = encode({**index, name: entry})
                    (root / 'inputs/analysis-files.json').write_bytes(updated)
                    modified['artifacts']['inputs']['analysis_files'].update(bytes=len(updated), sha256=digest(updated))
                    if bind:
                        run = encode(dict(projection, outputs={**projection['outputs'], name: entry}))
                        (root / report).write_bytes(run)
                        modified['artifacts']['inputs']['scientific_run']['sha256'] = digest(run)
                    value = encode(modified)
                    (root / 'manifest.json').write_bytes(value)
                    with self.subTest(download=name, bind=bind), self.assertRaises(ValueError):
                        daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
                    self.assertFalse((root.parent / 'public').exists())
                    (root / report).write_bytes(encode(projection))
                path.write_bytes(original)
                (root / 'inputs/analysis-files.json').write_bytes(encode(index))
            for scope in ('current', 'cumulative'):
                for field, nsf_value, combined in [('grants', 2, 4), ('dollars', '120.09', '130.10')]:
                    modified = deepcopy(manifest)
                    for totals in modified['grant_diff']['totals'].values():
                        totals['NSF'][scope][field] = nsf_value
                        totals['combined'][scope][field] = combined
                    value = encode(modified)
                    (root / 'manifest.json').write_bytes(value)
                    with self.subTest(scope=scope, field=field), self.assertRaises(ValueError):
                        daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
            private = encode(dict(projection, comparison={'files': {}}))
            cases = [('inputs', 'scientific_run', encode(bad)) for bad in self.invalid_reports(projection)]
            cases.extend(('tables', name, private) for name in ('grant_review', 'grant_changes'))
            diagnostic = json.loads(private)
            cases.extend((None, 'institutions', encode(payload)) for payload in (
                [diagnostic], {'wrapper': diagnostic}, {'GRANT_LOSSES': [dict(institution, extra=diagnostic)]},
                {'GRANT_LOSSES': [dict(institution, lat=float('inf'))]}, {'GRANT_LOSSES': [dict(institution, nih_num=True)]}))
            for invalid in (dict(institution, terminated_num=200), dict(institution, terminated_loss=1000)):
                cases.append((None, 'institutions', encode({'GRANT_LOSSES': [invalid]})))
            for area in ('states', 'counties', 'districts'):
                for kind in ('funding', 'econ', 'job'):
                    for nih, nsf, total in [(8, 2, 1000), (8, 0, None), (5, None, 5), (None, 5, 5), (None, None, 0)]:
                        invalid = {**table, f'nih_{kind}_loss': nih, f'nsf_{kind}_loss': nsf, f'total_{kind}_loss': total}
                        cases.append(('tables', area, encode([invalid])))
                cases.append(('tables', area, encode([dict(table, extra=diagnostic)])))
                cases.append(('tables', area, encode([dict(table, total_job_loss=False)])))
            for invalid in (dict(state, state_code='VA'), dict(state, idc_loss=1), dict(state, extra=diagnostic)):
                cases.append((None, 'state_totals', encode({'STATE_LOSSES': {'MD': invalid}})))
            cases.append(('inputs', 'analysis_files', encode({})))
            cases.append(('inputs', 'analysis_files', encode({**index, downloads[0]: dict(bytes=3, sha256='0' * 64)})))
            changed = deepcopy(self.snapshot)
            changed['NSF'][0][2]['total_loss'] = '700.00'
            cases.append(('tables', 'grant_review', encode(changed)))
            swapped = deepcopy(self.grants)
            swapped[1]['before'], swapped[2]['before'] = swapped[2]['before'], swapped[1]['before']
            cases.append(('tables', 'grant_changes', encode(swapped)))
            swapped[1]['records'][0]['changes'][0].update(before='5.01', delta='0.00')
            swapped[2]['records'][0]['changes'][0]['before'] = '5.00'
            cases.append(('tables', 'grant_changes', encode(swapped)))
            for group, name, data in cases:
                rehashed = deepcopy(manifest)
                artifacts = rehashed['artifacts']
                entry = artifacts[group][name] if group else artifacts[name]
                path = root / entry['path']
                kept = path.read_bytes()
                path.write_bytes(data)
                entry.update(sha256=digest(data), bytes=len(data))
                value = encode(rehashed)
                (root / 'manifest.json').write_bytes(value)
                with self.subTest(name=name), self.assertRaises(ValueError):
                    daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
                self.assertFalse((root.parent / 'public').exists())
                path.write_bytes(kept)
            import fetch_daily_inputs as sources
            county = b'county,commuters\n1,2\n'
            lock = {sources.COUNTY_NAME: (len(county), digest(county))}
            for name in ('institutions.json', 'tiles/states/1/1/1.pbf'):
                path = root / name
                kept = path.read_bytes()
                for data in (private, county, gzip.compress(county), gzip.compress(private),
                             gzip.compress(polygon.replace(b'states', b'secret')),
                             gzip.compress(polygon.replace(b'\x05state', b'\x05other')),
                             gzip.compress(polygon[:-1] + b'\x00'),
                             gzip.compress(polygon) + gzip.compress(county)):
                    path.write_bytes(data)
                    rehashed = deepcopy(manifest)
                    if name == 'institutions.json':
                        rehashed['artifacts']['institutions']['sha256'] = digest(data)
                    else:
                        rehashed['artifacts']['tiles']['states']['sha256'] = tile_digest(data)
                    value = encode(rehashed)
                    (root / 'manifest.json').write_bytes(value)
                    with self.subTest(name=name, county=data == county), patch.object(sources, 'read_lock', return_value=lock), self.assertRaises(ValueError):
                        daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
                    self.assertFalse((root.parent / 'public').exists())
                path.write_bytes(kept)
            injected = deepcopy(manifest)
            injected['grant_diff']['baseline_release_id'] = 'https://untrusted.example/'
            value = encode(injected)
            (root / 'manifest.json').write_bytes(value)
            self.calls.clear()
            with self.assertRaises(ValueError):
                daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
            self.assertEqual(self.calls, [])
            for invalid in self.invalid_manifests(manifest):
                value = encode(invalid)
                (root / 'manifest.json').write_bytes(value)
                with self.assertRaises(ValueError):
                    daily.staging_handoff({**env, 'BUILT_MANIFEST_SHA256': digest(value)}, inputs)
            (root / 'manifest.json').write_bytes(raw)
            for key in self.inputs:
                with self.assertRaises(ValueError):
                    daily.staging_handoff({**env, 'APPROVED_' + key.upper(): 'c' * 40}, {**inputs, key: 'c' * 40})
            for name in ('inputs/county_commute_NIH.csv', 'diagnostics.log', 'script.py', 'tiles/states/1/1/x.pbf'):
                (root / name).touch()
                with self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
                (root / name).unlink()
            path = root / 'institutions.json'
            path.chmod(0o755)
            with self.assertRaises(ValueError):
                daily.staging_handoff(env, inputs)
            path.unlink()
            path.symlink_to(root / report)
            with self.assertRaises(ValueError):
                daily.staging_handoff(env, inputs)
            path.unlink()
            path.write_bytes(institutions)
            for selection in (moved, encode(dict(live, release_id='next')), encode(dict(live, manifest_url='https://example.org/')),
                              encode(dict(live, manifest_sha256='c' * 64)), b''):
                with self.subTest(selection=selection), patch.dict(self.responses, {SITE: selection}), self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
            for url in baseline_urls:
                with self.subTest(url=url), patch.dict(self.responses, {url: self.responses[url] + b' '}), self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
            self.calls.clear()
            daily.staging_handoff(env, inputs)
            self.assertEqual(self.calls[:-1], baseline_urls)
            self.assertEqual(self.calls[-1].partition('?')[0], SITE)
            self.assertNotEqual(first_selection, self.calls[-1])
            self.assertEqual((root.parent / 'public/manifest.json').read_bytes(), raw)

    def test_rendered_review_requires_totals_ids_and_before_after_detail(self):
        page, totals, section = Mock(), Mock(), Mock()
        page.locator.side_effect = lambda selector: totals if 'totals' in selector else section
        bodies = Mock()
        totals.locator.side_effect = lambda selector: bodies if selector == 'tbody' else Mock(all_inner_texts=lambda: ['live', 'new'])
        bodies.count.return_value = 3
        groups = []
        for agency, count, amount in [('All agencies', '5', '$30.10'), ('NIH', '2', '$10.01'), ('NSF', '3', '$20.09')]:
            group = Mock()
            rows = group.locator.return_value
            rows.first.inner_text.return_value = agency
            items = [rows.first]
            for scope in ('Current', 'Cumulative'):
                for label, value, delta in [('grants', count, '0'), ('funding loss', amount, '$0')]:
                    row = Mock()
                    row.locator.return_value.all_inner_texts.return_value = [f'{scope} {label}', value, value, delta]
                    items.append(row)
            rows.all.return_value = items
            groups.append(group)
        bodies.nth.side_effect = groups.__getitem__
        rows = section.locator.return_value
        rows.count.return_value = 3
        rendered = []
        for kind, text in [('deletion', 'Before: $5.01'), ('modification', 'Before: $5\nAfter: $5.01'), ('insertion', 'After: $5')]:
            row = Mock()
            row.locator.side_effect = lambda selector, k=kind, t=text: Mock(
                all_inner_texts=lambda: [k.title(), 'NIH ' + k] if selector.startswith('th') else [t])
            rendered.append(row)
        rows.all.return_value = rendered
        staging_preview.check_review(page, self.diff, self.grants)
        for key, value in [('grant_id', 'wrong'), ('agency', 'NSF')]:
            with patch.dict(self.grants[0], {key: value}), self.assertRaises(ValueError):
                staging_preview.check_review(page, self.diff, self.grants)
        with patch.dict(self.diff['totals']['after']['NSF']['current'], dollars='20.10'), self.assertRaises(ValueError):
            staging_preview.check_review(page, self.diff, self.grants)
        rendered[1].locator.side_effect = lambda selector: Mock(all_inner_texts=lambda: (
            ['Modification', 'NIH modification'] if selector.startswith('th') else ['After: $5.01']))
        with self.assertRaises(ValueError):
            staging_preview.check_review(page, self.diff, self.grants)

    def test_daily_staging_only_posts_after_both_links_and_final_readback(self):
        class Created(io.BytesIO):
            status = 201

        env = self.review_env()
        inputs = dict(self.inputs, target='staging')
        posts, status = [], {'slackChannelId': 'sandbox', 'slackMessageTs': '1'}
        with tempfile.TemporaryDirectory() as work, patch.object(staging_preview, 'render') as render:
            env['GITHUB_OUTPUT'] = str(Path(work) / 'output')
            render.side_effect = ValueError('missing detail')
            with self.assertRaises(ValueError):
                daily.staging_preview(env, inputs, self.fetch)
            self.assertFalse(Path(env['GITHUB_OUTPUT']).exists())
            render.side_effect = None
            render.return_value = dict(grants_sha256=digest(b'grants'), review_sha256=digest(b'review'))
            daily.staging_preview(env, inputs, self.fetch)
            self.assertEqual(render.call_args.args[-1], self.grants)
            evidence = dict(line.split('=', 1) for line in Path(env['GITHUB_OUTPUT']).read_text().splitlines())
            env.update(STAGING_EVIDENCE=evidence['evidence'], EVIDENCE_SHA256=evidence['digest'])

        def send(request, timeout):
            self.assertEqual(request.headers['Authorization'], 'Bearer staging')
            if request.get_method() == 'GET':
                self.assertEqual(request.full_url, posts[-1] + '?releaseId=staging-1-1&manifestSha256=' + env['BUILT_MANIFEST_SHA256'])
                result = io.BytesIO(encode({'review': status}))
                result.status = 200
                return result
            posts.append(request.full_url)
            body = json.loads(request.data)
            self.assertEqual(body['manifestSha256'], env['BUILT_MANIFEST_SHA256'])
            self.assertEqual(body['releaseId'], 'staging-1-1')
            self.assertNotIn('reviewerIds', body)
            self.assertEqual(body['sources']['changes'], {'publicCutoff': '2026-12-15', 'modified': 1,
                                                         'added': 1, 'removed': 1, 'spendingUpdated': 0})
            status.update(body)
            self.assertEqual([body['previewUrl'], body['comparisonUrl']], self.calls[-5:-3])
            self.assertEqual([url.split('?')[0] for url in self.calls[-3:]], [SITE, PRODUCTION, LATEST])
            self.assertNotIn('grant_diff', body)
            return Created()

        for override in ({'SCIMAP_STAGING_REVIEW_API_TOKEN': ''}, {'GITHUB_RUN_ATTEMPT': '2'}, {'GITHUB_RUN_ID': '2'},
                         {'STAGING_DEPLOYMENT': '12345678'}, {'APPROVED_MAPS_SHA': '0' * 40},
                         {'BUILT_MANIFEST_SHA256': 'a' * 64}, {'SCIMAP_STAGING_REVIEW_CARDS_ENABLED': ''}):
            with self.assertRaises(ValueError):
                daily.staging_review({**env, **override}, inputs, self.fetch, send)
        for override in ({'publish': 'true'}, {'historical': 'true'}, {'target': 'daily'}, {'channel': 'prod'}):
            with self.assertRaises(ValueError):
                daily.staging_review(env, {**inputs, **override}, self.fetch, send)
        for url in self.responses:
            if '.pages.dev/' in url:
                with patch.dict(self.responses, {url: b'wrong'}), self.assertRaises(ValueError):
                    daily.staging_review(env, inputs, self.fetch, send)
        for override in ({'SCIMAP_STAGING_CHANNEL_ID': 'other'}, {'SCIMAP_OPERATIONS_URL': 'https://example.com'}):
            with self.assertRaises(daily.reviews.ReviewRequestError):
                daily.staging_review({**env, **override}, inputs, self.fetch, send)
        self.assertFalse(posts)
        daily.staging_review(env, inputs, self.fetch, send)
        self.assertEqual(posts, ['https://scimap-release-approval-staging.scimap.workers.dev/v1/reviews'])
        with patch.object(Created, 'status', 200), self.assertRaises(daily.reviews.ReviewRequestError):
            daily.staging_review(env, inputs, self.fetch, send)
        self.assertEqual(len(posts), 2)  # No retry or acceptance of an existing review.
        status['slackChannelId'] = 'other'
        with self.assertRaises(ValueError):
            daily.staging_review(env, inputs, self.fetch, send)
        self.assertEqual(len(posts), 3)

    def rejected(self, **changes):
        self.set_diff(**changes)
        with self.assertRaises((ValueError, KeyError)):
            gate.verify(self.approval(), self.inputs, self.fetch)

    def test_grant_counts_track_scope_membership_and_available_ids(self):
        for agency in ('NIH', 'NSF'):
            for scope in ('current', 'cumulative'):
                for sides in (('before',), ('after',), ('before', 'after')):
                    totals = deepcopy(self.diff['totals'])
                    for side in sides:
                        for key in (agency, 'combined'):
                            totals[side][key][scope]['grants'] += 1
                    with self.subTest(agency=agency, scope=scope, sides=sides):
                        self.rejected(totals=totals)
        self.grants[1]['before'].update(current=False, current_dollars=None)
        self.rejected()
        self.diff['totals']['before']['NIH']['current'].update(grants=1, dollars='5.01')
        self.diff['totals']['before']['combined']['current'].update(grants=4, dollars='25.10')
        self.rejected()
        self.grants[1]['before']['current_dollars'] = '0.00'
        self.grants[1]['records'][0]['changes'].append(dict(field='date_reinstated', before='2026-12-01', after=None, delta=None))
        self.pin_organizations(nih='5.01,1,0,0,10.01,2,0,0', combined='25.10,4,0,0,30.10,5,0,0')
        prior = self.prior_snapshot()
        prior['NIH'][1][2]['date_reinstated'] = '2026-12-01'
        self.pin_legacy(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_known_dollar_movements_and_field_deltas(self):
        for agency, inflated in [('NIH', '110.01'), ('NSF', '120.09')]:
            for side in ('before', 'after'):
                for scope in ('current', 'cumulative'):
                    totals = deepcopy(self.diff['totals'])
                    totals[side][agency][scope]['dollars'] = inflated
                    totals[side]['combined'][scope]['dollars'] = '130.10'
                    with self.subTest(agency=agency, side=side, scope=scope):
                        self.rejected(totals=totals)
        insertion, modification, deletion = self.grants
        for row, delta in [(insertion, '0.00'), (deletion, '0.00'), (modification, '999.00'), (modification, None)]:
            with patch.dict(row['records'][0]['changes'][0], delta=delta):
                self.rejected()
        for row, side in [(insertion, 'after'), (modification, 'before'), (modification, 'after'), (deletion, 'before')]:
            for scope in ('current_dollars', 'cumulative_dollars'):
                with patch.dict(row[side], {scope: '100.00'}):
                    self.rejected()

    def test_impacts_match_each_id_even_if_the_total_is_unchanged(self):
        first, second = [row['after'] for row in self.grants[:2]]
        for field in ('current_dollars', 'cumulative_dollars'):
            with patch.dict(first, {field: '5.01'}), patch.dict(second, {field: '5.00'}):
                self.rejected()
        for field, value in [('institutions', ['Other']), ('current', False), ('cumulative', False)]:
            with patch.dict(first, {field: value}):
                self.rejected()
        self.snapshot['NIH'][0][2]['date_reinstated'] = '2026-12-16'
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        self.snapshot['NIH'][0][2]['date_reinstated'] = '2026-12-15'
        self.rejected()

    def test_legacy_requires_pinned_membership_and_cleaned_evidence(self):
        with patch.dict(self.grants[2], grant_id='invented'):
            self.rejected()
        for field in ('release_id', 'manifest_sha256', 'nih_sha256', 'nsf_sha256'):
            with self.subTest(field=field), patch.dict(gate.LEGACY, {field: '0' * 64}):
                self.rejected()
        with patch.dict(self.responses, {LEGACY_URL: self.responses[LEGACY_URL] + b' '}):
            self.rejected()

    def test_legacy_deleted_loss_cannot_rewrite_live_totals(self):
        deleted = self.grants[2]
        deleted['records'][0]['changes'][0]['before'] = '105.01'
        deleted['before'].update(current_dollars='105.01', cumulative_dollars='105.01')
        for scope in ('current', 'cumulative'):
            self.diff['totals']['before']['NIH'][scope]['dollars'] = '110.01'
            self.diff['totals']['before']['combined'][scope]['dollars'] = '130.10'
        prior = self.prior_snapshot()
        prior['NIH'][0][2]['current_loss'] = '105.01'
        self.pin_legacy(prior)
        self.rejected()
        self.pin_organizations(nih='110.01,2,0,0,110.01,2,0,0', combined='130.10,5,0,0,130.10,5,0,0')
        self.pin_legacy(self.prior_snapshot())
        self.rejected()
        self.pin_legacy(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_legacy_before_impacts_cannot_cancel_each_other(self):
        first, second = [row['before'] for row in self.grants[1:]]
        for field in ('current_dollars', 'cumulative_dollars'):
            with patch.dict(first, {field: '5.01'}), patch.dict(second, {field: '5.00'}):
                self.rejected()
            with patch.dict(first, {field: None}):
                self.rejected()
        with patch.dict(first, institutions=['Other']):
            self.rejected()

    def prior_snapshot(self):
        prior = deepcopy(self.snapshot)
        prior['NIH'][0][0] = 'deletion'
        prior['NIH'][0][2]['current_loss'] = '5.01'
        prior['NIH'][1][2]['current_loss'] = '5.00'

        return prior

    def pin_snapshot(self, snapshot):
        base = self.base('live')
        path = 'tables/grant_review.json'
        manifest = json.loads(self.responses[base + 'manifest.json'])
        data = encode(snapshot)
        self.responses[base + path] = data
        manifest['artifacts']['tables']['grant_review'] = dict(path=path, bytes=len(data), sha256=digest(data))
        self.set_manifest('baseline', manifest)

    def test_live_snapshot_binds_prior_fields_categories_and_unchanged_ids(self):
        base = self.base('live')
        path = 'tables/grant_review.json'
        prior = self.prior_snapshot()
        self.pin_snapshot(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)
        self.responses[base + path] += b' '
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, self.fetch)
        for agency, index, field, value in [('NIH', 0, 'org_name', 'Other'), ('NIH', 1, 'current_loss', '5.20'),
                                             ('NSF', 0, 'status', 'different')]:
            wrong = deepcopy(prior)
            wrong[agency][index][2][field] = value
            self.pin_snapshot(wrong)
            with self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)
        for column, value in [(0, 'insertion'), (1, 'missing')]:
            wrong = deepcopy(prior)
            wrong['NIH'][0][column] = value
            self.pin_snapshot(wrong)
            with self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def earlier_cutoff(self):
        base = self.base('live')
        manifest = json.loads(self.responses[base + 'manifest.json'])
        path = base + 'inputs/scientific-run.json'
        manifest.update(as_of='2026-12-10', reporting_week='2026-12-04')
        self.responses[path] = encode(dict(json.loads(self.responses[path]), as_of=manifest['as_of']))
        manifest['artifacts']['inputs']['scientific_run']['sha256'] = digest(self.responses[path])
        self.set_manifest('baseline', manifest)

    def test_unchanged_nih_events_cross_the_two_cutoffs(self):
        self.earlier_cutoff()
        values = self.snapshot['NIH'][0][2]
        self.snapshot['NIH'].extend([
            ['restored', None, dict(values, current_loss='100.00', date_reinstated='2026-12-12')],
            ['newly_active', None, dict(values, current_loss='40.00', earliest_date_impacted='2026-12-13', latest_date_impacted='2026-12-13')]])
        before, after = self.diff['totals']['before'], self.diff['totals']['after']
        for scope in ('current', 'cumulative'):
            before['NIH'][scope].update(grants=3, dollars='110.01')
            before['combined'][scope].update(grants=6, dollars='130.10')
        after['NIH']['current'].update(grants=3, dollars='50.01')
        after['combined']['current'].update(grants=6, dollars='70.10')
        after['NIH']['cumulative'].update(grants=4, dollars='150.01')
        after['combined']['cumulative'].update(grants=7, dollars='170.10')
        self.pin_organizations(nih='110.01,3,0,0,110.01,3,0,0', combined='130.10,6,0,0,130.10,6,0,0')
        self.pin_legacy(self.prior_snapshot())
        gate.verify(self.approval(), self.inputs, self.fetch)
        self.pin_snapshot(self.prior_snapshot())
        gate.verify(self.approval(), self.inputs, self.fetch)
        active = dict(institutions=['University'], current=True, cumulative=True,
                      current_dollars='100.00', cumulative_dollars='100.00')
        unchanged = dict(field='current_loss', before='100.00', after='100.00', delta='0.00')
        self.grants.append(dict(agency='NIH', grant_id='restored', category='modification', before=active,
                                after=dict(active, current=False, current_dollars='0.00'),
                                records=[dict(identity={'subgrant_id': None}, changes=[unchanged])]))
        self.rejected(counts=dict(self.diff['counts'], modifications=2))
        self.grants.pop()
        before['NIH']['current']['dollars'] = '50.01'
        before['combined']['current']['dollars'] = '70.10'
        self.rejected()

    def test_prior_nsf_reinstatement_uses_signed_adjustment(self):
        previous = dict(self.snapshot['NSF'][0][2], date='2026-02-01', total_loss='-6.00', status='reinstated')
        record = dict(identity={'date_status': 'reinstatement_date'}, changes=[
            dict(field=key, before=value, after=None, delta=None) for key, value in previous.items()])
        before = dict(institutions=['University'], current=False, cumulative=True,
                      current_dollars='1.00', cumulative_dollars='7.00')
        self.grants.append(dict(agency='NSF', grant_id='0', category='modification', records=[record],
                                before=before, after=dict(before, current=True, current_dollars='7.00')))
        self.diff['counts']['modifications'] += 1
        self.diff['totals']['before']['NSF']['current'].update(grants=2, dollars='14.09')
        self.diff['totals']['before']['combined']['current'].update(grants=4, dollars='24.10')
        self.pin_organizations(nsf='14.09,2,0,0,20.09,3,0,0', combined='24.10,4,0,0,30.10,5,0,0')
        prior = self.prior_snapshot()
        prior['NSF'].append(['0', 'reinstatement_date', previous])
        self.pin_legacy(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)
        before['current_dollars'] = None
        self.rejected()

    def test_component_rounding_does_not_replace_organization_totals(self):
        for raw, rounded, total in [('1.000', '1.00', '4.00'), ('1.003', '1.00', '4.01'),
                                    ('1.004', '1.00', '4.02'), ('1.005', '1.01', '4.02')]:
            with self.subTest(raw=raw):
                values = dict(self.snapshot['NSF'][0][2], total_loss=rounded)
                self.snapshot['NSF'] = [[str(i), 'termination_date', values] for i in range(4)]
                combined = str(Decimal(total) + Decimal('10.01'))
                for totals in self.diff['totals'].values():
                    for scope in ('current', 'cumulative'):
                        totals['NSF'][scope].update(grants=4, dollars=total)
                        totals['combined'][scope].update(grants=6, dollars=combined)
                full = Decimal(raw) * 4
                self.pin_organizations(nsf=','.join([f'{full},4,0,0'] * 2),
                                       combined=','.join([f'{full + Decimal("10.01")},6,0,0'] * 2))
                self.pin_legacy(self.prior_snapshot())
                self.set_diff()
                gate.verify(self.approval(), self.inputs, self.fetch)
        # Inside the rounding bound, but wrong against the pinned baseline downloads.
        wrong = deepcopy(self.diff['totals'])
        wrong['before']['NSF']['current']['dollars'] = '4.03'
        wrong['before']['combined']['current']['dollars'] = '14.04'
        self.rejected(totals=wrong)
        self.pin_snapshot(self.prior_snapshot())
        # Four rounded rows cannot explain a three-cent error, even with no movement.
        wrong = deepcopy(self.diff['totals'])
        for totals in wrong.values():
            totals['NSF']['current']['dollars'] = '4.01'
            totals['combined']['current']['dollars'] = '14.02'
        self.rejected(totals=wrong)

    def test_rounding_movement_tracks_only_contributing_components(self):
        self.earlier_cutoff()
        values = dict(self.snapshot['NSF'][0][2], date='2026-12-12', total_loss='1.00')
        self.snapshot['NSF'] = [[str(i), 'termination_date', values] for i in range(4)]
        before, after = self.diff['totals']['before'], self.diff['totals']['after']
        for scope in ('current', 'cumulative'):
            before['NSF'][scope].update(grants=0, dollars='0.00')
            before['combined'][scope].update(grants=2, dollars='10.01')
            after['NSF'][scope].update(grants=4, dollars='4.02')
            after['combined'][scope].update(grants=6, dollars='14.03')
        self.pin_snapshot(self.prior_snapshot())
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        values['date'] = '2026-12-01'
        for scope in ('current', 'cumulative'):
            before['NSF'][scope].update(grants=4, dollars='4.00')
            before['combined'][scope].update(grants=6, dollars='14.01')
        self.pin_snapshot(self.prior_snapshot())
        self.rejected()

    def test_unchanged_snapshot_must_explain_residual_dollars(self):
        self.snapshot['NSF'][0][2]['total_loss'] = '700.00'
        self.rejected()

    def test_unknown_component_loss_is_not_zero(self):
        self.snapshot['NIH'][0][2]['current_loss'] = None
        row = self.grants[0]
        row['records'][0]['changes'][0]['after'] = None
        row['after'].update(current_dollars=None, cumulative_dollars=None)
        self.rejected()
        for scope in ('current', 'cumulative'):
            self.diff['totals']['after']['NIH'][scope]['dollars'] = '5.01'
            self.diff['totals']['after']['combined'][scope]['dollars'] = '25.10'
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        row['after']['current_dollars'] = '0.00'
        self.rejected()

    def test_missing_deleted_and_unchanged_losses_still_bind_totals(self):
        self.snapshot['NSF'][0][2]['total_loss'] = None
        prior = self.prior_snapshot()
        prior['NIH'][0][2]['current_loss'] = None
        deleted = self.grants[2]
        deleted['records'][0]['changes'][0]['before'] = None
        deleted['before'].update(current_dollars=None, cumulative_dollars=None)
        for scope in ('current', 'cumulative'):
            before, after = self.diff['totals']['before'], self.diff['totals']['after']
            before['NIH'][scope]['dollars'] = '5.00'
            before['NSF'][scope]['dollars'] = after['NSF'][scope]['dollars'] = '13.09'
            before['combined'][scope]['dollars'] = '18.09'
            after['combined'][scope]['dollars'] = '23.10'
        self.pin_snapshot(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)
        for side, agency in [('before', 'NIH'), ('before', 'NSF'), ('after', 'NSF')]:
            for scope in ('current', 'cumulative'):
                totals = deepcopy(self.diff['totals'])
                for group in (agency, 'combined'):
                    total = totals[side][group][scope]
                    total['dollars'] = str(Decimal(total['dollars']) + 100)
                with self.subTest(side=side, agency=agency, scope=scope):
                    self.rejected(totals=totals)

    def test_insertions_cover_all_components_but_edits_may_be_partial(self):
        values = dict(self.snapshot['NIH'][0][2], current_loss='-0.00')
        self.snapshot['NIH'].append(['insertion', 'second', values])
        self.snapshot['NIH'].append(['modification', 'unchanged', values])
        for side, count in [('before', 3), ('after', 4)]:
            for scope in ('current', 'cumulative'):
                self.diff['totals'][side]['NIH'][scope]['grants'] = count
                self.diff['totals'][side]['combined'][scope]['grants'] = count + 3
        self.pin_organizations(nih='10.01,3,0,0,10.01,3,0,0', combined='30.10,6,0,0,30.10,6,0,0')
        prior = self.prior_snapshot()
        prior['NIH'].pop(2)
        self.pin_legacy(prior)
        self.rejected()
        self.grants[0]['records'].append(dict(identity={'subgrant_id': 'second'}, changes=[
            dict(field='current_loss', before=None, after='0.00', delta=None)]))
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        nsf = self.snapshot['NSF'][0][2]
        self.snapshot['NSF'].extend([['new', 'termination_date', dict(nsf, total_loss='2.00')],
                                     ['new', 'reinstatement_date', dict(nsf, total_loss='-1.00')]])
        impact = dict(institutions=['University'], current=False, current_dollars='1.00',
                      cumulative=True, cumulative_dollars='2.00')
        records = [dict(identity={'date_status': status}, changes=[dict(field='total_loss', before=None, after=value, delta=None)])
                   for status, value in [('termination_date', '2.00'), ('reinstatement_date', '-1.00')]]
        self.grants.append(dict(agency='NSF', grant_id='new', category='insertion', before=None, after=impact, records=records))
        self.diff['counts']['insertions'] += 1
        after = self.diff['totals']['after']
        after['NSF']['current']['dollars'] = '21.09'
        after['combined']['current']['dollars'] = '31.10'
        after['NSF']['cumulative'].update(grants=4, dollars='22.09')
        after['combined']['cumulative'].update(grants=8, dollars='32.10')
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        records.pop()
        self.rejected()

    def test_approved_combined_totals_must_equal_both_agencies(self):
        for side in ('before', 'after'):
            for scope in ('current', 'cumulative'):
                for field, wrong in [('grants', 4), ('dollars', '30.12'), ('dollars', '30.08')]:
                    with self.subTest(side=side, scope=scope, field=field):
                        totals = deepcopy(self.diff['totals'])
                        totals[side]['combined'][scope][field] = wrong
                        self.rejected(totals=totals)
        totals['after']['combined']['cumulative']['dollars'] = '30.11'  # One cent of separate rounding.
        self.set_diff(totals=totals)
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_public_diff_must_match_the_pair_even_if_approved(self):
        for field, value in [('baseline_release_id', 'wrong'), ('candidate_release_id', 'wrong'), ('grants', []),
                             ('status', 'not_available'), ('reason', 'private'), ('baseline_manifest_sha256', '0' * 64),
                             ('counts', {'insertions': 1}),
                             ('counts', {'insertions': True, 'deletions': True, 'modifications': True})]:
            with self.subTest(field=field, value=value):
                self.rejected(**{field: value})

    def test_grant_rows_must_be_unique_real_changes_matching_counts(self):
        insertion, modification, deletion = self.grants
        same = {**modification, 'after': modification['before']}
        for rows in ([{**row, 'after': None} for row in self.grants], [insertion, modification],
                     [insertion, modification, insertion], [insertion, {**same, 'records': []}, deletion]):
            self.grants = rows
            self.rejected()
        renamed = [{'identity': {'subgrant_id': '1'}, 'changes': [{'field': 'full_award_number', 'before': 'A', 'after': 'B', 'delta': None}]}]
        self.grants = [insertion, {**same, 'records': renamed}, deletion]
        self.snapshot['NIH'][1][2]['current_loss'] = '5.00'
        for scope in ('current', 'cumulative'):
            self.diff['totals']['after']['NIH'][scope]['dollars'] = '10.00'
            self.diff['totals']['after']['combined'][scope]['dollars'] = '30.09'
        prior = self.prior_snapshot()
        prior['NIH'][1][2]['full_award_number'] = 'A'
        self.pin_legacy(prior)
        with patch.dict(renamed[0]['changes'][0], delta='1.00'):
            self.rejected()
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        renamed[0]['changes'][0]['before'] = 'B'
        self.pin_legacy(self.prior_snapshot())
        self.rejected()

    def test_dates_must_be_canonical_in_snapshots_and_changes(self):
        for agency, field in [('NIH', 'earliest_date_impacted'), ('NIH', 'latest_date_impacted'),
                              ('NIH', 'date_reinstated'), ('NSF', 'date')]:
            with self.subTest(field=field), patch.dict(self.snapshot[agency][0][2], {field: '20270101' if field == 'date_reinstated' else '20260101'}):
                self.rejected()
        deletion = self.grants[2]['records'][0]['changes']
        deletion.append(dict(field='latest_date_impacted', before='20260101', after=None, delta=None))
        self.rejected()
        deletion.pop()
        self.snapshot['NIH'][1][2]['current_loss'] = '5.00'
        row = self.grants[1]
        row['after'] = row['before']
        row['records'][0]['changes'] = [dict(field='latest_date_impacted', before='20260101', after='2026-01-01', delta=None)]
        for scope in ('current', 'cumulative'):
            self.diff['totals']['after']['NIH'][scope]['dollars'] = '10.00'
            self.diff['totals']['after']['combined'][scope]['dollars'] = '30.09'
        self.rejected()
        prior = self.prior_snapshot()
        prior['NIH'][1][2]['latest_date_impacted'] = '20260101'
        self.pin_snapshot(prior)
        self.rejected()

    def test_subcent_residue_is_unchanged_but_crossing_a_cent_is_an_edit(self):
        values = self.snapshot['NIH'][1][2]
        values.update(current_loss='5.00', spent_at_disruption='40000.001')
        prior = self.prior_snapshot()
        prior['NIH'][1][2]['spent_at_disruption'] = '40000.004'
        for scope in ('current', 'cumulative'):
            self.diff['totals']['after']['NIH'][scope]['dollars'] = '10.00'
            self.diff['totals']['after']['combined'][scope]['dollars'] = '30.09'
        row = self.grants.pop(1)
        self.diff['counts']['modifications'] = 0
        self.pin_snapshot(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)

        self.grants.append(row)
        self.diff['counts']['modifications'] = 1
        row['after'] = row['before']
        change = dict(field='spent_at_disruption', before='40000.004', after='40000.001', delta='-0.003')
        row['records'][0]['changes'] = [change]
        self.rejected()
        change['delta'] = '0.00'
        self.rejected()
        values['spent_at_disruption'] = '40000.005'
        change.update(after='40000.005', delta='0.001')
        self.rejected()
        change['delta'] = '0.01'
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_unchanged_grants_keep_raw_losses_for_each_snapshot(self):
        prior = self.prior_snapshot()
        for snapshot, loss in [(prior, '0.996'), (self.snapshot, '1.004')]:
            for i in range(4):
                snapshot['NSF'].append([f'extra{i}', 'termination_date', dict(snapshot['NSF'][0][2], total_loss=loss)])
        for side, nsf, combined in [('before', '24.07', '34.08'), ('after', '24.11', '34.12')]:
            for scope in ('current', 'cumulative'):
                self.diff['totals'][side]['NSF'][scope].update(grants=7, dollars=nsf)
                self.diff['totals'][side]['combined'][scope].update(grants=9, dollars=combined)
        self.pin_snapshot(prior)
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_money_format_alone_is_not_a_modification(self):
        self.snapshot['NIH'][1][2]['current_loss'] = '5.00'
        row = self.grants[1]
        row['after'] = row['before']
        for scope in ('current', 'cumulative'):
            self.diff['totals']['after']['NIH'][scope]['dollars'] = '10.00'
            self.diff['totals']['after']['combined'][scope]['dollars'] = '30.09'
        for pinned in (False, True):
            for field, old, new in [('current_loss', '5.0', '5.00'), ('spent_at_disruption', '-0.0', '0.00')]:
                self.snapshot['NIH'][1][2][field] = new
                prior = self.prior_snapshot()
                prior['NIH'][1][2][field] = old
                changes = [dict(field=field, before=old, after=new, delta='0.00')]
                row['records'][0]['changes'] = changes
                pin = self.pin_snapshot if pinned else self.pin_legacy
                pin(prior)
                with self.subTest(pinned=pinned, field=field):
                    self.rejected()
                    prior['NIH'][1][2]['full_award_number'] = 'A'
                    changes.append(dict(field='full_award_number', before='A', after='B', delta=None))
                    pin(prior)
                    self.set_diff()
                    gate.verify(self.approval(), self.inputs, self.fetch)

    def test_matching_noncanonical_grant_keys_and_legacy_deletions_fail(self):
        insertion, _, deletion = self.grants
        row = self.snapshot['NIH'][0]
        for column, field, invalid in [(0, 'grant_id', ('12345.0', 'NA', ' padded')),
                                       (1, 'subgrant_id', ('', 'NA', '1 '))]:
            original = row[column]
            for value in invalid:
                for grant in (insertion, deletion):
                    row[column] = value if grant is insertion else original
                    target = grant if column == 0 else grant['records'][0]['identity']
                    with self.subTest(field=field, value=value, category=grant['category']), patch.dict(target, {field: value}):
                        self.rejected()

    def test_changes_agree_with_snapshot_and_absent_sides(self):
        insertion, modification, deletion = self.grants
        record = insertion['records'][0]
        for target, change in [(insertion, dict(grant_id='missing')), (modification, dict(grant_id='missing')),
                               (record['changes'][0], dict(after='500.00')), (record['changes'][0], dict(before='1.00')),
                               (deletion['records'][0]['changes'][0], dict(after='5.01')),
                               (insertion, dict(records=[record, record])), (record, dict(changes=record['changes'] * 2)),
                               (record['identity'], dict(subgrant_id='missing'))]:
            with self.subTest(change=change), patch.dict(target, change):
                self.rejected()
        with patch.dict(self.snapshot, NIH=self.snapshot['NIH'] + [['deletion', None, self.snapshot['NIH'][0][2]]]):
            self.rejected()
        removed = dict(identity={'subgrant_id': 'old'}, changes=[
            dict(field='current_loss', before='0.00', after=None, delta=None),
            dict(field='date_reinstated', before=None, after=None, delta=None)])
        modification['records'].append(removed)
        prior = self.prior_snapshot()
        prior['NIH'].append(['modification', 'old', dict(prior['NIH'][1][2], current_loss='0.00',
                                                      earliest_date_impacted=None, latest_date_impacted=None)])
        self.pin_legacy(prior)
        self.set_diff()
        gate.verify(self.approval(), self.inputs, self.fetch)
        removed['changes'][0]['after'] = '0.00'
        self.rejected()

    def test_both_grant_files_must_be_declared(self):
        for name in ('grant_changes', 'grant_review'):
            manifest, diff = self.set_diff()
            del manifest['artifacts']['tables'][name]
            self.set_manifest('candidate', dict(manifest, grant_diff=diff))
            with self.subTest(name=name), self.assertRaises(KeyError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def test_rehashed_grant_payloads_reject_private_fields_and_invalid_identities(self):
        row = self.grants[1]
        record = row['records'][0]
        for target in (self.snapshot, self.snapshot['NIH'][0][2], self.snapshot['NSF'][0][2], row, row['before'],
                       row['after'], record, record['identity'], record['changes'][0], self.diff['totals']['before']['NIH']['current']):
            with patch.dict(target, comparison={'files': {}}):
                self.rejected()
        for rows in ([], self.snapshot['NSF'] * 2, [['0', 'reinstatement_date', self.snapshot['NSF'][0][2]]]):
            with patch.dict(self.snapshot, NSF=rows):
                self.rejected()
        with patch.object(self, 'snapshot', json.loads(self.responses[STAGING + 'new/inputs/scientific-run.json'])):
            self.rejected()
        with patch.dict(record['changes'][0], field='total_loss'):
            self.rejected()
        with patch.dict(row['before'], current_dollars='private'):
            self.rejected()

    def invalid_manifests(self, manifest):
        yield dict(manifest, status='failed')
        yield dict(manifest, status='validated')
        yield dict(manifest, metrics={})
        for section, changes in [('current', dict(tables=1)), ('current', dict(institutions=False)),
                                 ('overall', dict(description='private')), ('current', dict(tile_property='wrong'))]:
            modified = deepcopy(manifest)
            modified['metrics'][section].update(changes)
            yield modified
        for changes in (dict(description='private'), dict(requires_positive_current_grant_count=1),
                        *(dict(minimum_current_loss_dollars=v) for v in (0, '0.005', float('nan'), float('inf'), float('-inf')))):
            yield dict(manifest, institution_points={**manifest['institution_points'], **changes})
        for changes in (dict(min_zoom=False), dict(max_zoom=7.0), dict(max_zoom=9), dict(id_property='FIPS'),
                        dict(layer='states'), dict(path='tiles/counties/{z}/{x}/{y}.pbf'), dict(extra='private')):
            modified = deepcopy(manifest)
            modified['artifacts']['tiles']['states'].update(changes)
            yield modified
        yield dict(manifest, reporting_week='2026-12-04')
        yield dict(manifest, reporting_week='2026-12-15')
        yield dict(manifest, comparison={})
        yield dict(manifest, grant_diff=dict(manifest['grant_diff'], status='not_available'))
        diagnostics = {'checks': [{'name': 'source_freshness', 'status': 'passed', 'problems': ['private']}]}
        for key in ('validation', 'release_validation', 'sources', 'metrics', 'institution_points', 'code'):
            yield {**manifest, key: {**manifest[key], **diagnostics}}
        yield dict(manifest, limitations=[diagnostics])
        modified = deepcopy(manifest)
        modified['artifacts']['inputs']['scientific_run'].update(diagnostics)
        yield modified

    def test_only_public_successful_manifest_is_accepted(self):
        manifest = json.loads(self.responses[STAGING + 'new/manifest.json'])
        for invalid in self.invalid_manifests(manifest):
            self.set_manifest('candidate', invalid)
            with self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def invalid_reports(self, report):
        validation = report['validation']
        yield dict(report, comparison={})
        yield dict(report, inputs={})
        yield dict(report, as_of='2026-12-14')
        yield dict(report, outputs={})
        for filename, output in report['outputs'].items():
            yield dict(report, outputs={filename: output})
        yield dict(report, validation=dict(validation, problems=['text']))
        yield dict(report, validation=dict(validation, errors=['source_freshness']))
        yield dict(report, validation=dict(validation, checks=[], warnings=[]))
        checks = validation['checks']
        for name in ('nih_geographic_reconciliation', 'nsf_allocation_conserves_dollars', 'common_reporting_week'):
            check = next(item for item in checks if item['name'] == name)
            rest = [item for item in checks if item != check]
            yield dict(report, validation=dict(validation, checks=rest))
            yield dict(report, validation=dict(validation, checks=checks + [check]))
            for status in ('passed', 'info', 'warning'):
                changed = dict(check, status=status, problem_count=1)
                warnings = validation['warnings'] + ([name] if status == 'warning' else [])
                yield dict(report, validation=dict(validation, checks=rest + [changed], warnings=warnings))
        for source in ('nih_v3_terminations.csv', 'nsf_terminations.csv'):
            for group, key in [('freshness', source), ('snapshot_files', 'source-snapshot/' + source)]:
                bad = deepcopy(report)
                del bad['sources'][group][key]
                yield bad
        yield dict(report, validation=dict(validation, warnings=['unrelated']))
        yield dict(report, validation=dict(validation, checks=[dict(validation['checks'][0], status='error')]))
        for field, value in [('rows', True), ('rows', -1), ('rows', 'text'), ('events_after_as_of', False),
                             ('events_after_as_of', -1), ('required_data_changed', 1),
                             ('latest_event_on_or_before_as_of', '2026-02-30'),
                             ('latest_event_on_or_before_as_of', '2027-01-01')]:
            bad = deepcopy(report)
            bad['sources']['freshness']['nsf_terminations.csv'][field] = value
            yield bad

    def test_manifest_freshness_cannot_substitute_booleans_for_counts(self):
        url = STAGING + 'new/inputs/scientific-run.json'
        manifest = json.loads(self.responses[STAGING + 'new/manifest.json'])
        manifest['sources'] = json.loads(self.responses[url])['sources']
        manifest['sources']['freshness']['nsf_terminations.csv']['rows'] = True
        self.set_manifest('candidate', manifest)
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, self.fetch)

    def test_public_projection_accepts_producer_warning_and_info(self):
        from validate_termination_outputs import Report
        evidence = Report()
        evidence.checks = [item for item in science_evidence()[0]['checks']
                           if item['name'] not in ('institution_name_collisions', 'nih_unmatched_locations')]
        evidence.add('institution_name_collisions', 'info', ['detail'])
        evidence.add('nih_unmatched_locations', 'warning', ['detail'])
        validation = dict(evidence.result(), mode='enforce')
        validation['checks'] = [{key: item[key] for key in ('name', 'status', 'problem_count')} for item in validation['checks']]
        url = STAGING + 'new/inputs/scientific-run.json'
        report = dict(json.loads(self.responses[url]), validation=validation)
        self.responses[url] = encode(report)
        manifest = json.loads(self.responses[STAGING + 'new/manifest.json'])
        manifest.update(validation=validation, sources=report['sources'], release_validation=dict(status='passed', warnings=['Guam missing geometry']))
        manifest['artifacts']['inputs']['scientific_run']['sha256'] = digest(self.responses[url])
        self.set_manifest('candidate', manifest)
        gate.verify(self.approval(), self.inputs, self.fetch)

    def test_raw_report_is_refused_on_public_readback(self):
        url = STAGING + 'new/inputs/scientific-run.json'
        report = json.loads(self.responses[url])
        for change in self.invalid_reports(report):
            self.responses[url] = encode(change)
            manifest = json.loads(self.responses[STAGING + 'new/manifest.json'])
            manifest['artifacts']['inputs']['scientific_run']['sha256'] = digest(self.responses[url])
            self.set_manifest('candidate', manifest)
            with self.subTest(change=change), self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def test_selection_changes_during_verification(self):
        @cache
        def race(url):
            data = self.fetch(url)
            if url.startswith(PRODUCTION):
                self.responses[PRODUCTION] = b'changed'
            return data
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, race)
