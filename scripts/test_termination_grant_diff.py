from contextlib import redirect_stderr
import csv
from hashlib import sha256
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from compare_termination_rows import DEMO_DIR
import termination_grant_diff as diff


def encode(value):
    return json.dumps(value).encode()


EXPECTED_TOTALS = {
    'NIH': {'current': {'grants': 1, 'dollars': '100.00'}, 'cumulative': {'grants': 2, 'dollars': '200.00'}},
    'NSF': {'current': {'grants': 3, 'dollars': '325.50'}, 'cumulative': {'grants': 5, 'dollars': '590.75'}},
    'combined': {'current': {'grants': 4, 'dollars': '425.50'}, 'cumulative': {'grants': 7, 'dollars': '790.75'}},
}


class GrantDiffTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.week = '2026-10-16'
        self.cutoff = '2026-10-18'
        for side in ('baseline', 'candidate'):
            directory = self.root / side
            directory.mkdir()
            for spec in diff.FIELDS:
                with (DEMO_DIR / side / spec.filename).open() as source:
                    rows = list(csv.DictReader(source))
                with (directory / spec.filename).open('w', newline='') as output:
                    writer = csv.DictWriter(output, list(spec.required_columns) + ['abstract'])
                    writer.writeheader()
                    if side == 'candidate' and spec.agency == 'NSF':
                        rows.append(dict(rows[0], grant_id='SYN-NSF-NEW'))
                    for row in rows:
                        if (not row['grant_id'] or row['grant_id'] == 'SYN-NIH-0009'
                                or row.get('date_status') == 'suspension_date'):
                            continue  # separate test covers invalid identities
                        writer.writerow(dict(row, org_name='Synthetic University', abstract='not review data'))
        self.release = self.root / 'release'
        self.release.mkdir()
        (self.release / 'downloads').mkdir()
        downloads = {}
        agency_header = 'week,current_loss,current_grant_loss,overall_loss,overall_grant_loss'
        combined_header = ('week,current_loss.combined,current_grant_loss.combined,'
                           'overall_loss.combined,overall_grant_loss.combined')
        for filename, header, rows in (
            # Preserve sub-cent inputs until aggregation: rounding these rows first gives 100.01.
            ('terminations_org.csv', agency_header, ['50.005,1,100,1', '49.999,0,100,1']),
            ('terminations_org_nsf.csv', agency_header, ['125.25,1,250.50,2', '200.25,2,340.25,3']),
            ('terminations_org_combined.csv', combined_header, ['225.25,2,450.50,4', '200.25,2,340.25,3']),
        ):
            path = f'downloads/{filename}'
            body = (header + '\n2026-10-09,999,9,999,9\n' + ''.join(f'{self.week},{row}\n' for row in rows)).encode()
            (self.release / path).write_bytes(body)
            downloads[filename] = {'path': path, 'sha256': sha256(body).hexdigest()}
        self.manifest = {'schema_version': 1, 'release_id': 'synthetic-candidate', 'as_of': self.cutoff,
                         'reporting_week': self.week, 'artifacts': {'downloads': downloads, 'tables': {}},
                         'review_summary': {'schema_version': 1}}
        self.manifest_path = self.release / 'manifest.json'
        self.manifest_path.write_bytes(encode(self.manifest))

    def outputs(self, side):
        return {path.name: {'sha256': sha256(path.read_bytes()).hexdigest()}
                for path in (self.root / side).glob('*.csv')}

    def snapshot(self, side='baseline', cutoff=None, week=None):
        return diff.snapshot(self.root / side, cutoff or self.cutoff, week or self.week, self.outputs(side))

    def prepare(self, old, side='candidate', totals=None):
        with patch.object(diff, 'load_baseline', return_value=('synthetic-baseline', 'a' * 64, totals, old)):
            diff.prepare(self.root / side, self.release, self.outputs(side), online=True)

    def comparison(self):
        manifest = json.loads(self.manifest_path.read_bytes())
        return manifest, manifest['grant_diff']

    def assert_no_rows(self, manifest):
        self.assertNotIn('grants', manifest['grant_diff'])
        self.assertNotIn('grant_changes', manifest['artifacts']['tables'])
        self.assertFalse((self.release / 'tables/grant_changes.json').exists())

    def test_report_groups_grants_but_matches_composite_records(self):
        self.prepare(self.snapshot(), totals=EXPECTED_TOTALS)
        body = json.loads(self.manifest_path.read_bytes())
        self.assertEqual(body['review_summary'], self.manifest['review_summary'])
        result = body['grant_diff']
        self.assertEqual(result['baseline_release_id'], 'synthetic-baseline')
        self.assertEqual(result['candidate_release_id'], 'synthetic-candidate')
        snapshot = (self.release / 'tables/grant_review.json').read_bytes()
        self.assertEqual(body['artifacts']['tables']['grant_review'], {
            'path': 'tables/grant_review.json', 'bytes': len(snapshot), 'sha256': sha256(snapshot).hexdigest()})
        self.assertEqual(json.loads(snapshot), self.snapshot('candidate'))
        self.assertNotIn('not review data', self.manifest_path.read_text() + snapshot.decode())
        rows = (self.release / 'tables/grant_changes.json').read_bytes()
        self.assertEqual(body['artifacts']['tables']['grant_changes'], {
            'path': 'tables/grant_changes.json', 'bytes': len(rows), 'sha256': sha256(rows).hexdigest()})
        self.assertNotIn('grants', result)
        self.assertIs(diff.require_comparison(body, lambda path: (self.release / path).read_bytes()), result)
        self.assertEqual(result['counts'], {'modifications': 11, 'insertions': 1, 'deletions': 2})
        self.assertEqual(result['totals']['after'], EXPECTED_TOTALS)
        grants = {grant['grant_id']: grant for grant in json.loads(rows)}
        self.assertEqual(len(grants), 14)
        self.assertNotIn('SYN-NSF-0001', grants)
        self.assertNotIn('SYN-NIH-0012', grants)  # sub-cent noise
        for agency in ('NIH', 'NSF'):
            restored = grants[f'SYN-{agency}-0002']
            self.assertEqual(restored['category'], 'modification')
            self.assertTrue(restored['before']['current'])
            self.assertFalse(restored['after']['current'])
            self.assertTrue(restored['after']['cumulative'])
            self.assertEqual(restored['before']['cumulative_dollars'], restored['after']['cumulative_dollars'])
            self.assertEqual(restored['after']['current_dollars'], '0.00')
        self.assertEqual(grants['SYN-NIH-0008']['category'], 'modification')
        self.assertEqual([r['identity'] for r in grants['SYN-NIH-0008']['records']],
                         [{'subgrant_id': None}, {'subgrant_id': 'SUB-A'}, {'subgrant_id': 'SUB-B'}])
        self.assertEqual(grants['SYN-NIH-0011']['records'][0]['changes'], [
            {'field': 'latest_date_impacted', 'before': '2025-05-16', 'after': '2026-10-09', 'delta': None},
            {'field': 'spent_at_disruption', 'before': '10000.00', 'after': '12000.00', 'delta': '2000.00'},
            {'field': 'current_loss', 'before': '100000.00', 'after': '98000.00', 'delta': '-2000.00'}])
        self.assertIsNone(grants['SYN-NSF-0005']['after'])
        insertion = grants['SYN-NSF-NEW']
        self.assertEqual(insertion['category'], 'insertion')
        self.assertIsNone(insertion['before'])

    def test_grant_amounts_round_half_up(self):
        self.assertEqual(diff._render(diff._parse_value('money', '50.005')), '50.01')
        self.assertEqual(diff._render(diff._parse_value('money', '-50.005')), '-50.01')

    def test_signed_zero_is_not_a_grant_or_field_change(self):
        old, new = self.snapshot(), self.snapshot()
        for side, zero in ((old, '-0.00'), (new, '0.00')):
            side['NIH'][0][2].update(obligated_at_disruption=zero, spent_at_disruption=zero, current_loss=zero)
            side['NSF'][0][2]['total_loss'] = zero
        self.assertEqual(list(diff.changes(old, new)), [])
        self.assertEqual(list(diff.changes(new, old)), [])

        new['NIH'][0][2]['spent_at_disruption'] = None
        grant, = diff.changes(old, new)
        self.assertEqual(grant['records'][0]['changes'], [
            {'field': 'spent_at_disruption', 'before': '0.00', 'after': None, 'delta': None}])

    def test_selected_manifest_and_inputs_are_pinned_by_digest(self):
        release_id = 'synthetic-selected'
        base = f'{diff.PUBLIC_BASE}/releases/{release_id}'
        snapshot = encode(self.snapshot())
        downloads = self.manifest['artifacts']['downloads']
        manifest = dict(self.manifest, release_id=release_id, grant_diff={'schema_version': 1}, artifacts={
            'downloads': downloads,
            'tables': {'grant_review': {'path': 'tables/grant_review.json', 'bytes': len(snapshot),
                                        'sha256': sha256(snapshot).hexdigest()}}})
        manifest_url = f'{base}/manifest.json'
        urls = {manifest_url: encode(manifest), f'{base}/tables/grant_review.json': snapshot}
        pointer = 'https://scienceimpacts.org/termination-selection.json'
        urls[pointer] = encode({'schema_version': 1, 'manifest_url': manifest_url, 'release_id': release_id,
                                'manifest_sha256': sha256(urls[manifest_url]).hexdigest()})
        for entry in downloads.values():
            urls[f"{base}/{entry['path']}"] = (self.release / entry['path']).read_bytes()
        rollback = f'{diff.PUBLIC_BASE}/website-release.json'
        urls[rollback] = encode(dict(json.loads(urls[pointer]), release_id='rollback-test'))
        selected, digest, totals, records = diff.load_baseline(urls.__getitem__)
        self.assertEqual(digest, sha256(urls[manifest_url]).hexdigest())
        self.assertEqual(selected, release_id)
        self.assertEqual(totals, EXPECTED_TOTALS)
        self.assertEqual(records, json.loads(snapshot))
        self.assertIsNone(diff.load_baseline((urls | {f'{base}/tables/grant_review.json': b'{}'}).__getitem__)[3])
        urls[manifest_url] += b' '
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            diff.load_baseline(urls.__getitem__)

    def test_committed_legacy_snapshot_only_serves_its_exact_release(self):
        pin = diff.LEGACY_BASELINE
        records = json.loads(diff.verified(diff.LEGACY_SNAPSHOT.read_bytes(), pin['snapshot_sha256']))
        self.assertEqual({agency: len(rows) for agency, rows in records.items()}, {'NIH': 5557, 'NSF': 2338})
        self.assertEqual(list(diff.changes(records, records)), [])  # also checks the allowlisted field set

        def load(**legacy):
            url = f"{diff.PUBLIC_BASE}/releases/{pin['release_id']}/manifest.json"
            manifest = encode(dict(self.manifest, release_id=pin['release_id']))
            digest = sha256(manifest).hexdigest()
            selection = encode({'schema_version': 1, 'manifest_url': url, 'release_id': pin['release_id'],
                                'manifest_sha256': digest})
            with patch.dict(pin, {'manifest_sha256': digest} | legacy):
                return diff.load_baseline({url: manifest, diff.PUBLIC_SELECTION: selection}.__getitem__)[3]

        self.assertEqual(load(), records)
        for wrong in ({'release_id': 'other'}, {'manifest_sha256': '0' * 64}, {'snapshot_sha256': '0' * 64}):
            with self.subTest(wrong=wrong):
                self.assertIsNone(load(**wrong))

    def test_no_fallback_to_rollback_pointer_when_live_pin_is_missing(self):
        def missing(url):
            self.assertEqual(url, 'https://scienceimpacts.org/termination-selection.json')
            raise OSError('selection unavailable')

        load = diff.load_baseline
        with patch.object(diff, 'load_baseline', side_effect=lambda: load(get=missing)):
            diff.prepare(self.root / 'candidate', self.release, self.outputs('candidate'), online=True)
        result = json.loads(self.manifest_path.read_bytes())['grant_diff']
        self.assertEqual(result['reason'], 'public_baseline_unavailable')
        self.assertIsNone(result['baseline_release_id'])
        self.assertIsNone(result['totals']['before'])
        self.assertIsNone(result['counts'])

    def test_missing_baseline_does_not_claim_no_changes(self):
        self.prepare(None, totals=EXPECTED_TOTALS)
        manifest, result = self.comparison()
        self.assertEqual(result['baseline_release_id'], 'synthetic-baseline')
        self.assertEqual(result['status'], 'not_available')
        self.assertIsNone(result['counts'])
        self.assert_no_rows(manifest)
        self.assertEqual(result['totals']['before'], EXPECTED_TOTALS)

    def test_incomplete_baseline_does_not_create_insertions(self):
        old = self.snapshot()
        old['NSF'] = []
        log = io.StringIO()
        with redirect_stderr(log):
            self.prepare(old)
        self.assertIn('row comparison unavailable (InputUnavailable)', log.getvalue())
        manifest, result = self.comparison()
        self.assertEqual(result['reason'], 'baseline_snapshot_unavailable')
        self.assertIsNone(result['counts'])
        self.assert_no_rows(manifest)

    def test_unchanged_release_has_known_zero_counts(self):
        self.prepare(self.snapshot(), side='baseline')
        result = json.loads(self.manifest_path.read_bytes())['grant_diff']
        self.assertEqual(result['counts'], {'modifications': 0, 'insertions': 0, 'deletions': 0})
        self.assertEqual(json.loads((self.release / 'tables/grant_changes.json').read_bytes()), [])

    def test_offline_build_only_needs_local_totals(self):
        log = io.StringIO()
        with patch.object(diff, 'load_baseline') as load, redirect_stderr(log):
            diff.prepare(self.root / 'missing', self.release, {})
        load.assert_not_called()
        self.assertEqual(log.getvalue(), '')
        result = json.loads(self.manifest_path.read_bytes())['grant_diff']
        self.assertEqual(result['totals']['after'], EXPECTED_TOTALS)
        self.assertEqual(result['status'], 'not_available')
        self.assertEqual(result['reason'], 'public_baseline_unavailable')
        self.assertFalse((self.release / 'tables').exists())
        self.assertEqual(json.loads(self.manifest_path.read_bytes())['artifacts']['tables'], {})

    def test_public_reads_retry_only_transient_failures(self):
        url = 'https://data.example.org/manifest.json'

        def status(code):
            error = HTTPError(url, code, 'private detail', {}, None)
            self.addCleanup(error.close)
            return error

        def response(body, headers):
            stream = io.BytesIO(body)
            stream.headers = headers
            return stream

        fixed = {'Content-Length': '4'}
        for attempts in ([URLError('reset'), status(503), response(b'body', {})],
                         [IncompleteRead(b''), TimeoutError(), response(b'body', {})],
                         [response(b'bo', fixed), response(b'body', fixed)]):
            with (self.subTest(attempts=attempts), patch.object(diff, 'sleep'),
                  patch.object(diff, 'build_opener') as opener):
                opener.return_value.open.side_effect = attempts
                self.assertEqual(diff.fetch(url), b'body')
        for error, attempts in ((status(404), 1), (status(503), 3)):
            with (self.subTest(code=error.code), patch.object(diff, 'sleep'),
                  patch.object(diff, 'build_opener') as opener):
                opener.return_value.open.side_effect = error
                log = io.StringIO()
                with redirect_stderr(log):
                    diff.prepare(self.root / 'candidate', self.release, self.outputs('candidate'), online=True)
                self.assertEqual(opener.return_value.open.call_count, attempts)
                self.assertEqual(log.getvalue(), 'grant comparison: public baseline unavailable (HTTPError)\n')

    def test_future_restoration_is_not_counted_at_earlier_cutoff(self):
        old = self.snapshot('baseline', '2026-10-10', '2026-10-09')
        new = self.snapshot('candidate', '2026-10-10', '2026-10-09')
        restored = [row for row in diff.changes(old, new) if row['grant_id'].endswith('0002')]
        self.assertEqual(len(restored), 2)
        for row in restored:
            self.assertTrue(row['after']['current'])
            self.assertTrue(all(change['field'] != 'date_reinstated'
                                for record in row['records'] for change in record['changes']))

    def test_missing_candidate_data_does_not_become_zero(self):
        (self.root / 'candidate' / diff.FIELDS[0].filename).unlink()
        (self.release / 'downloads' / 'terminations_org.csv').unlink()
        self.prepare(self.snapshot())
        self.assertFalse((self.release / 'tables/grant_review.json').exists())
        result = json.loads(self.manifest_path.read_bytes())['grant_diff']
        self.assertEqual(result['reason'], 'candidate_snapshot_unavailable')
        self.assertIsNone(result['counts'])
        self.assertIsNone(result['totals']['after']['NIH'])

    def test_duplicate_composite_key_is_unavailable_not_guessed(self):
        path = self.root / 'candidate' / diff.FIELDS[0].filename
        with path.open('a') as output:
            output.write(path.read_text().splitlines()[1] + '\n')
        with self.assertRaisesRegex(diff.InputUnavailable, 'duplicate'):
            self.snapshot('candidate')

    def test_changed_or_header_only_candidate_is_not_a_mass_deletion(self):
        outputs = self.outputs('candidate')
        path = self.root / 'candidate' / diff.FIELDS[0].filename
        path.write_text(path.read_text().splitlines()[0] + '\n')
        with self.assertRaisesRegex(ValueError, 'checksum mismatch'):
            diff.snapshot(path.parent, self.cutoff, self.week, outputs)
        self.prepare(self.snapshot())
        self.assertFalse((self.release / 'tables/grant_review.json').exists())
        self.assertIsNone(json.loads(self.manifest_path.read_bytes())['grant_diff']['counts'])


if __name__ == '__main__':
    unittest.main()
