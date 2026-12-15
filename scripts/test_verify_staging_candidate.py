import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from copy import deepcopy
from functools import cache
from pathlib import Path
from hashlib import sha256
from unittest.mock import patch

import run_daily_terminations as daily
import verify_staging_candidate as gate

MAPS = 'scienceimpacts/SciMap_Maps'
WEBSITE = 'clvcooke/scimap'
SITE = 'https://scienceimpacts.org/termination-selection.json'
DATA = 'https://data.scienceimpacts.org/terminations'
PRODUCTION = DATA + '/website-release.json'
LATEST = DATA + '/latest-validated.json'


def digest(data):
    return sha256(data).hexdigest()


def encode(value):
    return json.dumps(value).encode()


class StagingGateTests(unittest.TestCase):
    def setUp(self):
        self.inputs = {'maps_sha': 'a' * 40, 'website_sha': 'b' * 40}
        self.responses = {}
        self.calls = []
        totals = {'NIH': (2, '10.01'), 'NSF': (3, '20.09'), 'combined': (5, '30.10')}
        self.diff = {
            'schema_version': 1, 'status': 'compared', 'baseline_release_id': 'live', 'candidate_release_id': 'new',
            'counts': {'modifications': 1, 'insertions': 1, 'deletions': 1},
            'grants': [{'agency': 'NIH', 'grant_id': kind, 'category': kind,
                        'before': None if kind == 'insertion' else {'current': True},
                        'after': None if kind == 'deletion' else {'current': False}}
                       for kind in ('insertion', 'modification', 'deletion')],
            'totals': {side: {agency: {scope: {'grants': count, 'dollars': amount}
                                       for scope in ('current', 'cumulative')}
                              for agency, (count, amount) in totals.items()} for side in ('before', 'after')},
        }
        self.receipt = {
            MAPS: 'a' * 40, WEBSITE: 'b' * 40, 'main_sha': 'd' * 40,
            'channel': '#scimap-alerts-staging', 'operations': 'https://scimap-release-approval-staging.scimap.workers.dev',
            'staging_route_verified': True,
            'diff_sha256': digest(json.dumps(self.diff, sort_keys=True, separators=(',', ':')).encode()),
            'preview_verified': True, 'deployment': '1234abcd', 'expires': int(time.time()) + 600,
            'live_url': SITE, 'grants_sha256': digest(b'grants'), 'review_sha256': digest(b'review'),
        }
        for repo in (MAPS, WEBSITE):
            revision = self.receipt[repo]
            self.responses[f'https://api.github.com/repos/{repo}/commits/{revision}'] = encode({'sha': revision})
        for key, name in (('baseline', 'live'), ('candidate', 'new')):
            base = f'{DATA}/releases/{name}/'
            code = {'revision': ('e' if key == 'baseline' else 'a') * 40, 'dirty': False}
            website = {'revision': ('f' if key == 'baseline' else 'b') * 40, 'dirty': False}
            report = encode({'code': code, 'status': 'passed', 'outputs': {
                f'{agency}_terminations_clean.csv': {'sha256': digest((name + agency).encode())}
                for agency in ('nih', 'nsf')}})
            self.responses[base + 'inputs/scientific-run.json'] = report
            manifest = encode({
                'release_id': name, 'approval_candidate': True, 'as_of': '2026-12-15',
                **({'grant_diff': self.diff} if key == 'candidate' else {}),
                'validation': {'status': 'passed'}, 'release_validation': {'status': 'passed'},
                'code': {'SciMap_Maps': code, 'scimap': website},
                'artifacts': {'inputs': {'scientific_run': {'path': 'inputs/scientific-run.json',
                                                           'sha256': digest(report)}}},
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

    def approval(self):
        raw = encode(self.receipt)
        return {'STAGING_RECEIPT': raw.decode(), 'APPROVED_SHA256': digest(raw), 'GITHUB_SHA': 'd' * 40}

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
            env = dict(self.approval(), GITHUB_RUN_ATTEMPT='1', SCIMAP_STAGING_REVIEW_CARDS_ENABLED='true',
                       SCIMAP_STAGING_REVIEW_API_TOKEN='staging', BUILT_MANIFEST_SHA256=self.receipt['candidate']['manifest_sha256'])
            with patch.dict(os.environ, env, GITHUB_EVENT_PATH=event), patch.object(gate, 'build_opener') as opener, \
                    patch.object(sys, 'argv', ['run_daily_terminations.py', '--staging-review']), \
                    patch.object(daily.reviews, 'build_opener') as worker, \
                    contextlib.redirect_stdout(io.StringIO()) as log, contextlib.chdir(work):
                opener.return_value.open.side_effect = request
                worker.return_value.open.return_value.__enter__.return_value.status = 201
                daily.main()
                destinations = [url.partition('?verify=')[0] for url in self.calls]
                self.assertCountEqual(destinations, [*self.responses, SITE, PRODUCTION, LATEST])
                self.assertEqual(len(set(self.calls)), len(self.calls))
                self.assertEqual(log.getvalue(), '')
                opener.return_value.open.side_effect = ValueError('restricted grant row')
                with self.assertRaises(SystemExit) as error:
                    daily.main()
                worker.return_value.open.assert_called_once()
                self.assertNotIn('restricted', str(error.exception) + log.getvalue())
                self.assertEqual(os.listdir(work), ['event.json'])

    def test_unapproved_and_injected_inputs(self):
        env = self.approval()
        for field, value in [('maps_sha', 'main'), ('website_sha', 'c' * 40),
                             ('pointer', 'latest-validated'), ('pointer', 'website-release'),
                             ('channel', '#scimap-alerts'), ('target', 'production')]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                gate.verify(env, {**self.inputs, field: value}, self.fetch)
        env['STAGING_RECEIPT'] = env['STAGING_RECEIPT'].replace(self.receipt['diff_sha256'], 'c' * 64)
        with self.assertRaises(ValueError):
            gate.verify(env, self.inputs, self.fetch)

    def test_even_approved_invalid_handoffs_fail(self):
        for field, value in [('channel', '#scimap-alerts'), ('operations', 'https://production.example'),
                             ('main_sha', 'e' * 40), ('deployment', 'main'), ('live_url', LATEST), ('expires', 1),
                             ('staging_route_verified', False), ('preview_verified', False),
                             ('baseline', {**self.receipt['baseline'], 'release_id': 'other'}),
                             ('candidate', {**self.receipt['candidate'], 'nih_sha256': '0' * 64})]:
            with self.subTest(field=field), patch.dict(self.receipt, {field: value}), self.assertRaises(ValueError):
                gate.verify(self.approval(), self.inputs, self.fetch)

    def test_valid_manifest_digest_does_not_excuse_wrong_provenance(self):
        for key, source in [('candidate', 'scimap'), ('candidate', 'SciMap_Maps'),
                            ('candidate', 'report'), ('baseline', 'report')]:
            for change in ({'dirty': True}, {'revision': 'c' * 40}):
                with self.subTest(key=key, source=source, change=change), patch.dict(self.responses), \
                        patch.object(self, 'receipt', deepcopy(self.receipt)):
                    base = f"{DATA}/releases/{self.receipt[key]['release_id']}/"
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
        url = f"{DATA}/releases/{release['release_id']}/manifest.json"
        self.responses[url] = encode(manifest)
        release['manifest_sha256'] = digest(self.responses[url])
        if key == 'baseline':
            self.responses[SITE] = encode({**json.loads(self.responses[SITE]),
                                           'manifest_sha256': release['manifest_sha256']})
            self.receipt['site_sha256'] = digest(self.responses[SITE])

    def set_report_path(self, key, path):
        url = f"{DATA}/releases/{self.receipt[key]['release_id']}/manifest.json"
        manifest = json.loads(self.responses[url])
        manifest['artifacts']['inputs']['scientific_run']['path'] = path
        self.set_manifest(key, manifest)

    def test_live_legacy_report_is_digest_bound(self):
        base = DATA + '/releases/live/'
        path = 'inputs/scientific-run-report.json'
        self.set_report_path('baseline', path)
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

    def test_staging_build_requires_pins_and_both_locked_public_inputs(self):
        import fetch_daily_inputs as sources

        inputs = dict(self.inputs, target='staging')
        with tempfile.TemporaryDirectory() as work, patch.object(sources, 'download_private') as private, \
                patch.object(sources, 'download_osf') as osf:
            env = dict(RUNNER_TEMP=work, APPROVED_MAPS_SHA=inputs['maps_sha'],
                       APPROVED_WEBSITE_SHA=inputs['website_sha'], GITHUB_RUN_ATTEMPT='1')
            for key in self.inputs:
                with self.assertRaises(ValueError):
                    daily.staging_inputs(env, {**inputs, key: 'c' * 40})
            with self.assertRaisesRegex(SystemExit, 'county_commute_NIH.csv'):
                daily.staging_inputs(env, inputs)
            directory = Path(work) / 'public-inputs'
            directory.mkdir()
            county = directory / sources.COUNTY_NAME
            county.write_bytes(b'wrong')
            with self.assertRaisesRegex(RuntimeError, 'Checksum mismatch'):
                daily.staging_inputs(env, inputs)
            osf.assert_not_called()
            county.write_bytes(b'county')
            osf.side_effect = lambda url, path, opener: path.write_bytes(b'district')
            lock = {sources.COUNTY_NAME: (6, digest(b'county')), sources.DISTRICT_NAME: (8, digest(b'district'))}
            with patch.object(sources, 'read_lock', return_value=lock):
                daily.staging_inputs(env, inputs)
            private.assert_not_called()

    def test_same_run_public_handoff_rechecks_bytes_pins_and_inventory(self):
        inputs = dict(self.inputs, target='staging')
        with tempfile.TemporaryDirectory() as work:
            root = Path(work) / 'staging-1-1/release'
            (root / 'inputs').mkdir(parents=True)
            base = DATA + '/releases/new/'
            report = 'inputs/scientific-run.json'
            (root / report).write_bytes(self.responses[base + report])
            manifest = json.loads(self.responses[base + 'manifest.json'])
            manifest['release_id'] = manifest['grant_diff']['candidate_release_id'] = 'staging-1-1'
            manifest['artifacts']['tables'] = [{'path': 'data.json', 'sha256': digest(b'[1]')}]
            (root / 'data.json').write_bytes(b'[1]')
            raw = encode(manifest)
            (root / 'manifest.json').write_bytes(raw)
            env = dict(RUNNER_TEMP=work, GITHUB_RUN_ID='1', GITHUB_RUN_ATTEMPT='1',
                       APPROVED_MAPS_SHA=inputs['maps_sha'], APPROVED_WEBSITE_SHA=inputs['website_sha'],
                       PUBLIC_RELEASE_PATHS=json.dumps([report, 'data.json']), BUILT_MANIFEST_SHA256=digest(raw))
            daily.staging_handoff(env, inputs)
            destination = Path(work) / 'review'
            env['RUNNER_TEMP'] = str(destination)
            root = Path(shutil.copytree(root.parent / 'public', destination / 'staging-1-1/release'))
            (destination / 'staging-2-1').mkdir()
            other = destination / 'staging-2-1/release'
            root.rename(other)
            with self.assertRaises(ValueError):
                daily.staging_handoff({**env, 'GITHUB_RUN_ID': '2'}, inputs)
            other.rename(root)
            for name in ('manifest.json', report, 'data.json'):
                path = root / name
                data = path.read_bytes()
                path.write_bytes(data + b' ')
                with self.subTest(name=name), self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
                path.write_bytes(data)
            for key in self.inputs:
                with self.assertRaises(ValueError):
                    daily.staging_handoff({**env, 'APPROVED_' + key.upper(): 'c' * 40}, {**inputs, key: 'c' * 40})
            for name in ('inputs/county_commute_NIH.csv', 'diagnostics.log', 'script.py'):
                (root / name).touch()
                with self.assertRaises(ValueError):
                    daily.staging_handoff(env, inputs)
                (root / name).unlink()
            (root / 'data.json').chmod(0o755)
            with self.assertRaises(ValueError):
                daily.staging_handoff(env, inputs)
            (root / 'data.json').unlink()
            (root / 'data.json').symlink_to(root / report)
            with self.assertRaises(ValueError):
                daily.staging_handoff(env, inputs)
            (root / 'data.json').unlink()
            (root / 'data.json').write_bytes(b'[1]')
            daily.staging_handoff(env, inputs)
            self.assertEqual((root.parent / 'public/manifest.json').read_bytes(), raw)

    def test_daily_staging_only_posts_after_both_links_and_final_readback(self):
        class Created(io.BytesIO):
            status = 201

        env = dict(self.approval(), SCIMAP_STAGING_REVIEW_CARDS_ENABLED='true', GITHUB_RUN_ATTEMPT='1',
                   SCIMAP_STAGING_REVIEW_API_TOKEN='staging', SCIMAP_REVIEW_API_TOKEN='production',
                   SCIMAP_OPERATIONS_URL='https://scimap-release-approval.scimap.workers.dev',
                   BUILT_MANIFEST_SHA256=self.receipt['candidate']['manifest_sha256'])
        inputs = dict(self.inputs, target='staging')
        posts = []

        def send(request, timeout):
            posts.append(request.full_url)
            self.assertEqual(request.headers['Authorization'], 'Bearer staging')
            body = json.loads(request.data)
            self.assertEqual(body['manifestSha256'], env['BUILT_MANIFEST_SHA256'])
            self.assertEqual(body['releaseId'], 'new')
            self.assertEqual([body['previewUrl'], body['comparisonUrl']], self.calls[-5:-3])
            self.assertEqual([url.split('?')[0] for url in self.calls[-3:]], [SITE, PRODUCTION, LATEST])
            self.assertNotIn('grant_diff', body)
            return Created()

        for override in ({'SCIMAP_STAGING_REVIEW_API_TOKEN': ''}, {'GITHUB_RUN_ATTEMPT': '2'},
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
        self.assertFalse(posts)
        daily.staging_review(env, inputs, self.fetch, send)
        self.assertEqual(posts, ['https://scimap-release-approval-staging.scimap.workers.dev/v1/reviews'])
        with patch.object(Created, 'status', 200), self.assertRaises(daily.reviews.ReviewRequestError):
            daily.staging_review(env, inputs, self.fetch, send)
        self.assertEqual(len(posts), 2)  # No retry or acceptance of an existing review.

    def test_approved_combined_totals_must_equal_both_agencies(self):
        for side in ('before', 'after'):
            for scope in ('current', 'cumulative'):
                for field, wrong in [('grants', 4), ('dollars', '30.11')]:
                    with self.subTest(side=side, scope=scope, field=field):
                        diff = deepcopy(self.diff)
                        diff['totals'][side]['combined'][scope][field] = wrong
                        manifest = json.loads(self.responses[DATA + '/releases/new/manifest.json'])
                        self.receipt['diff_sha256'] = digest(json.dumps(diff, sort_keys=True, separators=(',', ':')).encode())
                        self.set_manifest('candidate', dict(manifest, grant_diff=diff))
                        with self.assertRaises(ValueError):
                            gate.verify(self.approval(), self.inputs, self.fetch)

    def test_public_diff_must_match_the_pair_even_if_approved(self):
        for field, value in [('baseline_release_id', 'wrong'), ('candidate_release_id', 'wrong'),
                             ('status', 'not_available'), ('counts', {'insertions': 1}),
                             ('grants', [{**row, 'after': None} for row in self.diff['grants']])]:
            manifest = json.loads(self.responses[DATA + '/releases/new/manifest.json'])
            diff = dict(self.diff, **{field: value})
            self.receipt['diff_sha256'] = digest(json.dumps(diff, sort_keys=True, separators=(',', ':')).encode())
            self.set_manifest('candidate', dict(manifest, grant_diff=diff))
            with self.assertRaises(ValueError):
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
