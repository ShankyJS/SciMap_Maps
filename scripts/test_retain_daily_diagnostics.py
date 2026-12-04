from base64 import b64encode
from hashlib import md5
from io import BytesIO
import os
from pathlib import Path
from subprocess import CompletedProcess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from retain_daily_diagnostics import retain
from select_published_termination_release import RECORDS_BUCKET, aws_s3


class DiagnosticsTest(unittest.TestCase):
    def test_write_once_exact_reports_and_restricted_reads(self):
        records = {}
        expected = 'records/diagnostics/scienceimpacts/SciMap_Maps/12345-2.tar.gz'
        sentinel = b'SENTINEL-private-diagnostic-7f3a\n'

        def s3(command, *, capture_output, text, env):
            flags = {name: command[command.index(name) + 1] for name in ('--bucket', '--endpoint-url', '--key')}
            if command[2] == 'put-object':
                flags.update({name: command[command.index(name) + 1] for name in ('--body', '--content-md5', '--if-none-match')})
            self.assertEqual(flags['--bucket'], RECORDS_BUCKET)
            self.assertEqual(flags['--endpoint-url'], 'https://synthetic.invalid')
            key = flags['--key']
            access = env['AWS_ACCESS_KEY_ID']
            if command[2] == 'put-object' and access == 'candidate-writer':
                archive = Path(flags['--body']).read_bytes()
                self.assertEqual(flags['--content-md5'], b64encode(md5(archive, usedforsecurity=False).digest()).decode())
                self.assertEqual(flags['--if-none-match'], '*')
                if key in records:
                    return CompletedProcess(command, 1, '', 'PreconditionFailed')
                records[key] = archive
            elif command[2] == 'get-object' and access == 'authorized-reader':
                Path(command[-1]).write_bytes(records[key])
            else:
                return CompletedProcess(command, 1, '', 'AccessDenied')
            return CompletedProcess(command, 0, '{}', '')

        env = {'R2_ENDPOINT': 'https://synthetic.invalid', 'R2_ACCESS_KEY_ID': 'candidate-writer',
               'R2_SECRET_ACCESS_KEY': 'synthetic-secret'}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, env),
              patch('select_published_termination_release.subprocess.run', s3)):
            temp = Path(tmp)
            for attempt, status in (('2', b'passed'), ('3', b'failed')):
                with self.subTest(status=status):
                    work = temp / f'termination-12345-{attempt}'
                    (work / 'analysis').mkdir(parents=True)
                    (work / 'analysis/raw-input.csv').write_bytes(sentinel)
                    (work / 'daily-report.json').write_bytes(status + b'\n' + sentinel)
                    (work / 'analysis/run-report.json').write_bytes(sentinel + status)
                    (work / 'science.log').write_bytes(sentinel)
                    (temp / f'daily-candidate-12345-{attempt}.log').write_bytes(sentinel)
                    key = retain(temp, 'scienceimpacts/SciMap_Maps', '12345', attempt)
                    self.assertEqual(key, f'records/diagnostics/scienceimpacts/SciMap_Maps/12345-{attempt}.tar.gz')
                    stored = records[key]
                    with tarfile.open(fileobj=BytesIO(stored)) as archive:
                        expected_files = {'daily-report.json': status + b'\n' + sentinel,
                                          'analysis/run-report.json': sentinel + status,
                                          'stages/science.log': sentinel, 'candidate.log': sentinel}
                        self.assertCountEqual(archive.getnames(), expected_files)
                        for name, value in expected_files.items():
                            self.assertEqual(archive.extractfile(name).read(), value)
                    (work / 'science.log').write_text('replacement')
                    with self.assertRaisesRegex(RuntimeError, 'PreconditionFailed'):
                        retain(temp, 'scienceimpacts/SciMap_Maps', '12345', attempt)
                    self.assertEqual(records[key], stored)

            download = temp / 'readback.tar.gz'
            with patch.dict(os.environ, {'R2_ACCESS_KEY_ID': 'unauthorized-reader'}):
                with self.assertRaisesRegex(RuntimeError, 'AccessDenied'):
                    aws_s3('get-object', RECORDS_BUCKET, '--key', expected, download)
                self.assertFalse(download.exists())
            with patch.dict(os.environ, {'R2_ACCESS_KEY_ID': 'authorized-reader'}):
                aws_s3('get-object', RECORDS_BUCKET, '--key', expected, download)
                self.assertEqual(download.read_bytes(), records[expected])

    def test_input_failure_retains_existing_log_and_absent_diagnostics_fail(self):
        with tempfile.TemporaryDirectory() as tmp, patch('retain_daily_diagnostics.aws_s3') as s3:
            temp = Path(tmp)
            with self.assertRaisesRegex(RuntimeError, 'No diagnostics found'):
                retain(temp, 'scienceimpacts/SciMap_Maps', '12345', '2')
            s3.assert_not_called()
            (temp / 'daily-inputs-12345-2.log').write_text('SENTINEL-private-input-failure')

            def check_archive(*command):
                with tarfile.open(command[command.index('--body') + 1]) as archive:
                    self.assertEqual(archive.getnames(), ['inputs.log'])
                    self.assertEqual(archive.extractfile('inputs.log').read(), b'SENTINEL-private-input-failure')

            s3.side_effect = check_archive
            retain(temp, 'scienceimpacts/SciMap_Maps', '12345', '2')
            s3.assert_called_once()
