import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from copy import deepcopy
from functools import cache
from hashlib import sha256
from unittest.mock import patch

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
        self.receipt = {
            MAPS: 'a' * 40, WEBSITE: 'b' * 40, 'main_sha': 'd' * 40,
            'channel': '#scimap-alerts-staging', 'operations': 'https://scimap-release-approval-staging.scimap.workers.dev',
            'private_import_verified': True, 'diff_sha256': digest(b'private diff'),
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
                'release_id': name, 'approval_candidate': True,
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
                file.write(encode({'inputs': self.inputs}))
            env = self.approval()
            with patch.dict(os.environ, env, GITHUB_EVENT_PATH=event), patch.object(gate, 'build_opener') as opener, \
                    contextlib.redirect_stdout(io.StringIO()) as log, contextlib.chdir(work):
                opener.return_value.open.side_effect = request
                gate.main()
                destinations = [url.partition('?verify=')[0] for url in self.calls]
                self.assertCountEqual(destinations, [*self.responses, SITE, PRODUCTION, LATEST])
                self.assertEqual(len(set(self.calls)), len(self.calls))
                self.assertEqual(log.getvalue().strip(), 'Staging preflight passed for receipt SHA-256: ' + env['APPROVED_SHA256'])
                opener.return_value.open.side_effect = ValueError('restricted grant row')
                with self.assertRaises(SystemExit) as error:
                    gate.main()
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
                             ('private_import_verified', False), ('preview_verified', False),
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

    def test_selection_changes_during_verification(self):
        @cache
        def race(url):
            data = self.fetch(url)
            if url.startswith(PRODUCTION):
                self.responses[PRODUCTION] = b'changed'
            return data
        with self.assertRaises(ValueError):
            gate.verify(self.approval(), self.inputs, race)
