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
import re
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
        if name in (alerts.WEBHOOK_ENV, reviews.TOKEN_ENV, reviews.REVIEWERS_ENV) or name.startswith(('RCLONE_', 'AWS_')):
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
            env=child_environment(), timeout=150,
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
    if publish and log.stem in ('publish', 'retain-upload-record'):
        env['PATH'] = str(PUBLISHER_AWS) + os.pathsep + env.get('PATH', '')
    if publish and log.stem == 'retain-upload-record':
        # The receipt calls the S3 shim directly, which reads AWS_* names. The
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
        daily_publish = args.publish and not args.historical
        if daily_publish or args.compare_live:
            grant_diff.prepare(analysis, release, scientific.get('outputs', {}))
        manifest_bytes = (release / 'manifest.json').read_bytes()
        if args.publish:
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
            _, _, _, endpoint = publication_settings()
            step('retain-upload-record', ['aws', 's3api', 'put-object', '--bucket', RECORDS_BUCKET,
                 '--key', receipt_key, '--body', upload_record, '--if-none-match', '*',
                 '--content-md5', b64encode(md5(receipt, usedforsecurity=False).digest()).decode(),
                 '--endpoint-url', endpoint, '--region', 'auto'], publish=True)
            if not args.historical:
                step('latest', [args.release_python, scimap / 'scripts/select_termination_release.py', '--upload-record', upload_record,
                     '--pointer', 'latest-validated', '--apply', '--record', work / 'selection-record.json'], publish=True)
        if daily_publish:
            stage = 'review-request'
            review_stage = {'stage': stage, 'status': 'running'}
            report['stages'].append(review_stage)
            try:
                if os.environ.get('SCIMAP_REVIEW_CARDS_ENABLED') != 'true':
                    review_stage['status'] = 'skipped'
                    report['review_request'] = 'skipped_disabled'
                    note('Skipping Slack review request: SCIMAP_REVIEW_CARDS_ENABLED is not true')
                elif (result := reviews.send(manifest_bytes, record)) is reviews.SUPPRESSED:
                    review_stage['status'] = 'suppressed'
                    report['review_request'] = 'suppressed'
                    report['review_request_reason'] = 'active_release'
                    note('Slack review request suppressed: active_release')
                elif result:
                    review_stage['status'] = 'passed'
                    report['review_request'] = 'sent'
                    note('Slack review request accepted')
                else:
                    raise reviews.ReviewRequestError('Missing production review origin or token')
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
        if alerts.send(webhook, notifications.candidate_failed(stage, release_id)):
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
    p.add_argument('--compare-live', action='store_true',
                   help='Compare against the public selection (automatic for non-historical publishes)')
    p.add_argument('--publish', action='store_true')
    p.add_argument('--historical', action='store_true', help='Never advance latest-validated')
    p.add_argument('--notify', action='store_true')
    return p.parse_args(argv)


def staging_revisions(env, inputs):
    import verify_staging_candidate as gate

    gate.require(env['GITHUB_RUN_ATTEMPT'] == '1' and inputs['target'] == 'staging'
                 and inputs.get('publish', 'false') == inputs.get('historical', 'false') == 'false'
                 and not inputs.get('as_of'))
    revisions = {key: inputs[key] for key in ('maps_sha', 'website_sha')}
    gate.require(set(inputs) <= {*revisions, 'target', 'publish', 'historical', 'as_of'})
    return revisions


def approved_revisions(env, inputs):
    import verify_staging_candidate as gate

    revisions = staging_revisions(env, inputs)
    for name, sha in revisions.items():
        gate.require(re.fullmatch('[0-9a-f]{40}', sha) and sha == env['APPROVED_' + name.upper()])
    return revisions


def staging_inputs(env, inputs):
    import fetch_daily_inputs as sources
    from select_published_termination_release import RECEIPT_PREFIX, TARGETS, aws_s3
    from urllib.request import urlopen

    approved_revisions(env, inputs)
    locked = sources.read_lock(sources.LOCK)
    directory = Path(env['RUNNER_TEMP']) / 'staging-inputs'
    directory.mkdir()
    county = directory / sources.COUNTY_NAME
    aws_s3('get-object', TARGETS['staging'].receipts_bucket, '--key', sources.DEFAULT_KEY, county,
           credential_prefix=RECEIPT_PREFIX, endpoint=TARGETS['staging'].endpoint)
    sources.verify(county, *locked[county.name])
    district = directory / sources.DISTRICT_NAME
    sources.download_osf(sources.OSF_DISTRICT_URL, district, urlopen)
    sources.verify(district, *locked[district.name])


def staging_run(env):
    return f"staging-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"


def staging_handoff(env, inputs, check=lambda label: None):
    import fetch_daily_inputs as sources
    import verify_staging_candidate as gate
    from hashlib import file_digest, sha256
    from staging_tiles import check_tile

    check('identity')
    revisions = approved_revisions(env, inputs)
    run = staging_run(env)
    root = Path(env['RUNNER_TEMP']) / run / 'release'
    gate.require(not root.parent.is_symlink() and not root.is_symlink())
    check('inventory')
    paths = gate.parse(env['PUBLIC_RELEASE_PATHS'])
    gate.require(isinstance(paths, list) and gate.PUBLIC_FILES < set(paths) and len(set(paths)) == len(paths))
    digests = {}
    for path in root.rglob('*'):
        gate.require(not path.is_symlink())
        if path.is_dir():
            continue
        info = path.stat()
        gate.require(path.is_file() and info.st_nlink == 1 and not info.st_mode & 0o111)
        with path.open('rb') as stream:
            header = stream.peek()
            gate.require(not header.startswith((b'#!', b'\x7fELF', b'MZ')) and (not header or header.lstrip()))
            gate.require(path.suffix == '.json' or not header.lstrip().startswith((b'{', b'[')))
            digests[path.relative_to(root)] = file_digest(stream, 'sha256')

    # A tile level is one approved path template, pinned by the digest of its whole tree.
    layers = gate.parse(env['PUBLIC_TILE_LAYERS'])
    gate.require(gate.matches(layers, (gate.NAME, (gate.NAME, (gate.NAME, 'string|number|boolean')))))
    gate.require(layers.keys() == {name.split('/')[1] for name in paths if name.startswith('tiles/')})
    members = {}
    for name in paths:
        tiles = re.fullmatch(r'(tiles/[a-z]+/)\{z\}/\{x\}/\{y\}\.pbf', name)
        gate.require(tiles or name in gate.PUBLIC_FILES)
        pattern = re.escape(tiles[1]) + r'\d+/\d+/\d+\.pbf' if tiles else re.escape(name)
        members[name] = sorted(path for path in digests if re.fullmatch(pattern, path.as_posix()))
    allowed = [Path('manifest.json'), *(path for matched in members.values() for path in matched)]
    gate.require(all(members.values()) and len(allowed) == len(digests) and set(allowed) == set(digests))
    check('manifest-identity')
    raw = gate.checked((root / 'manifest.json').read_bytes(), env['BUILT_MANIFEST_SHA256'])
    manifest = gate.parse(raw)
    gate.require(manifest['as_of'] == env['REQUESTED_CUTOFF'])
    gate.check_code(manifest, revisions)
    check('release-validation')
    report = gate.check_release(manifest, run, lambda name: (root / name).read_bytes())
    check('privacy')
    private = {sources.read_lock(sources.LOCK)[sources.COUNTY_NAME][1], report['report_sha256']}
    gate.require(all(digest.hexdigest() not in private for digest in digests.values()))
    check('comparison')
    gate.comparison(manifest, lambda name: (root / name).read_bytes(), gate.get)
    check('public-json')
    for name in gate.PUBLIC_JSON - {'inputs/scientific-run.json', 'inputs/analysis-files.json',
                                    'tables/grant_review.json', 'tables/grant_changes.json'}:
        gate.check_public_json(name, gate.parse((root / name).read_bytes()))
    pinned = set()

    check('artifacts-and-tiles')
    for entry in gate.artifact_entries(manifest):
        name = entry['path']
        matched = members[name]
        if '{z}' in name:
            tree = sha256()
            for path in matched:
                check_tile((root / path).read_bytes(), layers[path.parts[1]])
                tree.update(Path(*path.parts[2:]).as_posix().encode() + b'\0' + digests[path].digest())
            gate.require(len(matched) == entry['file_count'])
        else:
            tree = digests[matched[0]]
            if 'bytes' in entry:
                gate.require((root / name).stat().st_size == entry['bytes'])
        gate.require(tree.hexdigest() == entry['sha256'])
        pinned.add(name)
    gate.require(pinned == set(paths))
    check('downloads')
    gate.check_downloads(root, manifest, report)
    check('live-selection')
    diff = manifest['grant_diff']
    gate.live_selection(gate.get, diff['baseline_release_id'], diff['baseline_manifest_sha256'])
    check('public-copy')
    ready = root.parent / 'public'
    ready.mkdir()
    for path in allowed:
        destination = ready / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        (root / path).rename(destination)


def staging_publish(env, inputs, fetch):
    """Upload the checked release under releases/ in the staging bucket, manifest last."""
    import verify_staging_candidate as gate
    from concurrent.futures import ThreadPoolExecutor
    from hashlib import sha256
    from publisher_aws.r2_s3api import put_object
    from select_published_termination_release import TARGETS, r2_settings

    approved_revisions(env, inputs)
    target = TARGETS['staging']
    access, secret, endpoint = r2_settings('R2_', target.endpoint, env)
    os.environ.update(AWS_ACCESS_KEY_ID=access, AWS_SECRET_ACCESS_KEY=secret)
    run = staging_run(env)
    root = Path(env['RUNNER_TEMP']) / run / 'public'
    gate.checked((root / 'manifest.json').read_bytes(), env['BUILT_MANIFEST_SHA256'])
    names = sorted(path.relative_to(root).as_posix() for path in root.rglob('*') if path.is_file())
    names.remove('manifest.json')

    def upload(name):
        body = (root / name).read_bytes()
        put_object({'--bucket': target.bucket, '--key': f'releases/{run}/{name}', '--body': str(root / name),
                    '--content-md5': b64encode(md5(body, usedforsecurity=False).digest()).decode(),
                    '--if-none-match': '*', '--endpoint-url': endpoint, '--region': 'auto'}, set(), [])

    def read_back(name):
        digest = sha256((root / name).read_bytes()).hexdigest()
        gate.checked(fetch(f'{gate.STAGING_RELEASES}/{run}/{name}?verify={uuid.uuid4().hex}'), digest)
        return dict(path=name, sha256=digest, matches=True)

    pool = ThreadPoolExecutor(32)
    try:
        list(pool.map(upload, names))
    finally:
        pool.shutdown(cancel_futures=True)
    # R2 checked each tile against its Content-MD5.
    samples = [read_back(name) for name in names if not name.startswith('tiles/')]
    upload('manifest.json')
    manifest = read_back('manifest.json')
    receipt = dict(status='published', release_id=run, public_url=f'{gate.STAGING_RELEASES}/{run}',
                   manifest_sha256=manifest['sha256'], public_samples=samples)
    with (root.parent / 'upload-record.json').open('x') as stream:
        json.dump(receipt, stream)


def staging_record(env, inputs):
    import verify_staging_candidate as gate
    from select_published_termination_release import RECEIPT_PREFIX, TARGETS, aws_s3

    approved_revisions(env, inputs)
    run = staging_run(env)
    path = Path(env['RUNNER_TEMP']) / run / 'upload-record.json'
    raw = path.read_bytes()
    receipt = gate.parse(raw)
    gate.require(receipt['release_id'] == run and receipt['manifest_sha256'] == env['BUILT_MANIFEST_SHA256']
                 and receipt['status'] == 'published' and receipt['public_url'] == f'{gate.STAGING_RELEASES}/{run}')
    target = TARGETS['staging']
    key = upload_record_key(run)
    settings = dict(credential_prefix=RECEIPT_PREFIX, endpoint=target.endpoint)
    aws_s3('put-object', target.receipts_bucket, '--key', key, '--body', path, '--content-type',
           'application/json', '--if-none-match', '*', **settings)
    copy = path.with_suffix('.readback')
    aws_s3('get-object', target.receipts_bucket, '--key', key, copy, **settings)
    gate.require(copy.read_bytes() == raw)


def staging_preview(env, inputs, fetch):
    from hashlib import sha256
    from staging_preview import evidence

    receipt = evidence(env, approved_revisions(env, inputs), staging_run(env), fetch)
    raw = json.dumps(receipt, separators=(',', ':'), allow_nan=False)
    with open(env['GITHUB_OUTPUT'], 'a') as output:
        print(f'evidence={raw}', file=output)
        print(f'digest={sha256(raw.encode()).hexdigest()}', file=output)


def staging_review(env, inputs, fetch, opener=None):
    import verify_staging_candidate as gate

    gate.require(env['SCIMAP_STAGING_REVIEW_CARDS_ENABLED'] == 'true')
    manifest, candidate, deployment, changes = gate.verify(env, approved_revisions(env, inputs), fetch)
    gate.require(candidate['manifest_sha256'] == env['BUILT_MANIFEST_SHA256']
                 and candidate['release_id'] == staging_run(env) and deployment == env['STAGING_DEPLOYMENT'])
    gate.require(reviews.send(manifest, candidate, environ=env, opener=opener, staging_deployment=deployment,
                              staging_changes=changes))


def main():
    staging = {'--staging-inputs': staging_inputs, '--staging-handoff': staging_handoff,
               '--staging-publish': staging_publish, '--staging-record': staging_record,
               '--staging-preview': staging_preview, '--staging-review': staging_review}
    if len(sys.argv) == 2 and sys.argv[1] in staging:
        import verify_staging_candidate as gate
        stage = staging[sys.argv[1]]
        checks = []
        args = (gate.get,) if stage in (staging_publish, staging_preview, staging_review) else ()
        if stage is staging_handoff:
            args = (checks.append,)
        try:
            event = gate.parse(Path(os.environ['GITHUB_EVENT_PATH']).read_bytes())
            stage(os.environ, event['inputs'], *args)
        except Exception:
            label = f' ({checks[-1]})' if checks else ''
            sys.exit(f'{sys.argv[1][2:]} failed{label}. See docs/staging-candidate.md before retrying.')
    else:
        run(parse_args())


if __name__ == '__main__':
    alerts.raise_on_sigterm()
    main()
