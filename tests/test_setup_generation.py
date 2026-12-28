"""Cloud Shell setup regression tests. All gcloud commands here are simulated."""
import json
from subprocess import CompletedProcess
import unittest
from unittest.mock import patch

from scripts import setup_generation as setup


class SetupGenerationTests(unittest.TestCase):
    def setUp(self):
        self.lookup = ('run', 'jobs', 'describe', setup.JOB, setup.REGION_FLAG, '--format=json')
        self.absent = f'ERROR: (gcloud.run.jobs.describe) Cannot find job [{setup.JOB}].'

    def test_missing_worker_is_expected_only_for_optional_lookup(self):
        result = CompletedProcess([], 1, '', self.absent)
        with patch.object(setup.subprocess, 'run', return_value=result):
            self.assertEqual(setup.gcloud(*self.lookup, optional=True), '')
            with self.assertRaisesRegex(SystemExit, 'NOT_FOUND'):
                setup.gcloud(*self.lookup)

    def test_unknown_and_permission_errors_do_not_allow_creation_or_expose_details(self):
        for stderr, code in (
            ('PERMISSION_DENIED: Permission denied (or resource not found)', 'PERMISSION_DENIED'),
            ('You do not currently have an active account selected.', 'UNAUTHENTICATED'),
            ('Cannot find job [different-name].', 'CLI_ERROR'),
            ('Unexpected CLI output', 'CLI_ERROR'),
        ):
            result = CompletedProcess([], 1, '', stderr + ' private-detail')
            with self.subTest(code=code), patch.object(setup.subprocess, 'run', return_value=result):
                with self.assertRaisesRegex(SystemExit, code) as error:
                    setup.gcloud(*self.lookup, optional=True)
                self.assertNotIn('private-detail', str(error.exception))

    def test_first_setup_reaches_sender_prompt_and_preserves_unrelated_jobs(self):
        service = {'status': {'latestReadyRevisionName': 'test-revision'},
                   'spec': {'template': {'spec': {'containers': [{}]}}}}
        for worker, expected in (
            (CompletedProcess([], 1, '', self.absent), 'sender prompt'),
            (CompletedProcess([], 0, '{"metadata":{"labels":{"component":"pmh-generation"}}}', ''),
             'sender prompt'),
            (CompletedProcess([], 0, '{"metadata":{"labels":{}}}', ''), 'unrelated job'),
        ):
            replies = [CompletedProcess([], 0, json.dumps(service), ''),
                       CompletedProcess([], 0, 'test/example@sha256:abc', ''), worker]
            with self.subTest(expected=expected), patch.object(setup.sys.stdin, 'isatty', return_value=True), \
                    patch.object(setup.subprocess, 'run', side_effect=replies) as cli, \
                    patch('builtins.input', side_effect=SystemExit('sender prompt')), patch('builtins.print'):
                with self.assertRaisesRegex(SystemExit, expected):
                    setup.main()
                self.assertEqual(cli.call_count, 3)
                self.assertTrue(all('describe' in call.args[0] for call in cli.call_args_list))
