#!/usr/bin/env python3
"""Execute one approved Slack publish request against the isolated staging pointer."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.request import ProxyHandler, Request, build_opener

from select_published_termination_release import (
    EXECUTOR_TOKEN_ENV, OPERATIONS_URL_ENV, SLACK_APPROVED_BY, STAGING_EXECUTOR_TOKEN_ENV,
    PublishHandoff, RefuseRedirects, alerts, aws_s3, receipt_for, recorded_status, slack_reason,
)

BUCKET = 'scimap-staging-selection'
R2_ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'
OPERATIONS_ORIGIN = 'https://scimap-release-approval-staging.scimap.workers.dev'
POINTER = 'staging-release'
KEY = f'terminations/{POINTER}.json'
REMOTE = f'r2:{BUCKET}'
TARGET = f'{REMOTE}/{KEY}'
PUBLIC_URL = f'https://data-staging.scienceimpacts.org/{KEY}'
PUBLIC_RELEASE_BASE = 'https://data.scienceimpacts.org/terminations'
HEADERS = ('--header-upload', 'Cache-Control: no-cache', '--header-upload', 'Content-Type: application/json')


def staging_s3(operation, *flags):
    return aws_s3(operation, BUCKET, *flags, credential_prefix='R2_STAGING_', endpoint=R2_ENDPOINT)


def staging_transport(claim, operation, *args):
    if operation == 'lsf' and args == (f'{REMOTE}/terminations/', '--max-depth', '1'):
        listing = json.loads(staging_s3('list-objects-v2', '--prefix', KEY))
        return f'{POINTER}.json' if any(obj['Key'] == KEY for obj in listing.get('Contents', [])) else ''
    if operation == 'cat' and args == (TARGET,):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'pointer.json'
            staging_s3('get-object', '--key', KEY, path)
            return path.read_text()
    if operation == 'copyto' and len(args) >= 2:
        source, target, *headers = args
        if target == TARGET and tuple(headers) == HEADERS:
            key, flags = KEY, ('--cache-control', 'no-cache')
        elif not headers and re.fullmatch(f'{REMOTE}/terminations/selections/[0-9a-f]{{32}}\\.json', target):
            key, flags = target.removeprefix(f'{REMOTE}/'), ('--if-none-match', '*')
        else:
            raise ValueError('Unexpected staging selector write')
        claim()
        return staging_s3('put-object', '--key', key, '--body', source, '--content-type', 'application/json', *flags)
    raise ValueError('Unexpected staging selector operation')


def staging_fetch(fetch, release_id, url):
    if url == f'{PUBLIC_RELEASE_BASE}/releases/{release_id}/manifest.json':
        return fetch(url)
    match = re.fullmatch(re.escape(f'{PUBLIC_RELEASE_BASE}/{POINTER}.json?verify=') + r'([0-9a-f]{32})', url)
    if not match:
        raise ValueError('Unexpected staging selector readback URL')
    request = Request(f'{PUBLIC_URL}?verify={match[1]}', headers={'Cache-Control': 'no-cache', 'Accept': 'application/json'})
    with build_opener(ProxyHandler({}), RefuseRedirects()).open(request, timeout=30) as response:
        body = response.read(65537)
    if len(body) > 65536:
        raise RuntimeError('Staging pointer readback exceeds 64 KiB')
    return body


def run(args):
    handoff = PublishHandoff(args.publish_request_id, args.release_id, args.expected_manifest_sha256, {
        OPERATIONS_URL_ENV: OPERATIONS_ORIGIN,
        EXECUTOR_TOKEN_ENV: os.environ.get(STAGING_EXECUTOR_TOKEN_ENV, ''),
        **{name: os.environ.get(name, '') for name in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')},
    })
    record = Path(args.output) / 'selection-record.json'
    status = None
    failed = False
    try:
        sys.path.insert(0, str(Path(args.scimap).resolve() / 'scripts'))
        import select_termination_release as selector

        selector.remote = partial(staging_transport, handoff.claim)
        selector.fetch = partial(staging_fetch, selector.fetch, args.release_id)
        with tempfile.TemporaryDirectory() as tmp:
            receipt = receipt_for(args.release_id, '', Path(tmp), s3=partial(
                aws_s3, credential_prefix='R2_RECEIPTS_', endpoint=R2_ENDPOINT))
            if json.loads(receipt.read_text()).get('manifest_sha256') != handoff.manifest_sha256:
                raise ValueError('The release manifest does not match the approved manifest; nothing was written')
            record.parent.mkdir(parents=True, exist_ok=False)
            try:
                # The pinned selector's CLI exposes only production choices. Its selection logic takes an explicit namespace.
                selector.select(argparse.Namespace(upload_record=receipt, pointer=POINTER, remote=REMOTE,
                                                   apply=True, historical=False, approved_by=SLACK_APPROVED_BY,
                                                   reason=slack_reason(args.publish_request_id), record=record))
            finally:
                status = recorded_status(record, None)
                if record.is_file() and handoff.claim_state == 'granted':
                    run_id, attempt = handoff.identity['runId'], handoff.identity['runAttempt']
                    staging_s3('put-object', '--key', f'records/selections/{POINTER}/{run_id}-{attempt}.json',
                               '--body', record, '--content-type', 'application/json', '--if-none-match', '*')
    except BaseException:
        failed = True
        raise
    finally:
        try:
            state = handoff.report(status)
            if not failed and state != 'published':
                raise RuntimeError(f'Staging publish was not confirmed by scimap-operations ({state})')
        except Exception as error:
            print(f'::error::{error}. Do not publish again; reconcile the staging request from the selection record.',
                  file=sys.stderr)
            if not failed:
                raise


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ('release-id', 'scimap', 'output', 'publish-request-id', 'expected-manifest-sha256'):
        parser.add_argument(f'--{name}', required=True)
    return parser.parse_args(argv)


if __name__ == '__main__':
    alerts.raise_on_sigterm()
    run(parse_args())
