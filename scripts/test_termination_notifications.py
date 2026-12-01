import os
import unittest
from unittest.mock import patch

import termination_notifications as notifications

ENV = {
    'GITHUB_REPOSITORY': 'scienceimpacts/SciMap_Maps',
    'GITHUB_SERVER_URL': 'https://github.com',
    'GITHUB_RUN_ID': '1234567890',
}
RELEASE = '2026-11-26-daily-20261126T131500Z-1234abcd'
PREVIOUS = '2026-11-25-daily-20261125T131500Z-9876fedc'
PREVIEW = f'<https://terminations-candidate.scimap.pages.dev/grants?release={RELEASE}|Open the exact release preview>'
WORKFLOW = ('<https://github.com/scienceimpacts/SciMap_Maps/actions/workflows/'
            'select-termination-release.yml|Publish or roll back website dataset>')
RUN = '<https://github.com/scienceimpacts/SciMap_Maps/actions/runs/1234567890|Open GitHub run>'
RELEASE_LINE = f'Release: `{RELEASE}`'
UNCHANGED = 'The public website selection stayed the same.'
HOLD = ('*Hold publication.* Ask the SciMap operations owner in this channel to check the GitHub run '
        'before retrying.')
WAIT = ('*Wait before retrying.* Ask the SciMap operations owner in this channel to check the current '
        'selection and the GitHub run.')


def notification_cases():
    """Yield the title, actual Slack text and expected lines for each scenario."""
    def info(title):
        return f':information_source: *{title}*'

    def error(title):
        return f':rotating_light: *{title}*'

    yield 'Candidate ready', notifications.candidate_ready(RELEASE, uploaded=True), [
        info('NIH and NSF candidate ready for review'), RELEASE_LINE,
        '*Review the preview.* Check the data dates, grant totals and map coverage. Check the GitHub run for warnings.',
        PREVIEW, f'Once approved, open {WORKFLOW} and click *Run workflow*.',
        'Paste the release above, keep `website-release`, fill in `approved_by` and `reason`, and leave `dry_run` checked.',
        UNCHANGED,
    ]
    yield 'Reference tables unchanged', notifications.candidate_ready(RELEASE, uploaded=True, reference_match=True), [
        info('NIH and NSF tables match the reference'), RELEASE_LINE,
        '*No action needed for this reference match.* If you expected an update, compare the preview with the last approved release.',
        UNCHANGED, PREVIEW,
    ]
    yield 'Test build', notifications.candidate_ready(RELEASE, uploaded=False), [
        info('NIH and NSF test build finished'), RELEASE_LINE,
        '*No action needed.* This was a test build. Open the GitHub run to see the checks.',
    ]
    for coverage, title in [
        (False, 'NIH and NSF data checks flagged a warning'),
        (True, 'NIH and NSF map coverage needs a check'),
    ]:
        yield title, notifications.candidate_warning(RELEASE, coverage=coverage), [
            f':warning: *{title}*', RELEASE_LINE, '*Wait for the run’s final status before reviewing.*',
            'Open the GitHub run for details and flag anything unexpected to the SciMap operations owner in this channel.',
        ]
    for stage, explanation in [
        ('setup', 'setting up the run'), ('inputs', 'fetching the files needed for the run'),
        ('capture', 'collecting the NIH and NSF data'), ('science', 'checking the NIH and NSF data'),
        ('build', 'building the maps and tables'), ('publish', 'preparing or uploading the candidate'),
        ('retain-upload-record', 'saving proof of the upload'), ('latest', 'updating the default candidate preview'),
    ]:
        release = None if stage in ('setup', 'inputs') else RELEASE
        yield f'Daily failure while {explanation}', notifications.candidate_failed(stage, release), [
            error(f'NIH and NSF daily run stopped while {explanation}'),
            *([RELEASE_LINE] if release else []), HOLD, UNCHANGED,
        ]
    yield 'Preflight failed', notifications.candidate_stopped('skipped', preflight_failed=True), [
        error('NIH and NSF daily run stopped while setting up the run'), HOLD, UNCHANGED,
    ]
    for result, outcome in [('failure', 'ended early'), ('cancelled', 'was cancelled')]:
        title = f'NIH and NSF daily run {outcome} without a status update'
        yield title, notifications.candidate_stopped(result), [error(title), HOLD, UNCHANGED]

    audit = {'previous': {'release_id': PREVIOUS, 'as_of': '2026-11-25'},
             'selection': {'release_id': RELEASE, 'as_of': '2026-11-26'}}
    previous_line = f'Previous: `{PREVIOUS}`'
    for pointer, target in [('website-release', 'Website'), ('latest-validated', 'Default candidate preview')]:
        def selection(*, apply=True, failed=False, record=audit):
            return notifications.selection_message(RELEASE, pointer, apply=apply, failed=failed, audit=record)

        yield f'{target} dry run', selection(apply=False, record=audit if pointer == 'website-release' else None), [
            info(f'{target} selection check finished'),
            f'{RELEASE_LINE} · {previous_line if pointer == "website-release" else "Previous: `No release selected`"}',
            '*Review the proposed release.* This check made no changes.', PREVIEW,
            f'With team approval, open {WORKFLOW} and click *Run workflow*.',
            'Use the same inputs, then uncheck `dry_run` to apply the selection.',
        ]
        confirmed = ['*No action needed in GitHub.* The workflow verified the selected release.', PREVIEW]
        if pointer == 'website-release':
            confirmed.append('To confirm what visitors see, <https://scienceimpacts.org/grants|check the public grants page>.')
        yield f'{target} selection verified', selection(), [
            info(f'{target} dataset selection verified'), f'{RELEASE_LINE} · {previous_line}', *confirmed,
        ]
        same = {**audit, 'previous': {'release_id': RELEASE, 'as_of': '2026-11-26'}}
        yield f'{target} selection already matched', selection(record=same), [
            info(f'{target} selection already matched'), f'{RELEASE_LINE} · Previous: `{RELEASE}`', *confirmed,
        ]
        if pointer == 'website-release':
            rollback = {**audit, 'previous': {'release_id': PREVIOUS, 'as_of': '2026-11-27'}}
            yield 'Website rollback', selection(record=rollback), [
                info('Website rollback selection verified'), f'{RELEASE_LINE} · {previous_line}', *confirmed,
            ]
        for apply, status, outcome in [
            (False, None, 'The check stopped before changing the selection.'),
            (True, 'failed_before_write', 'The check stopped before changing the selection.'),
            (True, 'unconfirmed', 'The workflow could not confirm which release is selected.'),
            (True, 'selected', 'The workflow verified the selection but failed while saving its record.'),
            (True, None, 'The workflow could not confirm which release is selected.'),
        ]:
            label = f'{target} failure ({status or ("unknown" if apply else "dry run")})'
            yield label, selection(apply=apply, failed=True, record={'status': status}), [
                error(f'{target} selection needs attention'), RELEASE_LINE, outcome, WAIT,
            ]


class NotificationTests(unittest.TestCase):
    def test_rendered_notifications(self):
        with patch.dict(os.environ, ENV, clear=True):
            for name, text, lines in notification_cases():
                with self.subTest(case=name):
                    self.assertEqual(text, '\n'.join([*lines, RUN]))

    def test_reference_comparison_requires_complete_zero_counts(self):
        counts = dict(keys_added=0, keys_removed=0, changed_values=0, coordinate_keys_changed=0)
        self.assertTrue(notifications.reference_tables_match({'comparison': {'files': {'states.csv': counts}}}))
        for key in counts:
            with self.subTest(change=key):
                tables = {'states.csv': counts, 'districts.csv': {**counts, key: 1}}
                self.assertFalse(notifications.reference_tables_match({'comparison': {'files': tables}}))
        self.assertFalse(notifications.reference_tables_match({'comparison': {'files': {'states.csv': {}}}}))
        self.assertFalse(notifications.reference_tables_match({}))

    def test_invalid_release_input_is_omitted(self):
        invalid = '<!channel>\nhttps://hooks.slack.com/services/secret'
        text = notifications.selection_message(invalid, 'website-release', apply=True, failed=True, audit=None)
        self.assertNotIn('Release:', text)
        self.assertNotIn('secret', text)
        self.assertNotIn('channel>', text)


if __name__ == '__main__':
    unittest.main()
