#!/usr/bin/env python3
"""Run the pinned website selector with an upload receipt and an AWS CLI transport.

With --publish-request-id the run carries out one Slack publish request from the
scimap-operations service: it selects only the exact approved manifest, asks that
service for permission immediately before its first write, and reports the outcome.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import alerts
import termination_notifications as notifications

RECORDS_BUCKET = 'scimap-private-inputs'
PUBLIC_BUCKET = 'scimap-data'
POINTERS = ('website-release', 'latest-validated')
OPERATIONS_URL_ENV = 'SCIMAP_OPERATIONS_URL'
EXECUTOR_TOKEN_ENV = 'PUBLISH_EXECUTOR_TOKEN'
# Credentials no child process needs: the AWS CLI and gh only get their own.
STAGING_EXECUTOR_TOKEN_ENV = 'STAGING_PUBLISH_EXECUTOR_TOKEN'
PRIVATE_ENV = ('GH_TOKEN', alerts.WEBHOOK_ENV, EXECUTOR_TOKEN_ENV, STAGING_EXECUTOR_TOKEN_ENV)
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,80}')
MANIFEST_SHA256 = re.compile(r'[0-9a-f]{64}')
# Written into the public pointer instead of Slack user IDs or free text.
SLACK_APPROVED_BY = 'SCIMaP Slack approval'
CALLBACK_ATTEMPTS = 3
CALLBACK_RETRY_SECONDS = 5


def upload_record_key(release_id):
    if not re.fullmatch(r'[A-Za-z0-9._-]+', release_id) or release_id in ('.', '..'):
        raise ValueError('Invalid release ID: use the published release folder name')
    return f'records/releases/{release_id}/upload-record.json'


class MissingObject(RuntimeError):
    pass


def aws_s3(operation, bucket, *flags, credential_prefix='R2_', endpoint=None):
    access, secret = (os.environ.get(credential_prefix + name, '').strip()
                      for name in ('ACCESS_KEY_ID', 'SECRET_ACCESS_KEY'))
    endpoint_name = 'R2_ENDPOINT' if endpoint is None else 'an R2 endpoint'
    endpoint = os.environ.get('R2_ENDPOINT', '').strip() if endpoint is None else endpoint
    if not all((access, secret, endpoint)):
        raise RuntimeError(f'{credential_prefix}ACCESS_KEY_ID, {credential_prefix}SECRET_ACCESS_KEY and {endpoint_name} are required')
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(('AWS_', 'R2_', 'RCLONE_')) and name not in PRIVATE_ENV}
    env.update(AWS_ACCESS_KEY_ID=access, AWS_SECRET_ACCESS_KEY=secret, AWS_EC2_METADATA_DISABLED='true',
               AWS_CONFIG_FILE='/dev/null', AWS_SHARED_CREDENTIALS_FILE='/dev/null', AWS_MAX_ATTEMPTS='1')
    result = subprocess.run(['aws', 's3api', operation, '--bucket', bucket, '--endpoint-url', endpoint,
                             '--region', 'auto', '--output', 'json', '--no-cli-pager', *map(str, flags)],
                            capture_output=True, text=True, env=env)
    if result.returncode:
        detail = result.stderr.strip()
        if operation == 'get-object' and ('(NoSuchKey)' in detail or '(404)' in detail):
            raise MissingObject(f'{bucket}: object not found')
        raise RuntimeError(f'R2 {operation} on {bucket} failed: {detail or result.returncode}')
    return result.stdout


def receipt_for(release_id, legacy_run_id, scratch):
    key = upload_record_key(release_id)
    path = scratch / 'upload-record.json'
    try:
        aws_s3('get-object', RECORDS_BUCKET, '--key', key, path)
    except MissingObject:
        if not legacy_run_id:
            raise RuntimeError(f'No durable receipt for {release_id}; supply legacy_run_id for a pre-existing release') from None
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(('AWS_', 'R2_', 'RCLONE_')) and name not in PRIVATE_ENV[1:]}
        subprocess.run(['gh', 'run', 'download', legacy_run_id, '--repo', os.environ['GITHUB_REPOSITORY'],
                        '--pattern', f'termination-{legacy_run_id}-*', '--dir', str(scratch / 'legacy')],
                       env=env, check=True)
        matches = [item for item in (scratch / 'legacy').rglob('upload-record.json')
                   if json.loads(item.read_text()).get('release_id') == release_id]
        if len(matches) != 1:
            raise RuntimeError(f'Expected one receipt for {release_id} in run {legacy_run_id}; found {len(matches)}')
        path = matches[0]
    if json.loads(path.read_text()).get('release_id') != release_id:
        raise ValueError('Upload receipt release ID does not match the requested release')
    return path


def object_key(remote_path):
    prefix = f'r2:{PUBLIC_BUCKET}/terminations/'
    if not remote_path.startswith(prefix):
        raise ValueError('Unexpected selector destination')
    return remote_path.removeprefix(f'r2:{PUBLIC_BUCKET}/')


def selector_transport(operation, *args):
    """Translate the pinned selector's transport calls without changing its selection logic."""
    if operation == 'lsf' and tuple(args[1:]) == ('--max-depth', '1'):
        prefix = object_key(args[0])
        listing = json.loads(aws_s3('list-objects-v2', PUBLIC_BUCKET, '--prefix', prefix, '--delimiter', '/'))
        return '\n'.join(item['Key'].removeprefix(prefix) for item in listing.get('Contents', []))
    if operation == 'cat' and len(args) == 1:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'pointer.json'
            aws_s3('get-object', PUBLIC_BUCKET, '--key', object_key(args[0]), path)
            return path.read_text()
    if operation == 'copyto':
        source, target, *headers = args
        key = object_key(target)
        if not headers and re.fullmatch(r'terminations/selections/[0-9a-f]{32}\.json', key):
            flags = ('--if-none-match', '*')
        elif (headers == ['--header-upload', 'Cache-Control: no-cache', '--header-upload', 'Content-Type: application/json']
              and key in {f'terminations/{pointer}.json' for pointer in POINTERS}):
            flags = ('--cache-control', 'no-cache')
        else:
            raise ValueError('Unexpected selector write')
        # Never retry a pointer PUT whose result may be uncertain.
        return aws_s3('put-object', PUBLIC_BUCKET, '--key', key, '--body', source, '--content-type', 'application/json', *flags)
    raise ValueError(f'Unexpected selector operation: {operation}')


def slack_reason(request_id):
    return f'scimap-operations publish request {request_id}'


def operations_origin(value):
    """Only a bare HTTPS origin is accepted, so the executor token cannot be sent elsewhere."""
    try:
        parts = urlsplit(value) if re.fullmatch(r'[\x21-\x7e]+', value) else None
        port = parts and parts.port
    except ValueError:
        parts = port = None
    if (not parts or parts.scheme != 'https' or not parts.hostname or parts.username is not None
            or parts.password is not None or port is not None or parts.path not in ('', '/')
            or parts.query or parts.fragment or not re.fullmatch(r'[a-z0-9.-]+', parts.hostname)
            or value.endswith(('?', '#'))):
        raise ValueError(f'{OPERATIONS_URL_ENV} must be an https:// origin with no path, port, query or credentials')
    return f'https://{parts.hostname}'


class RefuseRedirects(HTTPRedirectHandler):
    """A redirect is an error: the bearer token and report never follow it."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CallbackError(RuntimeError):
    pass


class PublishHandoff:
    """One Slack publish request's execution claim and result report to scimap-operations."""

    def __init__(self, request_id, release_id, manifest_sha256, environ=os.environ, opener=None, sleep=time.sleep,
                 *, token_env=EXECUTOR_TOKEN_ENV, log_request=True):
        if not REQUEST_ID.fullmatch(request_id):
            raise ValueError('publish_request_id is not a valid publish request ID')
        if not MANIFEST_SHA256.fullmatch(manifest_sha256):
            raise ValueError('expected_manifest_sha256 must be 64 lowercase hex characters')
        upload_record_key(release_id)
        run_id, attempt = environ.get('GITHUB_RUN_ID', ''), environ.get('GITHUB_RUN_ATTEMPT', '')
        if not re.fullmatch(r'[1-9][0-9]{0,19}', run_id) or not re.fullmatch(r'[1-9][0-9]{0,3}', attempt):
            raise ValueError('A publish request needs the GitHub run ID and attempt')
        token = environ.get(token_env, '').strip()
        if not re.fullmatch(r'[\x21-\x7e]+', token):
            raise ValueError(f'A publish request needs {token_env}')
        self.base = f'{operations_origin(environ.get(OPERATIONS_URL_ENV, "").strip())}/v1/publish-requests/{request_id}'
        self.request_id, self.release_id, self.manifest_sha256 = request_id, release_id, manifest_sha256
        self.identity = {'releaseId': release_id, 'manifestSha256': manifest_sha256, 'runId': run_id, 'runAttempt': attempt}
        self._token = token
        self._open = opener or build_opener(ProxyHandler({}), RefuseRedirects()).open
        self._sleep = sleep
        self._log_request = log_request
        self.claim_state = 'unclaimed'

    def __repr__(self):
        return f'PublishHandoff({self.request_id!r})' if self._log_request else 'PublishHandoff()'

    def post(self, call, body, retry_statuses=()):
        """POST once, repeating only when no response arrived (or a listed status) for this idempotent call."""
        request = Request(f'{self.base}/{call}', data=json.dumps(body).encode(), method='POST', headers={
            'Authorization': f'Bearer {self._token}', 'Content-Type': 'application/json',
            'Accept': 'application/json', 'User-Agent': 'scimap-release-selector'})
        for attempt in range(1, CALLBACK_ATTEMPTS + 1):
            try:
                with self._open(request, timeout=30) as response:
                    status = response.status
                    raw = response.read(65537) if self._log_request or status == 200 else b''
            except HTTPError as error:
                status = error.code
                raw = error.read(65537) if self._log_request and error.fp else b''
                error.close()
            except OSError as error:  # timeouts, refused connections, TLS and DNS failures
                if attempt == CALLBACK_ATTEMPTS:
                    raise CallbackError(f'scimap-operations {call}: no response ({type(error).__name__})') from None
                self._sleep(CALLBACK_RETRY_SECONDS * attempt)
                continue
            if status in retry_statuses and attempt < CALLBACK_ATTEMPTS:
                self._sleep(CALLBACK_RETRY_SECONDS * attempt)
                continue
            try:
                payload = json.loads(raw) if len(raw) <= 65536 else None
            except ValueError:
                payload = None
            return status, payload if isinstance(payload, dict) else None

    @staticmethod
    def code(status, payload):
        error = (payload or {}).get('error')
        return f'HTTP {status} {error}' if isinstance(error, str) and re.fullmatch(r'[a-z_]{1,64}', error) else f'HTTP {status}'

    def claim(self):
        """Ask for permission to write. Only an exact 200 grant for this request lets the selector write."""
        if self.claim_state == 'granted':
            return
        if self.claim_state != 'unclaimed':
            raise CallbackError('Publish request was not granted; nothing may be written')
        self.claim_state = 'refused'
        status, payload = self.post('execution', self.identity)
        expected = {'id': self.request_id, 'releaseId': self.release_id, 'manifestSha256': self.manifest_sha256}
        if status != 200:
            raise CallbackError(f'scimap-operations refused the publish request ({self.code(status, payload)}); nothing was written')
        if (not payload or payload.get('authorized') is not True or payload.get('request') != expected
                or payload.get('approvedBy', SLACK_APPROVED_BY) != SLACK_APPROVED_BY
                or payload.get('reason', slack_reason(self.request_id)) != slack_reason(self.request_id)):
            raise CallbackError('scimap-operations returned an unexpected grant; nothing was written')
        self.claim_state = 'granted'
        if self._log_request:
            print(f'scimap-operations granted publish request {self.request_id} to this run attempt')
        else:
            print('scimap-operations granted the publish request')

    def transport(self, operation, *args):
        """The selector's transport, with the claim placed immediately before its first write."""
        if operation == 'copyto':
            self.claim()
        return selector_transport(operation, *args)

    def report(self, status):
        """Report this run's outcome from the selector's own audit status."""
        outcome = {'selected': 'selected', 'write_started': 'unconfirmed', 'unconfirmed': 'unconfirmed'}.get(
            status, 'failed_before_write')
        # 503 means the service could not read the public pointer back yet; the same report may be repeated.
        code, payload = self.post('result', {**self.identity, 'outcome': outcome}, retry_statuses=(502, 503, 504))
        if code != 200:
            kind = outcome if self._log_request else 'publish'
            raise CallbackError(f'scimap-operations did not record the {kind} result ({self.code(code, payload)})')
        state = (payload or {}).get('state')
        state = state if isinstance(state, str) and re.fullmatch(r'[a-z_]{1,32}', state) else 'unknown'
        if self._log_request:
            print(f'Reported {outcome} for publish request {self.request_id}; scimap-operations recorded {state}')
        else:
            print('scimap-operations acknowledged the publish result')
        return state


def slack_request(args, environ=os.environ):
    """Validate a Slack publish request's run. Returns None for every manual run."""
    if args.publish_request_id:
        return PublishHandoff(args.publish_request_id, args.release_id, args.expected_manifest_sha256, environ)
    if args.expected_manifest_sha256:
        raise ValueError('expected_manifest_sha256 is only for a Slack publish request; leave it empty for manual runs')
    return None


def refuse_unless_slack_publish(args):
    if args.pointer != 'website-release' or not args.apply:
        raise ValueError('A Slack publish request can only apply website-release')
    if args.legacy_run_id or args.approved_by or args.reason:
        raise ValueError('A Slack publish request takes no legacy_run_id, approved_by or reason')


def recorded_status(record, audit):
    """The selector's last recorded status. A record that exists but cannot be read may hide a write."""
    if record.is_file():
        try:
            return json.loads(record.read_text()).get('status') or 'unconfirmed'
        except (OSError, ValueError, AttributeError):
            return 'unconfirmed'
    return (audit or {}).get('status')


def run(args, webhook):
    failed = False
    record = Path(args.output) / 'selection-record.json'
    audit = None
    handoff = None
    try:
        handoff = slack_request(args)
        if handoff:
            refuse_unless_slack_publish(args)
            args.approved_by, args.reason = SLACK_APPROVED_BY, slack_reason(args.publish_request_id)
        if args.pointer == 'website-release' and not (args.approved_by and args.reason):
            raise ValueError('website-release requires non-empty approved_by and reason')
        if args.legacy_run_id and not re.fullmatch(r'[1-9][0-9]*', args.legacy_run_id):
            raise ValueError('legacy_run_id must be a numeric GitHub Actions run ID')
        sys.path.insert(0, str(Path(args.scimap).resolve() / 'scripts'))
        import select_termination_release as selector

        selector.remote = handoff.transport if handoff else selector_transport
        with tempfile.TemporaryDirectory() as tmp:
            receipt = receipt_for(args.release_id, args.legacy_run_id, Path(tmp))
            if handoff and json.loads(receipt.read_text()).get('manifest_sha256') != handoff.manifest_sha256:
                raise ValueError('The release manifest does not match the approved manifest; nothing was written')
            flags = [f'--upload-record={receipt}', f'--pointer={args.pointer}',
                     f'--approved-by={args.approved_by}', f'--reason={args.reason}']
            if args.apply:
                record.parent.mkdir(parents=True, exist_ok=False)
                key = f"records/selections/{args.pointer}/{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}.json"
                flags.extend(['--apply', f'--record={record}'])
            try:
                # Apply includes the pinned selector's full object-store and public readback checks.
                audit = selector.select(selector.parse_args(flags))
            finally:
                if args.apply and record.is_file():
                    audit = json.loads(record.read_text())
                    aws_s3('put-object', RECORDS_BUCKET, '--key', key, '--body', record,
                           '--content-type', 'application/json', '--if-none-match', '*')
    except BaseException:
        failed = True
        raise
    finally:
        unreported = None
        if handoff:
            try:
                handoff.report(recorded_status(record, audit))
            except Exception as error:  # keep the run's own failure; never retry the selection itself
                unreported = error
                print(f'::error::{error}. Do not publish again; reconcile the request from the selection record.',
                      file=sys.stderr)
        sent = alerts.send(webhook, notifications.selection_message(
            args.release_id, args.pointer, apply=args.apply, failed=failed or unreported is not None, audit=audit))
        if unreported and not failed:
            raise RuntimeError('Publish result was not recorded by scimap-operations') from unreported
        if not sent and not failed:
            raise RuntimeError('Slack notification failed; check the run record before retrying any selection')


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('release-id', 'scimap', 'output'):
        parser.add_argument(f'--{name}', required=True)
    parser.add_argument('--pointer', choices=POINTERS, default='website-release')
    for name in ('approved-by', 'reason', 'legacy-run-id', 'publish-request-id', 'expected-manifest-sha256'):
        parser.add_argument(f'--{name}', default='', type=str.strip)
    parser.add_argument('--apply', action='store_true')
    return parser.parse_args(argv)


if __name__ == '__main__':
    alerts.raise_on_sigterm()
    run(parse_args(), alerts.webhook_from_env())
