#!/usr/bin/env python3
"""Run the pinned website selector with an upload receipt and an AWS CLI transport.

With --publish-request-id the run carries out one Slack publish request from the
scimap-operations service: it selects only the exact approved manifest, claims
permission before writing (and before private reads in staging), and reports the outcome.
"""
import argparse
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import dataclass
from functools import partial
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
PUBLIC_BASE = 'https://data.scienceimpacts.org/terminations'
OPERATIONS_URL_ENV = 'SCIMAP_OPERATIONS_URL'
EXECUTOR_TOKEN_ENV = 'PUBLISH_EXECUTOR_TOKEN'
RECEIPT_PREFIX = 'R2_RECEIPTS_'
PRODUCTION_ENDPOINT = 'https://17067e7373bbfee2043fe5186d66aeb9.r2.cloudflarestorage.com'
STAGING_ENDPOINT = 'https://06044e3b62abc41231b5a29a84ac7061.r2.cloudflarestorage.com'
STAGING_PUBLIC_BASE = 'https://pub-cab794f486094a0ab3ede3e7ceb28ab4.r2.dev/terminations'
STAGING_RELEASES = STAGING_PUBLIC_BASE.removesuffix('/terminations') + '/releases'
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,80}')
MANIFEST_SHA256 = re.compile(r'[0-9a-f]{64}')
# Written into the public pointer instead of Slack user IDs or free text.
SLACK_APPROVED_BY = 'SCIMaP Slack approval'
CALLBACK_ATTEMPTS = 3
CALLBACK_RETRY_SECONDS = 5


@dataclass(frozen=True)
class Target:
    environment: str
    concurrency: str
    pointers: tuple[str, ...]
    bucket: str
    public_base: str
    receipts_bucket: str
    operations_origin: str = ''
    manual: bool = False
    private_audit: bool = False
    protected_main: bool = False
    claim_before_receipt: bool = False
    endpoint: str | None = None


TARGETS = {
    'production': Target('scimap-candidates', 'termination-release-publication',
                         ('website-release', 'latest-validated'), 'scimap-data', PUBLIC_BASE,
                         RECORDS_BUCKET, manual=True, endpoint=PRODUCTION_ENDPOINT),
    'staging': Target('scimap-staging-publish', 'termination-staging-release-publication',
                      ('staging-release',), 'scimap-staging-selection', STAGING_PUBLIC_BASE,
                      'scimap-staging-receipts', operations_origin='https://scimap-release-approval-staging.scimap.workers.dev',
                      private_audit=True, protected_main=True,
                      claim_before_receipt=True, endpoint=STAGING_ENDPOINT),
}
PRODUCTION = TARGETS['production']
APPROVAL_FIELDS = ('approved_by', 'reason', 'legacy_run_id', 'publish_request_id', 'expected_manifest_sha256')
# Strip these from AWS subprocesses; only gh keeps GH_TOKEN.
PRIVATE_ENV = ('GH_TOKEN', alerts.WEBHOOK_ENV, EXECUTOR_TOKEN_ENV)


def resolve_target(name):
    if name not in TARGETS:
        raise ValueError('Unknown selector target; use production or staging')
    return TARGETS[name]


def read_dispatch(path):
    inputs = json.loads(Path(path).read_text())['inputs']
    return inputs, resolve_target(inputs['target'])


def dispatch_field(inputs, field, target):
    value = inputs.get(field, '')
    if not isinstance(value, str):
        raise ValueError(f'{field} must be a string')
    return value.strip() if target.manual and field in APPROVAL_FIELDS else value


def workflow_config(environ=os.environ):
    """Resolve the dispatch before the workflow can enter a protected environment."""
    inputs, target = read_dispatch(environ['GITHUB_EVENT_PATH'])
    if target.protected_main and (environ['GITHUB_REPOSITORY'], environ['GITHUB_REF']) != (
            'scienceimpacts/SciMap_Maps', 'refs/heads/main'):
        raise ValueError('This selector target requires the upstream main branch')
    slack_publish = bool(dispatch_field(inputs, 'publish_request_id', target))
    legacy_receipt = target.manual and bool(dispatch_field(inputs, 'legacy_run_id', target)) and not slack_publish
    with open(environ['GITHUB_OUTPUT'], 'a') as out:
        for name in ('environment', 'concurrency'):
            print(f'{name}={getattr(target, name)}', file=out)
        print(f'public_audit={str(not target.private_audit).lower()}', file=out)
        print(f'slack_publish={str(slack_publish).lower()}', file=out)
        print(f'legacy_receipt={str(legacy_receipt).lower()}', file=out)


def upload_record_key(release_id, *, error_type=ValueError):
    if not re.fullmatch(r'[A-Za-z0-9._-]+', release_id) or release_id in ('.', '..'):
        raise error_type('Invalid release ID: use the published release folder name')
    return f'records/releases/{release_id}/upload-record.json'


class MissingObject(RuntimeError):
    pass


class PrivateGuidance(RuntimeError):
    """A failure message that names only public settings, safe to print for a private target."""


class PreflightGuidance(RuntimeError):
    """A fixed message for a failure before any Worker call. It needs no reconciliation."""


@contextmanager
def private_guidance(target, message):
    try:
        yield
    except Exception as error:
        if not target.private_audit or isinstance(error, PrivateGuidance):
            raise
        raise PrivateGuidance(message) from None


def receipt_guidance(target):
    return private_guidance(target, f'Could not verify the release; check the authorized durable receipt in '
                                    f'{target.receipts_bucket}, the public manifest, and {RECEIPT_PREFIX}ACCESS_KEY_ID / '
                                    f'{RECEIPT_PREFIX}SECRET_ACCESS_KEY')


def guarded_prepare(prepare, target, upload):
    with receipt_guidance(target):
        release_id = upload['release_id']
        base = f'{STAGING_RELEASES}/{release_id}'
        if not re.fullmatch(r'staging-[1-9][0-9]*-1', release_id) or upload['public_url'] != base:
            raise ValueError('Unexpected staging receipt location')
        # The pinned selector uses its production namespace internally. selector_fetch
        # maps that exact manifest to staging; never persist the internal URL.
        selection = prepare(dict(upload, public_url=f'{PUBLIC_BASE}/releases/{release_id}'))
        return dict(selection, manifest_url=f'{base}/manifest.json')


def r2_settings(credential_prefix, endpoint, environ=os.environ):
    access, secret = (environ.get(credential_prefix + name, '').strip()
                      for name in ('ACCESS_KEY_ID', 'SECRET_ACCESS_KEY'))
    configured_endpoint = environ.get('R2_ENDPOINT', '').strip()
    if not all((access, secret, configured_endpoint)):
        raise RuntimeError(f'{credential_prefix}ACCESS_KEY_ID, {credential_prefix}SECRET_ACCESS_KEY and R2_ENDPOINT are required')
    if endpoint is not None and configured_endpoint != endpoint:
        raise RuntimeError('R2_ENDPOINT does not match the selector target')
    return access, secret, configured_endpoint


def aws_s3(operation, bucket, *flags, credential_prefix='R2_', endpoint=None):
    access, secret, configured_endpoint = r2_settings(credential_prefix, endpoint)
    env = {name: value for name, value in os.environ.items()
           if not name.startswith(('AWS_', 'R2_', 'RCLONE_')) and name not in PRIVATE_ENV}
    env.update(AWS_ACCESS_KEY_ID=access, AWS_SECRET_ACCESS_KEY=secret, AWS_EC2_METADATA_DISABLED='true',
               AWS_CONFIG_FILE='/dev/null', AWS_SHARED_CREDENTIALS_FILE='/dev/null', AWS_MAX_ATTEMPTS='1')
    result = subprocess.run(['aws', 's3api', operation, '--bucket', bucket, '--endpoint-url', configured_endpoint,
                             '--region', 'auto', '--output', 'json', '--no-cli-pager', *map(str, flags)],
                            capture_output=True, text=True, env=env)
    if result.returncode:
        detail = result.stderr.strip()
        if operation == 'get-object' and ('(NoSuchKey)' in detail or '(404)' in detail):
            raise MissingObject(f'{bucket}: object not found')
        raise RuntimeError(f'R2 {operation} on {bucket} failed: {detail or result.returncode}')
    return result.stdout


def receipt_for(release_id, legacy_run_id, scratch, target=PRODUCTION):
    key = upload_record_key(release_id)
    path = scratch / 'upload-record.json'
    try:
        aws_s3('get-object', target.receipts_bucket, '--key', key, path, credential_prefix=RECEIPT_PREFIX,
               endpoint=target.endpoint)
    except MissingObject:
        if not legacy_run_id or not target.manual:
            hint = '; supply legacy_run_id for a pre-existing release' if target.manual else ''
            raise RuntimeError(f'No durable receipt for {release_id}{hint}') from None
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


def selector_transport(operation, *args, target=PRODUCTION):
    """Translate only the pinned selector's allowed operations for this bucket."""
    remote = f'r2:{target.bucket}/'
    keys = {f'terminations/{pointer}.json' for pointer in target.pointers}

    def storage(operation, *flags, route=None):
        bucket, credential_prefix = (target.bucket, 'R2_') if route is None else route
        with private_guidance(target, f'Selection storage {operation} failed; check {bucket} access and '
                                      f'{credential_prefix}ACCESS_KEY_ID / {credential_prefix}SECRET_ACCESS_KEY'):
            return aws_s3(operation, bucket, *flags, credential_prefix=credential_prefix, endpoint=target.endpoint)

    if operation == 'lsf' and args == (f'{remote}terminations/', '--max-depth', '1'):
        flags = ('--prefix', next(iter(keys))) if len(keys) == 1 else ('--prefix', 'terminations/', '--delimiter', '/')
        listing = json.loads(storage('list-objects-v2', *flags))
        return '\n'.join(item['Key'].removeprefix('terminations/') for item in listing.get('Contents', []) if item['Key'] in keys)
    if operation == 'cat' and len(args) == 1 and args[0].startswith(remote) and args[0][len(remote):] in keys:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'pointer.json'
            storage('get-object', '--key', args[0][len(remote):], path)
            return path.read_text()
    if operation == 'copyto' and len(args) >= 2 and args[1].startswith(remote):
        source, destination, *headers = args
        key = destination[len(remote):]
        route = None
        if not headers and re.fullmatch(r'terminations/selections/[0-9a-f]{32}\.json', key):
            flags = ('--if-none-match', '*')
            # The staging selection bucket is public for every key, so its history stays in the private receipt bucket.
            if target.private_audit:
                route = (target.receipts_bucket, RECEIPT_PREFIX)
        elif (headers == ['--header-upload', 'Cache-Control: no-cache', '--header-upload', 'Content-Type: application/json']
              and key in keys):
            flags = ('--cache-control', 'no-cache')
        else:
            raise ValueError('Unexpected selector write')
        # Never retry a pointer PUT whose result may be uncertain.
        return storage('put-object', '--key', key, '--body', source, '--content-type', 'application/json', *flags, route=route)
    raise ValueError(f'Unexpected selector operation: {operation}')


def selector_fetch(target, release_id, pointer, url):
    if url == f'{PUBLIC_BASE}/releases/{release_id}/manifest.json':
        request = Request(f'{STAGING_RELEASES}/{release_id}/manifest.json', headers={
            'Cache-Control': 'no-cache', 'User-Agent': 'scimap-release-selector'})
        with build_opener(ProxyHandler({}), RefuseRedirects()).open(request, timeout=30) as response:
            if response.status != 200:
                raise ValueError('Unexpected staging manifest response')
            return response.read()
    match = re.fullmatch(re.escape(f'{PUBLIC_BASE}/{pointer}.json?verify=') + r'([0-9a-f]{32})', url)
    if not match:
        raise ValueError('Unexpected selector readback URL')
    with private_guidance(target, 'Could not fetch the public pointer after write; check the public readback endpoint'):
        request = Request(f'{target.public_base}/{pointer}.json?verify={match[1]}', headers={
            'Cache-Control': 'no-cache', 'Accept': 'application/json', 'User-Agent': 'scimap-release-selector'})
        with build_opener(ProxyHandler({}), RefuseRedirects()).open(request, timeout=30) as response:
            body = response.read(65537)
        if len(body) > 65536:
            raise RuntimeError('Pointer readback exceeds 64 KiB')
        return body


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
                 *, target=PRODUCTION):
        error_type = PreflightGuidance if target.private_audit else ValueError
        if not REQUEST_ID.fullmatch(request_id):
            raise error_type('publish_request_id is not a valid publish request ID')
        if not MANIFEST_SHA256.fullmatch(manifest_sha256):
            raise error_type('expected_manifest_sha256 must be 64 lowercase hex characters')
        upload_record_key(release_id, error_type=error_type)
        run_id, attempt = environ.get('GITHUB_RUN_ID', ''), environ.get('GITHUB_RUN_ATTEMPT', '')
        if not re.fullmatch(r'[1-9][0-9]{0,19}', run_id) or not re.fullmatch(r'[1-9][0-9]{0,3}', attempt):
            raise error_type('A publish request needs the GitHub run ID and attempt')
        token = environ.get(EXECUTOR_TOKEN_ENV, '').strip()
        if not re.fullmatch(r'[\x21-\x7e]+', token):
            raise error_type(f'A publish request needs {EXECUTOR_TOKEN_ENV}')
        try:
            origin = operations_origin(environ.get(OPERATIONS_URL_ENV, '').strip())
        except ValueError as error:
            raise error_type(str(error)) from None
        if target.operations_origin and origin != target.operations_origin:
            raise error_type(f'{OPERATIONS_URL_ENV} does not match the selector target')
        self.base = f'{origin}/v1/publish-requests/{request_id}'
        self.request_id, self.release_id, self.manifest_sha256 = request_id, release_id, manifest_sha256
        self.identity = {'releaseId': release_id, 'manifestSha256': manifest_sha256, 'runId': run_id, 'runAttempt': attempt}
        self._token = token
        self._open = opener or build_opener(ProxyHandler({}), RefuseRedirects()).open
        self._sleep = sleep
        self._log_request = not target.private_audit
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


def slack_request(args, target, environ=os.environ):
    """Validate a Slack publish request's run. Returns None for every manual run."""
    if args.publish_request_id:
        if not args.apply:
            apply_option = 'dry_run=false' if hasattr(args, 'dispatch_event') else '--apply'
            raise PreflightGuidance(f'A Slack publish request requires {apply_option}; a dry run does not contact the Worker')
        handoff = PublishHandoff(args.publish_request_id, args.release_id, args.expected_manifest_sha256, environ, target=target)
        if not target.manual:
            refuse_unless_slack_publish(args, target)
        try:
            for prefix in ('R2_', RECEIPT_PREFIX):
                r2_settings(prefix, target.endpoint, environ)
        except RuntimeError as error:
            raise PreflightGuidance(str(error)) from None
        return handoff
    if args.expected_manifest_sha256:
        raise ValueError('expected_manifest_sha256 is only for a Slack publish request; leave it empty for manual runs')
    return None


def refuse_unless_slack_publish(args, target):
    error_type = PreflightGuidance if target.private_audit else ValueError
    if args.pointer != target.pointers[0]:
        raise error_type(f'A Slack publish request can only apply {target.pointers[0]}')
    if args.legacy_run_id or args.approved_by or args.reason:
        raise error_type('A Slack publish request takes no legacy_run_id, approved_by or reason')


def recorded_status(record, audit):
    """The selector's last recorded status. A record that exists but cannot be read may hide a write."""
    if record.is_file():
        try:
            return json.loads(record.read_text()).get('status') or 'unconfirmed'
        except (OSError, ValueError, AttributeError):
            return 'unconfirmed'
    return (audit or {}).get('status')


def reconciliation_suffix(target, record, audit_retained):
    """Name the retained staging audit or the production record available for artifact upload."""
    if target.private_audit:
        return ' and the retained private audit' if audit_retained else ''
    return ' and selection-record.json' if record.is_file() else ''


def run(args, webhook=None):
    target = resolve_target(args.target)
    if args.pointer not in target.pointers:
        error_type = PreflightGuidance if target.private_audit else ValueError
        raise error_type('Pointer is not allowed for the selector target')
    if not target.manual and not args.publish_request_id:
        raise PreflightGuidance('This selector target requires a Slack publish request')
    failed = False
    audit_retained = False
    record = Path(args.output) / 'selection-record.json'
    audit = None
    handoff = None
    try:
        handoff = slack_request(args, target)
        if handoff:
            if target.manual:
                refuse_unless_slack_publish(args, target)
            args.approved_by, args.reason = SLACK_APPROVED_BY, slack_reason(args.publish_request_id)
        if args.pointer == target.pointers[0] and not (args.approved_by and args.reason):
            raise ValueError(f'{args.pointer} requires non-empty approved_by and reason')
        if args.legacy_run_id and not re.fullmatch(r'[1-9][0-9]*', args.legacy_run_id):
            raise ValueError('legacy_run_id must be a numeric GitHub Actions run ID')
        sys.path.insert(0, str(Path(args.scimap).resolve() / 'scripts'))
        import select_termination_release as selector

        if handoff and target.claim_before_receipt:
            handoff.claim()

        def transport(operation, *flags):
            if handoff and not target.claim_before_receipt and operation == 'copyto':
                handoff.claim()
            return selector_transport(operation, *flags, target=target)

        with tempfile.TemporaryDirectory() as tmp:
            with receipt_guidance(target):
                receipt = receipt_for(args.release_id, args.legacy_run_id, Path(tmp), target)
                if handoff and json.loads(receipt.read_text()).get('manifest_sha256') != handoff.manifest_sha256:
                    raise ValueError('The release manifest does not match the approved manifest; nothing was written')
            if args.apply:
                record.parent.mkdir(parents=True, exist_ok=False)
                key = f"records/selections/{args.pointer}/{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}.json"
            remote, fetch = selector.remote, selector.fetch
            selector.remote = transport
            if target.public_base != PUBLIC_BASE:
                selector.fetch = partial(selector_fetch, target, args.release_id, args.pointer)
            if target.private_audit:
                prepare = selector.prepare
                selector.prepare = partial(guarded_prepare, prepare, target)
            try:
                # The pinned CLI enumerates only its original pointers; the validated target supplies the namespace.
                with ExitStack() as output:
                    if target.private_audit:
                        sink = output.enter_context(open(os.devnull, 'w'))
                        output.enter_context(redirect_stdout(sink))
                    audit = selector.select(argparse.Namespace(
                        upload_record=receipt, pointer=args.pointer, remote=f'r2:{target.bucket}', apply=args.apply,
                        historical=False, approved_by=args.approved_by, reason=args.reason, record=record))
            except BaseException as error:
                failed = True
                if target.private_audit and type(error) is RuntimeError:
                    message = {
                        'Object-store pointer differs after write': 'Authenticated R2 pointer differs after write',
                        'Public pointer verification failed': 'Public pointer verification failed',
                    }.get(str(error))
                    if message:
                        raise PrivateGuidance(message) from None
                raise
            finally:
                selector.remote, selector.fetch = remote, fetch
                if target.private_audit:
                    selector.prepare = prepare
                if args.apply and record.is_file():
                    try:
                        audit = json.loads(record.read_text())
                    except (OSError, ValueError):
                        if not target.private_audit:
                            raise
                    try:
                        with private_guidance(target, f'Could not retain the private audit in {target.receipts_bucket}; '
                                                      'check the pointer before treating the publish as failed'):
                            aws_s3('put-object', target.receipts_bucket, '--key', key, '--body', record, '--content-type',
                                   'application/json', '--if-none-match', '*', credential_prefix=RECEIPT_PREFIX,
                                   endpoint=target.endpoint)
                        audit_retained = True
                    except Exception:
                        if not target.private_audit or not failed:
                            raise
                        print('::warning::Could not retain the selection audit in R2', file=sys.stderr)
    except BaseException:
        failed = True
        raise
    finally:
        args.audit_retained = audit_retained
        unreported = None
        if handoff:
            try:
                state = handoff.report(recorded_status(record, audit))
                if not failed and state != 'published':
                    raise CallbackError('Publish was not confirmed by scimap-operations')
            except Exception as error:  # keep the run's own failure; never retry the selection itself
                unreported = error
                detail = str(error) if not target.private_audit or isinstance(error, CallbackError) else type(error).__name__
                extra = reconciliation_suffix(target, record, audit_retained)
                print(f'::error::{detail}. Do not publish again; reconcile the request with the Worker and pointer{extra}.',
                      file=sys.stderr)
        sent = not webhook or alerts.send(webhook, notifications.selection_message(
            args.release_id, args.pointer, apply=args.apply, failed=failed, audit=audit,
            publish_unconfirmed=unreported is not None))
        if unreported and not failed:
            raise RuntimeError('Publish result was not recorded by scimap-operations') from unreported
        if not sent and not failed:
            raise RuntimeError('Slack notification failed; check the run record before retrying any selection')


def parse_args(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    dispatch = any(arg.partition('=')[0] == '--dispatch-event' for arg in argv)
    parser = argparse.ArgumentParser(description=None if dispatch else __doc__, allow_abbrev=not dispatch)
    if dispatch:
        parser.add_argument('--dispatch-event', type=Path, required=True)
    else:
        parser.add_argument('--release-id', required=True)
    for name in ('scimap', 'output'):
        parser.add_argument(f'--{name}', required=True)
    if not dispatch:
        parser.add_argument('--pointer', choices=PRODUCTION.pointers, default=PRODUCTION.pointers[0])
        for field in APPROVAL_FIELDS:
            parser.add_argument(f'--{field.replace("_", "-")}', type=str.strip, default='')
        parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    if dispatch:
        # Read dispatch values from the event, not a command line logged by Actions.
        try:
            inputs, target = read_dispatch(args.dispatch_event)
            args.target = inputs['target']
            for field in ('release_id', 'pointer', *APPROVAL_FIELDS):
                setattr(args, field, dispatch_field(inputs, field, target))
            if not target.manual and args.pointer != 'default':
                raise ValueError
            if args.pointer == 'default':
                args.pointer = target.pointers[0]
            if not args.release_id:
                raise ValueError
            dry_run = inputs.get('dry_run')
            args.apply = dry_run is False or dry_run == 'false'
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            parser.error('A readable workflow dispatch event with valid selector inputs is required')
    else:
        args.target = 'production'
    return args


def main():
    alerts.raise_on_sigterm()
    args = parse_args()
    target = resolve_target(args.target)
    try:
        run(args, None if target.private_audit else alerts.webhook_from_env())
    except (Exception, KeyboardInterrupt) as error:
        if isinstance(error, PreflightGuidance):
            raise SystemExit(str(error)) from None
        if not target.private_audit:
            raise
        # The runner is public; exception details can contain private receipts or pointer data.
        detail = str(error) if isinstance(error, (PrivateGuidance, CallbackError)) else 'Private publish failed'
        extra = reconciliation_suffix(target, None, getattr(args, 'audit_retained', False))
        raise SystemExit(f'{detail}. Reconcile the request with the Worker and pointer{extra} before retrying.') from None


if __name__ == '__main__':
    main()
