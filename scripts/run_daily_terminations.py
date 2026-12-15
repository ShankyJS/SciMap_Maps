#!/usr/bin/env python3
"""Capture, validate, build and optionally publish one daily termination release.

Default: local artifacts only. Publication updates latest-validated only, never
website-release. Historical replays publish immutable files without pointers.
Each stage has a retained log and failures stop all downstream work.
"""
import argparse
from base64 import b64encode
from datetime import date, datetime, timezone
from hashlib import md5
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

import alerts
from select_published_termination_release import RECORDS_BUCKET, upload_record_key
import termination_grant_diff as grant_diff
import termination_notifications as notifications
import termination_reviews as reviews

ROOT = Path(__file__).resolve().parent.parent
# The publisher's AWS CLI stand-in overlaps its puts in a per-run pool.
PUBLISHER_AWS = Path(__file__).resolve().parent / 'publisher_aws'
PUBLICATION_NAMES = ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY', 'R2_ENDPOINT', 'R2_ACCOUNT_ID')


def publication_settings():
    """Return (missing names, access key, secret, endpoint) for the AWS CLI publisher.

    The endpoint may be R2_ENDPOINT or derived from R2_ACCOUNT_ID, matching
    publish_termination_release.py. Secret values are never included in errors.
    """
    access = os.environ.get('R2_ACCESS_KEY_ID', '').strip()
    secret = os.environ.get('R2_SECRET_ACCESS_KEY', '').strip()
    endpoint = os.environ.get('R2_ENDPOINT', '').strip()
    account = os.environ.get('R2_ACCOUNT_ID', '').strip()
    missing = []
    if not access:
        missing.append('R2_ACCESS_KEY_ID')
    if not secret:
        missing.append('R2_SECRET_ACCESS_KEY')
    if not endpoint and not account:
        missing.append('R2_ENDPOINT or R2_ACCOUNT_ID')
    if not endpoint and account:
        endpoint = f'https://{account}.r2.cloudflarestorage.com'
    return missing, access, secret, endpoint


def require_publication_credentials():
    missing, _, _, _ = publication_settings()
    if missing:
        raise RuntimeError(
            'Missing publication credentials: ' + ', '.join(missing)
            + '. Native R2 publishing needs R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, '
            + 'and R2_ENDPOINT or R2_ACCOUNT_ID. '
            + 'latest-validated and website-release were not changed.'
        )


def child_environment(publish=False):
    """Pass R2 credentials only to publication and selection children."""
    env = dict(os.environ)
    for name in list(env):
        if name in (alerts.WEBHOOK_ENV, reviews.TOKEN_ENV) or name.startswith(('RCLONE_', 'AWS_')):
            del env[name]
        elif not publish and name in PUBLICATION_NAMES:
            del env[name]
    if not publish:
        return env
    missing, access, secret, endpoint = publication_settings()
    if not missing:
        env.update(R2_ACCESS_KEY_ID=access, R2_SECRET_ACCESS_KEY=secret, R2_ENDPOINT=endpoint)
    return env


def publish_pool_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location('scimap_publish_pool', PUBLISHER_AWS / 'publish_pool.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def publish_concurrency():
    """Worker count for the publish pool. Fail before any upload when it is unusable."""
    try:
        value = publish_pool_module().concurrency_from_env(os.environ.get('SCIMAP_PUBLISH_CONCURRENCY'))
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    return str(value)


def stop_publish_pool(pool_dir):
    """Ask the local pool to exit. A missing pool has nothing to stop."""
    if pool_dir is None or not (Path(pool_dir) / 'port').is_file():
        return
    try:
        subprocess.run(
            [sys.executable, '-S', str(PUBLISHER_AWS / 'r2_s3api.py'), '--shutdown', str(pool_dir)],
            timeout=150,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return


def note(text):
    """Progress for the local or restricted hosted run log."""
    print(text, file=sys.stderr, flush=True)


def mark_slack_reported():
    """Tell the follow-up job that this step already posted to Slack."""
    path = os.environ.get('GITHUB_OUTPUT', '').strip()
    if not path:
        return
    with open(path, 'a') as handle:
        handle.write('slack_reported=true\n')


def execute(command, log, publish=False):
    # Stage logs and heartbeat detail are retained together in private records on hosted runs.
    env = child_environment(publish)
    pool_dir = None
    # Keep the publisher and its private receipt on the existing transport.
    # The selector runs against AWS CLI directly.
    private_put = log.stem in ('retain-upload-record', 'retain-grant-review')
    if publish and (log.stem == 'publish' or private_put):
        env['PATH'] = str(PUBLISHER_AWS) + os.pathsep + env.get('PATH', '')
    if publish and private_put:
        # Private puts call the S3 shim directly, which reads AWS_* names. The
        # publisher maps R2_* itself; no other child receives these names.
        _, access, secret, _ = publication_settings()
        env.update(AWS_ACCESS_KEY_ID=access, AWS_SECRET_ACCESS_KEY=secret)
    if publish and log.stem == 'publish':
        env['SCIMAP_PUBLISH_CONCURRENCY'] = publish_concurrency()
        pool_dir = log.parent / 'publish-pool'
        pool_dir.mkdir(parents=True, exist_ok=True)
        env['SCIMAP_PUBLISH_POOL_DIR'] = str(pool_dir)
    process = subprocess.Popen(
        list(map(str, command)),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )
    state = {'last': ''}

    def pump():
        with log.open('wb') as output:
            assert process.stdout is not None
            while True:
                raw = process.stdout.readline()
                if not raw:
                    break
                output.write(raw)
                output.flush()
                text = raw.decode('utf-8', 'replace').strip()
                if text:
                    state['last'] = text[-300:]

    thread = threading.Thread(target=pump)
    thread.start()
    started = time.monotonic()
    note(f'stage {log.stem} starting')
    try:
        while True:
            try:
                code = process.wait(timeout=20)
                break
            except subprocess.TimeoutExpired:
                size = log.stat().st_size if log.exists() else 0
                last = f' last={state["last"]}' if state['last'] else ''
                note(f'stage {log.stem} running {int(time.monotonic() - started)}s log_bytes={size}{last}')
    except BaseException:
        if process.poll() is None:
            process.kill()
        if process.stdout:
            process.stdout.close()
        thread.join(timeout=5)
        stop_publish_pool(pool_dir)
        raise
    thread.join()
    if process.stdout:
        process.stdout.close()
    stop_publish_pool(pool_dir)
    if code:
        detail = log.read_text(errors='replace')[-1500:]
        raise RuntimeError(f'Exit {code}; see {log.name}\n{detail}')
    note(f'stage {log.stem} passed')


def run(args, executor=execute):
    date.fromisoformat(args.as_of)
    scimap = Path(args.scimap).resolve()
    for filename in ('build_termination_release.py', 'publish_termination_release.py', 'select_termination_release.py'):
        if not (scimap / 'scripts' / filename).is_file():
            raise ValueError(f'Missing website tooling: {filename}')
    work = Path(args.output).resolve()
    work.mkdir(parents=True, exist_ok=False)
    webhook = alerts.webhook_from_env() if args.notify else None
    release_id = args.release_id or f'{args.as_of}-daily-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}'
    snapshot = Path(args.source_snapshot).resolve() if args.source_snapshot else work / 'snapshot'
    analysis, release = work / 'analysis', work / 'release'
    report = {'status': 'running', 'as_of': args.as_of, 'release_id': release_id,
              'historical': args.historical, 'publish': args.publish, 'stages': [], 'website_selection_changed': False}
    note(f'daily candidate release_id={release_id} publish={args.publish} historical={args.historical}')
    report_path = work / 'daily-report.json'
    stage = 'setup'

    def save():
        report_path.write_text(json.dumps(report, indent=2) + '\n')

    def step(name, command, publish=False):
        nonlocal stage
        stage = name
        item = {'stage': name, 'status': 'running', 'log': f'{name}.log'}
        report['stages'].append(item)
        save()
        executor(command, work / item['log'], publish)
        item['status'] = 'passed'
        save()

    save()
    try:
        if args.publish:
            # Fail before capture, upload, or either pointer write.
            stage = 'publish'
            require_publication_credentials()
            receipt_key = upload_record_key(release_id)
            publish_concurrency()
        if not args.source_snapshot:
            step('capture', [sys.executable, ROOT / 'scripts/capture_termination_sources.py', '--output', snapshot])
        step('science', [sys.executable, ROOT / 'scripts/run_termination_pipeline.py', '--as-of', args.as_of,
             '--source-snapshot', snapshot, '--source-baseline', args.source_baseline,
             '--county-commute', args.county_commute, '--district-commute', args.district_commute,
             '--reference-output', args.reference_output, '--comparison-mode', 'report', '--validation', 'enforce', '--output', analysis])
        scientific = json.loads((analysis / 'run-report.json').read_text())
        if scientific.get('status') != 'passed' or scientific.get('validation', {}).get('mode') != 'enforce' or scientific['validation'].get('status') != 'passed':
            raise RuntimeError('Scientific run did not pass enforced validation')
        step('build', [args.release_python, scimap / 'scripts/build_termination_release.py', '--analysis-dir', analysis,
             '--release-id', release_id, '--output', release])
        grant_snapshot = grant_diff.prepare(analysis, release, work, scientific.get('outputs', {}), online=args.publish)
        manifest_bytes = (release / 'manifest.json').read_bytes()
        if args.publish:
            _, _, _, endpoint = publication_settings()

            def retain(name, key, path, body):
                digest = md5(body, usedforsecurity=False).digest()
                step(name, ['aws', 's3api', 'put-object', '--bucket', RECORDS_BUCKET,
                     '--key', key, '--body', path, '--if-none-match', '*',
                     '--content-md5', b64encode(digest).decode(),
                     '--endpoint-url', endpoint, '--region', 'auto'], publish=True)

            if grant_snapshot is not None:
                retain('retain-grant-review', grant_diff.snapshot_key(release_id), grant_snapshot, grant_snapshot.read_bytes())
            upload_record = work / 'upload-record.json'
            # Flags match publish_termination_release.py at the pinned website
            # revision: positional release directory, --record, and R2_* in the
            # environment. Defaults keep the scimap-data bucket and
            # terminations/releases prefix.
            step('publish', [args.release_python, scimap / 'scripts/publish_termination_release.py', release,
                 '--record', upload_record, '--scientific-report', analysis / 'run-report.json'], publish=True)
            receipt = upload_record.read_bytes()
            record = json.loads(receipt)
            if record.get('status') != 'published' or record.get('release_id') != release_id:
                raise RuntimeError('Publication not confirmed for the requested release; pointers preserved')
            retain('retain-upload-record', receipt_key, upload_record, receipt)
            if not args.historical:
                step('latest', [args.release_python, scimap / 'scripts/select_termination_release.py', '--upload-record', upload_record,
                     '--pointer', 'latest-validated', '--apply', '--record', work / 'selection-record.json'], publish=True)
        if args.publish and not args.historical:
            stage = 'review-request'
            review_stage = {'stage': stage, 'status': 'running'}
            report['stages'].append(review_stage)
            try:
                if os.environ.get('SCIMAP_REVIEW_CARDS_ENABLED') != 'true':
                    review_stage['status'] = 'skipped'
                    report['review_request'] = 'skipped_disabled'
                    note('Skipping Slack review request: SCIMAP_REVIEW_CARDS_ENABLED is not true')
                elif reviews.send(manifest_bytes, record):
                    review_stage['status'] = 'passed'
                    report['review_request'] = 'sent'
                    note('Slack review request accepted')
                else:
                    review_stage['status'] = 'skipped'
                    report['review_request'] = 'skipped_unconfigured'
                    note(f'Skipping Slack review request: set {reviews.OPERATIONS_URL_ENV} and {reviews.TOKEN_ENV}')
            except reviews.ReviewRequestError as error:
                report['review_request'] = 'failed'
                report['review_request_error'] = str(error)
                note(f'Slack review request failed: {error}')
                raise
        if not args.publish and alerts.send(webhook, notifications.test_build_finished(release_id)):
            mark_slack_reported()
        report['status'] = 'passed'
    except BaseException as error:
        report['status'] = 'failed'
        report['failed_stage'] = stage
        report['error'] = alerts.failure_reason(error)
        if report['stages']:
            report['stages'][-1]['status'] = 'failed'
        # A publisher may have completed before a later pointer failure. Do not claim otherwise.
        notice_stage = 'publish' if stage == 'retain-grant-review' else stage
        if alerts.send(webhook, notifications.candidate_failed(notice_stage, release_id)):
            mark_slack_reported()
        raise
    finally:
        report['finished_at'] = datetime.now(timezone.utc).isoformat()
        save()
    return report


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--as-of', default=date.today().isoformat(), help='ISO cutoff; workflow passes an explicit UTC date')
    for name in ('scimap', 'output', 'county-commute', 'district-commute', 'reference-output', 'source-baseline'):
        p.add_argument('--' + name, required=True)
    p.add_argument('--source-snapshot', help='Saved inputs; skip live capture')
    p.add_argument('--release-id')
    p.add_argument('--release-python', default=sys.executable)
    p.add_argument('--publish', action='store_true')
    p.add_argument('--historical', action='store_true', help='Never advance latest-validated')
    p.add_argument('--notify', action='store_true')
    return p.parse_args(argv)


if __name__ == '__main__':
    alerts.raise_on_sigterm()
    run(parse_args())
