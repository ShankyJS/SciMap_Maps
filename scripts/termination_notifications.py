"""Slack messages for the hosted candidate and release selection workflows."""

import re

import alerts

PREVIEW = 'https://terminations-candidate.scimap.pages.dev/grants'
OPERATIONS = 'Ask the SciMap operations owner in this channel'
DAILY_STAGES = {
    'setup': 'setting up the run',
    'inputs': 'fetching the files needed for the run',
    'capture': 'collecting the NIH and NSF data',
    'science': 'checking the NIH and NSF data',
    'build': 'building the maps and tables',
    'publish': 'preparing or uploading the candidate',
    'retain-upload-record': 'saving proof of the upload',
    'latest': 'updating the default candidate preview',
}


def release_name(release_id):
    # Never echo arbitrary workflow input, metadata or diagnostics into Slack.
    if release_id and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', release_id):
        return release_id
    return None


def preview_url(release_id):
    safe_id = release_name(release_id)
    return f'{PREVIEW}?release={safe_id}' if safe_id else ''


def preview_link(release_id):
    url = preview_url(release_id)
    return f'<{url}|Open the exact release preview>' if url else ''


def comparison_url(manifest, release_id):
    summary = manifest.get('review_summary')
    safe_id = release_name(release_id)
    if (safe_id and isinstance(summary, dict) and summary.get('schema_version') == 1
            and summary.get('release_id') == release_id):
        return f'https://scienceimpacts.org/review/{safe_id}'
    return ''


def workflow_link():
    repo = alerts.ci_repo_url() or 'https://github.com/scienceimpacts/SciMap_Maps'
    return f'<{repo}/actions/workflows/select-termination-release.yml|Publish or roll back website dataset>'


def notice(level, title, lines, release_id=None, **context):
    return alerts.message(level, title, {'Release': release_name(release_id), **context},
                          [line for line in lines if line], run_label='Open GitHub run')


def reference_tables_match(report):
    """Use the existing comparison to the checked-in tables for Slack copy only."""
    tables = report.get('comparison', {}).get('files', {})
    changes = ('keys_added', 'keys_removed', 'changed_values', 'coordinate_keys_changed')
    return bool(tables) and all(table.get(key) == 0 for table in tables.values() for key in changes)


def candidate_ready(release_id, *, uploaded, reference_match=False, comparison='', review_request=None):
    if not uploaded:
        return notice('info', 'NIH and NSF test build finished', [
            '*No action needed.* This was a test build. Open the GitHub run to see the checks.',
        ], release_id)
    review_link = f'<{comparison}|Review differences>' if comparison else ''
    selection = 'The public website selection stayed the same.'
    review_status = ''
    if review_request == 'sent':
        review_status = 'Open the separate Slack review card for this release to record your decision.'
    elif review_request == 'failed':
        review_status = '*The Slack review request failed.* The candidate was published; check the GitHub run for details.'
    if reference_match:
        return notice('info', 'NIH and NSF tables match the reference', [
            review_status or '*No action needed for this reference match.* If you expected an update, compare the preview with the last approved release.',
            selection,
            preview_link(release_id),
            review_link,
        ], release_id)
    return notice('info', 'NIH and NSF candidate ready for review', [
        '*Review the preview.* Check the data dates, grant totals and map coverage. Check the GitHub run for warnings.',
        preview_link(release_id),
        review_link,
        review_status,
        f'Once approved, open {workflow_link()} and click *Run workflow*.',
        'Paste the release above, keep `website-release`, fill in `approved_by` and `reason`, and leave `dry_run` checked.',
        selection,
    ], release_id)


def candidate_warning(release_id, *, coverage):
    title = 'NIH and NSF map coverage needs a check' if coverage else 'NIH and NSF data checks flagged a warning'
    return notice('warning', title, [
        '*Wait for the run’s final status before reviewing.*',
        'Open the GitHub run for details and flag anything unexpected to the SciMap operations owner in this channel.',
    ], release_id)


def candidate_failed(stage, release_id=None):
    return notice('error', f'NIH and NSF daily run stopped while {DAILY_STAGES[stage]}', [
        f'*Hold publication.* {OPERATIONS} to check the GitHub run before retrying.',
        'The public website selection stayed the same.',
    ], release_id)


def candidate_stopped(result, *, preflight_failed=False):
    if preflight_failed:
        return candidate_failed('setup')
    outcome = 'was cancelled' if result == 'cancelled' else 'ended early'
    return notice('error', f'NIH and NSF daily run {outcome} without a status update', [
        f'*Hold publication.* {OPERATIONS} to check the GitHub run before retrying.',
        'The public website selection stayed the same.',
    ])


def selection_message(release_id, pointer, *, apply, failed, audit):
    audit = audit or {}
    status = audit.get('status')
    previous = audit.get('previous') or {}
    before = release_name(previous.get('release_id'))
    website = pointer == 'website-release'
    target = 'Website' if website else 'Default candidate preview'
    if failed:
        return selection_failure(release_id, target, apply, status)

    if not apply:
        return notice('info', f'{target} selection check finished', [
            '*Review the proposed release.* This check made no changes.',
            preview_link(release_id),
            f'With team approval, open {workflow_link()} and click *Run workflow*.',
            'Use the same inputs, then uncheck `dry_run` to apply the selection.',
        ], release_id, Previous=before or 'No release selected')

    cutoff = (audit.get('selection') or {}).get('as_of')
    old_cutoff = previous.get('as_of')
    if release_id == before:
        title = f'{target} selection already matched'
    elif website and old_cutoff and cutoff and cutoff < old_cutoff:
        title = 'Website rollback selection verified'
    else:
        title = f'{target} dataset selection verified'
    lines = ['*No action needed in GitHub.* The workflow verified the selected release.', preview_link(release_id)]
    if website:
        lines.append('To confirm what visitors see, <https://scienceimpacts.org/grants|check the public grants page>.')
    return notice('info', title, lines, release_id, Previous=before)


def selection_failure(release_id, target, apply, status):
    title = f'{target} selection needs attention'
    if not apply or status == 'failed_before_write':
        outcome = 'The check stopped before changing the selection.'
    elif status == 'selected':
        outcome = 'The workflow verified the selection but failed while saving its record.'
    else:
        outcome = 'The workflow could not confirm which release is selected.'
    return notice('error', title, [
        outcome,
        f'*Wait before retrying.* {OPERATIONS} to check the current selection and the GitHub run.',
    ], release_id)
