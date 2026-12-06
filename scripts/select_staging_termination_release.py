#!/usr/bin/env python3
"""Execute one approved Slack publish request against the isolated staging pointer."""
import argparse
from contextlib import redirect_stdout
from functools import partial
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.request import ProxyHandler, Request, build_opener

from select_published_termination_release import (
    OPERATIONS_URL_ENV, SLACK_APPROVED_BY, STAGING_EXECUTOR_TOKEN_ENV,
    PublishHandoff, RefuseRedirects, alerts, aws_s3, recorded_status, slack_reason, upload_record_key,
)

BUCKET = 'scimap-staging-selection'
RECEIPTS_BUCKET = 'scimap-staging-receipts'
RECEIPT_ERROR = ('Could not verify the staging release; check the authorized durable receipt, public manifest, '
                 'and R2_STAGING_RECEIPTS_ACCESS_KEY_ID / R2_STAGING_RECEIPTS_SECRET_ACCESS_KEY')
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
    try:
        return aws_s3(operation, BUCKET, *flags, credential_prefix='R2_STAGING_', endpoint=R2_ENDPOINT)
    except (OSError, RuntimeError):
        raise RuntimeError(f'Staging selection storage {operation} failed; check scimap-staging-selection access and '
                           'R2_STAGING_ACCESS_KEY_ID / R2_STAGING_SECRET_ACCESS_KEY') from None


def staging_transport(operation, *args):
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


def staging_prepare(prepare, upload):
    try:
        return prepare(upload)
    except Exception:
        raise RuntimeError(RECEIPT_ERROR) from None


def run(args):
    handoff = PublishHandoff(args.publish_request_id, args.release_id, args.expected_manifest_sha256, {
        OPERATIONS_URL_ENV: OPERATIONS_ORIGIN,
        **{name: os.environ.get(name, '') for name in (
            STAGING_EXECUTOR_TOKEN_ENV, 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')},
    }, token_env=STAGING_EXECUTOR_TOKEN_ENV, log_request=False)
    record = Path(args.output) / 'selection-record.json'
    status = None
    failed = False
    try:
        sys.path.insert(0, str(Path(args.scimap).resolve() / 'scripts'))
        import select_termination_release as selector

        handoff.claim()
        selector.remote = staging_transport
        selector.fetch = partial(staging_fetch, selector.fetch, args.release_id)
        selector.prepare = partial(staging_prepare, selector.prepare)
        with tempfile.TemporaryDirectory() as tmp:
            receipt = Path(tmp) / 'upload-record.json'
            try:
                aws_s3('get-object', RECEIPTS_BUCKET, '--key', upload_record_key(args.release_id), receipt,
                       credential_prefix='R2_STAGING_RECEIPTS_', endpoint=R2_ENDPOINT)
                upload = json.loads(receipt.read_text())
                if (upload['release_id'] != args.release_id
                        or upload['manifest_sha256'] != handoff.manifest_sha256):
                    raise ValueError
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                raise RuntimeError(RECEIPT_ERROR) from None
            record.parent.mkdir(parents=True, exist_ok=False)
            try:
                # The pinned selector's CLI exposes only production choices. Its selection logic takes an explicit namespace.
                with open(os.devnull, 'w') as sink, redirect_stdout(sink):
                    selector.select(argparse.Namespace(upload_record=receipt, pointer=POINTER, remote=REMOTE,
                                                       apply=True, historical=False, approved_by=SLACK_APPROVED_BY,
                                                       reason=slack_reason(args.publish_request_id), record=record))
            except BaseException:
                failed = True
                raise
            finally:
                status = recorded_status(record, None)
                if record.is_file():
                    run_id, attempt = handoff.identity['runId'], handoff.identity['runAttempt']
                    try:
                        staging_s3('put-object', '--key', f'records/selections/{POINTER}/{run_id}-{attempt}.json',
                                   '--body', record, '--content-type', 'application/json', '--if-none-match', '*')
                    except RuntimeError as error:
                        message = f'Could not retain the private staging audit: {error}'
                        if not failed:
                            raise RuntimeError(message) from None
                        print(f'::warning::{message}', file=sys.stderr)
    except BaseException:
        failed = True
        raise
    finally:
        try:
            state = handoff.report(status)
            if not failed and state != 'published':
                raise RuntimeError('Staging publish was not confirmed by scimap-operations')
        except Exception as error:
            print(f'::error::{error}. Do not publish again; reconcile the request with the staging Worker and pointer.',
                  file=sys.stderr)
            if not failed:
                raise


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--event', type=Path, required=True)
    for name in ('scimap', 'output'):
        parser.add_argument(f'--{name}', required=True)
    options = parser.parse_args(argv)
    try:
        inputs = json.loads(options.event.read_text())['inputs']
        fields = {name: inputs[name] for name in ('release_id', 'publish_request_id', 'expected_manifest_sha256')}
    except (OSError, ValueError, KeyError, TypeError):
        parser.error('A readable workflow dispatch event with staging publish inputs is required')
    if not all(isinstance(value, str) and value for value in fields.values()):
        parser.error('Staging publish inputs must be nonempty strings')
    return argparse.Namespace(scimap=options.scimap, output=options.output, **fields)


if __name__ == '__main__':
    alerts.raise_on_sigterm()
    run(parse_args())
