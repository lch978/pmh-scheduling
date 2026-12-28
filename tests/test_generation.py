"""Background scheduling integration tests, using disposable data and no network."""
import json
import os
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from sqlalchemy import text

import test_workspace_api as fixtures
import generation
import generation_cloud as cloud
import generation_mail as mail
import generation_worker as worker
import helper as h


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.WorkspaceApiTests(methodName='runTest')
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.login()
        self.app = self.case.app
        self.client = self.case.client
        self.engine = self.case.engine
        env = patch.dict(os.environ, SCHEDULE_WORKER_MODE='poll',
                         SCHEDULE_SMTP_USERNAME='sender@example.test',
                         SCHEDULE_SMTP_PASSWORD='fake-password', SCHEDULE_PUBLIC_URL='https://example.test')
        env.start()
        self.addCleanup(env.stop)
        smtp = patch('smtplib.SMTP_SSL')
        self.smtp = smtp.start().return_value.__enter__.return_value
        self.addCleanup(smtp.stop)
        self.path = '/api/scheduling/jobs'
        self.payload = self.case.payload(time_limit_seconds=1800, confirmed_empty=True,
                                         preassignments={self.case.first_day: {'1A': 1, '2B': -1}})

    def queue(self):
        response = self.case.post_json(self.path, self.payload)
        self.assertEqual(response.status_code, 202)
        return response.get_json()['job_id']

    def history(self):
        return self.client.get(self.path).get_json()['jobs']

    def recipient(self, address='alice@example.test', action='add'):
        response = self.client.post('/scheduling/recipients', data={
            'email': address, 'action': action, 'csrf_token': self.case.csrf_token,
        })
        self.assertEqual(response.status_code, 302)

    def success(self, **kwargs):
        schedule = {day: {} for day in kwargs['days']}
        schedule[self.case.first_day] = {'1A': 'Primary One'}
        schedule['__report__'] = {
            'summary': {'hard_violations': 0}, 'coverage': {'required': 150, 'filled': 1},
            'fairness_target_status': 'met',
        }
        return schedule, 0

    def test_admin_csrf_and_prior_checks(self):
        public = self.app.test_client()
        for route in (self.path, '/config_max_calls', '/schedule_versions/1/excel'):
            self.assertIn('/admin_login', public.get(route).location)
        for route in (self.path, '/scheduling/recipients', self.path + '/x/cancel'):
            self.assertEqual(self.client.post(route).status_code, 400)
            token = self.case.get_token(public)
            response = public.post(route, json={}, headers={'X-CSRFToken': token})
            self.assertIn('/admin_login', response.location)
        self.assertEqual(self.case.post_json(self.path, self.case.payload()).status_code, 409)
        for invalid in (dict(time_limit_seconds=1801), dict(preassignments={'2027-03-01': {'3': 5}})):
            self.assertEqual(self.case.post_json(self.path, {**self.payload, **invalid}).status_code, 400)
        self.assertEqual(self.history(), [])

    def test_private_list_validates_deduplicates_and_removes_without_changing_call_settings(self):
        self.recipient('Alice@example.test')
        self.recipient()
        for invalid in ['bad@', '@example.test', 'bad@example.test\r\nBcc: two@else.test',
                        'a@b.test,c@d.test', 'a..b@email.test', 'ok@invalid']:
            self.recipient(invalid)
        with self.engine.connect() as db:
            self.assertEqual(mail.recipients(db), ['alice@example.test'])
        self.assertIn(b'alice@example.test', self.client.get('/config_max_calls').data)
        self.assertNotIn(b'alice@example.test', self.client.get('/api/scheduling/context?year=2027&month=2').data)
        self.recipient(action='remove')
        self.assertEqual(self.client.get(self.path).get_json()['recipients'], 0)

    def test_snapshot_draft_and_private_links_survive_web_restart(self):
        self.recipient()
        self.recipient('bob@example.test')
        published = self.case.post_json('/save_schedule_version', self.case.payload(
            schedule={self.case.first_day: {'1A': 2}}, publish=True)).get_json()
        self.case.insert_leave_and_independent_no_call()
        job = self.queue()
        with self.engine.begin() as db:
            db.execute(text('DELETE FROM surgeon_availability'))
        other = fixtures.app_module.create_app()
        with patch('scheduler.solve_schedule_or_tools', side_effect=self.success) as solve:
            self.assertTrue(worker.run_one(other))
            args = solve.call_args.kwargs
            self.assertTrue(args['availability_override'][1])
            self.assertEqual(args['time_limit_seconds'], 1800)
            self.assertEqual(args['preassignments'], self.payload['preassignments'])
            self.assertFalse(worker.run_one(other))
        result, = self.history()
        self.assertEqual(result['id'], job)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['notification'], 'sent')
        self.assertFalse(result['published'])
        self.assertEqual(result['version'], published['version'] + 1)
        self.assertNotIn('inputs', result)
        self.assertNotIn('owner', result)
        with self.engine.connect() as db:
            self.assertIsNone(db.execute(text('SELECT inputs FROM generation_jobs')).scalar_one())
            self.assertEqual(db.execute(text(
                'SELECT id FROM saved_schedule_versions WHERE published')).scalar_one(), published['version_id'])
        mail.notify(job)
        messages = [call.args[0] for call in self.smtp.send_message.call_args_list]
        self.assertEqual([m['To'] for m in messages], ['alice@example.test','bob@example.test'])
        self.assertNotIn('bob@example.test', str(messages[0]))
        for message in messages:
            self.assertNotIn('Primary One', message.get_content())
            self.assertIn('1 of 150', message.get_content())
            self.assertIn(f"version_id={result['version_id']}", message.get_content())
            self.assertIn(f"/schedule_versions/{result['version_id']}/excel", message.get_content())
        url = f"/api/scheduling/context?year=2027&month=2&version_id={result['version_id']}"
        self.assertEqual(self.client.get(url).get_json()['schedule'][self.case.first_day]['1A'], 1)
        excel = f"/schedule_versions/{result['version_id']}/excel"
        self.assertEqual(self.client.get(excel).data[:2], b'PK')
        self.case.post_json('/delete_schedule_version', self.case.payload(version=result['version']))
        self.case.post_json('/save_schedule_version', self.case.payload(schedule={}))
        self.assertIsNone(self.history()[0]['version_id'])
        self.assertEqual(self.client.get(url).status_code, 400)
        self.assertEqual(self.client.get(excel).status_code, 404)

    def test_cancel_queued_running_and_late_result(self):
        for claim in (False, True):
            job_id = self.queue()
            claimed = worker.claim() if claim else None
            path = f'{self.path}/{job_id}/cancel'
            self.assertEqual(self.case.post_json(path, {}).status_code, 200)
            if claimed:
                self.assertFalse(worker.heartbeat(claimed, 'Too late'))
                with self.app.app_context():
                    worker.finish(claimed, schedule={}, summary={})
            self.assertIsNone(worker.claim())
            self.assertEqual(self.case.post_json(path, {}).status_code, 409)
        self.assertEqual([j['status'] for j in self.history()], ['cancelled', 'cancelled'])
        self.assertEqual(self.case.version_count(), 0)
        self.smtp.send_message.assert_not_called()

    def test_cancel_from_another_process_stops_solver(self):
        job_id = self.queue()
        running = threading.Event()
        cancelled = threading.Event()
        def wait_for_cancel(**args):
            running.set()
            if args['cancel_event'].wait(timeout=5):
                cancelled.set()
            return {}, None
        with patch.object(worker, 'POLL_SECONDS', .03), patch(
                'scheduler.solve_schedule_or_tools', side_effect=wait_for_cancel):
            thread = threading.Thread(target=worker.run_one, args=(self.app,))
            thread.start()
            self.assertTrue(running.wait(timeout=3))
            self.case.post_json(f'{self.path}/{job_id}/cancel', {})
            thread.join(timeout=5)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.history()[0]['status'], 'cancelled')
        self.assertEqual(self.case.version_count(), 0)

    def test_expired_lease_cannot_save_a_second_draft(self):
        job_id = self.queue()
        old = worker.claim()
        self.assertIsNone(worker.claim())
        with self.engine.begin() as db:
            db.execute(text('UPDATE generation_jobs SET heartbeat=0'))
        new = worker.claim()
        self.assertEqual(new['id'], job_id)
        self.assertNotEqual(old['owner'], new['owner'])
        with self.app.app_context():
            worker.finish(old, schedule={}, summary={})
            self.assertEqual(self.case.version_count(), 0)
            worker.finish(new, schedule={}, summary={})
            worker.finish(old, schedule={}, summary={})
        self.assertEqual(self.case.version_count(), 1)

    def test_solver_failure_sends_sanitized_email_no_draft(self):
        self.recipient()
        self.queue()
        with patch('scheduler.solve_schedule_or_tools', side_effect=RuntimeError('sensitive details')):
            worker.run_one(self.app)
        result, = self.history()
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.case.version_count(), 0)
        message = self.smtp.send_message.call_args.args[0]
        self.assertIn('failed', message['Subject'])
        self.assertIn('history=1', message.get_content())
        self.assertNotIn('sensitive', str(message) + str(result))

    def test_draft_transaction_rolls_back_before_failure_notification(self):
        self.recipient()
        self.queue()
        def broken_insert(db, *args, **kwargs):
            db.execute(text("INSERT INTO saved_schedule_versions(year,month,version,schedule_data) "
                            "VALUES(2027,2,1,'{}')"))
            raise RuntimeError('partial save')
        with patch('scheduler.solve_schedule_or_tools', side_effect=self.success), patch.object(
                worker, 'insert_version', side_effect=broken_insert):
            worker.run_one(self.app)
        self.assertEqual(self.case.version_count(), 0)
        self.assertEqual(self.history()[0]['status'], 'failed')
        self.smtp.send_message.assert_called_once()

    def test_smtp_failure_does_not_lose_or_duplicate_the_draft(self):
        self.recipient()
        self.queue()
        self.smtp.login.side_effect = RuntimeError('bad-password')
        with patch('scheduler.solve_schedule_or_tools', side_effect=self.success):
            worker.run_one(self.app)
        result, = self.history()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['notification'], 'failed')
        self.assertEqual(self.case.version_count(), 1)
        self.assertNotIn('bad-password', str(result))

    def test_real_solve_and_no_recipients(self):
        self.payload['time_limit_seconds'] = 10
        self.queue()
        self.assertTrue(worker.run_one(self.app))
        result, = self.history()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['notification'], 'no_recipients')
        self.assertEqual(self.case.version_count(), 1)
        self.smtp.send_message.assert_not_called()

    def test_history_paging_and_equal_timestamps(self):
        with self.engine.begin() as db:
            db.execute(text("""
                INSERT INTO generation_jobs(id,year,month,seconds,status,submitted)
                VALUES(:id,2027,2,900,'cancelled',100)
            """), [{'id': f'{i:032x}'} for i in range(25)])
        recent = self.client.get(self.path).get_json()
        self.assertEqual(len(recent['jobs']), 20)
        older = self.client.get(self.path, query_string={'before': recent['more']}).get_json()
        self.assertEqual(len(older['jobs']), 5)
        self.assertIsNone(older['more'])
        self.assertEqual(len({j['id'] for j in recent['jobs'] + older['jobs']}), 25)

    def test_sender_check_does_not_consume_a_job_or_send_mail(self):
        self.queue()
        with patch('sys.argv', ['generation_worker', '--check']), patch('builtins.print'):
            worker.main()
        self.smtp.login.assert_called_once()
        self.smtp.send_message.assert_not_called()
        self.assertEqual(self.history()[0]['status'], 'queued')

    def test_missing_sender_saves_draft_and_reports_email_setup(self):
        self.recipient()
        self.queue()
        with patch.dict(os.environ, SCHEDULE_SMTP_PASSWORD=''), patch(
                'scheduler.solve_schedule_or_tools', side_effect=self.success):
            worker.run_one(self.app)
        self.assertEqual(self.history()[0]['notification'], 'not_configured')
        self.assertEqual(self.case.version_count(), 1)
        self.smtp.send_message.assert_not_called()

    def test_dispatch_failure_visible_and_does_not_orphan_queued_work(self):
        with patch.dict(os.environ, SCHEDULE_WORKER_MODE='tasks'), patch.object(
                generation, 'queue_enabled', return_value=True), patch.object(
                generation, 'dispatch', side_effect=RuntimeError('secret')):
            response = self.case.post_json(self.path, self.payload)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(b'secret', response.data)
        self.assertEqual(self.history()[0]['status'], 'failed')
        self.assertIsNone(worker.claim())

    def test_cloud_tasks_only_carries_an_authenticated_invocation(self):
        with patch.dict(os.environ, SCHEDULE_WORKER_MODE='tasks',
                        SCHEDULE_TASK_QUEUE='projects/test/locations/asia-east1/queues/example',
                        SCHEDULE_RUN_JOB='projects/test/locations/asia-east1/jobs/example',
                        SCHEDULE_TASK_ACCOUNT='dispatch@example.test'), patch.object(cloud, '_google') as call:
            job_id = self.queue()
        url, data = call.call_args.args
        self.assertTrue(url.endswith('/queues/example/tasks'))
        self.assertTrue(data['task']['name'].endswith(job_id))
        req = data['task']['httpRequest']
        self.assertEqual(req['url'], 'https://run.googleapis.com/v2/projects/test/locations/asia-east1/jobs/example:run')
        self.assertEqual(req['oauthToken']['serviceAccountEmail'], 'dispatch@example.test')
        self.assertNotIn('surgeon', json.dumps(data))

    def test_worker_provisioning_only_uses_immutable_image_and_secret_references(self):
        revision = {'containers': [{'image': 'registry/site@sha256:test', 'env': [
            {'name': 'SECRET_KEY', 'value': 'private-setting'},
            {'name': 'DATABASE_URL', 'valueSource': {'secretKeyRef': {'secret': 'db', 'version':'latest'}}},
        ]}], 'serviceAccount': 'existing@example.test'}
        responses = [HTTPError('url', 404, 'absent', {}, None), revision, {'done': True}, {}]
        with patch.dict(os.environ, K_SERVICE='pmh-scheduling-taiwan', K_REVISION='test-rev',
                        SCHEDULE_WORKER_MODE=''), patch.object(cloud, '_metadata', return_value='project'), patch.object(
                            cloud, '_google', side_effect=responses) as call:
            self.queue()
        job = call.call_args_list[2].args[1]
        self.assertNotIn('private-setting', json.dumps(job))
        self.assertEqual(job['template']['template']['timeout'], '2400s')
        self.assertTrue(call.call_args.args[0].endswith(':run'))
