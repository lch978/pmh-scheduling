"""HTTP integration tests using synthetic surgeons and disposable SQLite only."""

import contextlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from flask import template_rendered
from sqlalchemy import create_engine, event, text


# Set the database explicitly before importing modules that load .env/create ENGINE.
# No connection to the configured Supabase database is needed by these tests.
with patch.dict(os.environ, {"DATABASE_URL": "sqlite:///:memory:"}):
    import app as app_module
    import helper
    import scheduling_workspace


class WorkspaceApiTests(unittest.TestCase):
    year = 2027
    month = 2
    first_day = "2027-02-01"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pmh-workspace-test-")
        self.addCleanup(directory.cleanup)
        database_path = Path(directory.name) / "test.db"
        self.database_url = "sqlite:///" + str(database_path)
        self.engine = create_engine(self.database_url)
        self.addCleanup(self.engine.dispose)
        for module in (helper, app_module):
            patcher = patch.object(module, "ENGINE", self.engine)
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ, {
            "DATABASE_URL": self.database_url,
            "SECRET_KEY": "synthetic-workspace-test-secret",
            "BASIC_AUTH_USERNAME": "test-admin",
            "BASIC_AUTH_PASSWORD": "synthetic-admin-password",
            "FLASK_ENV": "development",
            "PMH_LOCAL_TEST": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.app = app_module.create_app(initialize_db=True)
        self.app.config.update(TESTING=True, WTF_CSRF_ENABLED=True)
        self.client = self.app.test_client()
        self.csrf_token = None
        surgeons = [
            (1, "Primary One", "1A,1B", "Team 1"),
            (2, "Primary Two", "1A,1B", "Team 2"),
            (3, "Supervised Two", "2A", "Team 3"),
            (4, "Supervisor Two", "2B", "Team 4"),
            (5, "Third Caller", "3", "Team 2"),
            (6, "Fourth Caller", "4", "Team 3"),
            (7, "Urology Caller", "Urology", "Urology"),
        ]
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeons (id,name,call_levels,team,nlth,manual_less_calls_credit,manual_more_calls_credit) "
                "VALUES (:id,:name,:levels,:team,0,0,0)"),
                [{"id": sid, "name": name, "levels": levels, "team": team}
                 for sid, name, levels, team in surgeons])

    def get_token(self, client=None):
        client = client or self.client
        response = client.get("/admin_login")
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(match, "Login form must expose a CSRF token.")
        return match.group(1)

    def login(self):
        self.csrf_token = self.get_token()
        response = self.client.post("/admin_login", data={
            "username": "test-admin", "password": "synthetic-admin-password",
            "csrf_token": self.csrf_token,
        })
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            self.assertTrue(session.get("is_admin_logged_in"))

    def post_json(self, route, payload):
        return self.client.post(route, json=payload, headers={"X-CSRFToken": self.csrf_token})

    def stream_solve(self, **fields):
        return self.client.post("/start_solve", json=self.payload(**fields), headers={
            "X-CSRFToken": self.csrf_token, "Accept": "application/x-ndjson",
        }, buffered=False)

    def payload(self, **extra):
        return {"year": self.year, "month": self.month, **extra}

    def version_count(self):
        with self.engine.connect() as connection:
            return connection.execute(text("SELECT COUNT(*) FROM saved_schedule_versions")).scalar_one()

    @contextlib.contextmanager
    def capture_writes(self):
        statements = []

        def collect(connection, cursor, statement, parameters, context, executemany):
            if statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "ALTER", "CREATE", "DROP")):
                statements.append(statement)

        event.listen(self.engine, "before_cursor_execute", collect)
        try:
            yield statements
        finally:
            event.remove(self.engine, "before_cursor_execute", collect)

    def insert_prior_version(self, published):
        schedule = {"2027-01-30": {"1A": "Primary One"}, "2027-01-31": {"4": "Fourth Caller"}}
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO saved_schedule_versions (year,month,version,version_name,schedule_data,published) "
                "VALUES (2027,1,1,'Synthetic prior',:schedule,:published)"),
                {"schedule": json.dumps(schedule), "published": published})

    def insert_leave_and_independent_no_call(self):
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeon_availability (surgeon_id,request_type,date) VALUES (1,:kind,:day)"),
                [{"kind": "unavailable", "day": "2027-02-01"},
                 {"kind": "no_call", "day": "2027-01-31"},
                 {"kind": "study_leave", "day": "2027-02-05"}])

    def availability_context(self):
        rendered = []

        def capture(sender, template, context, **extra):
            rendered.append(context)

        with template_rendered.connected_to(capture, self.app):
            response = self.client.get("/availability?surgeon_id=1")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Auto no call", response.get_data(as_text=True))
        self.assertEqual(len(rendered), 1)
        return rendered[0]

    def test_admin_and_csrf_are_required_for_workspace_routes(self):
        for route in (
            "/schedule_workspace", "/api/scheduling/context?year=2027&month=2",
            "/list_schedule_versions?year=2027&month=2", "/scheduling_priorities",
        ):
            with self.subTest(route=route):
                response = self.client.get(route)
                self.assertEqual(response.status_code, 302)
                self.assertIn("/admin_login", response.headers["Location"])
        guest_token = self.get_token()
        denied = self.client.post("/save_schedule_version", json=self.payload(schedule={}),
                                  headers={"X-CSRFToken": guest_token})
        self.assertEqual(denied.status_code, 302)
        self.assertEqual(self.version_count(), 0)
        self.login()
        missing_csrf = self.client.post("/save_schedule_version", json=self.payload(schedule={}))
        self.assertEqual(missing_csrf.status_code, 400)
        self.assertEqual(self.version_count(), 0)
        context = self.client.get("/api/scheduling/context?year=2027&month=2")
        self.assertEqual(context.status_code, 200)

    def test_get_context_versions_and_legacy_pages_never_seed_or_write(self):
        self.login()
        with self.capture_writes() as writes:
            context = self.client.get("/api/scheduling/context?year=2027&month=2")
            versions = self.client.get("/list_schedule_versions?year=2027&month=2")
            for route in ("/new_schedule?year=2027&month=2", "/edit_publish?year=2027&month=2"):
                self.assertEqual(self.client.get(route).status_code, 302)
        self.assertEqual(context.status_code, 200)
        self.assertEqual(versions.get_json(), {"versions": []})
        self.assertTrue(context.get_json()["local_test"])
        self.assertEqual(len(context.get_json()["schedule"]), 28)
        self.assertEqual(writes, [])
        self.assertEqual(self.version_count(), 0)

    def test_context_availability_status_is_date_scoped_and_read_only(self):
        self.login()
        self.insert_leave_and_independent_no_call()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeon_availability (surgeon_id,request_type,date) VALUES (2,'unavailable',:day)"),
                [{'day': '2026-12-01'}, {'day': '2027-03-20'}])
        with self.capture_writes() as writes:
            response = self.client.get('/api/scheduling/context?year=2027&month=2')
        self.assertEqual(response.status_code, 200)
        context = response.get_json()
        statuses = context['availability_status']
        self.assertEqual(set(statuses), set(context['days']) | {'2027-01-30', '2027-01-31'})
        self.assertTrue(all(set(rows) == {str(sid) for sid in range(1, 8)} for rows in statuses.values()))
        self.assertNotIn('availability', context)
        self.assertNotIn('2026-12-01', json.dumps(statuses))
        self.assertNotIn('2027-03-20', json.dumps(statuses))
        self.assertEqual(statuses['2027-02-02']['1'], {
            'status': 'available', 'label': 'Available', 'reasons': [],
        })
        self.assertEqual(writes, [])

    def test_context_availability_status_marks_explicit_and_derived_requests(self):
        self.login()
        self.insert_leave_and_independent_no_call()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeon_availability (surgeon_id,request_type,date) VALUES (2,'no_call','2027-02-03')"))
        statuses = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()['availability_status']
        self.assertEqual(statuses['2027-02-01']['1']['status'], 'unavailable')
        self.assertEqual(statuses['2027-02-01']['1']['label'], 'Unavailable')
        self.assertEqual(statuses['2027-02-05']['1']['label'], 'Unavailable (study leave)')
        self.assertEqual(statuses['2027-02-04']['1']['label'], 'No call (automatic)')
        self.assertIn('Automatic no call before study leave on 2027-02-05.', statuses['2027-02-04']['1']['reasons'])
        self.assertEqual(statuses['2027-01-31']['1']['status'], 'no_call')
        self.assertIn('No-call request for 2027-01-31.', statuses['2027-01-31']['1']['reasons'])
        self.assertIn('Automatic no call before unavailability on 2027-02-01.', statuses['2027-01-31']['1']['reasons'])
        self.assertEqual(statuses['2027-02-03']['2']['label'], 'No call')

    def test_context_availability_status_combines_team_and_automatic_and_prioritizes_leave(self):
        self.login()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeon_availability (surgeon_id,request_type,date) VALUES (1,:kind,:day)"),
                [{'kind': 'study_leave', 'day': '2027-02-09'},
                 {'kind': 'unavailable', 'day': '2027-02-15'},
                 {'kind': 'study_leave', 'day': '2027-02-16'},
                 {'kind': 'no_call', 'day': '2027-02-15'}])
            connection.execute(text("UPDATE team_day_preferences SET preference=2 WHERE team='Team 1' AND weekday=0"))
            connection.execute(text("UPDATE global_config SET value='0' WHERE key='no_call_hard'"))
        statuses = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()['availability_status']
        self.assertEqual(statuses['2027-02-01']['1']['label'], 'No call (team)')
        self.assertEqual(statuses['2027-02-08']['1']['label'], 'No call (automatic, team)')
        self.assertEqual(statuses['2027-02-15']['1']['status'], 'unavailable')
        self.assertEqual(statuses['2027-02-15']['1']['label'], 'Unavailable')
        self.assertTrue(any('Automatic' in reason for reason in statuses['2027-02-15']['1']['reasons']))
        self.assertTrue(any('Team 1' in reason for reason in statuses['2027-02-15']['1']['reasons']))
        self.assertEqual(statuses['2027-02-08']['2']['status'], 'available')

    def test_context_availability_status_includes_next_month_and_year_boundary_sources(self):
        self.login()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeon_availability (surgeon_id,request_type,date) VALUES (1,'study_leave',:day)"),
                [{'day': '2027-01-01'}, {'day': '2027-03-01'}])
        january = self.client.get('/api/scheduling/context?year=2027&month=1').get_json()['availability_status']
        february = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()['availability_status']
        self.assertEqual(january['2026-12-31']['1']['label'], 'No call (automatic)')
        self.assertEqual(january['2027-01-01']['1']['label'], 'Unavailable (study leave)')
        self.assertEqual(february['2027-02-28']['1']['label'], 'No call (automatic)')
        self.assertNotIn('2027-03-01', february)

    def test_available_status_does_not_claim_rest_caps_or_duty_eligibility(self):
        self.login()
        self.insert_prior_version(published=True)
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE max_calls_config SET max_calls=0 WHERE level_group='1'"))
        context = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()
        self.assertEqual(context['availability_status'][self.first_day]['1'], {
            'status': 'available', 'label': 'Available', 'reasons': [],
        })
        self.assertEqual({surgeon['id'] for surgeon in context['surgeons']}, set(range(1, 8)))

    def test_picker_eligibility_matches_duty_rules_and_is_independent_of_availability(self):
        self.login()
        self.insert_leave_and_independent_no_call()
        with self.engine.begin() as db:
            db.execute(text("INSERT INTO surgeons (name,team,call_levels) VALUES "
                            "('Independent','Team 1','2A,2B'),('Dual','Team 1','2B,3')"))
        ctx = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()
        pools = {s['name']: s['eligible_levels'] for s in ctx['surgeons']}
        self.assertEqual(pools['Primary One'], ['1A', '1B'])
        self.assertEqual(pools['Supervised Two'], ['1A', '2A'])
        self.assertEqual(pools['Independent'], ['2A'])
        self.assertEqual(pools['Dual'], ['2B', '3'])
        self.assertEqual(pools['Urology Caller'], ['Urology'])

    def test_unpublished_history_does_not_satisfy_generation_boundary(self):
        self.login()
        self.insert_prior_version(published=False)
        with patch.object(scheduling_workspace.threading, "Thread") as thread:
            blocked = self.post_json("/start_solve", self.payload())
            self.assertEqual(blocked.status_code, 409)
            self.assertTrue(blocked.get_json()["prior"]["needs_confirmation"])
            thread.assert_not_called()
            accepted = self.post_json("/start_solve", self.payload(confirmed_empty=True))
            self.assertEqual(accepted.status_code, 200)
            self.assertIn("job_id", accepted.get_json())
            thread.return_value.start.assert_called_once()

    def test_published_prior_history_loads_automatically(self):
        self.login()
        self.insert_prior_version(published=True)
        context = self.client.get("/api/scheduling/context?year=2027&month=2").get_json()
        self.assertFalse(context["prior"]["needs_confirmation"])
        self.assertEqual(context["prior"]["schedule"]["2027-01-30"]["1A"], "Primary One")
        self.assertEqual(set(context["prior"]["sources"].values()), {"published"})
        with patch.object(scheduling_workspace.threading, "Thread") as thread:
            response = self.post_json("/start_solve", self.payload())
            self.assertEqual(response.status_code, 200)
            thread.return_value.start.assert_called_once()

    def test_saved_explicit_no_call_confirmation_allows_later_generation(self):
        self.login()
        saved = self.post_json("/save_prior_last_two", self.payload(m2={}, m1={}, confirmed_empty=True))
        self.assertEqual(saved.status_code, 200)
        self.assertFalse(saved.get_json()["prior"]["needs_confirmation"])
        with patch.object(scheduling_workspace.threading, "Thread") as thread:
            response = self.post_json("/start_solve", self.payload())
            self.assertEqual(response.status_code, 200)
            thread.return_value.start.assert_called_once()

    def test_invalid_schedule_ids_dates_and_shapes_are_rejected(self):
        self.login()
        invalid_schedules = [
            {self.first_day: {"1A": 99999}},
            {self.first_day: {"1A": True}},
            {"2027-03-01": {"1A": 1}},
            {self.first_day: {"unknown-duty": 1}},
            {self.first_day: [1, 2]},
            [self.first_day],
        ]
        for route in ("/api/scheduling/validate", "/save_schedule_version"):
            for schedule in invalid_schedules:
                with self.subTest(route=route, schedule=schedule):
                    response = self.post_json(route, self.payload(schedule=schedule))
                    self.assertEqual(response.status_code, 400)
                    self.assertIn("error", response.get_json())
        self.assertEqual(self.version_count(), 0)

    def test_invalid_fixed_assignments_and_prior_corrections_cannot_start_jobs(self):
        self.login()
        with patch.object(scheduling_workspace.threading, "Thread") as thread:
            invalid_fixed = self.post_json("/start_solve", self.payload(
                confirmed_empty=True, preassignments={self.first_day: {"1A": 99999}}))
            self.assertEqual(invalid_fixed.status_code, 400)
            invalid_prior = self.post_json("/start_solve", self.payload(
                confirmed_empty=True, prior_last_two={"m1": {"1A": 99999}}))
            self.assertEqual(invalid_prior.status_code, 400)
            thread.assert_not_called()

    def test_validation_reports_conflicts_without_persisting(self):
        self.login()
        schedule = {self.first_day: {"1A": 1, "1B": 1}, "2027-02-02": {"1A": 1}}
        with self.capture_writes() as writes:
            response = self.post_json("/api/scheduling/validate", self.payload(schedule=schedule))
        self.assertEqual(response.status_code, 200)
        report = response.get_json()
        self.assertGreater(report["summary"]["hard_violations"], 0)
        self.assertGreater(report["coverage"]["empty"], 0)
        self.assertIn("cohorts", report)
        self.assertEqual(writes, [])
        self.assertEqual(self.version_count(), 0)

    def test_warnings_allow_manual_save_and_publication_with_one_published_version(self):
        self.login()
        schedule = {self.first_day: {"1A": 1, "1B": 1}, "2027-02-02": {"1A": 1}}
        draft = self.post_json("/save_schedule_version", self.payload(
            schedule=schedule, publish=False, version_name="Synthetic draft"))
        self.assertEqual(draft.status_code, 200)
        self.assertGreater(draft.get_json()["report"]["summary"]["hard_violations"], 0)
        published = self.post_json("/save_schedule_version", self.payload(
            schedule=schedule, publish=True, version_name="Synthetic second version"))
        self.assertEqual(published.status_code, 200)
        first_version = draft.get_json()["version"]
        republished = self.post_json("/publish_schedule_version", self.payload(
            version=first_version, published=True))
        self.assertEqual(republished.status_code, 200)
        self.assertTrue(republished.get_json()["published"])
        self.assertGreater(republished.get_json()["report"]["summary"]["hard_violations"], 0)
        versions = self.client.get("/list_schedule_versions?year=2027&month=2").get_json()["versions"]
        self.assertEqual([version["version"] for version in versions if version["published"]], [first_version])
        self.assertEqual(len(versions), 2)

    def test_all_eleven_soft_rule_controls_and_settings_persist(self):
        self.login()
        identifiers = ["fairness", "primary_avoidance", "no_call", "spacing", "weekend_balance",
                       "consecutive_weekends", "team_days", "team_weekends", "urology_weekends",
                       "minimum_urology", "minimum_nlth"]
        rules = [{"id": identifier, "enabled": index % 2 == 0, "priority": 1 + index % 4,
                  "weight": 20 + index} for index, identifier in enumerate(identifiers)]
        response = self.post_json("/scheduling_priorities", {
            "rules": rules,
            "settings": {"no_call_hard": False, "spacing_threshold": 9, "unavail_credit_days": 5,
                         "max_weekend_calls": 4, "min_calls_nlth": 2, "fairness_hard_cap_range": 0},
            "team_day_prefs": {"Team 1": {"0": 2, "1": -1}},
        })
        self.assertEqual(response.status_code, 200)
        context = self.client.get("/api/scheduling/context?year=2027&month=2").get_json()
        actual = {rule["id"]: rule for rule in context["soft_rules"]}
        self.assertEqual(set(actual), set(identifiers))
        for expected in rules:
            for field in ("enabled", "priority", "weight"):
                self.assertEqual(actual[expected["id"]][field], expected[field])
        self.assertEqual(context["config"]["no_call_hard"], "0")
        self.assertEqual(context["config"]["spacing_threshold"], "9")
        self.assertEqual(context["config"]["unavail_credit_days"], "5")
        self.assertEqual(context["config"]["fairness_hard_cap_range"], "0")
        with self.engine.connect() as connection:
            stored = connection.execute(text(
                "SELECT value FROM global_config WHERE key='scheduling_soft_rules'")).scalar_one()
            preference = connection.execute(text(
                "SELECT preference FROM team_day_preferences WHERE team='Team 1' AND weekday=0")).scalar_one()
        self.assertEqual(json.loads(stored), rules)
        self.assertEqual(preference, 2)

    def test_request_page_shows_derived_no_call_sources_without_storing_rows(self):
        self.insert_leave_and_independent_no_call()
        with self.capture_writes() as writes:
            context = self.availability_context()
        self.assertEqual(writes, [])
        automatic = {item["date"]: item for item in context["automatic_no_calls"]}
        self.assertEqual(automatic, {
            "2027-01-31": {"date": "2027-01-31", "source_date": "2027-02-01",
                           "source_type": "unavailable", "also_explicit": True},
            "2027-02-04": {"date": "2027-02-04", "source_date": "2027-02-05",
                           "source_type": "study_leave", "also_explicit": False},
        })
        self.assertEqual(context["events"]["no_call"], [{"start": "2027-01-31", "end": "2027-01-31"}])
        with self.engine.connect() as connection:
            count = connection.execute(text("SELECT COUNT(*) FROM surgeon_availability")).scalar_one()
        self.assertEqual(count, 3)

    def test_deleting_leave_updates_automatic_request_without_removing_independent_no_call(self):
        self.login()
        self.insert_leave_and_independent_no_call()
        response = self.client.post("/delete_availability", data={
            "surgeon_id": 1, "csrf_token": self.csrf_token,
            "expected_versions": json.dumps(self.availability_context()["calendar_state"]["versions"]),
            "delete_requests": json.dumps([{"reqType": "unavailable", "start": "2027-02-01", "end": "2027-02-01"}]),
        })
        self.assertEqual(response.status_code, 302)
        context = self.availability_context()
        self.assertNotIn("2027-01-31", [item["date"] for item in context["automatic_no_calls"]])
        self.assertEqual(context["events"]["no_call"], [{"start": "2027-01-31", "end": "2027-01-31"}])
        with self.engine.connect() as connection:
            remaining = connection.execute(text(
                "SELECT request_type,date FROM surgeon_availability WHERE date='2027-01-31'"
            )).all()
        self.assertEqual(remaining, [("no_call", "2027-01-31")])

    def test_deleting_independent_request_retains_automatic_no_call_from_leave(self):
        self.login()
        self.insert_leave_and_independent_no_call()
        response = self.client.post("/delete_availability", data={
            "surgeon_id": 1, "csrf_token": self.csrf_token,
            "expected_versions": json.dumps(self.availability_context()["calendar_state"]["versions"]),
            "delete_requests": json.dumps([{"reqType": "no_call", "start": "2027-01-31", "end": "2027-01-31"}]),
        })
        self.assertEqual(response.status_code, 302)
        context = self.availability_context()
        automatic = {item["date"]: item for item in context["automatic_no_calls"]}
        self.assertEqual(automatic["2027-01-31"]["source_date"], "2027-02-01")
        self.assertFalse(automatic["2027-01-31"]["also_explicit"])
        self.assertNotIn("no_call", context["events"])
        with self.engine.connect() as connection:
            no_call_rows = connection.execute(text(
                "SELECT COUNT(*) FROM surgeon_availability WHERE request_type='no_call'")).scalar_one()
        self.assertEqual(no_call_rows, 0)


    def test_manual_credit_save_commits_after_surgeon_lookup(self):
        self.login()
        result = self.post_json('/save_surgeon_call_credits', {'credits': {'1': {'call_credit': -2}}})
        self.assertEqual(result.status_code, 200)
        with self.engine.connect() as connection:
            row = connection.execute(text('SELECT manual_less_calls_credit,manual_more_calls_credit FROM surgeons WHERE id=1')).one()
        self.assertEqual(tuple(row), (2, 0))

    def test_configure_max_calls_moves_2b_plus_3_balance_without_changing_eligibility(self):
        self.login()
        with self.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO surgeons (id,name,call_levels,team,nlth) VALUES (8,'Dual Caller','2B,3','Team 1',0)"))
        route = "/config_max_calls"
        self.assertIn(b'value="G3" selected', self.client.get(route).data)
        for pool in ("G2B", "G3"):
            result = self.client.post(route, data={"csrf_token": self.csrf_token, "l2g4_balance_group": pool,
                                                   "group_3": 5, "l2g4_max_2b": 2}, follow_redirects=True)
            self.assertIn(f'value="{pool}" selected'.encode(), result.data)
            ctx = self.client.get("/api/scheduling/context?year=2027&month=2").get_json()
            self.assertEqual(ctx["config"]["l2g4_balance_group"], pool)
            self.assertEqual((ctx["max_calls"]["3"], ctx["max_calls"]["l2g4_max_2b"]), (5, 2))
            schedule = {"2027-02-06": {"2B": 8}, "2027-02-10": {"3": 8}}
            report = self.post_json("/api/scheduling/validate", self.payload(schedule=schedule)).get_json()
            for summary, raw, weekends in ((ctx["report"], 0, 0), (report, 2, 1)):
                dual = [(group["id"], member["raw"], member["weekend_calls"])
                        for group in summary["cohorts"] for member in group["members"] if member["id"] == 8]
                self.assertEqual(dual, [(pool, raw, weekends)])
            days = self.client.get("/cohort_availability_data?start=2027-02-01&end=2027-02-02").get_json()
            self.assertIn(8, days["days"][self.first_day]["g3"]["available_ids"])

    def test_balance_option_rejects_invalid_group_and_preserves_omitted_value(self):
        self.login()
        data = {"csrf_token": self.csrf_token, "group_3": 5}
        self.client.post("/config_max_calls", data={**data, "l2g4_balance_group": "G2B"})
        self.client.post("/config_max_calls", data=data)
        with self.capture_writes() as writes:
            self.client.post("/config_max_calls", data={**data, "l2g4_balance_group": "G1", "group_3": 0})
        self.assertEqual(writes, [])
        context = self.client.get("/api/scheduling/context?year=2027&month=2").get_json()
        self.assertEqual(context["config"]["l2g4_balance_group"], "G2B")
        self.assertEqual(context["max_calls"]["3"], 5)

    def test_soft_minimum_does_not_raise_hard_maximum(self):
        self.login()
        result = self.client.post('/config_max_calls', data={
            'csrf_token': self.csrf_token, 'group_1': 7, 'group_2': 6, 'group_3': 5, 'group_4': 4,
            'urology_min': 8, 'urology_max': 2,
        })
        self.assertEqual(result.status_code, 302)
        with self.engine.connect() as connection:
            values = dict(connection.execute(text('SELECT level_group,max_calls FROM max_calls_config')).all())
        self.assertEqual(values['urology_max'], 2)
        self.assertEqual(values['urology_min'], 8)
        self.assertEqual([values[str(i)] for i in range(1,5)], [7,6,5,4])

    def test_legacy_save_forms_use_versioned_warning_permitted_workflow(self):
        self.login()
        result = self.client.post('/save_schedule', data={
            'csrf_token': self.csrf_token, 'year': self.year, 'month': self.month,
            'schedule_json': json.dumps({self.first_day: {'1A': 'Third Caller'}}),
        })
        self.assertEqual(result.status_code, 302)
        self.assertEqual(self.version_count(), 1)
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(text('SELECT COUNT(*) FROM saved_schedule')).scalar_one(), 1)
        result = self.client.post('/save_schedule_version_form', data={
            'csrf_token': self.csrf_token, 'year': self.year, 'month': self.month, 'publish': '1',
            'schedule_json_ids': json.dumps({self.first_day: {'1A': 5}}),
        })
        self.assertEqual(result.status_code, 302)
        self.assertEqual(self.version_count(), 2)
        with self.engine.connect() as connection:
            self.assertEqual(connection.execute(text('SELECT COUNT(*) FROM saved_schedule_versions WHERE published=1')).scalar_one(), 1)

    def test_stats_and_excel_count_combined_holiday_duties_once(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.login()
        schedule = {'2027-01-01': {'1A': 'Primary One', '1B': 'Primary One', 'Urology': 'Primary One'}}
        with self.engine.begin() as connection:
            connection.execute(text("INSERT INTO saved_schedule_versions (year,month,version,version_name,schedule_data,published) VALUES (2027,1,1,'Published synthetic',:schedule,1)"), {'schedule': json.dumps(schedule)})
        contexts = []
        def capture(sender, template, context, **extra):
            contexts.append(context)
        with template_rendered.connected_to(capture, self.app):
            response = self.client.get('/stats?start_year=2027&start_month=1&end_year=2027&end_month=1')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Primary One', response.get_data(as_text=True))
        response = self.client.post('/export_schedule', data={'csrf_token': self.csrf_token, 'year': 2027, 'month': 1, 'schedule_json': json.dumps(schedule)})
        self.assertEqual(response.status_code, 200)
        book = load_workbook(BytesIO(response.data), data_only=True)
        rows = list(book['Monthly Stats'].values)
        row = dict(zip(rows[0], rows[1]))
        self.assertEqual(row['Total Calls'], 1)
        self.assertEqual(row['Weekend Calls'], 1)

    def test_empty_schedule_can_be_exported(self):
        from io import BytesIO
        from openpyxl import load_workbook
        self.login()
        response = self.client.post('/export_schedule', data={'csrf_token': self.csrf_token, 'year': self.year, 'month': self.month, 'schedule_json': json.dumps({self.first_day: {}})})
        self.assertEqual(response.status_code, 200)
        self.assertIn('Monthly Stats', load_workbook(BytesIO(response.data)).sheetnames)

    def test_import_requires_admin_csrf_and_a_valid_file(self):
        route = '/api/scheduling/import'
        self.assertEqual(self.client.get(route + '-template?year=2027&month=2').status_code, 302)
        denied = self.client.post(route, data=self.payload(csrf_token=self.get_token()))
        self.assertEqual(denied.status_code, 302)
        self.login()
        self.assertEqual(self.client.post(route, data=self.payload()).status_code, 400)
        with self.capture_writes() as writes:
            for filename in ('broken.xlsx', 'broken.xls', 'broken.pdf', 'list.txt', ''):
                response = self.client.post(route, data=self.payload(
                    csrf_token=self.csrf_token, file=(BytesIO(b'invalid'), filename)))
                self.assertEqual(response.status_code, 400)
                self.assertIn('error', response.get_json())
            self.app.config['MAX_CONTENT_LENGTH'] = 1024
            response = self.client.post(route, data=self.payload(csrf_token=self.csrf_token,
                file=(BytesIO(b'x' * 1024), 'large.pdf')))
            self.assertEqual(response.status_code, 413)
        self.assertEqual(writes, [])

    def test_import_template_and_export_round_trip_to_separate_draft(self):
        from openpyxl import load_workbook
        self.login()
        published = self.post_json('/save_schedule_version', self.payload(
            schedule={self.first_day: {'1A': 2}}, publish=True))
        self.assertEqual(published.status_code, 200)
        with self.capture_writes() as writes:
            template = self.client.get('/api/scheduling/import-template?year=2027&month=2')
            book = load_workbook(BytesIO(template.data))
            sheet = book['Call Schedule']
            self.assertEqual(sheet.max_row, 29)
            self.assertEqual(sheet['A29'].value.date().isoformat(), '2027-02-28')
            sheet['B2'] = ' primary  ONE '
            sheet['C2'] = sheet['D2'] = 'Urology Caller'
            sheet['H2'] = 'Fourth Caller'
            filled = BytesIO()
            book.save(filled)
            filled.seek(0)
            response = self.client.post('/api/scheduling/import', data=self.payload(
                csrf_token=self.csrf_token, file=(filled, 'template.xlsx')))
            self.assertEqual(response.status_code, 200)
            preview = response.get_json()
            self.assertEqual(preview['assignments'], 4)
            self.assertEqual(preview['dates'], 28)
            self.assertEqual(preview['missing_levels'], [])
            self.assertEqual(preview['schedule'][self.first_day], {
                '1A': 1, '1B': 7, 'Urology': 7, '2A': None, '2B': None, '3': None, '4': 6})
            source = {self.first_day: {'1A': 'Primary One', '1B': 'Urology Caller',
                                       'Urology': 'Urology Caller', '4': 'Fourth Caller'}}
            export = self.client.post('/export_schedule', data=self.payload(
                csrf_token=self.csrf_token, schedule_json=json.dumps(source)))
            self.assertEqual(export.status_code, 200)
            imported = self.client.post('/api/scheduling/import', data=self.payload(
                file=(BytesIO(export.data), 'call_list.xlsx')), headers={'X-CSRFToken': self.csrf_token})
            self.assertEqual(imported.get_json()['schedule'], preview['schedule'])
        self.assertEqual(writes, [])
        saved = self.post_json('/save_schedule_version', self.payload(
            schedule=preview['schedule'], publish=False)).get_json()
        self.assertFalse(saved['published'])
        self.assertEqual(self.version_count(), 2)
        loaded = self.client.get('/load_schedule_version?year=2027&month=2&version=2').get_json()
        self.assertEqual(loaded['schedule'], preview['schedule'])
        public = self.app.test_client().get('/saved_schedule?year=2027&month=2').get_data(as_text=True)
        self.assertIn('Primary Two', public)
        self.assertNotIn('Primary One', public)

    def test_validation_uses_submitted_locks_including_clearing_them(self):
        self.login()
        schedule = {self.first_day: {'1A': 5}}
        with self.engine.begin() as connection:
            connection.execute(text('INSERT INTO preassignments (year,month,preassignment_data) VALUES (:y,:m,:data)'), {'y': self.year, 'm': self.month, 'data': json.dumps(schedule)})
        for fixed, expected in (({}, False), (schedule, True)):
            response = self.post_json('/api/scheduling/validate', self.payload(schedule=schedule, preassignments=fixed))
            self.assertEqual(response.status_code, 200)
            issue = next(item for item in response.get_json()['issues'] if item['code']=='eligibility')
            self.assertEqual(issue['override'], expected)

    def exception_warning_id(self, schedule, code='same_day_duties'):
        response = self.post_json('/api/scheduling/validate', self.payload(schedule=schedule))
        self.assertEqual(response.status_code, 200)
        report = response.get_json()
        issue = next(issue for issue in report['issues'] if issue['code'] == code)
        self.assertRegex(issue['id'], r'^[0-9a-f]{64}$')
        return issue['id'], report

    def stored_exception_envelope(self, version):
        with self.engine.connect() as connection:
            value = connection.execute(text('SELECT value FROM global_config WHERE key=:key'),
                {'key': scheduling_workspace._exception_key(self.year, self.month, version)}).scalar_one()
        return json.loads(value)

    def load_exception_version(self, version):
        response = self.client.get(f'/load_schedule_version?year={self.year}&month={self.month}&version={version}')
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def test_exception_acceptance_persists_without_changing_schedule_json(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, original_report = self.exception_warning_id(schedule)
        response = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id, warning_id, '0' * 64]))
        self.assertEqual(response.status_code, 200)
        saved = response.get_json()
        self.assertEqual(saved['accepted_exceptions'], [warning_id])
        report = saved['report']
        self.assertEqual(report['summary']['hard_violations'], original_report['summary']['hard_violations'])
        self.assertEqual(len(report['issues']), len(original_report['issues']))
        self.assertEqual(report['summary']['accepted_warnings'], 1)
        self.assertEqual(report['summary']['active_warnings'], len(report['issues']) - 1)
        self.assertTrue(next(issue for issue in report['issues'] if issue['id'] == warning_id)['accepted'])
        with self.engine.connect() as connection:
            row = connection.execute(text('SELECT id,schedule_data FROM saved_schedule_versions WHERE version=:v'),
                                     {'v': saved['version']}).mappings().one()
        roster = json.loads(row['schedule_data'])
        self.assertEqual(set(roster), set(scheduling_workspace._days(self.year, self.month)))
        self.assertEqual(roster[self.first_day]['1A'], 'Primary One')
        self.assertTrue(all(set(assignments) == set(scheduling_workspace.LEVELS) for assignments in roster.values()))
        self.assertEqual(self.stored_exception_envelope(saved['version']),
                         {'version_id': row['id'], 'accepted_exceptions': [warning_id]})
        with self.capture_writes() as writes:
            loaded = self.load_exception_version(saved['version'])
            context = self.client.get('/api/scheduling/context?year=2027&month=2').get_json()
        self.assertEqual(writes, [])
        self.assertEqual(loaded['accepted_exceptions'], [warning_id])
        self.assertEqual(context['accepted_exceptions'], [warning_id])
        self.assertEqual(context['report']['accepted_exceptions'], [warning_id])
        self.assertFalse(any(key.startswith('schedule_exceptions_v1_') for key in context['config']))

    def test_exception_validate_labels_warnings_without_writing(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, original = self.exception_warning_id(schedule)
        with self.capture_writes() as writes:
            response = self.post_json('/api/scheduling/validate', self.payload(
                schedule=schedule, accepted_exceptions=[warning_id]))
        self.assertEqual(response.status_code, 200)
        report = response.get_json()
        self.assertEqual(report['accepted_exceptions'], [warning_id])
        self.assertEqual(report['summary']['hard_violations'], original['summary']['hard_violations'])
        self.assertEqual(writes, [])
        self.assertEqual(self.version_count(), 0)

    def test_exception_overwrite_omission_preserves_and_empty_list_clears(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        first = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()
        version = first['version']
        preserved = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, overwrite_version=version)).get_json()
        self.assertEqual(preserved['accepted_exceptions'], [warning_id])
        cleared = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, overwrite_version=version, accepted_exceptions=[])).get_json()
        self.assertEqual(cleared['accepted_exceptions'], [])
        self.assertEqual(cleared['report']['summary']['accepted_warnings'], 0)
        self.assertEqual(self.stored_exception_envelope(version)['accepted_exceptions'], [])
        self.assertEqual(self.load_exception_version(version)['accepted_exceptions'], [])

    def test_acceptance_survives_transient_manual_override_markers(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        saved = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, manual_assignments=schedule, accepted_exceptions=[warning_id])).get_json()
        issue = next(item for item in saved['report']['issues'] if item['id'] == warning_id)
        self.assertTrue(issue['override'])
        loaded = self.load_exception_version(saved['version'])
        self.assertEqual(loaded['accepted_exceptions'], [warning_id])
        issue = next(item for item in loaded['report']['issues'] if item['id'] == warning_id)
        self.assertFalse(issue['override'])
        self.assertTrue(issue['accepted'])

    def test_exception_acceptances_are_isolated_between_versions(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        accepted = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()
        fresh = self.post_json('/save_schedule_version', self.payload(schedule=schedule)).get_json()
        copied = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()
        self.assertEqual(self.load_exception_version(accepted['version'])['accepted_exceptions'], [warning_id])
        self.assertEqual(fresh['accepted_exceptions'], [])
        self.assertEqual(self.load_exception_version(fresh['version'])['accepted_exceptions'], [])
        self.assertEqual(self.load_exception_version(copied['version'])['accepted_exceptions'], [warning_id])
        self.assertNotEqual(self.stored_exception_envelope(accepted['version'])['version_id'],
                            self.stored_exception_envelope(copied['version'])['version_id'])

    def test_publish_preserves_existing_acceptances_unless_explicitly_cleared(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        version = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()['version']
        published = self.post_json('/publish_schedule_version', self.payload(version=version, published=True))
        self.assertEqual(published.status_code, 200)
        self.assertEqual(published.get_json()['accepted_exceptions'], [warning_id])
        self.assertGreater(published.get_json()['report']['summary']['hard_violations'], 0)
        self.assertTrue(self.load_exception_version(version)['published'])
        cleared = self.post_json('/publish_schedule_version', self.payload(
            version=version, published=True, accepted_exceptions=[]))
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.get_json()['accepted_exceptions'], [])

    def test_changed_assignment_drops_stale_acceptance_without_get_writes(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        version = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()['version']
        # Simulate an edit made by the original app, which knows nothing about acknowledgements.
        changed = {self.first_day: {'1A': 'Primary Two', '1B': 'Primary Two'}}
        with self.engine.begin() as connection:
            connection.execute(text('UPDATE saved_schedule_versions SET schedule_data=:data WHERE version=:v'),
                               {'data': json.dumps(changed), 'v': version})
        with self.capture_writes() as writes:
            loaded = self.load_exception_version(version)
        self.assertEqual(writes, [])
        self.assertEqual(loaded['accepted_exceptions'], [])
        issue = next(item for item in loaded['report']['issues'] if item['code'] == 'same_day_duties')
        self.assertNotEqual(issue['id'], warning_id)
        self.assertFalse(issue['accepted'])
        self.assertEqual(self.stored_exception_envelope(version)['accepted_exceptions'], [warning_id])
        saved = self.post_json('/save_schedule_version', self.payload(schedule=changed, overwrite_version=version))
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.stored_exception_envelope(version)['accepted_exceptions'], [])

    def test_changed_relevant_rule_invalidates_acceptance_even_when_warning_remains(self):
        self.login()
        schedule = {self.first_day: {'1A': 1}, '2027-02-04': {'1A': 1}}
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE max_calls_config SET max_calls=0 WHERE level_group='1'"))
        warning_id, _ = self.exception_warning_id(schedule, 'monthly_cap')
        version = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()['version']
        with self.engine.begin() as connection:
            connection.execute(text("UPDATE max_calls_config SET max_calls=1 WHERE level_group='1'"))
        with self.capture_writes() as writes:
            loaded = self.load_exception_version(version)
        self.assertEqual(writes, [])
        self.assertEqual(loaded['accepted_exceptions'], [])
        current = next(issue for issue in loaded['report']['issues'] if issue['code'] == 'monthly_cap')
        self.assertNotEqual(current['id'], warning_id)
        self.assertFalse(current['accepted'])

    def test_invalid_exception_payloads_are_rejected_without_writes(self):
        self.login()
        invalid_values = [None, {}, True, 1, '[]', ['bad'], [True], [['0' * 64]],
                          ['g' * 64], ['0' * 63], ['0' * 65]]
        for route in ('/api/scheduling/validate', '/save_schedule_version'):
            for value in invalid_values:
                with self.subTest(route=route, value=value), self.capture_writes() as writes:
                    response = self.post_json(route, self.payload(schedule={}, accepted_exceptions=value))
                    self.assertEqual(response.status_code, 400)
                    self.assertIn('accepted_exceptions', response.get_json()['error'])
                    self.assertEqual(writes, [])
        self.assertEqual(self.version_count(), 0)

    def test_exception_storage_failure_rolls_back_the_version_write(self):
        self.login()
        with patch.object(scheduling_workspace, '_write_accepted_exceptions', side_effect=RuntimeError('synthetic write failure')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic write failure'):
                self.post_json('/save_schedule_version', self.payload(schedule={}, accepted_exceptions=[]))
        self.assertEqual(self.version_count(), 0)
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        version = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()['version']
        changed = {self.first_day: {'1A': 2, '1B': 2}}
        with patch.object(scheduling_workspace, '_write_accepted_exceptions', side_effect=RuntimeError('synthetic overwrite failure')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic overwrite failure'):
                self.post_json('/save_schedule_version', self.payload(
                    schedule=changed, overwrite_version=version, accepted_exceptions=[]))
        loaded = self.load_exception_version(version)
        self.assertEqual(loaded['schedule'][self.first_day]['1A'], 1)
        self.assertEqual(loaded['accepted_exceptions'], [warning_id])
        self.assertEqual(self.version_count(), 1)

    def test_orphaned_acceptances_do_not_follow_a_reused_version_number(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, _ = self.exception_warning_id(schedule)
        version = self.post_json('/save_schedule_version', self.payload(
            schedule=schedule, accepted_exceptions=[warning_id])).get_json()['version']
        old_id = self.stored_exception_envelope(version)['version_id']
        with self.engine.begin() as connection:
            row = connection.execute(text('SELECT schedule_data FROM saved_schedule_versions WHERE version=:v'),
                                     {'v': version}).mappings().one()
            connection.execute(text('DELETE FROM saved_schedule_versions WHERE version=:v'), {'v': version})
            connection.execute(text(
                'INSERT INTO saved_schedule_versions (id,year,month,version,version_name,schedule_data,published) '
                "VALUES (:id,:y,:m,:v,'Replacement',:data,0)"),
                {'id': old_id + 1000, 'y': self.year, 'm': self.month, 'v': version, 'data': row['schedule_data']})
        with self.capture_writes() as writes:
            loaded = self.load_exception_version(version)
        self.assertEqual(writes, [])
        self.assertEqual(loaded['accepted_exceptions'], [])
        self.assertFalse(any(issue['accepted'] for issue in loaded['report']['issues']))
        self.assertEqual(self.stored_exception_envelope(version)['version_id'], old_id)

    def test_generation_stream_delivers_progress_and_roster_without_a_poll_or_database_write(self):
        self.login()
        self.app.config["SOLVE_REQUEST_BUDGET_SECONDS"] = 290
        self.app.config["SOLVE_SEARCH_WORKERS"] = 2

        def solve(**kwargs):
            self.assertEqual(kwargs["preassignments"][self.first_day]["3"], 5)
            self.assertIsNotNone(kwargs["request_deadline"])
            self.assertEqual(kwargs["num_search_workers"], 2)
            kwargs["progress_callback"]({"stage": "clinical_coverage"})
            return {self.first_day: {"3": "Third Caller"}, "__solver_mode__": "test_mode"}, 7

        with self.capture_writes() as writes, patch("scheduler.solve_schedule_or_tools", side_effect=solve):
            response = self.stream_solve(confirmed_empty=True, preassignments={self.first_day: {"3": 5}})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "application/x-ndjson")
            self.assertTrue(response.cache_control.no_store)
            updates = [json.loads(line) for line in response.response if line.strip()]
        self.assertEqual(writes, [])
        self.assertEqual([u["status"] for u in updates], ["running", "running", "done"])
        self.assertEqual(updates[1]["progress"]["stage"], "clinical_coverage")
        result = updates[-1]
        self.assertNotIn("job_id", result)
        self.assertNotIn("cancel_event", result)
        self.assertEqual(len(result["solution"]), 28)
        self.assertEqual(result["solution"][self.first_day]["3"], 5)
        self.assertEqual(result["best"], 7)
        self.assertEqual(result["solver_mode"], "test_mode")
        self.assertEqual(result["accepted_exceptions"], [])
        self.assertIn("cohorts", result["report"])

    def test_stream_disconnect_signals_the_active_solver(self):
        self.login()
        stopped = threading.Event()

        def solve(**kwargs):
            kwargs["progress_callback"]({"stage": "clinical_coverage"})
            if kwargs["cancel_event"].wait(5):
                stopped.set()
            return {"errors": ["Stopped"]}, None

        with patch("scheduler.solve_schedule_or_tools", side_effect=solve):
            response = self.stream_solve(confirmed_empty=True)
            try:
                chunks = iter(response.response)
                self.assertEqual(json.loads(next(chunks))["status"], "running")
                self.assertEqual(json.loads(next(chunks))["progress"]["stage"], "clinical_coverage")
            finally:
                response.close()
            self.assertTrue(stopped.wait(2))

    def test_stream_returns_errors_and_diagnostics_without_an_incomplete_roster(self):
        self.login()
        failure = {"errors": ["No solution"], "analysis": {"stage": "coverage"}, "__report__": {"stages": []}}
        with patch("scheduler.solve_schedule_or_tools", return_value=(failure, None)):
            response = self.stream_solve(confirmed_empty=True)
            last = json.loads(response.data.splitlines()[-1])
        self.assertEqual(last["status"], "failed")
        self.assertEqual(last["errors"], failure["errors"])
        self.assertEqual(last["analysis"], failure["analysis"])
        self.assertEqual(last["report"], failure["__report__"])
        self.assertNotIn("solution", last)

    def test_stream_keeps_authentication_csrf_and_prior_checks(self):
        self.csrf_token = self.get_token()
        self.assertEqual(self.stream_solve().status_code, 302)
        self.login()
        with patch.object(scheduling_workspace.threading, "Thread") as thread:
            response = self.stream_solve()
            self.assertEqual(response.status_code, 409)
            self.assertTrue(response.get_json()["prior"]["needs_confirmation"])
            self.csrf_token = ""
            self.assertEqual(self.stream_solve(confirmed_empty=True).status_code, 400)
            thread.assert_not_called()

    def test_generation_starts_with_no_accepted_exceptions(self):
        self.login()
        schedule = {self.first_day: {'1A': 1, '1B': 1}}
        warning_id, report = self.exception_warning_id(schedule)
        report = scheduling_workspace._decorate_report(report, [warning_id])
        solution = dict(schedule, __report__=report)
        class ImmediateThread:
            def __init__(self, target, args=(), daemon=None):
                self.target, self.args = target, args
            def start(self):
                self.target(*self.args)
        with patch.object(scheduling_workspace.threading, 'Thread', ImmediateThread), \
             patch('scheduler.solve_schedule_or_tools', return_value=(solution, 0)):
            started = self.post_json('/start_solve', self.payload(confirmed_empty=True, accepted_exceptions=[warning_id]))
        self.assertEqual(started.status_code, 200)
        result = self.client.get('/solve_status/' + started.get_json()['job_id']).get_json()
        self.assertEqual(result['status'], 'done')
        self.assertEqual(result['accepted_exceptions'], [])
        self.assertEqual(result['report']['accepted_exceptions'], [])
        self.assertFalse(any(issue['accepted'] for issue in result['report']['issues']))

    def test_default_factory_never_initializes_shared_database(self):
        with patch.object(app_module, 'init_db') as initialize:
            app_module.create_app()
        initialize.assert_not_called()


if __name__ == "__main__":
    unittest.main()
