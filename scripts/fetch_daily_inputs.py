#!/usr/bin/env python3
"""Fetch the two approved commuter inputs and verify the locked checksums.

home_119_workTR.csv comes from its public OSF URL. county_commute_NIH.csv
comes from a private R2 bucket. This command never reads or writes the public
scimap-data bucket. A missing secret or a checksum mismatch leaves no input
file in place and does not touch release pointers.
"""
import argparse
import csv
import errno
import hashlib
import http.client
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / 'external-inputs.lock.csv'
OSF_DISTRICT_URL = 'https://osf.io/m5kb6/download'
PUBLIC_BUCKET = 'scimap-data'
DEFAULT_BUCKET = 'scimap-private-inputs'
DEFAULT_KEY = 'inputs/county_commute_NIH.csv'
DISTRICT_NAME = 'home_119_workTR.csv'
COUNTY_NAME = 'county_commute_NIH.csv'
OSF_ATTEMPTS = 3
OSF_TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
OSF_HOST_CHARACTERS = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-')
OSF_NETWORK_ERRNOS = frozenset({
    errno.ECONNRESET, errno.ECONNABORTED, errno.ECONNREFUSED, errno.ENETDOWN,
    errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTUNREACH, errno.EHOSTDOWN,
    errno.ETIMEDOUT, errno.EPIPE, errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR,
    errno.ESHUTDOWN,
})


def read_lock(path):
    rows = {}
    with Path(path).open(newline='') as handle:
        for row in csv.DictReader(handle):
            rows[row['Input']] = (int(row['Bytes']), row['SHA256'])
    for name in (DISTRICT_NAME, COUNTY_NAME):
        if name not in rows:
            raise RuntimeError(f'Lock file has no row for {name}')
    return rows


def require_private_credentials():
    missing = [name for name in ('R2_ACCESS_KEY_ID', 'R2_SECRET_ACCESS_KEY', 'R2_ENDPOINT') if not os.environ.get(name, '').strip()]
    if missing:
        raise RuntimeError(
            'Missing private input credentials: ' + ', '.join(missing)
            + '. county_commute_NIH.csv stays in the private bucket and was not fetched. '
            + 'latest-validated and website-release were not changed.'
        )


def sha256(path):
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            size += len(block)
            digest.update(block)
    return size, digest.hexdigest()


def verify(path, expected_bytes, expected_sha):
    size, actual = sha256(path)
    if size != expected_bytes or actual != expected_sha:
        path.unlink(missing_ok=True)
        raise RuntimeError(
            f'Checksum mismatch for {path.name}: expected {expected_bytes} bytes {expected_sha}, '
            f'got {size} bytes {actual}. Pointers were not changed.'
        )


def osf_allowlisted_host(host):
    if not host or any(character not in OSF_HOST_CHARACTERS for character in host):
        return None
    return host


def osf_source_label(url):
    if url == OSF_DISTRICT_URL:
        return url
    host = osf_allowlisted_host(urllib.parse.urlparse(url).hostname)
    if host:
        return f'configured district download (host {host})'
    return 'configured district download'


def osf_error_host(error):
    raw = getattr(error, 'url', None)
    if not isinstance(raw, str) or not raw:
        return None
    return osf_allowlisted_host(urllib.parse.urlparse(raw).hostname)


def osf_network_oserror(error):
    if isinstance(error, (TimeoutError, ConnectionError, ssl.SSLEOFError)):
        return True
    return getattr(error, 'errno', None) in OSF_NETWORK_ERRNOS


def osf_permanent_tls(error):
    if isinstance(error, ssl.SSLCertVerificationError):
        return True
    return isinstance(error, ssl.SSLError) and not isinstance(error, ssl.SSLEOFError)


def osf_transient(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in OSF_TRANSIENT_STATUS
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if osf_permanent_tls(reason):
        return False
    if isinstance(reason, http.client.IncompleteRead):
        return True
    if isinstance(reason, http.client.HTTPException):
        return False
    if isinstance(reason, OSError):
        return osf_network_oserror(reason)
    if isinstance(error, urllib.error.URLError):
        return True
    return False


def osf_failure(url, error, attempts):
    detail = 'timeout or connection error'
    if isinstance(error, urllib.error.HTTPError):
        detail = f'HTTP {int(error.code)}'
    host = osf_error_host(error)
    if host:
        detail = f'{detail} from host {host}'
    label = 'attempt' if attempts == 1 else 'attempts'
    return RuntimeError(
        f'{osf_source_label(url)} failed: {detail} after {attempts} {label}. Pointers were not changed.'
    )


def download_osf(url, dest, opener, sleeper=None, attempts=OSF_ATTEMPTS):
    dest = Path(dest)
    pause = time.sleep if sleeper is None else sleeper
    for attempt in range(1, attempts + 1):
        dest.unlink(missing_ok=True)
        try:
            request = urllib.request.Request(url, headers={'User-Agent': 'scimap-daily-inputs'})
            with opener(request, timeout=300) as response:
                payload = response.read()
            dest.write_bytes(payload)
            return
        except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
            dest.unlink(missing_ok=True)
            close = getattr(error, 'close', None)
            if close is not None:
                close()
            if attempt >= attempts or not osf_transient(error):
                raise osf_failure(url, error, attempt) from None
            pause(attempt)


def download_private(bucket, key, dest, runner):
    if bucket == PUBLIC_BUCKET:
        raise RuntimeError(
            'Refusing to read county_commute_NIH.csv from public bucket scimap-data. '
            'Pointers were not changed.'
        )
    access = os.environ['R2_ACCESS_KEY_ID'].strip()
    secret = os.environ['R2_SECRET_ACCESS_KEY'].strip()
    endpoint = os.environ['R2_ENDPOINT'].strip()
    env = os.environ.copy()
    env['AWS_ACCESS_KEY_ID'] = access
    env['AWS_SECRET_ACCESS_KEY'] = secret
    env['AWS_DEFAULT_REGION'] = 'auto'
    env['AWS_REGION'] = 'auto'
    env['AWS_EC2_METADATA_DISABLED'] = 'true'
    env['AWS_PAGER'] = ''
    env['AWS_CLI_AUTO_PROMPT'] = 'off'
    # A workspace AWS config/region is for real AWS and makes R2 return 400.
    env['AWS_CONFIG_FILE'] = '/dev/null'
    env['AWS_SHARED_CREDENTIALS_FILE'] = '/dev/null'
    env.pop('AWS_SESSION_TOKEN', None)
    env.pop('AWS_PROFILE', None)
    env.pop('AWS_DEFAULT_PROFILE', None)
    # The outfile is last. Flags after it are not accepted by the AWS CLI.
    result = runner(
        ['aws', 's3api', 'get-object', '--bucket', bucket, '--key', key,
         '--endpoint-url', endpoint, '--region', 'auto', '--output', 'json', '--no-cli-pager',
         str(dest)],
        env=env, capture_output=True, text=True,
    )
    if result.returncode:
        dest.unlink(missing_ok=True)
        detail = (result.stderr or '').strip().splitlines()
        tail = detail[-1][:300] if detail else f'exit {result.returncode}'
        raise RuntimeError(f'Private county input missing or unreadable ({tail}). Pointers were not changed.')


def fetch(output, lock_path, bucket, key, url, opener=urllib.request.urlopen, runner=subprocess.run):
    require_private_credentials()
    if bucket == PUBLIC_BUCKET:
        raise RuntimeError(
            'Refusing to read county_commute_NIH.csv from public bucket scimap-data. '
            'Pointers were not changed.'
        )
    locked = read_lock(lock_path)
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    district = output / DISTRICT_NAME
    county = output / COUNTY_NAME
    download_osf(url, district, opener)
    verify(district, *locked[DISTRICT_NAME])
    download_private(bucket, key, county, runner)
    verify(county, *locked[COUNTY_NAME])
    return district, county


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True, help='Directory for the two verified CSV files')
    parser.add_argument('--error-log', help='Write the failure text here for the workflow alert')
    parser.add_argument('--lock', default=LOCK)
    parser.add_argument('--bucket', default=os.environ.get('SCIMAP_PRIVATE_BUCKET', DEFAULT_BUCKET))
    parser.add_argument('--key', default=os.environ.get('SCIMAP_PRIVATE_KEY', DEFAULT_KEY))
    parser.add_argument('--district-url', default=os.environ.get('SCIMAP_OSF_DISTRICT_URL', OSF_DISTRICT_URL))
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        fetch(args.output, args.lock, args.bucket, args.key, args.district_url)
    except Exception as error:
        message = str(error) or type(error).__name__
        if args.error_log:
            Path(args.error_log).write_text(message + '\n')
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
