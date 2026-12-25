"""Version deletion clears exception acceptance in the same transaction."""
import unittest
from sqlalchemy import event, text
import test_workspace_api as fixtures


class ExceptionDeletionTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.WorkspaceApiTests(methodName='runTest')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.login()
        self.case.insert_leave_and_independent_no_call()
        self.payload = self.case.payload(schedule={self.case.first_day: {'1A': 1}})
        report = self.case.post_json('/api/scheduling/validate', self.payload).get_json()
        issue = next(item for item in report['issues'] if item['code'] == 'unavailable')
        self.payload['accepted_exceptions'] = [issue['id']]
        self.saved = self.case.post_json('/save_schedule_version', self.payload).get_json()
        self.key = f'schedule_exceptions_v1_{self.case.year}_{self.case.month}_{self.saved["version"]}'

    def test_delete_removes_only_that_version_acceptance(self):
        second = self.case.post_json('/save_schedule_version', self.payload).get_json()
        second_key = f'schedule_exceptions_v1_{self.case.year}_{self.case.month}_{second["version"]}'
        response = self.case.post_json('/delete_schedule_version', self.case.payload(version=self.saved['version']))
        self.assertEqual(response.status_code, 200)
        with self.case.engine.connect() as connection:
            self.assertIsNone(connection.execute(text('SELECT value FROM global_config WHERE key=:key'), {'key': self.key}).scalar())
            self.assertIsNotNone(connection.execute(text('SELECT value FROM global_config WHERE key=:key'), {'key': second_key}).scalar())
        self.assertEqual(self.case.version_count(), 1)
        loaded = self.case.client.get(f'/load_schedule_version?year={self.case.year}&month={self.case.month}&version={second["version"]}').get_json()
        self.assertEqual(loaded['accepted_exceptions'], self.payload['accepted_exceptions'])

    def test_acceptance_delete_failure_rolls_back_version_delete(self):
        def fail_cleanup(connection, cursor, statement, parameters, context, executemany):
            if statement.startswith('DELETE FROM global_config'):
                raise RuntimeError('Synthetic cleanup failure')
        event.listen(self.case.engine, 'before_cursor_execute', fail_cleanup)
        try:
            with self.assertRaisesRegex(RuntimeError, 'Synthetic cleanup failure'):
                self.case.post_json('/delete_schedule_version', self.case.payload(version=self.saved['version']))
        finally:
            event.remove(self.case.engine, 'before_cursor_execute', fail_cleanup)
        self.assertEqual(self.case.version_count(), 1)

    def test_published_version_is_protected_even_if_page_still_shows_a_draft(self):
        target = self.case.payload(version=self.saved["version"], version_id=self.saved["version_id"])
        self.assertEqual(self.case.post_json('/publish_schedule_version', target).status_code, 200)
        result = self.case.post_json('/delete_schedule_version', target)
        self.assertEqual(result.status_code, 409)
        self.assertTrue(self.case.load_exception_version(target['version'])['published'])
        self.assertEqual(self.case.version_count(), 1)

    def test_stale_delete_cannot_target_a_reused_version_number(self):
        target = self.case.payload(version=self.saved['version'], version_id=self.saved['version_id'])
        self.assertEqual(self.case.post_json('/delete_schedule_version', target).status_code, 200)
        replacement = self.case.post_json('/save_schedule_version', self.payload).get_json()
        self.assertEqual(replacement['version'], target['version'])
        self.assertNotEqual(replacement['version_id'], target['version_id'])
        self.assertEqual(self.case.post_json('/delete_schedule_version', target).status_code, 409)
        stale_edit = dict(self.payload, overwrite_version=target['version'], overwrite_id=target['version_id'])
        self.assertEqual(self.case.post_json('/save_schedule_version', stale_edit).status_code, 409)
        self.assertEqual(self.case.version_count(), 1)
        with self.case.engine.connect() as connection:
            self.assertIsNotNone(connection.execute(text('SELECT value FROM global_config WHERE key=:key'), {'key': self.key}).scalar())

    def test_draft_cannot_replace_published_version_and_former_publication_can_be_deleted(self):
        target = self.case.payload(version=self.saved['version'], version_id=self.saved['version_id'])
        self.assertEqual(self.case.post_json('/publish_schedule_version', target).status_code, 200)
        edit = dict(self.payload, overwrite_version=target['version'], publish=False)
        self.assertEqual(self.case.post_json('/save_schedule_version', edit).status_code, 409)
        self.assertTrue(self.case.load_exception_version(target['version'])['published'])
        new = self.case.post_json('/save_schedule_version', dict(self.payload, publish=True)).get_json()
        self.assertEqual(self.case.post_json('/delete_schedule_version', target).status_code, 200)
        self.assertTrue(self.case.load_exception_version(new['version'])['published'])


if __name__ == '__main__':
    unittest.main()
