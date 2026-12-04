#!/usr/bin/env python3
"""Retain one hosted daily attempt's exact diagnostics in restricted R2 records."""
from base64 import b64encode
from hashlib import file_digest, md5
import os
from pathlib import Path
import re
import tarfile
import tempfile

from select_published_termination_release import RECORDS_BUCKET, aws_s3


def retain(temp, repository, run_id, attempt):
    if not re.fullmatch(r'[A-Za-z0-9-]+/[A-Za-z0-9_.-]+', repository) or repository.endswith(('/.', '/..')):
        raise ValueError('Invalid Actions repository name')
    if not all(re.fullmatch(r'[1-9][0-9]*', value) for value in (run_id, attempt)):
        raise ValueError('Invalid Actions run ID or attempt')
    run = f'{run_id}-{attempt}'
    key = f'records/diagnostics/{repository}/{run}.tar.gz'
    work = temp / f'termination-{run}'
    files = {
        **{name: work / name for name in (
            'daily-report.json', 'analysis/run-report.json', 'upload-record.json', 'selection-record.json',
        )},
        **{f'stages/{path.name}': path for path in work.glob('*.log')},
        'candidate.log': temp / f'daily-candidate-{run}.log',
        'inputs.log': temp / f'daily-inputs-{run}.log',
    }
    files = {name: path for name, path in files.items() if path.is_file() and not path.is_symlink()}
    if not files:
        raise RuntimeError('No diagnostics found for the hosted attempt')
    with tempfile.TemporaryDirectory() as scratch:
        archive = Path(scratch) / 'diagnostics.tar.gz'
        with tarfile.open(archive, 'w:gz') as bundle:
            for name, path in files.items():
                bundle.add(path, arcname=name)
        with archive.open('rb') as body:
            digest = file_digest(body, lambda: md5(usedforsecurity=False)).digest()
        checksum = b64encode(digest).decode()
        aws_s3('put-object', RECORDS_BUCKET, '--key', key, '--body', archive,
               '--if-none-match', '*', '--content-md5', checksum, '--content-type', 'application/gzip',
               '--cache-control', 'private, no-store')
    return key


if __name__ == '__main__':
    try:
        key = retain(Path(os.environ['RUNNER_TEMP']), os.environ['GITHUB_REPOSITORY'],
                     os.environ['GITHUB_RUN_ID'], os.environ['GITHUB_RUN_ATTEMPT'])
    except Exception:
        # Storage and filesystem errors are not safe to echo from this public job.
        raise SystemExit('Private diagnostics retention failed. Check runner storage and restricted R2 records access; '
                         'no public fallback was attempted.') from None
    print(f'Retained diagnostics: s3://{RECORDS_BUCKET}/{key}')
